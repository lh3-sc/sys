import os
import io
import zipfile
import re
import json
import shutil
import time
from datetime import datetime, date
from typing import List
from flask import Blueprint, request, jsonify, send_file

from sys.config import BASE_CHECK_PATH, CHECKLIST_ROOT, TMP_UPLOAD_FOLDER, VERSIONS_ROOT, TRASH_ROOT
from sys.security import login_required, role_required, current_user
from sys.services.fs_service import sanitize_name, parse_date, extract_date_from_filename, _is_subpath, safe_target_path, get_path_structure, normalize_name_without_date
from sys.services.permission_service import Permission
from sys.db import execute, query
from sys.services.audit_service import log_action

bp_files = Blueprint('files', __name__, url_prefix='/api/files')

# 从 trash 模块导入回收站功能
try:
    import importlib.util
    import sys as pysys
    trash_mod_path = os.path.join(os.path.dirname(__file__), 'trash.py')
    spec = importlib.util.spec_from_file_location('sys_trash_helper', trash_mod_path)
    trash_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trash_mod)
    _ensure_trash_root = trash_mod.ensure_trash_root
    _record_trash = trash_mod.record_trash
    _lookup_trash = trash_mod.lookup_trash
    _remove_trash_record = trash_mod.remove_trash_record
except Exception as e:
    print(f'[WARNING] 无法加载 trash 模块: {e}')
    # 提供后备实现
    def _ensure_trash_root(): pass
    def _record_trash(*args, **kwargs): pass
    def _lookup_trash(p): return None
    def _remove_trash_record(p): pass


def _coerce_to_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str):
        dt = parse_date(value)
        if dt:
            return dt
        try:
            return datetime.fromisoformat(value)
        except Exception:
            return None
    return None


def _resolve_existing_file_date(file_path: str, filename: str) -> datetime | None:
    date_str = extract_date_from_filename(filename or '')
    dt = parse_date(date_str) if date_str else None
    if dt:
        return dt
    try:
        rows = query('SELECT audit_date FROM files WHERE path=%s LIMIT 1', (file_path,))
        if rows and rows[0][0]:
            return _coerce_to_datetime(rows[0][0])
    except Exception:
        pass
    return None


def _move_item_to_trash(item_path: str, acting_user: dict, reason: str = '') -> tuple[bool, str | None]:
    """将指定路径移动到回收站，并记录数据库。"""
    if not item_path or not os.path.exists(item_path):
        return False, None
    try:
        _ensure_trash_root()
        base = _get_base_for_path(item_path)
        rel = _rel_from_base(item_path, base or '') if base else os.path.basename(item_path)
        if not rel:
            rel = os.path.basename(item_path)
        target = os.path.join(TRASH_ROOT, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.exists(target):
            target = os.path.join(TRASH_ROOT, f"{rel}_{int(time.time())}")

        uploader_name = None
        uploader_id = None
        try:
            rows = query('SELECT f.uploader_id, u.username FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE f.path=%s LIMIT 1', (item_path,))
            if rows:
                uploader_id = rows[0][0] if rows[0][0] else None
                uploader_name = rows[0][1] if rows[0][1] else None
        except Exception:
            try:
                rows = query('SELECT uploader_id FROM files WHERE path=%s LIMIT 1', (item_path,))
                uploader_id = rows[0][0] if rows else None
            except Exception:
                pass

        shutil.move(item_path, target)
        _record_trash(target, item_path, acting_user.get('username'), uploader_name, uploader_id)

        # 删除数据库中的记录（文件/文件夹已移动到回收站）
        try:
            like_prefix = item_path.rstrip('\\/').replace('\\', '\\\\') + '%'
            if os.path.isdir(target):
                # 如果是文件夹，删除该文件夹下所有文件和子文件夹的记录
                execute("DELETE FROM files WHERE path LIKE %s ESCAPE '\\\\'", (like_prefix,))
                execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (like_prefix,))
                # 也删除文件夹自身的记录
                execute("DELETE FROM folders WHERE path=%s", (item_path,))
                print(f'[数据库] 已删除目录及子项记录: {item_path}')
            else:
                # 如果是单个文件，删除精确匹配的记录
                execute("DELETE FROM files WHERE path=%s", (item_path,))
                print(f'[数据库] 已删除文件记录: {item_path}')
        except Exception as e:
            print(f'[数据库删除失败] {e}')

        try:
            item_type = 'folder' if os.path.isdir(target) else 'file'
            item_name = os.path.basename(item_path)
            deleted_at = time.strftime('%Y-%m-%d %H:%M:%S')
            execute('''INSERT INTO trash (name, type, path, original_path, deleted_by, deleted_at)
                      VALUES (%s, %s, %s, %s, %s, %s)''',
                   (item_name, item_type, target, item_path, acting_user.get('username') or '', deleted_at))
            print(f'[trash表] 已记录: {item_name}, original_path: {item_path}')
        except Exception as e:
            print(f'[trash表记录失败] {e}')

        log_action(None, acting_user.get('username') or '', 'trash', 'file', item_path, reason or f"-> {target}")
        return True, target
    except Exception as e:
        print(f'[auto_trash] 失败: {e}')
        return False, None


def _rel_from_base(path: str, base_path: str) -> str:
    try:
        base = os.path.realpath(base_path)
        real = os.path.realpath(path)
        if real.startswith(base):
            rel = real[len(base):].lstrip('\\/')
            return rel
    except Exception:
        pass
    return sanitize_name(path)


def _infer_mine_from_rel(rel: str) -> str | None:
    parts = rel.split('\\') if rel else []
    if not parts:
        return None
    if '检查' in (parts[0] or ''):
        return parts[1] if len(parts) > 1 else None
    return parts[0]

def _infer_check_from_rel(rel: str) -> str | None:
    parts = rel.split('\\') if rel else []
    if len(parts) >= 3:
        return parts[2]
    return None

def _infer_category_from_rel(rel: str) -> str | None:
    """从相对路径推断类别（第二级目录）"""
    parts = rel.split('\\') if rel else []
    if len(parts) >= 2:
        return parts[1]
    return None

def _has_check_access(user: dict, mine: str | None, check: str | None, category: str | None = None) -> bool:
    """统一权限校验：必须匹配分配的矿区+类别+检查名。
    系统管理员默认放行，其他所有角色都需要检查权限。
    """
    perm = Permission(user)
    # 系统管理员可以访问所有路径
    if perm.is_admin():
        return True
    
    # 其他角色需要验证是否有对应矿区、类别和检查项的权限
    if not mine:
        return False
    
    assigned = user.get('checks') or []
    for it in assigned:
        ck_mine = (it.get('mine') or '').strip()
        ck_category = (it.get('category') or '').strip()
        ck_check = (it.get('check') or '').strip()
        
        # 矿区必须匹配
        if ck_mine != (mine or '').strip():
            continue
        
        # 如果提供了类别，则类别也必须匹配
        if category and ck_category != (category or '').strip():
            continue
        
        # 如果提供了检查名，则检查名也必须匹配
        if check and ck_check != (check or '').strip():
            continue
        
        return True
    return False


def _get_base_for_path(path: str) -> str | None:
    try:
        real = os.path.realpath(path)
        cb = os.path.realpath(CHECKLIST_ROOT) if CHECKLIST_ROOT else None
        bb = os.path.realpath(BASE_CHECK_PATH) if BASE_CHECK_PATH else None
        if cb and real.startswith(cb):
            return CHECKLIST_ROOT
        if bb and real.startswith(bb):
            return BASE_CHECK_PATH
    except Exception:
        return None
    return None


