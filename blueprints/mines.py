import os
import shutil
import time
from flask import Blueprint, request, jsonify
from flask import session
from sys.config import CHECKLIST_ROOT, TRASH_ROOT
from sys.security import login_required, current_user
from sys.services.permission_service import Permission
from sys.services.fs_service import sanitize_name
from sys.db import query, execute


bp_mines = Blueprint('mines', __name__, url_prefix='/api/mines')


def _allowed_mines_for_user(user: dict) -> set:
    perm = Permission(user or {})
    # 汇总用户可访问的矿区集合
    mines = set()
    if perm.is_admin():
        # 管理员：数据库中所有启用的矿区
        try:
            rows = query('SELECT name FROM mines WHERE status=1') or []
            for r in rows:
                nm = (r[0] or '').strip()
                if nm:
                    mines.add(nm)
        except Exception:
            pass
    # 直接分配的矿区列表（mine_admin / admin 持有，其他角色可能为空）
    for nm in (user.get('mines') or []):
        if (nm or '').strip():
            mines.add(nm.strip())
    # 检查管理员：从其分配的检查项目中提取矿区名称
    if perm.is_check_admin():
        for ck in (user.get('checks') or []):
            m = (ck or {}).get('mine')
            if (m or '').strip():
                mines.add(m.strip())
    return mines


@bp_mines.get('/names')
@login_required
def list_mine_names():
    """返回严格来源于 `mines` 主数据表的启用矿区列表，并按角色过滤：
    - 管理员：返回所有启用矿区（status=1）。
    - 矿区管理员：返回其分配矿区与主数据启用矿区的交集。
    - 检查管理员：返回其被分配检查所涉及矿区与主数据启用矿区的交集。
    其他角色：若有分配矿区，则与主数据启用矿区取交集，否则为空。
    """
    user = current_user() or {}
    perm = Permission(user)
    # 取主数据中启用的矿区
    active_rows = query('SELECT name FROM mines WHERE status=1') or []
    active = set()
    for r in active_rows:
        nm = (r[0] or '').strip()
        if nm:
            active.add(nm)
    mines: list[str] = []
    if perm.is_admin():
        mines = sorted(active)
    elif perm.is_mine_admin():
        assigned = [ (m or '').strip() for m in (user.get('mines') or []) if (m or '').strip() ]
        mines = sorted([m for m in assigned if m in active])
    elif perm.is_check_admin():
        assigned = set()
        for ck in (user.get('checks') or []):
            m = (ck or {}).get('mine')
            m = (m or '').strip()
            if m:
                assigned.add(m)
        mines = sorted([m for m in assigned if m in active])
    else:
        # 上传员等：若有个人分配矿区，仍与主数据取交集
        assigned = [ (m or '').strip() for m in (user.get('mines') or []) if (m or '').strip() ]
        mines = sorted([m for m in assigned if m in active])
    return jsonify({'success': True, 'mines': mines})


@bp_mines.get('/checks')
@login_required
def list_mine_checks():
    """按矿区+检查类型列出可选检查项，根据角色过滤。"""
    user = current_user() or {}
    perm = Permission(user)
    mine = (request.args.get('mine') or '').strip()
    category = (request.args.get('category') or '').strip()
    if not mine or not category:
        return jsonify({'success': False, 'error': '缺少矿区或检查类型参数'}), 400
    allowed_mines = _allowed_mines_for_user(user)
    if mine not in allowed_mines:
        return jsonify({'success': False, 'error': '无权访问该矿区检查'}), 403
    checks: list[dict] = []
    try:
        if perm.is_admin() or perm.is_mine_admin():
            rows = query('SELECT id,name,category FROM checks WHERE mine_name=%s AND category=%s AND (status=1 OR status IS NULL) ORDER BY name', (mine, category)) or []
            checks = [{ 'id': r[0], 'name': r[1], 'category': r[2], 'mine_name': mine } for r in rows]
        elif perm.is_check_admin():
            seen = set()
            for ck in user.get('checks') or []:
                if (ck.get('mine') or '').strip() != mine:
                    continue
                if (ck.get('category') or '').strip() != category:
                    continue
                name = (ck.get('check') or '').strip()
                if not name or name in seen:
                    continue
                checks.append({ 'id': ck.get('check_id'), 'name': name, 'category': category, 'mine_name': mine })
                seen.add(name)
        else:
            checks = []
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': True, 'checks': checks})


