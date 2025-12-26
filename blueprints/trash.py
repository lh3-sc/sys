"""
回收站管理模块
提供文件/文件夹的软删除、还原、清空等功能
支持基于角色的权限控制
"""
import os
import json
import shutil
from flask import Blueprint, request, jsonify

from sys.config import BASE_CHECK_PATH, CHECKLIST_ROOT, TRASH_ROOT
from sys.security import login_required, current_user
from sys.services.permission_service import Permission
from sys.db import execute, query
from sys.services.audit_service import log_action

bp_trash = Blueprint('trash', __name__, url_prefix='/api/files/trash')


# ==================== 辅助函数 ====================

def _ensure_trash_root():
    """确保回收站根目录存在"""
    try:
        if TRASH_ROOT:
            os.makedirs(TRASH_ROOT, exist_ok=True)
            # 迁移旧索引文件（向后兼容）
            legacy_idx = os.path.join(TRASH_ROOT, '_index.json')
            new_idx = _trash_index_path()
            if os.path.exists(legacy_idx) and not os.path.exists(new_idx):
                shutil.move(legacy_idx, new_idx)
    except Exception as e:
        print(f'[回收站] 初始化目录失败: {e}')


def _trash_index_path():
    """获取回收站索引文件路径（放在 Multidata_files 根目录）"""
    base = os.path.dirname(TRASH_ROOT or '')
    return os.path.join(base or '', '_trash_index.json')


def _read_trash_index():
    """读取回收站索引（向后兼容）"""
    try:
        p = _trash_index_path()
        if os.path.exists(p):
            with open(p, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        print(f'[回收站] 读取索引失败: {e}')
    return {}


def _write_trash_index(idx: dict):
    """写入回收站索引"""
    try:
        p = _trash_index_path()
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f'[回收站] 写入索引失败: {e}')


def _record_trash(trash_path: str, original_path: str, username: str | None = None, 
                  uploader_name: str | None = None, uploader_id: int | None = None):
    """记录删除的文件到索引和数据库"""
    try:
        idx = _read_trash_index()
        idx[trash_path] = {
            'original_path': original_path,
            'deleted_by': username,
            'uploader': uploader_name,
            'uploader_id': uploader_id
        }
        _write_trash_index(idx)
    except Exception as e:
        print(f'[回收站] 记录索引失败: {e}')


def _lookup_trash(trash_path: str) -> dict | None:
    """查找回收站索引"""
    try:
        idx = _read_trash_index()
        return idx.get(trash_path)
    except Exception:
        return None


def _remove_trash_record(trash_path: str):
    """从索引中移除记录"""
    try:
        idx = _read_trash_index()
        if trash_path in idx:
            del idx[trash_path]
            _write_trash_index(idx)
    except Exception as e:
        print(f'[回收站] 移除索引记录失败: {e}')


def _delete_db_records_for_trash(trash_path: str, original_path: str = None):
    """删除回收站项目对应的数据库记录（仅删除 folders 表）
    
    注意：不删除 files 表记录！
    原因：文件删除到回收站时，files 表记录已经被删除了。
    如果用户之后上传了同名文件，那是新的记录，清空回收站不应该影响它。
    
    Args:
        trash_path: 回收站中的路径（用于回退逻辑）
        original_path: 原始路径（从 trash 表读取，优先使用）
    """
    try:
        # 优先使用传入的 original_path，否则尝试从 trash_path 推断
        if original_path:
            original_full_path = original_path
        else:
            # 回退：从 trash_path 推断（不可靠，但保持向后兼容）
            rel_from_trash = os.path.relpath(trash_path, TRASH_ROOT)
            original_full_path = os.path.join(CHECKLIST_ROOT or BASE_CHECK_PATH, rel_from_trash)
        
        print(f'[删除DB记录] 准备删除 folders 记录: {original_full_path}')
        
        # 如果是目录，删除所有子项的 folders 记录
        raw_prefix = original_full_path.rstrip('\\/')
        like_escaped = raw_prefix.replace('\\', '\\\\') + '%'
        like_plain = raw_prefix + '%'
        alt_like = raw_prefix.replace('\\', '/') + '%'
        
        # 注意：不删除 files 表记录！
        # 文件删除到回收站时，files 表记录已经被删除。
        # 如果有同名新文件，那是新的记录，不应该被影响。
        
        # 删除 folders 表记录
        try:
            execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (like_escaped,))
        except Exception:
            pass
        try:
            execute("DELETE FROM folders WHERE path LIKE %s", (like_plain,))
        except Exception:
            pass
        try:
            execute("DELETE FROM folders WHERE REPLACE(path,'\\\\','/') LIKE %s", (alt_like,))
        except Exception:
            pass
        
        # 删除精确路径的 folders 记录
        execute("DELETE FROM folders WHERE path=%s", (original_full_path,))
        
        print(f'[删除DB记录] 已删除 {original_full_path} 的 folders 记录')
    except Exception as e:
        print(f'[删除DB记录] 失败: {e}')


def _get_base_for_path(p: str) -> str | None:
    """获取路径对应的基础目录"""
    try:
        real = os.path.realpath(p)
        if CHECKLIST_ROOT:
            check_root = os.path.realpath(CHECKLIST_ROOT)
            if real.startswith(check_root):
                return check_root
        if BASE_CHECK_PATH:
            base_check = os.path.realpath(BASE_CHECK_PATH)
            if real.startswith(base_check):
                return base_check
    except Exception:
        pass
    return CHECKLIST_ROOT or BASE_CHECK_PATH


def _rel_from_base(path: str, base_path: str) -> str:
    """计算相对于基础路径的相对路径"""
    try:
        base = os.path.realpath(base_path)
        real = os.path.realpath(path)
        if real.startswith(base):
            rel = real[len(base):].lstrip('\\/')
            return rel
    except Exception:
        pass
    return os.path.basename(path)


# ==================== API 端点 ====================