@bp_files.get('/tree')
@login_required
def files_tree():
    """列出文件列表（受角色与矿区范围限制）。
    - admin: 全部矿区
    - mine_admin: 仅自己矿区
    - uploader/check_admin: 按分配的检查权限范围
    可选过滤：mine, category
    """
    user = current_user() or {}
    perm = Permission(user)
    mine_filter = (request.args.get('mine') or '').strip()
    category_filter = (request.args.get('category') or '').strip()
    results = []

    # 所有角色统一走文件系统遍历，按权限范围过滤
    # admin / mine_admin / check_admin / uploader: 从文件系统遍历，按矿区与类别过滤
    allowed_mines = set(user.get('mines') or [])
    results = []
    seen_paths = set()
    # 去重：当两个根相同（默认配置相同）时仅遍历一次
    unique_bases = []
    for b in [BASE_CHECK_PATH, CHECKLIST_ROOT]:
        if not b:
            continue
        rp = os.path.realpath(b)
        if rp not in unique_bases:
            unique_bases.append(rp)
    for base in unique_bases:
        for root, _, names in os.walk(base):
            rel = _rel_from_base(root, base)
            mine_guess = _infer_mine_from_rel(rel)
            check_guess = _infer_check_from_rel(rel)
            category_guess = _infer_category_from_rel(rel)
            
            # 角色范围过滤（保持不变）
            if perm.is_mine_admin():
                if mine_guess and (mine_guess not in allowed_mines):
                    continue
            elif perm.is_check_admin():
                if not _has_check_access(user, mine_guess, check_guess, category_guess):
                    continue
            # 参数过滤
            if mine_filter and (mine_guess != mine_filter):
                continue
            if category_filter:
                parts = rel.split('\\')
                cat_guess = parts[1] if len(parts) > 1 else None
                if cat_guess != category_filter:
                    continue
            for name in names:
                path = os.path.join(root, name)
                if path in seen_paths:
                    continue
                # 采集文件大小
                try:
                    size = os.path.getsize(path)
                except Exception:
                    size = None
                # 尝试从DB获取审核/上传时间（若有记录）
                uploaded_at = None
                audit_date = None
                try:
                    rows = query('SELECT uploaded_at,audit_date FROM files WHERE path=%s LIMIT 1', (path,))
                    if rows:
                        uploaded_at = str(rows[0][0]) if rows[0][0] else None
                        audit_date = str(rows[0][1]) if rows[0][1] else None
                except Exception:
                    pass
                results.append({'name': name, 'path': path, 'size': size or 0, 'uploaded_at': uploaded_at, 'audit_date': audit_date})
                seen_paths.add(path)
            if len(results) >= 2000:
                break
    return jsonify({'success': True, 'files': results})


@bp_files.get('/folders')
@login_required
def list_folders():
    """从数据库构建最多三级的目录树：矿区 -> 类别 -> 标题。
    左侧目录树仅展示到第三级（标题层）。
    规则优化：
    - 仅纳入 CHECKLIST_ROOT 下的目录（与检查清单一致）
    - 路径深度严格为 3 才作为第三级节点（矿区/类别/标题），更深的目录不进入左侧树
    - 跳过自重复节点：矿区下的“矿区名”以及类别下的“类别名”不再作为子节点显示
    - 无第三级（标题）的矿区/类别，保持已有层级显示，不创建空的第三级占位"""
    user = current_user() or {}
    role = user.get('role')
    allowed_mines = set(user.get('mines') or [])
    # 读取 folders 表（只显示 status=1 的有效记录）
    rows = []
    try:
        # 左连接 checks 表，只显示 status=1 的检查对应的文件夹
        # 如果是矿区或类别层级，则通过 mines 表的 status 过滤
        rows = query('''
            SELECT DISTINCT f.id, f.path, f.mine, f.category, f.title, f.created_at 
            FROM folders f
            LEFT JOIN checks c ON f.title = c.name AND f.mine = c.mine_name AND f.category = c.category
            LEFT JOIN mines m ON f.mine = m.name
            WHERE (c.status = 1 OR c.id IS NULL) AND (m.status = 1 OR m.id IS NULL)
        ''')
        # 添加调试日志
        print(f'[list_folders] 查询到 {len(rows)} 条 folders 记录')
    except Exception as e:
        print(f'[folders查询失败] {e}')
        # 回退：不过滤status
        try:
            rows = query('SELECT id, path, mine, category, title, created_at FROM folders')
        except Exception:
            rows = []

    # 组织为三级树
    mines: dict[str, dict] = {}
    for r in rows:
        fid, fpath, mine, category, title, created_at = r
        mine_key = sanitize_name(mine or '')
        cat_key = sanitize_name(category or '') if category else ''
        title_key = sanitize_name(title or '')
        if not mine_key:
            # 跳过缺少矿区的信息
            continue
        # 跳过类别名为空但有title的异常数据（如 category=NULL, title='矿区名'）
        if not cat_key and title_key and title_key == mine_key:
            continue
        # 仅纳入检查清单根下的路径
        base_for_path = _get_base_for_path(fpath or '')
        if base_for_path != CHECKLIST_ROOT:
            # 非检查清单目录不出现在左侧树
            continue
        # 角色权限过滤：基于 user_mines 和 user_checks
        perm = Permission(user)
        
        # 系统管理员可以看到所有目录
        if not perm.is_admin():
            # 获取用户的矿区和检查权限
            user_mines_list = set(user.get('mines', []))
            user_checks = user.get('checks', [])
            
            # 如果用户没有任何矿区权限，跳过
            if mine not in user_mines_list:
                continue
            
            # 矿区管理员可以看到所属矿区的所有类别和检查
            if perm.is_mine_admin():
                # 矿区管理员自动拥有该矿区的完整访问权限，无需进一步检查
                has_access = True
            else:
                # check_admin 和 uploader 需要检查具体的检查权限
                # 构建该矿区的检查权限映射
                mine_checks = [ck for ck in user_checks if ck.get('mine') == mine]
                
                has_access = False
                
                # 1. 如果是矿区层（无类别、无标题）
                if not category and not title:
                    # 只要用户有该矿区权限，就显示矿区节点
                    has_access = True
                
                # 2. 如果有类别或标题，需要检查是否有检查权限
                else:
                    # 如果用户在该矿区没有任何检查权限，跳过
                    if not mine_checks:
                        continue
                    
                    # 检查是否有匹配的检查权限
                    for ck in mine_checks:
                        ck_category = ck.get('category', '')
                        ck_check = ck.get('check', '')
                        
                        # 如果当前行是类别层（有类别但无标题）
                        if category and not title:
                            # 只要类别匹配，就显示类别节点
                            if category == ck_category:
                                has_access = True
                                break
                        
                        # 如果当前行是检查层（有标题）
                        elif category and title:
                            # 类别和检查名都要匹配
                            if category == ck_category and title == ck_check:
                                has_access = True
                                break
            
            # 没有权限，过滤掉
            if not has_access:
                continue

        # 构造矿区根节点
        if mine_key not in mines:
            mines[mine_key] = {
                'name': mine or '',
                'path': None,
                'mtime': None,
                'subfolders': [],
                '_map': {}
            }
        root = mines[mine_key]

        # 第二层：类别（有类别才创建）
        if cat_key:
            # 确保类别名称不为空
            clean_cat_name = (category or '').strip()
            if not clean_cat_name:
                continue
            
            if cat_key not in root['_map']:
                cat_node = {
                    'name': clean_cat_name,
                    'path': None,
                    'mtime': None,
                    'subfolders': [],
                    '_map': {}
                }
                root['_map'][cat_key] = cat_node
                root['subfolders'].append(cat_node)
            else:
                cat_node = root['_map'][cat_key]
        else:
            # 无类别则直接挂到矿区（不创建自重复的“矿区名”子节点）
            cat_node = root

        # 深度判定：严格只接受 rel 深度为 3 的路径作为标题层
        depth_ok = False
        try:
            rel = _rel_from_base(fpath or '', CHECKLIST_ROOT)
            parts = [p for p in rel.split('\\') if p]
            if len(parts) == 3:
                depth_ok = True
        except Exception:
            depth_ok = False

        # 跳过自重复：矿区下的“矿区名”与类别下的“类别名”
        if (not cat_key and title_key and (title_key == mine_key)):
            continue
        if (cat_key and title_key and (title_key == cat_key)):
            continue

        # 第三层：标题（终止层，仅当深度匹配）
        if title_key and depth_ok:
            # 对于非管理员和非矿区管理员，需要再次检查是否有该具体检查的权限
            can_add_check = True
            if not perm.is_admin() and not perm.is_mine_admin():
                can_add_check = False
                for ck in user_checks:
                    if (ck.get('mine', '') == mine and 
                        ck.get('category', '') == category and 
                        ck.get('check', '') == title):
                        can_add_check = True
                        break
                
                if not can_add_check:
                    continue
            
            # 检查路径是否真实存在，过滤掉已删除或不存在的目录
            if fpath and not os.path.exists(fpath):
                if '常态化运行' in (title or ''):
                    print(f'[DEBUG] 跳过不存在的路径: {fpath}')
                continue
            
            # 调试日志：检查是否重复添加
            if '常态化运行' in (title or ''):
                print(f'[DEBUG] 处理标题节点: mine={mine}, category={category}, title={title}')
                print(f'[DEBUG] title_key={title_key}, 是否已存在: {title_key in cat_node["_map"]}')
                print(f'[DEBUG] path={fpath}, exists={os.path.exists(fpath) if fpath else False}')
                print(f'[DEBUG] 当前类别节点的subfolders数量: {len(cat_node.get("subfolders", []))}')
            
            if title_key not in cat_node['_map']:
                title_node = {
                    'name': sanitize_name(title or ''),
                    'path': fpath,
                    'mtime': str(created_at) if created_at else None,
                    'subfolders': []
                }
                cat_node['_map'][title_key] = title_node
                cat_node['subfolders'].append(title_node)
                
                if '常态化运行' in (title or ''):
                    print(f'[DEBUG] 新增标题节点，subfolders数量: {len(cat_node["subfolders"])}')
            else:
                # 如果已有，优先保留有路径与时间的节点
                title_node = cat_node['_map'][title_key]
                if not title_node.get('path'):
                    title_node['path'] = fpath
                if not title_node.get('mtime'):
                    title_node['mtime'] = str(created_at) if created_at else None
                
                if '常态化运行' in (title or ''):
                    print(f'[DEBUG] 标题节点已存在，跳过添加')

    # 清理子节点的内部映射字段
    for mk, node in list(mines.items()):
        children = node.get('subfolders') or []
        for c in children:
            # 移除内部使用的 _map 字段
            c.pop('_map', None)
            # 递归清理子节点
            for sc in c.get('subfolders') or []:
                sc.pop('_map', None)
    # 序列化结果并移除内部映射
    roots = []
    for k in sorted(mines.keys()):
        node = mines[k]
        node.pop('_map', None)
        roots.append({
            'name': node['name'],
            'path': node.get('path'),
            'mtime': node.get('mtime'),
            'subfolders': [
                { 'name': s['name'], 'path': s.get('path'), 'mtime': s.get('mtime'), 'subfolders': s.get('subfolders') }
                for s in node.get('subfolders') or []
            ]
        })
    return jsonify({'success': True, 'folders': roots})