def _list_three_levels_db(allowed_mines: set) -> list:
    """
    基于数据库构建三层结构：矿区 -> 类别 -> 检查标题
    数据来源：
      - mines(status=1) 提供矿区
      - folders 提供类别（category 不为空）
      - checks(status=1) 提供检查标题（name）
    若某矿区无类别或类别无检查，仍保留空节点，方便前端继续创建。
    """
    mines_rows = query('SELECT name FROM mines WHERE status=1') or []
    mine_names = [ (r[0] or '').strip() for r in mines_rows if (r[0] or '').strip() ]
    data = []
    # 预取类别 (folders) - 获取所有类别（不限制 title 字段）
    # 修复：之前要求 title IS NULL 导致某些类别记录被过滤
    folder_rows = query('SELECT DISTINCT mine, category FROM folders WHERE category IS NOT NULL AND category != ""') or []
    print(f'[_list_three_levels_db] 从folders表查询到 {len(folder_rows)} 个类别记录')
    # 预取 checks
    checks_rows = query('SELECT mine_name, category, name FROM checks WHERE status=1') or []
    # 组织类别映射
    mine_to_categories: dict[str, set] = {}
    for m, cat in folder_rows:
        m = (m or '').strip(); cat = (cat or '').strip()
        if not m or not cat: continue
        mine_to_categories.setdefault(m, set()).add(cat)
        if m == '测试1':
            print(f'[_list_three_levels_db] 发现测试1矿区的类别: {cat}')
    # 从 checks 中补充类别（防止 folders 缺失记录）
    for m, cat, _ in checks_rows:
        m = (m or '').strip(); cat = (cat or '').strip()
        if not m or not cat: continue
        mine_to_categories.setdefault(m, set()).add(cat)
    # 组织检查映射
    cat_titles: dict[tuple[str, str], set] = {}
    for m, cat, name in checks_rows:
        m = (m or '').strip(); cat = (cat or '').strip(); name = (name or '').strip()
        if not m or not cat or not name: continue
        cat_titles.setdefault((m, cat), set()).add(name)
    # 构建结构
    for mine in sorted(mine_names):
        if allowed_mines and mine not in allowed_mines:
            continue
        cats = sorted(mine_to_categories.get(mine, set()))
        if mine == '测试1':
            print(f'[_list_three_levels_db] 测试1矿区的所有类别: {cats}')
        mine_item = { 'name': mine, 'categories': [] }
        for cat in cats:
            titles = sorted(cat_titles.get((mine, cat), set()))
            cat_item = { 'name': cat, 'titles': [ {'name': t} for t in titles ] }
            mine_item['categories'].append(cat_item)
        data.append(mine_item)
    return data


@bp_mines.get('/tree')
@login_required
def get_tree():
    user = current_user() or {}
    perm = Permission(user)
    # 检查管理员也允许查看树，但仅限其有权限的矿区
    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    mines = _allowed_mines_for_user(user)
    data = _list_three_levels_db(mines)
    return jsonify({'success': True, 'data': data})


def _ensure_folder_record(path: str, mine: str | None, category: str | None, title: str | None):
    try:
        execute('INSERT IGNORE INTO folders(path, mine, category, title) VALUES (%s,%s,%s,%s)', (path, mine, category, title))
        execute('UPDATE folders SET mine=%s, category=%s, title=%s WHERE path=%s', (mine, category, title, path))
    except Exception:
        pass