@bp_trash.get('')
@login_required
def list_trash():
    """
    列出回收站内容（基于角色过滤）
    - admin: 所有内容
    - mine_admin: 所属矿区的内容
    - check_admin: 所管理检查的内容
    - uploader: 自己删除的内容
    """
    user = current_user() or {}
    role = user.get('role')
    username = user.get('username', '')
    perm = Permission(user)
    
    _ensure_trash_root()
    
    items = []
    try:
        # 根据角色构建不同的SQL查询
        if role == 'admin':
            # 系统管理员：看到所有删除的文件和文件夹
            rows = query('SELECT id, name, type, path, original_path, deleted_by, deleted_at FROM trash ORDER BY deleted_at DESC')
        elif role == 'mine_admin':
            # 矿区管理员：看到自己所属矿区下的所有文件和文件夹
            user_mines = user.get('mines', [])
            if not user_mines:
                rows = []
            else:
                # original_path 是完整路径，需要匹配路径中包含矿区名称
                # 例如: D:\HX\Multidata_files\check\青东矿\...
                # 注意：在SQL LIKE中，反斜杠需要转义为 \\\\（四个反斜杠表示一个字面反斜杠）
                # 注意：在Python DB-API中，%需要转义为%%（因为%用作参数占位符）
                mine_conditions = []
                for mine in user_mines:
                    # 转义矿区名称中的特殊字符
                    escaped_mine = mine.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    # 匹配以下情况：
                    # 1. 路径中包含 "\\矿区\\" (矿区是中间节点)
                    # 2. 路径中包含 "/矿区/" (矿区是中间节点，Unix风格)
                    # 3. 路径以 "\\矿区" 结尾 (矿区本身)
                    # 4. 路径以 "/矿区" 结尾 (矿区本身，Unix风格)
                    # MySQL中LIKE需要用\\\\来匹配一个反斜杠
                    # Python DB-API需要用%%来表示字面%
                    mine_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}' OR original_path LIKE '%%/{escaped_mine}')")
                sql = f'SELECT id, name, type, path, original_path, deleted_by, deleted_at FROM trash WHERE ({" OR ".join(mine_conditions)}) ORDER BY deleted_at DESC'
                rows = query(sql)
        elif role == 'check_admin':
            # 检查管理员：看到当前检查下的所有文件和文件夹
            user_checks = user.get('checks', [])
            if not user_checks:
                rows = []
            else:
                # original_path 是完整路径，需要匹配路径中包含检查名称
                # 例如: D:\HX\Multidata_files\check\青东矿\机电\变电所检查\...
                check_conditions = []
                for ck in user_checks:
                    mine = ck.get('mine', '')
                    category = ck.get('category', '')
                    check = ck.get('check', '')
                    
                    # 转义特殊字符
                    escaped_mine = mine.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    escaped_category = category.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    escaped_check = check.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    
                    if mine and category and check:
                        # 匹配完整路径中包含 "\矿区\类别\检查\" 或 "/矿区/类别/检查/" 或 "\矿区\类别\检查" 结尾
                        # MySQL中LIKE需要用\\\\来匹配一个反斜杠
                        # Python DB-API需要用%%来表示字面%
                        check_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\{escaped_category}\\\\\\\\{escaped_check}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/{escaped_category}/{escaped_check}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\{escaped_category}\\\\\\\\{escaped_check}' OR original_path LIKE '%%/{escaped_mine}/{escaped_category}/{escaped_check}')")
                    elif mine and check:
                        # 如果没有类别信息，匹配 "\矿区\*\检查\" 或 "/矿区/*/检查/"
                        check_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%\\\\\\\\{escaped_check}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/%%/{escaped_check}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%\\\\\\\\{escaped_check}' OR original_path LIKE '%%/{escaped_mine}/%%/{escaped_check}')")
                if check_conditions:
                    sql = f"SELECT id, name, type, path, original_path, deleted_by, deleted_at FROM trash WHERE ({' OR '.join(check_conditions)}) ORDER BY deleted_at DESC"
                    rows = query(sql)
                else:
                    rows = []
        else:
            # 普通上传用户：只能看到自己删除的文件和文件夹
            rows = query('SELECT id, name, type, path, original_path, deleted_by, deleted_at FROM trash WHERE deleted_by=%s ORDER BY deleted_at DESC', (username,))
        
        for r in rows:
            tid, name, item_type, path, original_path, deleted_by, deleted_at = r
            # 验证文件/文件夹是否真实存在
            if path and os.path.exists(path):
                items.append({
                    'id': tid,
                    'name': name,
                    'path': path,
                    'type': item_type,
                    'original_path': original_path,
                    'deleted_at': str(deleted_at) if deleted_at else None,
                    'deleted_by': deleted_by
                })
    except Exception as e:
        print(f'[回收站] 查询失败: {e}')
    
    # 如果数据库为空，回退到文件索引（向后兼容）
    if not items:
        try:
            idx = _read_trash_index()
            for trash_path, meta in idx.items():
                if os.path.exists(trash_path):
                    original = meta.get('original_path', '')
                    deleted_by = meta.get('deleted_by', '')
                    
                    # 应用角色过滤
                    show_item = False
                    if role == 'admin':
                        show_item = True
                    elif role == 'mine_admin':
                        user_mines = user.get('mines', [])
                        for mine in user_mines:
                            # 更精确的路径匹配，支持Windows和Unix路径分隔符
                            # 匹配：路径包含"\矿区\"或"/矿区/"，或以"\矿区"或"/矿区"结尾
                            if (f'\\{mine}\\' in original or f'/{mine}/' in original or 
                                original.endswith(f'\\{mine}') or original.endswith(f'/{mine}')):
                                show_item = True
                                break
                    elif role == 'check_admin':
                        user_checks = user.get('checks', [])
                        for ck in user_checks:
                            mine = ck.get('mine', '')
                            category = ck.get('category', '')
                            check = ck.get('check', '')
                            if mine and category and check:
                                # 匹配完整路径（支持Windows和Unix路径）
                                win_path = f'{mine}\\{category}\\{check}'
                                unix_path = f'{mine}/{category}/{check}'
                                if (f'\\{win_path}\\' in original or f'/{unix_path}/' in original or 
                                    original.endswith(f'\\{win_path}') or original.endswith(f'/{unix_path}')):
                                    show_item = True
                                    break
                            elif mine and check:
                                # 兼容没有类别的情况
                                if ((f'\\{mine}\\' in original and f'\\{check}\\' in original) or
                                    (f'/{mine}/' in original and f'/{check}/' in original) or
                                    original.endswith(f'\\{check}') or original.endswith(f'/{check}')):
                                    show_item = True
                                    break
                    else:
                        if deleted_by == username:
                            show_item = True
                    
                    if show_item:
                        items.append({
                            'name': os.path.basename(trash_path),
                            'path': trash_path,
                            'type': 'folder' if os.path.isdir(trash_path) else 'file',
                            'original_path': original,
                            'deleted_by': deleted_by
                        })
        except Exception as e:
            print(f'[回收站] 从索引读取失败: {e}')
    
    return jsonify({'success': True, 'items': items})