@bp_files.get('/children')
@login_required
def list_children():
    """返回某目录的子项（纯数据库）：
    - 有直接子文件夹时：返回 kind=folders（只列出直接下一级目录），含名称、路径、文件数与创建时间。
    - 无直接子文件夹时：返回该目录的文件列表 kind=files。
    - 查询兼容缺失 uploader_id/audit_date/uploaded_at 等列，避免 500 错误。
    参数：path（必须）
    """
    import os
    user = current_user() or {}
    perm = Permission(user)
    allowed_mines = set(user.get('mines') or [])
    path = (request.args.get('path') or '').strip()
    if not path:
        return jsonify({'success': False, 'error': '缺少目录路径'}), 400
    base = _get_base_for_path(path)
    if not base:
        return jsonify({'success': False, 'error': '非法路径'}), 400
    # 角色范围校验：所有非管理员角色统一进行三级权限检查（矿区+类别+检查名）
    try:
        rel0 = _rel_from_base(path, base)
        mine0 = _infer_mine_from_rel(rel0)
        category0 = _infer_category_from_rel(rel0)
        check0 = _infer_check_from_rel(rel0)
        # 角色范围校验（保持不变）
        if not perm.is_admin() and not _has_check_access(user, mine0, check0, category0):
            return jsonify({'success': False, 'error': '无权限访问此路径'}), 403
    except Exception:
        pass

    sep = '\\'  # DB 中路径使用 Windows 分隔符

    # 1) 先查找直接子文件夹：path + sep + '*'，并筛选仅多一层深度
    child_rows = []
    # 在 LIKE 模式中，反斜杠是默认的转义字符，需要将路径中的反斜杠加倍以匹配字面量反斜杠
    like_prefix = (path or '').replace('\\', '\\\\') + '%'
    fallback_prefix = (path or '') + '%'
    slash_parent = (path or '').replace('\\', '/')
    alt_like_prefix = slash_parent + '%'
    # 调试输出移除
    # 依次尝试三种查询；打印每次执行与异常
    try:
        # 注意：ESCAPE 子句中的反斜杠需要在 SQL 字面量中写成 \\，
        # 这样 MySQL 解析后得到单个反斜杠作为转义字符。
        child_rows = query("SELECT id, path, mine, category, title, created_at FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (like_prefix,))
        
    except Exception as e:
        print(f"[children] SQL1 异常: {e}")
        child_rows = []
    if not child_rows:
        try:
            child_rows = query('SELECT id, path, mine, category, title, created_at FROM folders WHERE path LIKE %s', (fallback_prefix,))
            
        except Exception as e:
            print(f"[children] SQL2 异常: {e}")
            child_rows = []
    if not child_rows:
        try:
            # 使用 SQL 端替换把 path 中的反斜杠统一成正斜杠后再做 LIKE
            child_rows = query("SELECT id, path, mine, category, title, created_at FROM folders WHERE REPLACE(path,'\\\\','/') LIKE %s", (alt_like_prefix,))
            
        except Exception as e:
            print(f"[children] SQL3 异常: {e}")
            child_rows = []
    # 已移除候选子路径的非错误日志打印

    def _is_direct_child(parent: str, child: str) -> bool:
        if not (parent and child):
            return False
        # 同时支持反斜杠和正斜杠分隔的路径
        for s in ('\\', '/'):
            if child.startswith(parent + s):
                rel = child[len(parent) + 1:]
                return ('\\' not in rel) and ('/' not in rel) and bool(rel)
        return False

    folder_items = []
    for r in child_rows:
        fid, fpath, mine, category, title, created_at = r
        if not _is_direct_child(path, fpath or ''):
            continue
        
        # 权限过滤：所有非管理员角色都验证该子文件夹是否在其权限范围内
        if not perm.is_admin():
            try:
                child_rel = _rel_from_base(fpath or '', base)
                child_mine = _infer_mine_from_rel(child_rel)
                child_category = _infer_category_from_rel(child_rel)
                child_check = _infer_check_from_rel(child_rel)
                if not _has_check_access(user, child_mine, child_check, child_category):
                    continue
            except Exception:
                continue
        
        # 检查文件夹是否真实存在（过滤掉已软删除的项）
        if not os.path.exists(fpath or ''):
            continue
        
        # 统计该子目录下的文件数量
        fcount = 0
        try:
            crows = query('SELECT COUNT(*) FROM files WHERE folder_id=%s', (fid,))
            fcount = int((crows or [[0]])[0][0])
        except Exception:
            fcount = 0
        # 名称优先使用路径的叶子名，避免所有项都显示为上级类别（如“电机车”）
        name = (os.path.basename(fpath or '') or title or '').strip()
        folder_items.append({'id': fid, 'name': name, 'path': fpath, 'count': fcount, 'created_at': (str(created_at) if created_at else None), 'type': 'folder'})
    # 2) 查询当前目录下的文件（按本目录的 folder_id）
    try:
        frows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (path,))
        folder_id = frows[0][0] if frows else None
    except Exception:
        folder_id = None

    file_items = []
    if folder_id is not None:
        rows = []
        # 按 folder_id 查询，并关联 users 获取上传人；必要时回退到不关联的最小列集
        # 所有角色统一查询该目录下的文件（权限已在目录级别校验）
        try:
            rows = query('SELECT f.name, f.path, f.size, f.uploaded_at, f.audit_date, u.username AS uploader FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE f.folder_id=%s ORDER BY f.uploaded_at DESC', (folder_id,))
        except Exception:
            try:
                rows = query('SELECT name, path, size, uploaded_at, audit_date, uploader_id FROM files WHERE folder_id=%s ORDER BY uploaded_at DESC', (folder_id,))
            except Exception:
                try:
                    rows = query('SELECT name, path, size, uploaded_at FROM files WHERE folder_id=%s ORDER BY uploaded_at DESC', (folder_id,))
                except Exception:
                    rows = []
        for r in rows:
            name = r[0] if len(r) > 0 else None
            fpath = r[1] if len(r) > 1 else None
            # 检查文件是否真实存在（过滤掉已软删除的项）
            if not os.path.exists(fpath or ''):
                continue
            size = r[2] if len(r) > 2 else None
            uploaded_at = r[3] if len(r) > 3 else None
            audit_date = None
            uploader = None
            if len(r) == 6:
                audit_date = r[4]
                uploader = r[5]
            elif len(r) >= 5:
                audit_date = r[4]
            file_items.append({
                'name': name,
                'path': fpath,
                'size': size or 0,
                'uploaded_at': (str(uploaded_at) if uploaded_at else None),
                'audit_date': (str(audit_date) if audit_date else None),
                'uploader': uploader,
                'type': 'file'
            })
    # 若文件列表为空（不论是否存在子文件夹），回退按路径前缀在 files 中查找直接文件
    if not file_items:
        rows = []
        # 使用 uploader_id 关联 users 表获取上传者用户名
        # 所有角色统一查询（权限已在目录级别校验）
        try:
            rows = query("SELECT f.name, f.path, f.size, f.uploaded_at, f.audit_date, u.username AS uploader FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE REPLACE(f.path,'\\','/') LIKE %s ORDER BY f.uploaded_at DESC", (alt_like_prefix,))
        except Exception:
            try:
                rows = query("SELECT name, path, size, uploaded_at, audit_date, uploader_id FROM files WHERE REPLACE(path,'\\','/') LIKE %s ORDER BY uploaded_at DESC", (alt_like_prefix,))
            except Exception:
                # 回退到原始 path LIKE
                try:
                    rows = query('SELECT f.name, f.path, f.size, f.uploaded_at, f.audit_date, u.username AS uploader FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE f.path LIKE %s ORDER BY f.uploaded_at DESC', (fallback_prefix,))
                except Exception:
                    try:
                        rows = query('SELECT name, path, size, uploaded_at, audit_date, uploader_id FROM files WHERE path LIKE %s ORDER BY uploaded_at DESC', (fallback_prefix,))
                    except Exception:
                        try:
                            rows = query("SELECT f.name, f.path, f.size, f.uploaded_at, f.audit_date, u.username AS uploader FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE f.path LIKE %s ORDER BY f.uploaded_at DESC", (like_prefix,))
                        except Exception as e:
                            print(f"[children] files 前缀查询异常: {e}")
                            rows = []
        for r in rows:
            name = r[0] if len(r) > 0 else None
            fpath = r[1] if len(r) > 1 else None
            if not _is_direct_child(path, fpath or ''):
                continue
            # 检查文件是否真实存在（过滤掉已软删除的项）
            if not os.path.exists(fpath or ''):
                continue
            size = r[2] if len(r) > 2 else None
            uploaded_at = r[3] if len(r) > 3 else None
            ftype = None
            audit_date = None
            uploader = None
            if len(r) == 7:
                ftype = r[4]
                audit_date = r[5]
                uploader = r[6]
            elif len(r) == 6:
                audit_date = r[4]
                uploader = r[5]
            elif len(r) >= 4:
                # name, path, size, uploaded_at
                pass
            file_items.append({
                'name': name,
                'path': fpath,
                'size': size or 0,
                'uploaded_at': (str(uploaded_at) if uploaded_at else None),
                'audit_date': (str(audit_date) if audit_date else None),
                'uploader': uploader,
                'type': 'file'
            })
    # 3) 返回规则：若存在子文件夹或同时存在文件，则以 kind=folders 返回两类条目合并显示；
    #    若仅有文件且无子文件夹，则以 kind=files 返回。
    if folder_items:
        # 合并：文件夹优先，其次文件
        items = folder_items + file_items
        return jsonify({'success': True, 'kind': 'folders', 'items': items})
    else:
        return jsonify({'success': True, 'kind': 'files', 'items': file_items})