@bp_mines.post('/create')
@login_required
def create_item():
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    level = (data.get('level') or '').strip()  # mine|category|title
    mine_name = sanitize_name(data.get('mine') or '')
    category = sanitize_name(data.get('category') or '')
    title = sanitize_name(data.get('title') or '')
    allowed = _allowed_mines_for_user(user)
    # 检查管理员仅允许操作第三层且不能新增未分配的检查
    if perm.is_check_admin():
        if level != 'title':
            return jsonify({'success': False, 'error': '检查管理员仅可创建检查(第三级)'}), 403
        # 不允许创建新的检查（只管理既有）——若需要创建可去掉此限制
        return jsonify({'success': False, 'error': '检查管理员不允许创建新的检查'}), 403
    try:
        if level == 'mine':
            if not mine_name:
                return jsonify({'success': False, 'error': '缺少矿区名称'}), 400
            # 系统管理员(admin)可以创建任何新矿区，无需检查授权范围
            # 矿区管理员(mine_admin)只能在其授权矿区范围内操作
            if perm.is_mine_admin() and allowed and mine_name not in allowed:
                return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403
            target = os.path.join(CHECKLIST_ROOT, mine_name)
            os.makedirs(target, exist_ok=True)
            try:
                # 先检查矿区是否已存在
                existing = query('SELECT id, status FROM mines WHERE name=%s LIMIT 1', (mine_name,))
                is_new_mine = False
                if existing:
                    # 矿区已存在，更新 status=1（重新激活）
                    execute('UPDATE mines SET status=1 WHERE name=%s', (mine_name,))
                    print(f'[创建矿区] 矿区 {mine_name} 已存在，已重新激活 (status=1)')
                else:
                    # 矿区不存在，插入新记录
                    execute('INSERT INTO mines(name, status) VALUES(%s, 1)', (mine_name,))
                    is_new_mine = True
                    print(f'[创建矿区] 新建矿区 {mine_name}')
                
                # 自动授权给所有系统管理员
                if is_new_mine:
                    try:
                        admin_users = query("SELECT id FROM users WHERE role='admin'") or []
                        for (user_id,) in admin_users:
                            # 使用 INSERT IGNORE 避免重复插入
                            execute('INSERT IGNORE INTO user_mines (user_id, mine) VALUES (%s, %s)', 
                                   (user_id, mine_name))
                        print(f'[创建矿区] 已将矿区 {mine_name} 授权给 {len(admin_users)} 个系统管理员')
                    except Exception as e:
                        print(f'[创建矿区] 自动授权失败: {e}')
            except Exception as e:
                print(f'[创建矿区] 数据库操作失败: {e}')
            _ensure_folder_record(target, mine_name, None, mine_name)
            return jsonify({'success': True, 'path': target})
        elif level == 'category':
            if not mine_name or not category:
                return jsonify({'success': False, 'error': '缺少矿区或类别'}), 400
            # 系统管理员可以在任何矿区下创建类别
            if perm.is_mine_admin() and allowed and mine_name not in allowed:
                return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403
            target = os.path.join(CHECKLIST_ROOT, mine_name, category)
            os.makedirs(target, exist_ok=True)
            _ensure_folder_record(target, mine_name, category, category)
            return jsonify({'success': True, 'path': target})
        elif level == 'title':
            if not mine_name or not category or not title:
                return jsonify({'success': False, 'error': '缺少矿区/类别/主标题'}), 400
            # 系统管理员可以在任何矿区下创建检查
            if perm.is_mine_admin() and allowed and mine_name not in allowed:
                return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403
            target = os.path.join(CHECKLIST_ROOT, mine_name, category, title)
            os.makedirs(target, exist_ok=True)
            _ensure_folder_record(target, mine_name, category, title)
            # 同步到 checks 表
            try:
                mid_rows = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine_name,)) or []
                mid = mid_rows[0][0] if mid_rows else None
                
                # 先检查检查项是否已存在
                existing_check = query('SELECT id, status FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', 
                                      (title, mine_name, category))
                is_new_check = False
                if existing_check:
                    # 检查项已存在，更新 status=1（重新激活）
                    execute('UPDATE checks SET status=1, mine_id=%s WHERE name=%s AND mine_name=%s AND category=%s', 
                           (mid, title, mine_name, category))
                    print(f'[创建检查] 检查 {mine_name}/{category}/{title} 已存在，已重新激活 (status=1)')
                else:
                    # 检查项不存在，插入新记录
                    execute('INSERT INTO checks(name, mine_name, mine_id, category, status) VALUES(%s, %s, %s, %s, 1)', 
                           (title, mine_name, mid, category))
                    is_new_check = True
                    print(f'[创建检查] 新建检查 {mine_name}/{category}/{title}')
                
                # 自动授权给系统管理员和相关矿区管理员
                if is_new_check:
                    try:
                        # 获取新创建的检查的 ID
                        check_id_result = query('SELECT id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', 
                                               (title, mine_name, category))
                        check_id = check_id_result[0][0] if check_id_result else None
                        
                        # 1. 授权给所有系统管理员
                        admin_users = query("SELECT id FROM users WHERE role='admin'") or []
                        for (user_id,) in admin_users:
                            execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                   (user_id, mine_name, category, mid, title, check_id))
                        print(f'[创建检查] 已将检查授权给 {len(admin_users)} 个系统管理员')
                        
                        # 2. 授权给该矿区的所有矿区管理员
                        mine_admin_users = query(
                            "SELECT DISTINCT u.id FROM users u "
                            "INNER JOIN user_mines um ON u.id = um.user_id "
                            "WHERE u.role='mine_admin' AND um.mine=%s", 
                            (mine_name,)
                        ) or []
                        for (user_id,) in mine_admin_users:
                            execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                   (user_id, mine_name, category, mid, title, check_id))
                        print(f'[创建检查] 已将检查授权给 {len(mine_admin_users)} 个矿区管理员')
                    except Exception as e:
                        import traceback
                        print(f'[创建检查] 自动授权失败: {e}')
                        traceback.print_exc()
            except Exception as e:
                print(f'[创建检查] 数据库操作失败: {e}')
            # 会话即时更新：矿区管理员创建新检查后无需重新登录即可在文件目录树看到
            try:
                if perm.is_mine_admin():
                    cu = session.get('user') or {}
                    checks_list = cu.get('checks') or []
                    exists = any((c.get('mine') == mine_name and c.get('category') == category and c.get('check') == title) for c in checks_list)
                    if not exists:
                        cid_row = query('SELECT id,mine_id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', (title, mine_name, category)) or []
                        check_id = cid_row[0][0] if cid_row else None
                        mine_id_val = cid_row[0][1] if cid_row and len(cid_row[0]) > 1 else None
                        checks_list.append({'mine': mine_name, 'category': category, 'check': title, 'mine_id': mine_id_val, 'check_id': check_id})
                        cu['checks'] = checks_list
                        session['user'] = cu
                        try:
                            session.modified = True
                        except Exception:
                            pass
                        return jsonify({'success': True, 'path': target, 'session_updated': True})
            except Exception:
                pass
            return jsonify({'success': True, 'path': target, 'session_updated': False})
        else:
            return jsonify({'success': False, 'error': '无效的 level 值'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_mines.put('/rename')
@login_required
def rename_item():
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    level = (data.get('level') or '').strip()
    mine_name = sanitize_name(data.get('mine') or '')
    category = sanitize_name(data.get('category') or '')
    title = sanitize_name(data.get('title') or '')
    new_name = sanitize_name(data.get('new_name') or '')
    if not new_name:
        return jsonify({'success': False, 'error': '缺少新名称'}), 400
    allowed = _allowed_mines_for_user(user)
    if allowed and mine_name and mine_name not in allowed:
        return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403
    # 检查管理员：仅允许重命名其拥有的检查（第三级）
    if perm.is_check_admin():
        if level != 'title':
            return jsonify({'success': False, 'error': '检查管理员仅可重命名检查(第三级)'}), 403
        has_ck = any((c.get('mine')==mine_name and c.get('check')==title) for c in (user.get('checks') or []))
        if not has_ck:
            return jsonify({'success': False, 'error': '无权重命名该检查'}), 403
    try:
        if level == 'mine':
            old_path = os.path.join(CHECKLIST_ROOT, mine_name)
            new_path = os.path.join(CHECKLIST_ROOT, new_name)
            old_normalized = os.path.normpath(old_path)
            new_normalized = os.path.normpath(new_path)
            
            print(f'[重命名矿区-开始] 旧名称: {mine_name}, 新名称: {new_name}')
            
            # 先进行数据库检查（在修改文件系统前）
            try:
                # 检查新名称是否已存在（mines 表有 UNIQUE 约束）
                name_conflict = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (new_name,))
                if name_conflict:
                    return jsonify({'success': False, 'error': f'矿区名称 "{new_name}" 已存在'}), 400
                
                # 检查旧名称是否存在
                existing = query('SELECT id, name FROM mines WHERE name=%s LIMIT 1', (mine_name,))
                if not existing:
                    print(f'[重命名矿区-警告] mines 表中未找到名为 "{mine_name}" 的记录')
                else:
                    print(f'[重命名矿区] 找到 mines 表记录: id={existing[0][0]}, name={existing[0][1]}')
            except Exception as e:
                import traceback
                print(f'[重命名矿区-错误] 数据库检查失败: {e}')
                traceback.print_exc()
                return jsonify({'success': False, 'error': f'数据库检查失败: {str(e)}'}), 500
            
            # 执行文件系统重命名
            try:
                # 检查新路径是否已存在
                if os.path.exists(new_path):
                    return jsonify({'success': False, 'error': f'目标路径已存在: {new_path}'}), 400
                
                # 尝试使用 shutil.move，比 os.replace 更健壮
                try:
                    shutil.move(old_path, new_path)
                    print(f'[重命名矿区] 文件系统重命名成功: {old_path} -> {new_path}')
                except PermissionError as pe:
                    print(f'[重命名矿区-权限错误] {pe}，尝试使用 robocopy')
                    if os.name == 'nt':  # Windows
                        import subprocess
                        # 先复制到临时目录，然后删除原目录
                        temp_new = new_path + '_temp'
                        result = subprocess.run(['robocopy', old_path, temp_new, '/E', '/MOVE'], 
                                              capture_output=True, text=True)
                        # robocopy 返回码 0-7 都表示成功
                        if result.returncode >= 8:
                            raise Exception(f'robocopy 失败，返回码: {result.returncode}')
                        # 重命名临时目录为最终目录
                        os.rename(temp_new, new_path)
                        print(f'[重命名矿区] 使用 robocopy 成功重命名')
                    else:
                        raise pe
            except Exception as e:
                import traceback
                print(f'[重命名矿区-错误] 文件系统重命名失败: {e}')
                traceback.print_exc()
                return jsonify({'success': False, 'error': f'文件系统重命名失败: {str(e)}'}), 500
            
            # 更新数据库
            try:
                # 准备 LIKE 模式
                like_pattern_backslash = old_normalized.replace('\\', '\\\\') + '\\\\%'
                like_pattern_slash = old_normalized.replace('\\', '/') + '/%'
                
                # 更新 mines 表（必须先更新，因为其他表可能有外键依赖）
                if existing:
                    try:
                        count = execute('UPDATE mines SET name=%s WHERE name=%s', (new_name, mine_name))
                        print(f'[重命名矿区] mines 表已更新 {count} 条记录: {mine_name} -> {new_name}')
                    except Exception as e:
                        print(f'[重命名矿区-错误] mines 表更新失败: {e}')
                        raise
                
                # 更新 checks 表的 mine_name
                try:
                    count = execute('UPDATE checks SET mine_name=%s WHERE mine_name=%s', (new_name, mine_name))
                    print(f'[重命名矿区] checks 表已更新 {count} 条记录: {mine_name} -> {new_name}')
                except Exception as e:
                    print(f'[重命名矿区-错误] checks 表更新失败: {e}')
                    raise
                
                # 更新 folders 表：路径和 mine 字段
                # 先查询有多少条记录匹配
                try:
                    matching_folders = query('SELECT id, path FROM folders WHERE path=%s OR path LIKE %s OR path LIKE %s LIMIT 5', 
                                           (old_normalized, like_pattern_backslash, like_pattern_slash))
                    print(f'[重命名矿区] folders 表匹配到 {len(matching_folders) if matching_folders else 0} 条记录（显示前5条）')
                    if matching_folders:
                        for frow in matching_folders:
                            print(f'  - ID: {frow[0]}, Path: {frow[1][:100]}...' if len(frow[1]) > 100 else f'  - ID: {frow[0]}, Path: {frow[1]}')
                except Exception as e:
                    print(f'[重命名矿区] 查询 folders 匹配记录失败: {e}')
                
                try:
                    count = execute('UPDATE folders SET path=REPLACE(path,%s,%s), mine=%s WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                           (old_normalized, new_normalized, new_name, old_normalized, like_pattern_backslash, like_pattern_slash))
                    print(f'[重命名矿区] folders 表已更新 {count} 条记录: {mine_name} -> {new_name}')
                except Exception as e:
                    print(f'[重命名矿区-错误] folders 表更新失败: {e}')
                    raise
                
                # 更新 files 表：路径（files 表只有 path 字段）
                # 先查询有多少条记录匹配
                try:
                    matching_files = query('SELECT id, path FROM files WHERE path=%s OR path LIKE %s OR path LIKE %s LIMIT 5', 
                                         (old_normalized, like_pattern_backslash, like_pattern_slash))
                    print(f'[重命名矿区] files 表匹配到 {len(matching_files) if matching_files else 0} 条记录（显示前5条）')
                    if matching_files:
                        for frow in matching_files:
                            print(f'  - ID: {frow[0]}, Path: {frow[1][:100]}...' if len(frow[1]) > 100 else f'  - ID: {frow[0]}, Path: {frow[1]}')
                except Exception as e:
                    print(f'[重命名矿区] 查询 files 匹配记录失败: {e}')
                
                try:
                    count = execute('UPDATE files SET path=REPLACE(path,%s,%s) WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                           (old_normalized, new_normalized, old_normalized, like_pattern_backslash, like_pattern_slash))
                    print(f'[重命名矿区] files 表已更新 {count} 条记录（仅路径）: {mine_name} -> {new_name}')
                except Exception as e:
                    print(f'[重命名矿区-错误] files 表更新失败: {e}')
                    raise
                
                # 更新用户关联表
                # 注意：user_mines 表的字段是 mine，不是 mine_name
                try:
                    count1 = execute('UPDATE user_mines SET mine=%s WHERE mine=%s', (new_name, mine_name))
                    count2 = execute('UPDATE user_checks SET mine_name=%s WHERE mine_name=%s', (new_name, mine_name))
                    print(f'[重命名矿区] user_mines 表已更新 {count1} 条, user_checks 表已更新 {count2} 条')
                except Exception as e:
                    print(f'[重命名矿区-错误] user_mines/user_checks 表更新失败: {e}')
                    raise
            except Exception as e:
                import traceback
                print(f'[重命名矿区-错误] 数据库更新失败: {e}')
                traceback.print_exc()
                # 尝试回滚文件系统重命名
                try:
                    os.replace(new_path, old_path)
                    print(f'[重命名矿区] 文件系统已回滚')
                except:
                    print(f'[重命名矿区-严重错误] 文件系统回滚失败，数据不一致！')
                return jsonify({'success': False, 'error': f'数据库更新失败: {str(e)}'}), 500
            
            return jsonify({'success': True, 'old': old_path, 'new': new_path})
        elif level == 'category':
            old_path = os.path.join(CHECKLIST_ROOT, mine_name, category)
            new_path = os.path.join(CHECKLIST_ROOT, mine_name, new_name)
            old_normalized = os.path.normpath(old_path)
            new_normalized = os.path.normpath(new_path)
            
            print(f'[重命名类别-开始] 旧名称: {mine_name}/{category}, 新名称: {new_name}')
            
            # 执行文件系统重命名
            try:
                # 检查新路径是否已存在
                if os.path.exists(new_path):
                    return jsonify({'success': False, 'error': f'目标路径已存在: {new_path}'}), 400
                
                # 尝试使用 shutil.move
                try:
                    shutil.move(old_path, new_path)
                    print(f'[重命名类别] 文件系统重命名成功: {old_path} -> {new_path}')
                except PermissionError as pe:
                    print(f'[重命名类别-权限错误] {pe}，尝试使用 robocopy')
                    if os.name == 'nt':  # Windows
                        import subprocess
                        temp_new = new_path + '_temp'
                        result = subprocess.run(['robocopy', old_path, temp_new, '/E', '/MOVE'], 
                                              capture_output=True, text=True)
                        if result.returncode >= 8:
                            raise Exception(f'robocopy 失败，返回码: {result.returncode}')
                        os.rename(temp_new, new_path)
                        print(f'[重命名类别] 使用 robocopy 成功重命名')
                    else:
                        raise pe
            except Exception as e:
                import traceback
                print(f'[重命名类别-错误] 文件系统重命名失败: {e}')
                traceback.print_exc()
                return jsonify({'success': False, 'error': f'文件系统重命名失败: {str(e)}'}), 500
            
            # 更新数据库
            try:
                # 准备 LIKE 模式
                like_pattern_backslash = old_normalized.replace('\\', '\\\\') + '\\\\%'
                like_pattern_slash = old_normalized.replace('\\', '/') + '/%'
                
                # 更新 folders 表：路径和 category 字段
                count = execute('UPDATE folders SET path=REPLACE(path,%s,%s), category=%s WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                       (old_normalized, new_normalized, new_name, old_normalized, like_pattern_backslash, like_pattern_slash))
                print(f'[重命名类别] folders 表已更新 {count} 条记录: {mine_name}/{category} -> {new_name}')
                
                # 更新 files 表：仅路径（files 表没有 category 字段）
                count = execute('UPDATE files SET path=REPLACE(path,%s,%s) WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                       (old_normalized, new_normalized, old_normalized, like_pattern_backslash, like_pattern_slash))
                print(f'[重命名类别] files 表已更新 {count} 条记录（仅路径）: {mine_name}/{category} -> {new_name}')
                
                # 更新 checks 表的 category
                count = execute('UPDATE checks SET category=%s WHERE mine_name=%s AND category=%s', (new_name, mine_name, category))
                print(f'[重命名类别] checks 表已更新 {count} 条记录: {mine_name}/{category} -> {new_name}')
                # 同步 user_checks 表中的 category
                count_uc = execute('UPDATE user_checks SET category=%s WHERE mine_name=%s AND category=%s', (new_name, mine_name, category))
                print(f'[重命名类别] user_checks 表已更新 {count_uc} 条记录: {mine_name}/{category} -> {new_name}')
            except Exception as e:
                import traceback
                print(f'[重命名类别-错误] 数据库更新失败: {e}')
                traceback.print_exc()
                # 尝试回滚文件系统重命名
                try:
                    os.replace(new_path, old_path)
                    print(f'[重命名类别] 文件系统已回滚')
                except:
                    print(f'[重命名类别-严重错误] 文件系统回滚失败，数据不一致！')
                return jsonify({'success': False, 'error': f'数据库更新失败: {str(e)}'}), 500
            
            return jsonify({'success': True, 'old': old_path, 'new': new_path})
        elif level == 'title':
            old_path = os.path.join(CHECKLIST_ROOT, mine_name, category, title)
            new_path = os.path.join(CHECKLIST_ROOT, mine_name, category, new_name)
            old_normalized = os.path.normpath(old_path)
            new_normalized = os.path.normpath(new_path)
            
            print(f'[重命名检查-开始] 旧名称: {mine_name}/{category}/{title}, 新名称: {new_name}')
            
            # 执行文件系统重命名
            try:
                # 检查新路径是否已存在
                if os.path.exists(new_path):
                    return jsonify({'success': False, 'error': f'目标路径已存在: {new_path}'}), 400
                
                # 尝试使用 shutil.move
                try:
                    shutil.move(old_path, new_path)
                    print(f'[重命名检查] 文件系统重命名成功: {old_path} -> {new_path}')
                except PermissionError as pe:
                    print(f'[重命名检查-权限错误] {pe}，尝试使用 robocopy')
                    if os.name == 'nt':  # Windows
                        import subprocess
                        temp_new = new_path + '_temp'
                        result = subprocess.run(['robocopy', old_path, temp_new, '/E', '/MOVE'], 
                                              capture_output=True, text=True)
                        if result.returncode >= 8:
                            raise Exception(f'robocopy 失败，返回码: {result.returncode}')
                        os.rename(temp_new, new_path)
                        print(f'[重命名检查] 使用 robocopy 成功重命名')
                    else:
                        raise pe
            except Exception as e:
                import traceback
                print(f'[重命名检查-错误] 文件系统重命名失败: {e}')
                traceback.print_exc()
                return jsonify({'success': False, 'error': f'文件系统重命名失败: {str(e)}'}), 500
            
            # 更新数据库
            try:
                # 准备 LIKE 模式
                like_pattern_backslash = old_normalized.replace('\\', '\\\\') + '\\\\%'
                like_pattern_slash = old_normalized.replace('\\', '/') + '/%'
                
                # 更新 folders 表：路径和 title 字段
                count = execute('UPDATE folders SET path=REPLACE(path,%s,%s), title=%s WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                       (old_normalized, new_normalized, new_name, old_normalized, like_pattern_backslash, like_pattern_slash))
                print(f'[重命名检查] folders 表已更新 {count} 条记录: {mine_name}/{category}/{title} -> {new_name}')
                
                # 更新 files 表：仅路径（files 表没有 main_title/checklist_name 字段）
                count = execute('UPDATE files SET path=REPLACE(path,%s,%s) WHERE path=%s OR path LIKE %s OR path LIKE %s', 
                       (old_normalized, new_normalized, old_normalized, like_pattern_backslash, like_pattern_slash))
                print(f'[重命名检查] files 表已更新 {count} 条记录（仅路径）: {mine_name}/{category}/{title} -> {new_name}')
                
                # 同步 checks / user_checks
                try:
                    count1 = execute('UPDATE checks SET name=%s WHERE name=%s AND mine_name=%s AND category=%s', (new_name, title, mine_name, category))
                    print(f'[重命名检查] checks 表已更新 {count1} 条: {title} -> {new_name}')
                except Exception as e:
                    print(f'[重命名检查-错误] checks 表更新失败: {e}')
                    raise
                
                try:
                    count2 = execute('UPDATE user_checks SET check_name=%s WHERE check_name=%s AND mine_name=%s AND category=%s', (new_name, title, mine_name, category))
                    print(f'[重命名检查] user_checks 表已更新 {count2} 条: {title} -> {new_name}')
                except Exception as e:
                    print(f'[重命名检查-错误] user_checks 表更新失败: {e}')
                    raise
            except Exception as e:
                import traceback
                print(f'[重命名检查-错误] 数据库更新失败: {e}')
                traceback.print_exc()
                # 尝试回滚文件系统重命名
                try:
                    os.replace(new_path, old_path)
                    print(f'[重命名检查] 文件系统已回滚')
                except:
                    print(f'[重命名检查-严重错误] 文件系统回滚失败，数据不一致！')
                return jsonify({'success': False, 'error': f'数据库更新失败: {str(e)}'}), 500
            
            return jsonify({'success': True, 'old': old_path, 'new': new_path})
        else:
            return jsonify({'success': False, 'error': '无效的 level 值'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_mines.delete('/delete')
@login_required
def delete_item():
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    level = (data.get('level') or '').strip()
    mine_name = sanitize_name(data.get('mine') or '')
    category = sanitize_name(data.get('category') or '')
    title = sanitize_name(data.get('title') or '')
    allowed = _allowed_mines_for_user(user)
    if allowed and mine_name and mine_name not in allowed:
        return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403
    # 检查管理员仅允许删除其拥有的检查（第三级）
    if perm.is_check_admin():
        if level != 'title':
            return jsonify({'success': False, 'error': '检查管理员仅可删除检查(第三级)'}), 403
        has_ck = any((c.get('mine')==mine_name and c.get('check')==title) for c in (user.get('checks') or []))
        if not has_ck:
            return jsonify({'success': False, 'error': '无权删除该检查'}), 403
    try:
        # 检查源路径是否存在
        if level == 'mine':
            src = os.path.join(CHECKLIST_ROOT, mine_name)
            dst_base = os.path.join(TRASH_ROOT, mine_name)
        elif level == 'category':
            src = os.path.join(CHECKLIST_ROOT, mine_name, category)
            dst_base = os.path.join(TRASH_ROOT, mine_name, category)
        elif level == 'title':
            src = os.path.join(CHECKLIST_ROOT, mine_name, category, title)
            dst_base = os.path.join(TRASH_ROOT, mine_name, category, title)
        else:
            return jsonify({'success': False, 'error': '无效的 level 值'}), 400
        
        # 初始化目标路径
        dst = None
        
        # 检查源路径是否存在
        if not os.path.exists(src):
            print(f'[删除警告] 源路径不存在: {src}')
            dst = dst_base  # 设置默认目标路径用于返回
            # 即使文件不存在，也继续清理数据库
        else:
            # 确保回收站目录存在
            os.makedirs(TRASH_ROOT, exist_ok=True)
            
            # 如果目标路径已存在，添加时间戳后缀避免冲突
            dst = dst_base
            if os.path.exists(dst):
                timestamp = int(time.time())
                base_name = os.path.basename(dst_base)
                parent_dir = os.path.dirname(dst_base)
                dst = os.path.join(parent_dir, f"{base_name}_{timestamp}")
                print(f'[回收站] 目标已存在，添加时间戳: {dst}')
            
            # 确保目标目录的父目录存在
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            
            # 使用 shutil.move 代替 os.replace，更好地处理权限问题
            try:
                shutil.move(src, dst)
                print(f'[回收站] 成功移动: {src} -> {dst}')
            except PermissionError as e:
                print(f'[权限错误] {e}')
                # 尝试使用 robocopy (Windows) 或 cp (Linux) 作为备选方案
                try:
                    if os.name == 'nt':  # Windows
                        # 使用 robocopy 复制后删除原文件
                        import subprocess
                        result = subprocess.run(['robocopy', src, dst, '/E', '/MOVE'], 
                                              capture_output=True, text=True)
                        # robocopy 返回码 0-7 都表示成功
                        if result.returncode >= 8:
                            raise Exception(f'robocopy failed with code {result.returncode}')
                        print(f'[回收站] 使用 robocopy 成功移动')
                    else:
                        raise e
                except Exception as e2:
                    print(f'[备选方案失败] {e2}')
                    return jsonify({'success': False, 'error': f'无法移动文件夹: {str(e)}'}), 500
        
        # 软删除：设置 status=0 标记为已删除，同时清理关联表
        db_info = {
            'soft_delete': True,
            'message': '软删除：status设置为0，清理folders和user_mines'
        }
        try:
            # 软删除：设置 status=0
            if level == 'mine':
                # 软删除矿区：设置 mines 和该矿区下所有 checks 的 status=0
                print(f'[软删除矿区] 设置 mine={mine_name} 的 status=0')
                try:
                    m_count = execute('UPDATE mines SET status=0 WHERE name=%s', (mine_name,))
                    db_info['mines_updated'] = m_count
                    print(f'[mines] status=0: {m_count}条')
                except Exception as e:
                    print(f'[mines更新失败] {e}')
                    db_info['mines_error'] = str(e)
                
                try:
                    c_count = execute('UPDATE checks SET status=0 WHERE mine_name=%s', (mine_name,))
                    db_info['checks_updated'] = c_count
                    print(f'[checks] status=0: {c_count}条')
                except Exception as e:
                    print(f'[checks更新失败] {e}')
                    db_info['checks_error'] = str(e)
                
                # 删除 folders 表中该矿区的所有记录（使用路径前缀匹配）
                try:
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    f_count = execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['folders_deleted'] = f_count
                    print(f'[folders] 删除了 {f_count} 条记录 (路径前缀: {src})')
                except Exception as e:
                    print(f'[folders删除失败] {e}')
                    db_info['folders_error'] = str(e)
                
                # 删除 files 表中该矿区的所有文件记录
                try:
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    files_count = execute("DELETE FROM files WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['files_deleted'] = files_count
                    print(f'[files] 删除了 {files_count} 条记录')
                except Exception as e:
                    print(f'[files删除失败] {e}')
                    db_info['files_error'] = str(e)
                
                # 删除 user_mines 表中的用户授权关联
                try:
                    um_count = execute('DELETE FROM user_mines WHERE mine=%s', (mine_name,))
                    db_info['user_mines_deleted'] = um_count
                    print(f'[user_mines] 删除了 {um_count} 条授权记录')
                except Exception as e:
                    print(f'[user_mines删除失败] {e}')
                    db_info['user_mines_error'] = str(e)
                
            elif level == 'category':
                # 软删除类别：设置该类别下所有 checks 的 status=0
                print(f'[软删除类别] 设置 mine={mine_name}, category={category} 的 status=0')
                try:
                    c_count = execute('UPDATE checks SET status=0 WHERE mine_name=%s AND category=%s', 
                                    (mine_name, category))
                    db_info['checks_updated'] = c_count
                    print(f'[checks] status=0: {c_count}条')
                except Exception as e:
                    print(f'[checks更新失败] {e}')
                    db_info['checks_error'] = str(e)
                
                # 删除 folders 表中该类别的所有记录（使用路径前缀匹配）
                try:
                    # 使用原始路径前缀删除，确保删除所有子目录
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    f_count = execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['folders_deleted'] = f_count
                    print(f'[folders] 删除了 {f_count} 条记录 (路径前缀: {src})')
                except Exception as e:
                    print(f'[folders删除失败] {e}')
                    db_info['folders_error'] = str(e)
                
                # 删除 files 表中该类别的所有文件记录
                try:
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    files_count = execute("DELETE FROM files WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['files_deleted'] = files_count
                    print(f'[files] 删除了 {files_count} 条记录')
                except Exception as e:
                    print(f'[files删除失败] {e}')
                    db_info['files_error'] = str(e)
                    
            elif level == 'title':
                # 软删除检查：设置该检查的 status=0
                print(f'[软删除检查] 设置 mine={mine_name}, category={category}, title={title} 的 status=0')
                try:
                    c_count = execute('UPDATE checks SET status=0 WHERE name=%s AND mine_name=%s AND category=%s', 
                                    (title, mine_name, category))
                    db_info['checks_updated'] = c_count
                    print(f'[checks] status=0: {c_count}条')
                except Exception as e:
                    print(f'[checks更新失败] {e}')
                    db_info['checks_error'] = str(e)
                
                # 删除 folders 表中该检查的所有记录（使用路径前缀匹配）
                try:
                    # 使用原始路径前缀删除，确保删除所有子目录
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    f_count = execute("DELETE FROM folders WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['folders_deleted'] = f_count
                    print(f'[folders] 删除了 {f_count} 条记录 (路径前缀: {src})')
                except Exception as e:
                    print(f'[folders删除失败] {e}')
                    db_info['folders_error'] = str(e)
                
                # 删除 files 表中该检查的所有文件记录
                try:
                    path_prefix = src.rstrip('\\/').replace('\\', '\\\\') + '%'
                    files_count = execute("DELETE FROM files WHERE path LIKE %s ESCAPE '\\\\'", (path_prefix,))
                    db_info['files_deleted'] = files_count
                    print(f'[files] 删除了 {files_count} 条记录')
                except Exception as e:
                    print(f'[files删除失败] {e}')
                    db_info['files_error'] = str(e)
            
            print(f'[软删除完成] 已设置相关记录的 status=0')
            
            # 记录到 trash 表（使用相对路径便于权限过滤）
            if dst:
                try:
                    item_type = 'folder'
                    item_name = os.path.basename(src)
                    username = user.get('username') or 'unknown'
                    deleted_at = time.strftime('%Y-%m-%d %H:%M:%S')
                    
                    # 使用完整的原始路径（不是相对路径）
                    original_full_path = src
                    
                    # 插入 trash 记录（使用完整原始路径）
                    execute('''INSERT INTO trash (name, type, path, original_path, deleted_by, deleted_at) 
                              VALUES (%s, %s, %s, %s, %s, %s)''',
                           (item_name, item_type, dst, original_full_path, username, deleted_at))
                    db_info['trash_recorded'] = True
                    print(f'[回收站记录] 已记录到 trash 表: {item_name}, original_path: {original_full_path}')
                except Exception as e:
                    # trash 表可能不存在，不影响主流程
                    print(f'[回收站记录失败] {e}')
                    db_info['trash_recorded'] = False
            
            # 旧的硬删除逻辑，现已禁用
            # 软删除模式：保留所有数据库记录，只移动文件
            if False and level == 'mine':
                # [已禁用] 删除矿区：硬删除矿区、硬删除所有检查、删除所有用户关联
                print(f'[删除矿区-开始] 准备删除矿区: {mine_name}')
                pass
                
            elif False and level == 'category':
                # [已禁用] 删除类别：硬删除该类别下所有检查
                pass
                
            elif False and level == 'title':
                # [已禁用] 删除检查：硬删除检查，删除用户关联
                pass
            
            # 软删除：只记录到回收站，不删除任何数据库记录
            print(f'[软删除] {level}: {mine_name}/{category}/{title} - 数据库记录已保留')
                
        except Exception as e:
            # 记录异常但不中断文件移动操作
            import traceback
            print(f'数据库同步删除失败: {e}')
            traceback.print_exc()
            db_info['error'] = str(e)
            
        return jsonify({'success': True, 'from': src, 'to': dst, 'db_sync': db_info})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