@bp_trash.post('/restore')
@login_required
def restore_from_trash():
    """
    还原文件/文件夹（基于角色权限检查）
    """
    user = current_user() or {}
    role = user.get('role')
    username = user.get('username', '')
    trash_path = (request.json.get('path') if request.is_json else request.form.get('path')) or ''
    trash_id = (request.json.get('id') if request.is_json else request.form.get('id')) or None
    if not trash_path:
        return jsonify({'success': False, 'error': '缺少参数'}), 400
    
    # 优先从 trash 表读取元数据
    meta = None
    original = None
    deleted_by = None
    try:
        if trash_id:
            rows = query('SELECT original_path, deleted_by FROM trash WHERE id=%s LIMIT 1', (trash_id,))
        else:
            rows = query('SELECT original_path, deleted_by FROM trash WHERE path=%s LIMIT 1', (trash_path,))
        if rows:
            original = rows[0][0]
            deleted_by = rows[0][1]
            meta = {'original_path': original, 'deleted_by': deleted_by}
    except Exception as e:
        print(f'[还原] 从trash表读取失败: {e}')
    
    # 回退：从文件索引读取
    if not meta:
        meta = _lookup_trash(trash_path)
    if not meta:
        return jsonify({'success': False, 'error': '索引缺失，无法还原'}), 400
    if not original:
        original = meta.get('original_path')
    if not original:
        return jsonify({'success': False, 'error': '原始路径缺失'}), 400
    if not deleted_by:
        deleted_by = meta.get('deleted_by', '')
    
    # 权限检查：根据角色判断是否有权限还原该文件
    # 规则：只要用户能在列表中看到（list_trash有权限查询到），就能还原
    has_permission = False
    perm = Permission(user)
    
    if perm.is_admin():
        # 系统管理员可以还原所有文件
        has_permission = True
    elif perm.is_mine_admin():
        # 矿区管理员可以还原所属矿区的文件
        user_mines = user.get('mines', [])
        for mine in user_mines:
            # 支持 Windows 和 Unix 风格路径分隔符
            # 匹配: \矿区\ 或 /矿区/ 或 \矿区 结尾 或 /矿区 结尾
            if (f'\\{mine}\\' in original or f'/{mine}/' in original or 
                original.endswith(f'\\{mine}') or original.endswith(f'/{mine}')):
                has_permission = True
                break
    elif perm.is_check_admin():
        # 检查管理员可以还原所管理检查下的文件
        user_checks = user.get('checks', [])
        for ck in user_checks:
            mine = ck.get('mine', '')
            category = ck.get('category', '')
            check = ck.get('check', '')
            
            if mine and category and check:
                # 匹配完整路径: \矿区\类别\检查\ 或 /矿区/类别/检查/ 或对应结尾
                if (f'\\{mine}\\{category}\\{check}\\' in original or 
                    f'/{mine}/{category}/{check}/' in original or
                    original.endswith(f'\\{mine}\\{category}\\{check}') or 
                    original.endswith(f'/{mine}/{category}/{check}')):
                    has_permission = True
                    break
            elif mine and check:
                # 兼容没有类别的情况: \矿区\*\检查\ 或 /矿区/*/检查/
                if ((f'\\{mine}\\' in original and f'\\{check}\\' in original) or
                    (f'/{mine}/' in original and f'/{check}/' in original) or
                    (f'\\{mine}\\' in original and original.endswith(f'\\{check}')) or
                    (f'/{mine}/' in original and original.endswith(f'/{check}'))):
                    has_permission = True
                    break
    else:
        # 普通用户只能还原自己删除的文件
        if deleted_by == username:
            has_permission = True
    
    if not has_permission:
        return jsonify({'success': False, 'error': '无权限还原此文件'}), 403
    
    try:
        # 如果 original 是相对路径，需要转换成完整路径
        if not os.path.isabs(original):
            # 相对路径，需要拼接基础路径
            base_path = CHECKLIST_ROOT or BASE_CHECK_PATH
            if base_path:
                original = os.path.join(base_path, original)
        
        os.makedirs(os.path.dirname(original), exist_ok=True)
        shutil.move(trash_path, original)
        
        # 重建DB记录（最佳努力）
        try:
            if os.path.isdir(original):
                # 先确保 folders 记录，并补全 mine/category/title
                base_for_original = _get_base_for_path(original) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
                rel_parts = []
                try:
                    rel = _rel_from_base(original, base_for_original)
                    rel_parts = [p for p in rel.split('\\') if p]
                except Exception:
                    rel_parts = []
                mine = rel_parts[0] if rel_parts else None
                category = rel_parts[1] if len(rel_parts) > 1 else None
                title = os.path.basename(original)
                try:
                    execute('INSERT IGNORE INTO folders(path) VALUES (%s)', (original,))
                except Exception:
                    pass
                try:
                    execute('UPDATE folders SET mine=%s, category=%s, title=%s WHERE path=%s', (mine, category, title, original))
                except Exception:
                    pass
                rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (original,))
                folder_id = rows[0][0] if rows else None
                for root, _, files in os.walk(original):
                    # 确保每个子目录也作为 folders 记录
                    try:
                        relp = []
                        try:
                            rp = _rel_from_base(root, base_for_original)
                            relp = [p for p in rp.split('\\') if p]
                        except Exception:
                            relp = []
                        m2 = relp[0] if relp else mine
                        c2 = relp[1] if len(relp) > 1 else category
                        t2 = os.path.basename(root)
                        execute('INSERT IGNORE INTO folders(path) VALUES (%s)', (root,))
                        try:
                            execute('UPDATE folders SET mine=%s, category=%s, title=%s WHERE path=%s', (m2, c2, t2, root))
                        except Exception:
                            pass
                    except Exception:
                        pass
                    r2 = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (root,))
                    f_id = r2[0][0] if r2 else folder_id
                    for fn in files:
                        fp = os.path.join(root, fn)
                        try:
                            size = os.path.getsize(fp)
                        except Exception:
                            size = 0
                        execute('INSERT IGNORE INTO files(folder_id, name, path, size) VALUES (%s,%s,%s,%s)', (f_id, fn, fp, size))
            else:
                parent = os.path.dirname(original)
                # 确保父目录 folders 记录
                base_for_parent = _get_base_for_path(parent) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
                rel_parts = []
                try:
                    rel = _rel_from_base(parent, base_for_parent)
                    rel_parts = [p for p in rel.split('\\') if p]
                except Exception:
                    rel_parts = []
                mine = rel_parts[0] if rel_parts else None
                category = rel_parts[1] if len(rel_parts) > 1 else None
                title = os.path.basename(parent)
                try:
                    execute('INSERT IGNORE INTO folders(path) VALUES (%s)', (parent,))
                except Exception:
                    pass
                try:
                    execute('UPDATE folders SET mine=%s, category=%s, title=%s WHERE path=%s', (mine, category, title, parent))
                except Exception:
                    pass
                rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (parent,))
                folder_id = rows[0][0] if rows else None
                size = 0
                try:
                    size = os.path.getsize(original)
                except Exception:
                    size = 0
                # 优先恢复上传人信息
                uid = meta.get('uploader_id')
                uname = meta.get('uploader')
                inserted = False
                if uid is not None:
                    try:
                        execute('INSERT IGNORE INTO files(folder_id, name, path, size, uploader_id) VALUES (%s,%s,%s,%s,%s)', 
                                (folder_id, os.path.basename(original), original, size, uid))
                        inserted = True
                    except Exception:
                        inserted = False
                if (not inserted) and uname:
                    try:
                        execute('INSERT IGNORE INTO files(folder_id, name, path, size, uploader) VALUES (%s,%s,%s,%s,%s)', 
                                (folder_id, os.path.basename(original), original, size, uname))
                        inserted = True
                    except Exception:
                        inserted = False
                if not inserted:
                    execute('INSERT IGNORE INTO files(folder_id, name, path, size) VALUES (%s,%s,%s,%s)', 
                            (folder_id, os.path.basename(original), original, size))
        except Exception:
            pass
        
        # 恢复 mines 和 checks 表的 status
        try:
            base_for_original = _get_base_for_path(original) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
            rel_parts = []
            try:
                rel = _rel_from_base(original, base_for_original)
                rel_parts = [p for p in rel.split('\\') if p]
            except Exception:
                rel_parts = []
            
            if len(rel_parts) >= 1:
                mine_name = rel_parts[0]
                category = rel_parts[1] if len(rel_parts) >= 2 else None
                check_title = rel_parts[2] if len(rel_parts) >= 3 else None
                
                if len(rel_parts) == 1:
                    # 还原矿区：确保 mines 表有记录
                    try:
                        execute('INSERT INTO mines (name, type, status) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE status=1', 
                                (mine_name, 'mine', 1))
                        print(f'[还原矿区] {mine_name}: 已恢复到mines表')
                    except Exception as e:
                        print(f'[还原矿区] {mine_name}: 插入mines表失败 - {e}')
                        # 回退：尝试UPDATE
                        try:
                            execute('UPDATE mines SET status=1 WHERE name=%s', (mine_name,))
                        except Exception:
                            pass
                    # 恢复该矿区下所有检查的status
                    try:
                        execute('UPDATE checks SET status=1 WHERE mine_name=%s', (mine_name,))
                    except Exception:
                        pass
                    print(f'[还原矿区] {mine_name}: status已恢复')
                elif len(rel_parts) == 2:
                    # 还原类别下的所有检查
                    try:
                        execute('UPDATE checks SET status=1 WHERE mine_name=%s AND category=%s', (mine_name, category))
                        print(f'[还原类别] {mine_name}/{category}: status已恢复')
                    except Exception as e:
                        print(f'[还原类别] {mine_name}/{category}: 更新失败 - {e}')
                elif len(rel_parts) >= 3:
                    # 还原检查：确保 checks 表有记录
                    try:
                        # 先查询是否存在
                        existing = query('SELECT id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1',
                                       (check_title, mine_name, category))
                        if existing:
                            # 存在则更新status
                            execute('UPDATE checks SET status=1 WHERE name=%s AND mine_name=%s AND category=%s', 
                                    (check_title, mine_name, category))
                            print(f'[还原检查] {mine_name}/{category}/{check_title}: status已更新')
                        else:
                            # 不存在则插入新记录
                            # 先确保矿区存在
                            execute('INSERT IGNORE INTO mines (name, type, status) VALUES (%s, %s, %s)', 
                                    (mine_name, 'mine', 1))
                            # 插入检查记录
                            execute('INSERT INTO checks (name, mine_name, category, status) VALUES (%s, %s, %s, %s)',
                                    (check_title, mine_name, category, 1))
                            print(f'[还原检查] {mine_name}/{category}/{check_title}: 已重新插入checks表')
                    except Exception as e:
                        print(f'[还原检查] {mine_name}/{category}/{check_title}: 失败 - {e}')
        except Exception as e:
            print(f'[还原] 恢复status失败: {e}')
        
        # 删除回收站记录
        _remove_trash_record(trash_path)
        try:
            if trash_id:
                execute('DELETE FROM trash WHERE id=%s', (trash_id,))
            else:
                execute('DELETE FROM trash WHERE path=%s', (trash_path,))
            print(f'[还原] 已从trash表删除记录')
        except Exception as e:
            print(f'[还原] 从trash表删除失败: {e}')
        
        log_action(None, user.get('username') or '', 'restore', 'file', original, '')
        return jsonify({'success': True, 'restored_path': original})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_trash.post('/empty')