@bp_files.get('/my-uploads')
@login_required
def my_uploads():
    user = current_user() or {}
    username = user.get('username') or ''
    rows = query('SELECT id,name,path,size,uploaded_at,type FROM files WHERE uploader=%s ORDER BY uploaded_at DESC LIMIT 200', (username,))
    results = []
    for r in rows:
        fid, name, path, size, uploaded_at, ftype = r
        results.append({'id': fid, 'name': name, 'path': path, 'size': size, 'uploaded_at': str(uploaded_at), 'type': ftype})
    return jsonify({'success': True, 'files': results})

# 简易创建子文件夹：仅管理员与矿区管理员可用
@bp_files.post('/create-folder')
@login_required
def create_folder():
    user = current_user() or {}
    perm = Permission(user)
    if not perm.has_permission('create_folder'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    parent = (data.get('parent') or '').strip()
    name = (data.get('name') or '').strip()
    if not parent or not name:
        return jsonify({'success': False, 'error': '缺少父目录或名称'}), 400
    safe = sanitize_name(name)
    # 目标路径
    try:
        if not os.path.isdir(parent):
            return jsonify({'success': False, 'error': '父目录不存在'}), 400
        target = os.path.join(parent, safe)
        if os.path.exists(target):
            return jsonify({'success': False, 'error': '同名文件或目录已存在'}), 400
        os.makedirs(target, exist_ok=True)
        # 写入 folders 表，保证新建文件夹在目录树与子目录列表可见
        try:
            # 若已有记录则不重复插入
            exists = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target,))
            if not exists:
                # 推断矿区、类别与标题（标题用叶子名）
                base_for_parent = _get_base_for_path(parent)
                rel_parts = []
                try:
                    rel = _rel_from_base(target, base_for_parent or (CHECKLIST_ROOT or BASE_CHECK_PATH))
                    rel_parts = [p for p in rel.split('\\') if p]
                except Exception:
                    rel_parts = []
                mine = rel_parts[0] if rel_parts else None
                category = rel_parts[1] if len(rel_parts) > 1 else None
                title = os.path.basename(target)
                try:
                    execute('INSERT INTO folders(path, mine, category, title) VALUES (%s,%s,%s,%s)', (target, mine, category, title))
                except Exception:
                    # 兼容最简 schema（无 folders 表）
                    pass
                # 若新建的是第三层目录（矿区/类别/标题），将标题写入 checks 表
                try:
                    # 仅当在 CHECKLIST_ROOT 下且是第三级目录（矿/类/标题）时写入 checks
                    if _is_subpath(target, CHECKLIST_ROOT):
                        rel = os.path.relpath(target, CHECKLIST_ROOT)
                        parts = [p for p in rel.split(os.sep) if p]
                        if len(parts) == 3:
                            mine, category, title = parts[0], parts[1], parts[2]
                            # 获取/创建矿区ID
                            mid = None
                            try:
                                mrow = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine,))
                                mid = mrow[0][0] if mrow else None
                                if mid is None:
                                    execute('INSERT IGNORE INTO mines(name,status) VALUES(%s,1)', (mine,))
                                    mrow2 = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine,))
                                    mid = mrow2[0][0] if mrow2 else None
                            except Exception:
                                mid = None
                            # 先检查是否存在同名检查（可能是软删除状态），存在则恢复status=1，不存在则插入
                            try:
                                existing = query('SELECT id, status FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', (title, mine, category))
                                is_new_check = False
                                if existing:
                                    # 存在记录，恢复状态
                                    if existing[0][1] == 0:
                                        execute('UPDATE checks SET status=1 WHERE id=%s', (existing[0][0],))
                                        print(f'[创建文件夹] 检查已存在，恢复status: {mine}/{category}/{title}')
                                else:
                                    # 不存在，插入新记录
                                    execute('INSERT INTO checks(name,mine_name,mine_id,category,status) VALUES(%s,%s,%s,%s,1)', (title, mine, mid, category))
                                    is_new_check = True
                                
                                # 自动授权给系统管理员和相关矿区管理员
                                if is_new_check:
                                    try:
                                        # 获取新创建的检查的 ID
                                        check_id_result = query('SELECT id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', 
                                                               (title, mine, category))
                                        check_id = check_id_result[0][0] if check_id_result else None
                                        
                                        # 1. 授权给所有系统管理员
                                        admin_users = query("SELECT id FROM users WHERE role='admin'") or []
                                        for (user_id,) in admin_users:
                                            execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                                   (user_id, mine, category, mid, title, check_id))
                                        
                                        # 2. 授权给该矿区的所有矿区管理员
                                        mine_admin_users = query(
                                            "SELECT DISTINCT u.id FROM users u "
                                            "INNER JOIN user_mines um ON u.id = um.user_id "
                                            "WHERE u.role='mine_admin' AND um.mine=%s", 
                                            (mine,)
                                        ) or []
                                        for (user_id,) in mine_admin_users:
                                            execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                                   (user_id, mine, category, mid, title, check_id))
                                        print(f'[创建文件夹] 已将检查 {mine}/{category}/{title} 授权给 {len(admin_users)} 个系统管理员和 {len(mine_admin_users)} 个矿区管理员')
                                    except Exception as e:
                                        import traceback
                                        print(f'[创建文件夹] 自动授权失败: {e}')
                                        traceback.print_exc()
                            except Exception:
                                try:
                                    execute('INSERT IGNORE INTO checks(name) VALUES(%s)', (title,))
                                except Exception:
                                    pass
                except Exception:
                    pass
        except Exception:
            pass
        try:
            log_action(None, user.get('username') or '', 'create_folder', 'folder', target, '')
        except Exception:
            pass
        return jsonify({'success': True, 'path': target})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# 直接上传到指定目录：仅管理员与矿区管理员可用
@bp_files.post('/upload')
@login_required
def upload_to_folder():
    user = current_user() or {}
    perm = Permission(user)
    
    # 基于权限检查：只有拥有 upload_file 权限的用户才能上传
    if not perm.has_permission('upload_file'):
        return jsonify({'success': False, 'error': '无上传文件权限'}), 403
    
    parent = (request.form.get('path') or '').strip()
    f = request.files.get('file')
    if not parent or not f:
        return jsonify({'success': False, 'error': '缺少目标目录或文件'}), 400
    if not os.path.isdir(parent):
        return jsonify({'success': False, 'error': '目标目录不存在'}), 400
    try:
        # 统一三级权限检查：所有非管理员都需要检查是否有权限访问该目录
        base_for_parent = _get_base_for_path(parent)
        if base_for_parent and not perm.is_admin():
            rel = _rel_from_base(parent, base_for_parent)
            mine_guess = _infer_mine_from_rel(rel)
            check_guess = _infer_check_from_rel(rel)
            category_guess = _infer_category_from_rel(rel)
            
            # 检查用户是否有权限访问这个目录（上传到该位置）
            if not _has_check_access(user, mine_guess, check_guess, category_guess):
                return jsonify({'success': False, 'error': '无权限在此目录上传文件'}), 403
        base, ext = os.path.splitext(f.filename or '')
        safe_name = re.sub(r'[\\/*?:"<>|]', '', f.filename or '') or 'uploaded_file'
        target = os.path.join(parent, safe_name)
        # 上传重名处理策略：replace（覆盖）/ continue（改名续传，默认）
        conflict = (request.form.get('conflict') or '').strip().lower()
        # 去重：若存在则改名后保存
        if os.path.exists(target):
            if conflict == 'replace':
                # 覆盖同名文件：直接写入 target（覆盖），并同步 DB 记录大小
                pass
            else:
                # 继续上传（默认）：改名避免冲突
                i = 1
                while True:
                    alt = os.path.join(parent, f"{base}_{i}{ext}")
                    if not os.path.exists(alt):
                        target = alt
                        break
                    i += 1
        f.save(target)
        size = 0
        try:
            size = os.path.getsize(target)
        except Exception:
            size = 0
        
        # 从文件名提取审核日期
        audit_date = None
        try:
            date_str = extract_date_from_filename(os.path.basename(target))
            if date_str:
                dt = parse_date(date_str)
                if dt:
                    audit_date = dt.strftime('%Y-%m-%d')
        except Exception:
            pass
        
        # 写入 files 表（若存在该表）
        try:
            # 关联 folders 记录（若存在）
            folder_id = None
            try:
                rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (parent,))
                folder_id = rows[0][0] if rows else None
            except Exception:
                folder_id = None
            # uploader as id
            uploader_id = None
            try:
                urows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (user.get('username') or ''))
                uploader_id = urows[0][0] if urows else None
            except Exception:
                uploader_id = None
            # 若存在记录且选择 replace，则更新；否则按原逻辑插入（避免重复）
            existing = query('SELECT id FROM files WHERE path=%s LIMIT 1', (target,))
            if existing:
                try:
                    execute('UPDATE files SET size=%s, audit_date=%s WHERE id=%s', (size, audit_date, existing[0][0]))
                except Exception:
                    # 回退：最简 schema 下可能缺少该列，忽略更新
                    pass
            else:
                try:
                    execute('INSERT INTO files(folder_id, name, path, size, uploader_id, audit_date) VALUES (%s,%s,%s,%s,%s,%s)', (folder_id, os.path.basename(target), target, size, uploader_id, audit_date))
                except Exception:
                    try:
                        execute('INSERT INTO files(name, path, size, uploader, audit_date) VALUES (%s,%s,%s,%s,%s)', (os.path.basename(target), target, size, user.get('username') or '', audit_date))
                    except Exception:
                        execute('INSERT INTO files(name, path, size, uploader) VALUES (%s,%s,%s,%s)', (os.path.basename(target), target, size, user.get('username') or ''))
        except Exception:
            pass
        try:
            log_action(None, user.get('username') or '', 'upload', 'file', target, '')
        except Exception:
            pass
        return jsonify({'success': True, 'path': target})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@bp_files.post('/update-audit')