@login_required
def empty_trash():
    """
    清空回收站（基于角色的范围清空）
    硬删除：直接从 mines 和 checks 表中删除记录，而不是软删除
    """
    user = current_user() or {}
    role = user.get('role')
    username = user.get('username', '')
    
    try:
        _ensure_trash_root()
        
        # 根据角色清空不同范围的回收站
        if role == 'admin':
            # 系统管理员：清空所有回收站内容，并硬删除 mines 和 checks 记录
            deleted_mines = set()
            deleted_categories = set()  # 类别删除：(mine_name, category)
            deleted_checks = set()
            
            # 先从 trash 表获取所有被删除的项目信息
            try:
                all_trash = query('SELECT id, path, original_path, type FROM trash')
                for row in all_trash:
                    trash_id, trash_path, original_path, item_type = row
                    
                    # 只处理文件夹删除，文件删除不影响 mines/checks 表
                    if item_type != 'folder':
                        continue
                    
                    # 解析原始路径，提取矿区、类别、检查信息
                    if original_path:
                        try:
                            # original_path 现在是完整路径，需要提取相对路径
                            base_for_original = _get_base_for_path(original_path) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
                            rel = _rel_from_base(original_path, base_for_original)
                            
                            # 统一处理路径分隔符（支持 \ 和 /）
                            rel_parts = [p for p in rel.replace('/', '\\').split('\\') if p]
                            
                            if len(rel_parts) >= 1:
                                mine_name = rel_parts[0]
                                category = rel_parts[1] if len(rel_parts) >= 2 else None
                                check_title = rel_parts[2] if len(rel_parts) >= 3 else None
                                
                                print(f'[解析路径] original_path={original_path}, rel={rel}, parts={rel_parts}, type={item_type}')
                                
                                if len(rel_parts) == 1:
                                    # 整个矿区被删除
                                    deleted_mines.add(mine_name)
                                    print(f'[识别矿区删除] {mine_name}')
                                elif len(rel_parts) == 2:
                                    # 类别被删除（删除该类别下所有检查）
                                    deleted_categories.add((mine_name, category))
                                    print(f'[识别类别删除] {mine_name}/{category}')
                                elif len(rel_parts) == 3 and check_title:
                                    # 检查项文件夹被删除（注意：只有3层，不是4层或更多）
                                    deleted_checks.add((mine_name, category, check_title))
                                    print(f'[识别检查删除] {mine_name}/{category}/{check_title}')
                                # 4层及以上是检查项下的子文件夹，不删除 checks 表记录
                        except Exception as e:
                            print(f'[清空回收站] 解析路径失败 {original_path}: {e}')
            except Exception as e:
                print(f'[清空回收站] 读取trash表失败: {e}')
            
            # 物理删除回收站文件
            for name in os.listdir(TRASH_ROOT or ''):
                p = os.path.join(TRASH_ROOT, name)
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                except Exception:
                    pass
            _write_trash_index({})
            
            # 删除 folders 和 files 表中对应的记录
            try:
                trash_items = query('SELECT path, original_path FROM trash')
                for trash_path, original_path in trash_items:
                    _delete_db_records_for_trash(trash_path, original_path)
            except Exception as e:
                print(f'[清空回收站] 删除数据库记录失败: {e}')
            
            # 硬删除 mines 表记录及相关权限
            print(f'\n[清空回收站] 准备删除 {len(deleted_mines)} 个矿区')
            for mine_name in deleted_mines:
                # 先删除 folders 表中该矿区的所有记录（使用 mine 字段精确匹配）
                try:
                    f_count = execute('DELETE FROM folders WHERE mine=%s', (mine_name,))
                    print(f'[删除folders] 矿区 {mine_name} 删除了 {f_count} 条路径记录')
                except Exception as e:
                    print(f'[删除folders失败] 矿区 {mine_name}: {e}')
            
            for mine_name in deleted_mines:
                try:
                    # 先查询确认记录存在
                    check_result = query('SELECT name, status FROM mines WHERE name=%s', (mine_name,))
                    if check_result:
                        print(f'[确认矿区] name={check_result[0][0]}, status={check_result[0][1]}')
                    else:
                        print(f'[警告] mines 表中没有找到: {mine_name}')
                    
                    # 删除权限
                    user_mines_count = execute('DELETE FROM user_mines WHERE mine=%s', (mine_name,))
                    print(f'[删除权限] user_mines 删除了 {user_mines_count} 条')
                    
                    # 先删除该矿区下所有 checks 的权限（因为外键约束）
                    user_checks_count = execute('DELETE FROM user_checks WHERE mine_name=%s', (mine_name,))
                    print(f'[删除权限] user_checks 删除了 {user_checks_count} 条')
                    
                    # 删除该矿区下所有 checks 记录（必须在删除 mines 之前）
                    checks_count = execute('DELETE FROM checks WHERE mine_name=%s', (mine_name,))
                    print(f'[删除检查] 删除了该矿区下 {checks_count} 个检查')
                    
                    # 删除矿区
                    result = execute('DELETE FROM mines WHERE name=%s', (mine_name,))
                    print(f'[硬删除矿区] {mine_name}，删除了 {result} 条记录')
                except Exception as e:
                    import traceback
                    print(f'[硬删除矿区失败] {mine_name}: {e}')
                    traceback.print_exc()
            
            # 硬删除类别下的所有检查
            print(f'\n[清空回收站] 准备删除 {len(deleted_categories)} 个类别')
            for mine_name, category in deleted_categories:
                # 先删除 folders 表中该类别的所有记录
                try:
                    f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s', 
                                    (mine_name, category))
                    print(f'[删除folders] 类别 {mine_name}/{category} 删除了 {f_count} 条路径记录')
                except Exception as e:
                    print(f'[删除folders失败] 类别 {mine_name}/{category}: {e}')
            
            for mine_name, category in deleted_categories:
                try:
                    # 删除该类别下所有检查的权限
                    # 删除该类别下所有检查的权限记录
                    category_checks = query('SELECT name FROM checks WHERE mine_name=%s AND category=%s', 
                                           (mine_name, category))
                    for (check_name,) in category_checks:
                        execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                               (mine_name, category, check_name))
                    
                    # 删除该类别下所有检查
                    result = execute('DELETE FROM checks WHERE mine_name=%s AND category=%s', 
                                    (mine_name, category))
                    print(f'[硬删除类别] {mine_name}/{category}，删除了 {result} 个检查')
                except Exception as e:
                    import traceback
                    print(f'[硬删除类别失败] {mine_name}/{category}: {e}')
                    traceback.print_exc()
            
            # 硬删除 checks 表记录及相关权限
            print(f'\n[清空回收站] 准备删除 {len(deleted_checks)} 个检查')
            for mine_name, category, check_title in deleted_checks:
                # 先删除 folders 表中该检查的所有记录
                try:
                    f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s AND title=%s', 
                                    (mine_name, category, check_title))
                    print(f'[删除folders] 检查 {mine_name}/{category}/{check_title} 删除了 {f_count} 条路径记录')
                except Exception as e:
                    print(f'[删除folders失败] 检查 {mine_name}/{category}/{check_title}: {e}')
            
            for mine_name, category, check_title in deleted_checks:
                try:
                    # 先查询确认记录存在
                    check_result = query('SELECT name, mine_name, category, status FROM checks WHERE name=%s AND mine_name=%s AND category=%s', 
                                        (check_title, mine_name, category))
                    if check_result:
                        print(f'[确认检查] name={check_result[0][0]}, mine={check_result[0][1]}, cat={check_result[0][2]}, status={check_result[0][3]}')
                    else:
                        print(f'[警告] checks 表中没有找到: {mine_name}/{category}/{check_title}')
                    
                    # 删除权限（包含 category 字段）
                    user_checks_count = execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                           (mine_name, category, check_title))
                    print(f'[删除权限] user_checks 删除了 {user_checks_count} 条')
                    
                    # 删除检查（不检查 status，因为可能已被还原为 status=1）
                    result = execute('DELETE FROM checks WHERE name=%s AND mine_name=%s AND category=%s', 
                           (check_title, mine_name, category))
                    print(f'[硬删除检查] {mine_name}/{category}/{check_title}，删除了 {result} 条记录')
                except Exception as e:
                    import traceback
                    print(f'[硬删除检查失败] {mine_name}/{category}/{check_title}: {e}')
                    traceback.print_exc()
            
            # 清空 trash 表
            try:
                execute('DELETE FROM trash')
                print(f'[清空回收站] 系统管理员已清空所有trash表记录，硬删除了 {len(deleted_mines)} 个矿区、{len(deleted_categories)} 个类别和 {len(deleted_checks)} 个检查项')
            except Exception as e:
                print(f'[清空回收站] 清空trash表失败: {e}')
        elif role == 'mine_admin':
            # 矿区管理员：清空所属矿区的回收站内容，并硬删除相关记录
            user_mines = user.get('mines', [])
            if user_mines:
                # original_path 是完整路径，需要匹配路径中包含矿区名称
                # Python DB-API需要用%%来表示字面%
                mine_conditions = []
                for mine in user_mines:
                    escaped_mine = mine.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    mine_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}' OR original_path LIKE '%%/{escaped_mine}')")
                sql = f'SELECT id, path, original_path, type FROM trash WHERE ({" OR ".join(mine_conditions)})'
                rows = query(sql)
                
                deleted_mines = set()
                deleted_categories = set()
                deleted_checks = set()
                
                for row in rows:
                    trash_id, trash_path, original_path, item_type = row
                    
                    # 只处理文件夹删除，文件删除不影响 mines/checks 表
                    if item_type != 'folder':
                        # 物理删除文件和数据库记录（但不删除 mines/checks）
                        try:
                            if trash_path and os.path.exists(trash_path):
                                if os.path.isdir(trash_path):
                                    shutil.rmtree(trash_path)
                                else:
                                    os.remove(trash_path)
                            _delete_db_records_for_trash(trash_path, original_path)
                            execute('DELETE FROM trash WHERE id=%s', (trash_id,))
                            _remove_trash_record(trash_path)
                        except Exception as e:
                            print(f'[清空回收站] 删除文件失败: {e}')
                        continue
                    
                    # 解析原始路径
                    if original_path:
                        try:
                            # original_path 现在是完整路径，需要提取相对路径
                            base_for_original = _get_base_for_path(original_path) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
                            rel = _rel_from_base(original_path, base_for_original)
                            
                            rel_parts = [p for p in rel.replace('/', '\\').split('\\') if p]
                            
                            if len(rel_parts) >= 1:
                                mine_name = rel_parts[0]
                                category = rel_parts[1] if len(rel_parts) >= 2 else None
                                check_title = rel_parts[2] if len(rel_parts) >= 3 else None
                                
                                if len(rel_parts) == 1:
                                    deleted_mines.add(mine_name)
                                elif len(rel_parts) == 2:
                                    deleted_categories.add((mine_name, category))
                                elif len(rel_parts) == 3 and check_title:
                                    # 只有正好3层的文件夹才是检查项
                                    deleted_checks.add((mine_name, category, check_title))
                                # 4层及以上是检查项下的子文件夹，不删除 checks 表记录
                        except Exception as e:
                            print(f'[清空回收站] 解析路径失败 {original_path}: {e}')
                    
                    # 物理删除文件和数据库记录
                    try:
                        if trash_path and os.path.exists(trash_path):
                            if os.path.isdir(trash_path):
                                shutil.rmtree(trash_path)
                            else:
                                os.remove(trash_path)
                        # 删除数据库记录（使用 original_path）
                        _delete_db_records_for_trash(trash_path, original_path)
                        execute('DELETE FROM trash WHERE id=%s', (trash_id,))
                        _remove_trash_record(trash_path)
                    except Exception as e:
                        print(f'[清空回收站] 删除失败: {e}')
                
                # 硬删除 mines 和 checks 记录及相关权限
                # 先删除 folders 表
                for mine_name in deleted_mines:
                    try:
                        f_count = execute('DELETE FROM folders WHERE mine=%s', (mine_name,))
                        print(f'[删除folders] 矿区 {mine_name} 删除了 {f_count} 条路径记录')
                    except Exception as e:
                        print(f'[删除folders失败] 矿区 {mine_name}: {e}')
                
                for mine_name in deleted_mines:
                    try:
                        # 删除权限
                        execute('DELETE FROM user_mines WHERE mine=%s', (mine_name,))
                        execute('DELETE FROM user_checks WHERE mine_name=%s', (mine_name,))
                        
                        # 先删除该矿区下所有 checks（因为外键约束）
                        execute('DELETE FROM checks WHERE mine_name=%s', (mine_name,))
                        
                        # 删除矿区
                        result = execute('DELETE FROM mines WHERE name=%s', (mine_name,))
                        print(f'[硬删除矿区] {mine_name}，删除了 {result} 条记录')
                    except Exception as e:
                        print(f'[硬删除矿区失败] {mine_name}: {e}')
                
                # 硬删除类别下的所有检查
                # 先删除 folders 表
                for mine_name, category in deleted_categories:
                    try:
                        f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s', 
                                        (mine_name, category))
                        print(f'[删除folders] 类别 {mine_name}/{category} 删除了 {f_count} 条路径记录')
                    except Exception as e:
                        print(f'[删除folders失败] 类别 {mine_name}/{category}: {e}')
                
                for mine_name, category in deleted_categories:
                    try:
                        category_checks = query('SELECT name FROM checks WHERE mine_name=%s AND category=%s', 
                                               (mine_name, category))
                        for (check_name,) in category_checks:
                            execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                                   (mine_name, category, check_name))
                        result = execute('DELETE FROM checks WHERE mine_name=%s AND category=%s', 
                                        (mine_name, category))
                        print(f'[硬删除类别] {mine_name}/{category}，删除了 {result} 个检查')
                    except Exception as e:
                        print(f'[硬删除类别失败] {mine_name}/{category}: {e}')
                
                # 先删除 folders 表
                for mine_name, category, check_title in deleted_checks:
                    try:
                        f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s AND title=%s', 
                                        (mine_name, category, check_title))
                        print(f'[删除folders] 检查 {mine_name}/{category}/{check_title} 删除了 {f_count} 条路径记录')
                    except Exception as e:
                        print(f'[删除folders失败] 检查 {mine_name}/{category}/{check_title}: {e}')
                
                for mine_name, category, check_title in deleted_checks:
                    try:
                        # 删除权限（包含 category 字段）
                        execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                               (mine_name, category, check_title))
                        result = execute('DELETE FROM checks WHERE name=%s AND mine_name=%s AND category=%s', 
                               (check_title, mine_name, category))
                        print(f'[硬删除检查] {mine_name}/{category}/{check_title}，删除了 {result} 条记录')
                    except Exception as e:
                        print(f'[硬删除检查失败] {mine_name}/{category}/{check_title}: {e}')
                
                print(f'[清空回收站] 矿区管理员已清空 {len(rows)} 条记录，硬删除了 {len(deleted_mines)} 个矿区、{len(deleted_categories)} 个类别和 {len(deleted_checks)} 个检查项')
        elif role == 'check_admin':
            # 检查管理员：清空所管理检查的回收站内容，并硬删除相关记录
            user_checks = user.get('checks', [])
            if user_checks:
                check_conditions = []
                for ck in user_checks:
                    mine = ck.get('mine', '')
                    category = ck.get('category', '')
                    check = ck.get('check', '')
                    
                    # 转义特殊字符
                    escaped_mine = mine.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    escaped_category = category.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    escaped_check = check.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    
                    if mine and category and check:
                        # original_path 是完整路径，匹配 "\矿区\类别\检查\" 或 "/矿区/类别/检查/"
                        # Python DB-API需要用%%来表示字面%
                        check_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\{escaped_category}\\\\\\\\{escaped_check}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/{escaped_category}/{escaped_check}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\{escaped_category}\\\\\\\\{escaped_check}' OR original_path LIKE '%%/{escaped_mine}/{escaped_category}/{escaped_check}')")
                    elif mine and check:
                        check_conditions.append(f"(original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%\\\\\\\\{escaped_check}\\\\\\\\%%' OR original_path LIKE '%%/{escaped_mine}/%%/{escaped_check}/%%' OR original_path LIKE '%%\\\\\\\\{escaped_mine}\\\\\\\\%%\\\\\\\\{escaped_check}' OR original_path LIKE '%%/{escaped_mine}/%%/{escaped_check}')")
                if check_conditions:
                    sql = f"SELECT id, path, original_path, type FROM trash WHERE ({' OR '.join(check_conditions)})"
                    rows = query(sql)
                    
                    deleted_categories = set()  # 记录删除的类别
                    deleted_checks = set()
                    
                    for row in rows:
                        trash_id, trash_path, original_path, item_type = row
                        
                        # 只处理文件夹删除，文件删除不影响 checks 表
                        if item_type != 'folder':
                            # 物理删除文件和数据库记录（但不删除 checks）
                            try:
                                if trash_path and os.path.exists(trash_path):
                                    if os.path.isdir(trash_path):
                                        shutil.rmtree(trash_path)
                                    else:
                                        os.remove(trash_path)
                                _delete_db_records_for_trash(trash_path, original_path)
                                execute('DELETE FROM trash WHERE id=%s', (trash_id,))
                                _remove_trash_record(trash_path)
                            except Exception as e:
                                print(f'[清空回收站] 删除文件失败: {e}')
                            continue
                        
                        # 解析原始路径
                        if original_path:
                            try:
                                # original_path 现在是完整路径，需要提取相对路径
                                base_for_original = _get_base_for_path(original_path) or (CHECKLIST_ROOT or BASE_CHECK_PATH)
                                rel = _rel_from_base(original_path, base_for_original)
                                
                                rel_parts = [p for p in rel.replace('/', '\\').split('\\') if p]
                                
                                if len(rel_parts) == 2:
                                    # 删除的是类别（矿区/类别）
                                    mine_name = rel_parts[0]
                                    category = rel_parts[1]
                                    deleted_categories.add((mine_name, category))
                                elif len(rel_parts) == 3:
                                    # 只有正好3层的文件夹才是检查项
                                    mine_name = rel_parts[0]
                                    category = rel_parts[1]
                                    check_title = rel_parts[2]
                                    deleted_checks.add((mine_name, category, check_title))
                                # 4层及以上是检查项下的子文件夹，不删除 checks 表记录
                            except Exception as e:
                                print(f'[清空回收站] 解析路径失败 {original_path}: {e}')
                        
                        # 物理删除文件和数据库记录
                        try:
                            if trash_path and os.path.exists(trash_path):
                                if os.path.isdir(trash_path):
                                    shutil.rmtree(trash_path)
                                else:
                                    os.remove(trash_path)
                            # 删除数据库记录（使用 original_path）
                            _delete_db_records_for_trash(trash_path, original_path)
                            execute('DELETE FROM trash WHERE id=%s', (trash_id,))
                            _remove_trash_record(trash_path)
                        except Exception as e:
                            print(f'[清空回收站] 删除失败: {e}')
                    
                    # 硬删除类别下的所有检查
                    # 先删除 folders 表
                    for mine_name, category in deleted_categories:
                        try:
                            f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s', 
                                            (mine_name, category))
                            print(f'[删除folders] 类别 {mine_name}/{category} 删除了 {f_count} 条路径记录')
                        except Exception as e:
                            print(f'[删除folders失败] 类别 {mine_name}/{category}: {e}')
                    
                    for mine_name, category in deleted_categories:
                        try:
                            category_checks = query('SELECT name FROM checks WHERE mine_name=%s AND category=%s', 
                                                   (mine_name, category))
                            for (check_name,) in category_checks:
                                execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                                       (mine_name, category, check_name))
                            result = execute('DELETE FROM checks WHERE mine_name=%s AND category=%s', 
                                            (mine_name, category))
                            print(f'[硬删除类别] {mine_name}/{category}，删除了 {result} 个检查')
                        except Exception as e:
                            print(f'[硬删除类别失败] {mine_name}/{category}: {e}')
                    
                    # 硬删除 checks 记录及相关权限
                    # 先删除 folders 表
                    for mine_name, category, check_title in deleted_checks:
                        try:
                            f_count = execute('DELETE FROM folders WHERE mine=%s AND category=%s AND title=%s', 
                                            (mine_name, category, check_title))
                            print(f'[删除folders] 检查 {mine_name}/{category}/{check_title} 删除了 {f_count} 条路径记录')
                        except Exception as e:
                            print(f'[删除folders失败] 检查 {mine_name}/{category}/{check_title}: {e}')
                    
                    for mine_name, category, check_title in deleted_checks:
                        try:
                            # 删除权限（包含 category 字段）
                            execute('DELETE FROM user_checks WHERE mine_name=%s AND category=%s AND check_name=%s', 
                                   (mine_name, category, check_title))
                            result = execute('DELETE FROM checks WHERE name=%s AND mine_name=%s AND category=%s', 
                                   (check_title, mine_name, category))
                            print(f'[硬删除检查] {mine_name}/{category}/{check_title}，删除了 {result} 条记录')
                        except Exception as e:
                            print(f'[硬删除检查失败] {mine_name}/{category}/{check_title}: {e}')
                    
                    print(f'[清空回收站] 检查管理员已清空 {len(rows)} 条记录，硬删除了 {len(deleted_categories)} 个类别和 {len(deleted_checks)} 个检查项')
        else:
            # 普通用户：清空自己删除的回收站内容（普通用户不能删除矿区和检查项，所以不需要硬删除）
            rows = query('SELECT id, path, original_path FROM trash WHERE deleted_by=%s', (username,))
            for row in rows:
                trash_id, trash_path, original_path = row
                try:
                    if trash_path and os.path.exists(trash_path):
                        if os.path.isdir(trash_path):
                            shutil.rmtree(trash_path)
                        else:
                            os.remove(trash_path)
                    # 删除数据库记录（使用 original_path）
                    _delete_db_records_for_trash(trash_path, original_path)
                    execute('DELETE FROM trash WHERE id=%s', (trash_id,))
                    _remove_trash_record(trash_path)
                except Exception as e:
                    print(f'[清空回收站] 删除失败: {e}')
            print(f'[清空回收站] 普通用户已清空 {len(rows)} 条记录')
        
        log_action(None, user.get('username') or '', 'trash_empty', 'file', TRASH_ROOT, '')
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ==================== 导出接口（供其他模块调用）====================

def ensure_trash_root():
    """供外部调用的回收站初始化函数"""
    return _ensure_trash_root()


def record_trash(trash_path: str, original_path: str, username: str | None = None,
                 uploader_name: str | None = None, uploader_id: int | None = None):
    """供外部调用的回收站记录函数"""
    return _record_trash(trash_path, original_path, username, uploader_name, uploader_id)


def lookup_trash(trash_path: str) -> dict | None:
    """供外部调用的回收站查找函数"""
    return _lookup_trash(trash_path)


def remove_trash_record(trash_path: str):
    """供外部调用的回收站记录删除函数"""
    return _remove_trash_record(trash_path)