@login_required
def update_audit_date():
    """更新文件的审核日期（audit_date）。"""
    user = current_user() or {}
    perm = Permission(user)
    if not perm.has_permission('modify_audit_date'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    path = (data.get('path') or '').strip()
    audit_date = (data.get('audit_date') or '').strip()
    if not path:
        return jsonify({'success': False, 'error': '缺少文件路径'}), 400
    try:
        rows = query('SELECT id FROM files WHERE path=%s LIMIT 1', (path,))
        if not rows:
            return jsonify({'success': False, 'error': '文件记录不存在'}), 404
        try:
            execute('UPDATE files SET audit_date=%s WHERE id=%s', (audit_date or None, rows[0][0]))
        except Exception as e:
            return jsonify({'success': False, 'error': f'更新失败: {e}'}), 500
        try:
            log_action(None, user.get('username') or '', 'update_audit', 'file', path, audit_date)
        except Exception:
            pass
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_files.post('/archive/confirm')
@login_required
def archive_confirm():
    user = current_user() or {}
    perm = Permission(user)
    
    # 获取计划ID和每个文件的路径映射
    plan_id = (request.form.get('plan_id') or request.json.get('plan_id') if request.is_json else None) or ''
    file_paths = (request.json.get('file_paths') if request.is_json else None) or {}  # {tmp_name: target_path}
    
    if not plan_id:
        return jsonify({'success': False, 'error': '缺少计划ID'}), 400
    
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"pending_plan_{plan_id}.json")
    if not os.path.exists(plan_path):
        return jsonify({'success': False, 'error': '计划不存在或已过期'}), 404
    
    try:
        with open(plan_path, 'r', encoding='utf-8') as f:
            plan = json.load(f)
    except Exception:
        return jsonify({'success': False, 'error': '无法读取计划文件'}), 500

    # 获取文件计划列表（新格式）
    file_plans = plan.get('file_plans') or []
    if not file_plans:
        return jsonify({'success': False, 'error': '计划中没有文件'}), 400

    # Ensure versions root exists
    os.makedirs(VERSIONS_ROOT, exist_ok=True)

    success_count = 0
    replaced_files = []
    skipped_files = []  # 跟踪因日期较旧而跳过的文件
    
    for file_plan in file_plans:
        tmp_name = file_plan.get('tmp_name')
        if not tmp_name:
            continue
            
        tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
        if not os.path.exists(tmp_path):
            continue
        
        # 获取该文件的目标路径（从file_paths映射或file_plan的suggested_path）
        target_folder = file_paths.get(tmp_name) or file_plan.get('suggested_path')
        if not target_folder:
            continue
        
        # 范围校验：mine_admin 限矿；check_admin 限矿+检查
        try:
            rel = _rel_from_base(target_folder, BASE_CHECK_PATH)
            mine_guess = _infer_mine_from_rel(rel)
            check_guess = _infer_check_from_rel(rel)
            if perm.is_mine_admin():
                if mine_guess and (mine_guess not in (user.get('mines') or [])):
                    print(f"[archive] 权限不足：矿井 {mine_guess} 不在授权范围")
                    continue
            elif perm.is_check_admin():
                if not _has_check_access(user, mine_guess, check_guess):
                    print(f"[archive] 权限不足：检查 {mine_guess}/{check_guess} 不在授权范围")
                    continue
        except Exception as e:
            print(f"[archive] 权限校验异常: {e}")
            pass
        
        new_filename = file_plan.get('new_filename') or file_plan.get('orig_name')
        extension = file_plan.get('extension') or os.path.splitext(new_filename)[1]
        safe_filename = re.sub(r'[\\/*?:"<>|]', '', new_filename) or f"archive_{tmp_name}"

        # 版本检测：寻找同目录下除日期外同名的旧文件
        normalized_key = file_plan.get('normalized_key') or normalize_name_without_date(safe_filename)
        new_date = _coerce_to_datetime(file_plan.get('audit_date'))
        if not new_date:
            fallback_from_name = extract_date_from_filename(new_filename or '')
            if fallback_from_name:
                new_date = parse_date(fallback_from_name)
        
        # 检查是否应该跳过此文件（新文件日期旧于已有文件）
        should_skip = False
        if normalized_key and new_date:
            try:
                for existing in os.listdir(target_folder):
                    if existing == safe_filename:
                        continue
                    candidate_path = os.path.join(target_folder, existing)
                    if not os.path.isfile(candidate_path):
                        continue
                    candidate_key = normalize_name_without_date(existing)
                    if candidate_key != normalized_key:
                        continue
                    existing_date = _resolve_existing_file_date(candidate_path, existing)
                    if existing_date:
                        # 新文件日期旧于已有文件，放弃上传
                        if new_date < existing_date:
                            should_skip = True
                            skipped_files.append({
                                'new_file': safe_filename,
                                'new_date': new_date.strftime('%Y-%m-%d'),
                                'existing_file': existing,
                                'existing_date': existing_date.strftime('%Y-%m-%d'),
                                'reason': '新文件审核日期旧于已有文件'
                            })
                            break
                        # 新文件日期新于已有文件，替换旧文件
                        elif new_date > existing_date:
                            moved, trashed = _move_item_to_trash(candidate_path, user, 'auto_version_replace')
                            if moved:
                                replaced_files.append({
                                    'path': candidate_path, 
                                    'trashed_path': trashed,
                                    'old_date': existing_date.strftime('%Y-%m-%d'),
                                    'new_date': new_date.strftime('%Y-%m-%d')
                                })
            except Exception as e:
                print(f"[archive] 版本检测异常: {e}")
                pass
        
        # 如果应该跳过，清理临时文件并继续下一个
        if should_skip:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            continue

        # Final write with dedup and DB sync
        final_path = os.path.join(target_folder, safe_filename)
        os.makedirs(target_folder, exist_ok=True)
        # dedup: if same path already exists, keep tmp for retry with new target
        # Do NOT delete tmp here so user can re-confirm to a different folder
        if os.path.exists(final_path):
            try:
                print(f"[archive] duplicate detected, skip writing: {final_path}")
            except Exception:
                pass
            continue
        try:
            shutil.move(tmp_path, final_path)
            size = os.path.getsize(final_path)
            # Ensure folder record and insert file record per mine_docs schema
            try:
                rel_parts = _rel_from_base(target_folder, BASE_CHECK_PATH).split('\\')
                mine_name = rel_parts[0] if rel_parts and rel_parts[0] else None
                category = rel_parts[1] if len(rel_parts) > 1 else None
                title = os.path.basename(target_folder)
                # ensure folder
                folder_id = None
                try:
                    frows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target_folder,))
                    if frows:
                        folder_id = frows[0][0]
                    else:
                        execute('INSERT INTO folders(path, mine, category, title) VALUES (%s,%s,%s,%s)', (target_folder, mine_name, category, title))
                        f2 = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target_folder,))
                        folder_id = f2[0][0] if f2 else None
                except Exception:
                    # 在最简 schema 下可能不存在 folders 表，忽略
                    folder_id = None
                # uploader id
                uid = None
                try:
                    urows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (user.get('username') or ''))
                    uid = urows[0][0] if urows else None
                except Exception:
                    uid = None
                # dedup in DB
                if not query('SELECT id FROM files WHERE path=%s LIMIT 1', (final_path,)):
                    # 审核日期：优先使用条目自带字段
                    plan_audit_date = file_plan.get('audit_date') or plan.get('inspection_date') or None
                    # 从file_plan获取description
                    description = file_plan.get('description') or None
                    # 兼容简化版 files 表（uploader 字符串列），优先尝试完整列
                    try:
                        execute('INSERT INTO files(folder_id, name, path, size, uploader_id, audit_date, description) VALUES (%s,%s,%s,%s,%s,%s,%s)', (folder_id, safe_filename, final_path, size, uid, plan_audit_date, description))
                    except Exception:
                        # 尝试使用 uploader 字段，并包含 audit_date 和 description
                        try:
                            execute('INSERT INTO files(name, path, size, uploader, audit_date, description) VALUES (%s,%s,%s,%s,%s,%s)', (safe_filename, final_path, size, user.get('username') or '', plan_audit_date, description))
                        except Exception:
                            # 最后回退：无 audit_date/description 列时
                            execute('INSERT INTO files(name, path, size, uploader) VALUES (%s,%s,%s,%s)', (safe_filename, final_path, size, user.get('username') or ''))
            except Exception:
                pass
            success_count += 1
        except Exception:
            # keep tmp for troubleshooting
            try:
                print(f"[archive] move failed: tmp={tmp_path} -> {final_path}")
            except Exception:
                pass

    # 当没有任何文件成功处理时，保留计划文件以便排查，并返回失败
    if success_count <= 0:
        # 无论失败与否，清理临时文件与计划文件
        try:
            for file_plan in file_plans:
                tmp_name = file_plan.get('tmp_name')
                if tmp_name:
                    tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
        except Exception:
            pass
        try:
            if os.path.exists(plan_path):
                os.remove(plan_path)
        except Exception:
            pass
        try:
            log_action(None, user.get('username') or '', 'archive_confirm', 'file', 'multiple_folders', f'success=0, skipped={len(skipped_files)}, cleaned_tmp')
        except Exception:
            pass
        
        # 如果所有文件都因日期较旧被跳过，返回详细信息
        if skipped_files:
            error_msg = '所有文件均因审核日期旧于已有文件而被跳过'
            return jsonify({
                'success': False, 
                'error': error_msg, 
                'skipped': skipped_files,
                'message': '版本更新规则：只保留最新审核日期的文件'
            }), 400
        
        return jsonify({'success': False, 'error': '未处理任何文件：可能目标路径下已存在同名文件或临时文件缺失，已清理临时文件'}), 400

    # cleanup plan file，仅在成功处理后删除
    try:
        os.remove(plan_path)
    except Exception:
        pass
    # 成功后也清理所有剩余的临时文件（通常已被移动，不存在）
    try:
        for file_plan in file_plans:
            tmp_name = file_plan.get('tmp_name')
            if tmp_name:
                tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
    except Exception:
        pass
    
    log_action(None, user.get('username') or '', 'archive_confirm', 'file', 'multiple_folders', f'success={success_count}, replaced={len(replaced_files)}, skipped={len(skipped_files)}')
    
    result = {
        'success': True, 
        'count': success_count,
        'replaced': replaced_files
    }
    
    # 构建详细的提示消息
    messages = []
    if success_count > 0:
        messages.append(f'✅ 成功上传 {success_count} 个文件')
    
    if replaced_files:
        messages.append(f'🔄 自动替换了 {len(replaced_files)} 个旧版本文件：')
        for rf in replaced_files[:5]:  # 最多显示5个
            old_file = os.path.basename(rf.get('path', ''))
            messages.append(f'  • {old_file} ({rf.get("old_date")} → {rf.get("new_date")})')
        if len(replaced_files) > 5:
            messages.append(f'  • ... 还有 {len(replaced_files) - 5} 个文件被替换')
        result['replaced_details'] = replaced_files
    
    if skipped_files:
        messages.append(f'⚠️ {len(skipped_files)} 个文件因审核日期较旧被跳过：')
        for sf in skipped_files[:5]:  # 最多显示5个
            messages.append(f'  • {sf.get("new_file")} ({sf.get("new_date")}) 旧于现有文件 ({sf.get("existing_date")})')
        if len(skipped_files) > 5:
            messages.append(f'  • ... 还有 {len(skipped_files) - 5} 个文件被跳过')
        result['skipped'] = skipped_files
    
    result['message'] = '\n'.join(messages)
    
    return jsonify(result)


@bp_files.post('/archive/cancel')
@login_required
def archive_cancel():
    """取消归档，清理临时文件和计划文件"""
    user = current_user() or {}
    plan_id = (request.form.get('plan_id') or request.json.get('plan_id') if request.is_json else None) or ''
    
    if not plan_id:
        return jsonify({'success': False, 'error': '缺少计划ID'}), 400
    
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"pending_plan_{plan_id}.json")
    
    # 读取计划文件
    file_plans = []
    if os.path.exists(plan_path):
        try:
            with open(plan_path, 'r', encoding='utf-8') as f:
                plan = json.load(f)
            # 支持新旧格式
            file_plans = plan.get('file_plans') or plan.get('items') or []
        except Exception as e:
            print(f"[archive_cancel] 读取计划文件失败: {e}")
    
    # 清理临时文件
    cleaned_count = 0
    for file_plan in file_plans:
        tmp_name = file_plan.get('tmp_name')
        if tmp_name:
            tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                    cleaned_count += 1
                    print(f"[archive_cancel] 已删除临时文件: {tmp_path}")
            except Exception as e:
                print(f"[archive_cancel] 删除临时文件失败 {tmp_path}: {e}")
    
    # 清理计划文件
    try:
        if os.path.exists(plan_path):
            os.remove(plan_path)
            print(f"[archive_cancel] 已删除计划文件: {plan_path}")
    except Exception as e:
        print(f"[archive_cancel] 删除计划文件失败: {e}")
    
    # 记录日志
    try:
        log_action(None, user.get('username') or '', 'archive_cancel', 'file', '', f'plan_id={plan_id}, cleaned={cleaned_count}')
    except Exception:
        pass
    
    return jsonify({'success': True, 'cleaned_count': cleaned_count})


@bp_files.get('/archive-structure')
@login_required
def get_archive_structure():
    """获取归档目录结构（三级联动：矿区→检查类型→检查项目→目录）
    
    参数：
    - mine: 矿区名称（可选）
    - category: 检查类型（可选，需要mine）
    - check: 检查项目（可选，需要mine和category）
    
    返回：
    - 无参数：返回所有矿区列表
    - 仅mine：返回该矿区下的所有检查类型
    - mine+category：返回该检查类型下的所有检查项目
    - mine+category+check：返回该检查项目下的所有目录（包括子目录）
    """
    from sys.services.fs_service import sanitize_name
    
    user = current_user() or {}
    perm = Permission(user)
    
    mine = request.args.get('mine', '').strip()
    category = request.args.get('category', '').strip()
    check = request.args.get('check', '').strip()
    
    try:
        # 情况1：返回所有有权限的矿区
        if not mine:
            mines = []
            for item in os.listdir(BASE_CHECK_PATH):
                item_path = os.path.join(BASE_CHECK_PATH, item)
                if not os.path.isdir(item_path):
                    continue
                
                mine_name_clean = sanitize_name(item)
                
                # 权限检查
                if perm.is_admin():
                    pass
                elif perm.is_mine_admin():
                    if mine_name_clean not in (user.get('mines') or []):
                        continue
                else:
                    checks = user.get('checks') or []
                    if not any((ck.get('mine') or '').strip() == mine_name_clean for ck in checks):
                        continue
                
                mines.append(item)
            
            return jsonify({'success': True, 'mines': sorted(mines)})
        
        # 情况2：返回指定矿区下的所有检查类型
        if mine and not category:
            mine_path = os.path.join(BASE_CHECK_PATH, mine)
            if not os.path.exists(mine_path) or not os.path.isdir(mine_path):
                return jsonify({'success': False, 'error': '矿区不存在'}), 404
            
            categories = []
            for item in os.listdir(mine_path):
                item_path = os.path.join(mine_path, item)
                if os.path.isdir(item_path):
                    categories.append(item)
            
            return jsonify({'success': True, 'categories': sorted(categories)})
        
        # 情况3：返回指定检查类型下的所有检查项目
        if mine and category and not check:
            category_path = os.path.join(BASE_CHECK_PATH, mine, category)
            if not os.path.exists(category_path) or not os.path.isdir(category_path):
                return jsonify({'success': False, 'error': '检查类型不存在'}), 404
            
            checks = []
            for item in os.listdir(category_path):
                item_path = os.path.join(category_path, item)
                if os.path.isdir(item_path):
                    checks.append(item)
            
            return jsonify({'success': True, 'checks': sorted(checks)})
        
        # 情况4：返回指定检查项目下的所有目录（包括子目录，递归）
        if mine and category and check:
            check_path = os.path.join(BASE_CHECK_PATH, mine, category, check)
            if not os.path.exists(check_path) or not os.path.isdir(check_path):
                return jsonify({'success': False, 'error': '检查项目不存在'}), 404
            
            # 权限检查
            from sys.services.archive_service import _leaf_allowed
            if not _leaf_allowed(perm, user, check_path):
                return jsonify({'success': False, 'error': '权限不足'}), 403
            
            # 递归收集所有子目录
            folders = []
            
            def collect_folders(current_path, relative_base=''):
                """递归收集所有子目录"""
                try:
                    for item in os.listdir(current_path):
                        item_path = os.path.join(current_path, item)
                        if os.path.isdir(item_path):
                            # 计算相对于检查项目的路径
                            if relative_base:
                                display_name = f"{relative_base}/{item}"
                            else:
                                display_name = item
                            
                            folders.append({
                                'path': item_path,
                                'display_name': display_name
                            })
                            
                            # 递归子目录
                            collect_folders(item_path, display_name)
                except Exception as e:
                    print(f"[archive-structure] 读取目录失败 {current_path}: {e}")
            
            # 从检查项目根目录开始收集
            collect_folders(check_path)
            
            # 按显示名称排序
            folders.sort(key=lambda x: x['display_name'])
            
            return jsonify({'success': True, 'folders': folders})
        
        return jsonify({'success': False, 'error': '参数不完整'}), 400
    
    except Exception as e:
        print(f"[archive-structure] 获取目录结构失败: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'获取目录结构失败: {str(e)}'}), 500


@bp_files.get('/download')
@login_required
def download():
    """下载文件，使用权限控制：
    - 需要 download_file 权限
    - 角色范围限制：uploader仅可下载自己的文件，mine_admin仅可下载自己矿区文件
    """
    user = current_user() or {}
    perm = Permission(user)
    path = (request.args.get('path') or '').strip()
    if not path:
        return jsonify({'success': False, 'error': '缺少文件路径'}), 400
    # 权限检查
    if not perm.has_permission('download_file'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    base = _get_base_for_path(path)
    if not base:
        return jsonify({'success': False, 'error': '非法路径'}), 400
    # 角色范围限制
    if perm.is_uploader():
        try:
            rows = query('SELECT id FROM files WHERE path=%s AND uploader=%s LIMIT 1', (path, user.get('username') or ''))
        except Exception:
            rows = []
        if not rows:
            return jsonify({'success': False, 'error': '权限不足，仅可下载自己上传的文件'}), 403
    elif perm.is_mine_admin() or perm.is_check_admin():
        rel = _rel_from_base(os.path.dirname(path), base)
        mine_guess = _infer_mine_from_rel(rel)
        check_guess = _infer_check_from_rel(rel)
        if perm.is_mine_admin():
            if mine_guess and (mine_guess not in (user.get('mines') or [])):
                return jsonify({'success': False, 'error': '仅可下载本矿区文件'}), 403
        else:
            if not _has_check_access(user, mine_guess, check_guess):
                return jsonify({'success': False, 'error': '仅可下载所属矿区的指定检查文件'}), 403
    # 审计并下载
    try:
        log_action(None, user.get('username') or '', 'download', 'file', path, '')
    except Exception:
        pass
    try:
        return send_file(path, as_attachment=True)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_files.get('/raw')
@login_required
def raw_file():
    """内嵌预览原始文件：图片/PDF等直接在页面展示。
    权限限制与 /download 一致，但以 inline 方式返回。
    """
    user = current_user() or {}
    perm = Permission(user)
    path = (request.args.get('path') or '').strip()
    if not path:
        return jsonify({'success': False, 'error': '缺少文件路径'}), 400
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': '文件不存在'}), 404
    base = _get_base_for_path(path)
    if not base:
        return jsonify({'success': False, 'error': '非法路径'}), 400
    # 角色权限校验
    if perm.is_admin():
        # 管理员直接放行
        pass
    elif perm.is_uploader():
        # uploader 优先检查 DB 中 uploader_id 或 uploader 字段
        has_access = False
        try:
            rows = query('SELECT id FROM files WHERE path=%s AND (uploader=%s OR uploader_id=(SELECT id FROM users WHERE username=%s LIMIT 1)) LIMIT 1', 
                        (path, user.get('username') or '', user.get('username') or ''))
            if rows:
                has_access = True
        except Exception:
            pass
        # 若 DB 中无记录，检查是否在允许的矿区/检查范围内（文件路径匹配）
        if not has_access:
            try:
                rel = _rel_from_base(os.path.dirname(path), base)
                mine_guess = _infer_mine_from_rel(rel)
                check_guess = _infer_check_from_rel(rel)
                if _has_check_access(user, mine_guess, check_guess):
                    has_access = True
            except Exception:
                pass
        if not has_access:
            return jsonify({'success': False, 'error': '权限不足，仅可预览自己上传或所属检查范围内的文件'}), 403
    elif perm.is_mine_admin() or perm.is_check_admin():
        rel = _rel_from_base(os.path.dirname(path), base)
        mine_guess = _infer_mine_from_rel(rel)
        check_guess = _infer_check_from_rel(rel)
        if perm.is_mine_admin():
            if mine_guess and (mine_guess not in (user.get('mines') or [])):
                return jsonify({'success': False, 'error': '仅可预览本矿区文件'}), 403
        else:
            if not _has_check_access(user, mine_guess, check_guess):
                return jsonify({'success': False, 'error': '仅可预览所属矿区的指定检查文件'}), 403
    # 审计：标记为 raw 预览
    try:
        log_action(None, user.get('username') or '', 'raw_preview', 'file', path, '')
    except Exception:
        pass
    try:
        return send_file(path, as_attachment=False)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_files.get('/download-batch')
@login_required
def download_batch():
    """批量下载选中项目，文件直接打包，文件夹递归打包。
    使用权限控制：
    - 需要 download_file 权限
    - 角色范围限制：uploader仅可包含自己上传的文件，mine_admin仅本矿区内路径
    """
    user = current_user() or {}
    perm = Permission(user)
    # 权限检查
    if not perm.has_permission('download_file'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    paths = request.args.getlist('path')
    if not paths:
        return jsonify({'success': False, 'error': '缺少路径参数'}), 400
    included = []
    for p in paths:
        if not p:
            continue
        base = _get_base_for_path(p)
        if not base:
            continue
        if perm.is_uploader():
            # 仅允许DB中属于自己的文件；目录不支持
            if os.path.isdir(p):
                continue
            try:
                rows = query('SELECT id FROM files WHERE path=%s AND uploader=%s LIMIT 1', (p, user.get('username') or ''))
            except Exception:
                rows = []
            if rows:
                included.append(p)
        elif perm.is_mine_admin() or perm.is_check_admin():
            rel = _rel_from_base(os.path.dirname(p), base)
            mine_guess = _infer_mine_from_rel(rel)
            check_guess = _infer_check_from_rel(rel)
            if perm.is_mine_admin():
                if mine_guess and (mine_guess in (user.get('mines') or [])):
                    included.append(p)
            else:
                if _has_check_access(user, mine_guess, check_guess):
                    included.append(p)
        else:
            included.append(p)
    if not included:
        return jsonify({'success': False, 'error': '无可下载的项目'}), 400
    # 打包为zip
    buf = io.BytesIO()
    zf = zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True)
    for p in included:
        try:
            if os.path.isdir(p):
                root_name = os.path.basename(p.rstrip('\\/')) or 'folder'
                for r, _, files in os.walk(p):
                    for fn in files:
                        fp = os.path.join(r, fn)
                        try:
                            rel = os.path.relpath(fp, p)
                        except Exception:
                            rel = fn
                        arc = os.path.join(root_name, rel).replace('\\', '/')
                        try:
                            zf.write(fp, arcname=arc)
                        except Exception:
                            pass
            else:
                arc = os.path.basename(p) or 'file'
                try:
                    zf.write(p, arcname=arc)
                except Exception:
                    pass
        except Exception:
            pass
    try:
        zf.close()
    except Exception:
        pass
    try:
        buf.seek(0)
    except Exception:
        pass
    try:
        log_action(None, user.get('username') or '', 'download_batch', 'file', ';'.join(included), f'count={len(included)}')
    except Exception:
        pass
    return send_file(buf, as_attachment=True, download_name='选中项.zip', mimetype='application/zip')


@bp_files.post('/rename')
@login_required
def rename_item():
    user = current_user() or {}
    perm = Permission(user)
    item_path = (request.json.get('path') if request.is_json else request.form.get('path')) or ''
    new_name = (request.json.get('new_name') if request.is_json else request.form.get('new_name')) or ''
    if not item_path or not new_name:
        return jsonify({'success': False, 'error': '缺少参数'}), 400
    if not perm.has_permission('rename_folder'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    try:
        base = _get_base_for_path(item_path)
        if not base:
            return jsonify({'success': False, 'error': '非法路径'}), 400
        # mine_admin角色的矿区范围限制
        if perm.is_mine_admin():
            rel = _rel_from_base(os.path.dirname(item_path), base)
            mine_guess = _infer_mine_from_rel(rel)
            if mine_guess and (mine_guess not in (user.get('mines') or [])):
                return jsonify({'success': False, 'error': '仅可在本矿区内操作'}), 403
        parent = os.path.dirname(item_path)
        safe_new_name = sanitize_name(new_name) or '未命名'
        new_path = os.path.join(parent, safe_new_name)
        if not _is_subpath(new_path, base):
            return jsonify({'success': False, 'error': '非法新路径'}), 400
        if os.path.exists(new_path):
            return jsonify({'success': False, 'error': '同名目标已存在'}), 409
        os.rename(item_path, new_path)
        # 同步数据库：若为文件则更新 files，若为目录则批量更新 folders/files
        try:
            if os.path.isdir(new_path):
                like = item_path.rstrip('\\/') + '%'
                execute("UPDATE folders SET path=REPLACE(path,%s,%s) WHERE path LIKE %s", (item_path, new_path, like))
                execute("UPDATE files SET path=REPLACE(path,%s,%s) WHERE path LIKE %s", (item_path, new_path, like))
            else:
                execute("UPDATE files SET path=%s, name=%s WHERE path=%s", (new_path, safe_new_name, item_path))
        except Exception:
            pass
        log_action(None, user.get('username') or '', 'rename', 'file', item_path, f'-> {new_path}')
        return jsonify({'success': True, 'old_path': item_path, 'new_path': new_path})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_files.post('/delete')
@login_required
def delete_item():
    user = current_user() or {}
    perm = Permission(user)
    item_path = (request.json.get('path') if request.is_json else request.form.get('path')) or ''
    if not item_path:
        return jsonify({'success': False, 'error': '缺少参数'}), 400
    if not perm.has_permission('delete_file'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    try:
        base = _get_base_for_path(item_path)
        if not base:
            return jsonify({'success': False, 'error': '非法路径'}), 400
        
        # mine_admin角色的矿区范围限制
        if perm.is_mine_admin():
            rel = _rel_from_base(os.path.dirname(item_path), base)
            mine_guess = _infer_mine_from_rel(rel)
            if mine_guess and (mine_guess not in (user.get('mines') or [])):
                return jsonify({'success': False, 'error': '仅可在本矿区内操作'}), 403
        
        # check_admin角色的检查项范围限制
        if perm.is_check_admin():
            rel = _rel_from_base(os.path.dirname(item_path), base)
            mine_guess = _infer_mine_from_rel(rel)
            check_guess = _infer_check_from_rel(rel)
            if mine_guess and check_guess:
                # 检查是否有该矿区+检查项的权限
                user_checks = user.get('checks') or []
                has_permission = any(
                    c.get('mine') == mine_guess and c.get('check') == check_guess 
                    for c in user_checks
                )
                if not has_permission:
                    return jsonify({'success': False, 'error': '仅可在授权的检查项内操作'}), 403
        
        # 若源路径在文件系统中不存在，执行僵尸记录清理并返回成功
        if not os.path.exists(item_path):
            try:
                raw_prefix = item_path.rstrip('\\/')
                like_escaped = raw_prefix.replace('\\', '\\\\') + '%'
                like_plain = raw_prefix + '%'
                alt_like = raw_prefix.replace('\\', '/') + '%'
                # 同时清理精确路径与其子项（目录场景），兼容反斜杠/正斜杠
                execute("DELETE FROM files WHERE path=%s", (item_path,))
                execute("DELETE FROM folders WHERE path=%s", (item_path,))
                # 反斜杠转义的 LIKE
                execute("DELETE FROM files WHERE path LIKE %s ESCAPE '\\\\'", (like_escaped,))
                execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (like_escaped,))
                # 无 ESCAPE 的回退
                execute("DELETE FROM files WHERE path LIKE %s", (like_plain,))
                execute("DELETE FROM folders WHERE path LIKE %s", (like_plain,))
                # 统一替换为正斜杠再匹配
                execute("DELETE FROM files WHERE REPLACE(path,'\\\\','/') LIKE %s", (alt_like,))
                execute("DELETE FROM folders WHERE REPLACE(path,'\\\\','/') LIKE %s", (alt_like,))
                log_action(None, user.get('username') or '', 'trash_missing', 'file', item_path, 'path_not_found_cleanup')
            except Exception:
                pass
            return jsonify({'success': True, 'ghost_cleanup': True, 'original_path': item_path})
        success, target = _move_item_to_trash(item_path, user)
        if not success:
            return jsonify({'success': False, 'error': '移动到回收站失败'}), 500
        return jsonify({'success': True, 'trashed_path': target, 'original_path': item_path})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_files.post('/delete-preview')
@login_required
def delete_preview():
    user = current_user() or {}
    perm = Permission(user)
    paths = []
    if request.is_json:
        paths = request.json.get('paths') or []
    else:
        raw = request.form.get('paths') or ''
        try:
            paths = json.loads(raw)
        except Exception:
            paths = []
    if not perm.has_permission('delete_file'):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    total_files = 0
    total_dirs = 0
    details = []
    for p in paths:
        if not p:
            continue
        try:
            if os.path.isdir(p):
                fcount = 0
                dcount = 1
                for root, dirs, files in os.walk(p):
                    dcount += len(dirs)
                    fcount += len(files)
                total_files += fcount
                total_dirs += dcount
                details.append({'path': p, 'type': 'folder', 'files': fcount, 'dirs': dcount})
            else:
                total_files += 1
                details.append({'path': p, 'type': 'file', 'files': 1, 'dirs': 0})
        except Exception:
            details.append({'path': p, 'type': 'unknown', 'files': 0, 'dirs': 0})
    return jsonify({'success': True, 'summary': {'total_files': total_files, 'total_dirs': total_dirs}, 'details': details})


# 回收站功能已迁移到独立的 trash.py 模块
# API 路由: /api/files/trash (GET, POST /restore, POST /empty)

# 文件审批信息功能已迁移到独立的 file_approvals.py 模块
# API 路由: /api/file-approvals/info (GET), /api/file-approvals/export-pdf (GET)
