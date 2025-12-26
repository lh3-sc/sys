import hashlib
from flask import Blueprint, request, jsonify

from sys.security import login_required, role_required, current_user
from sys.services.permission_service import Permission
from sys.db import query, execute

bp_users = Blueprint('users', __name__, url_prefix='/api/users')


def _hash_password(pw: str) -> str:
    return hashlib.sha256((pw or '').encode('utf-8')).hexdigest()


def _can_manage(user, target_row) -> bool:
    perm = Permission(user)
    # Admin can manage all
    if perm.is_admin():
        return True
    # Mine admin can manage users in their mine
    if perm.is_mine_admin():
        umines = set(user.get('mines') or [])
        tmines = set(target_row.get('mines') or ([] if target_row.get('mine_name') is None else [target_row.get('mine_name')]))
        overlap = bool(umines & tmines) or (target_row.get('username') == user.get('username'))
        return (target_row.get('role') != 'admin') and overlap
    return False


@bp_users.get('/')
@login_required
def list_users():
    user = current_user() or {}
    perm = Permission(user)
    rows = query('SELECT id,username,role,mine_name,can_upload_checklist FROM users ORDER BY id DESC')
    # 统计每个用户的检查项数量
    check_counts_map = {}
    try:
        cc_rows = query('SELECT user_id, COUNT(*) AS cnt FROM user_checks GROUP BY user_id') or []
        for r in cc_rows:
            check_counts_map[int(r[0])] = int(r[1] or 0)
    except Exception:
        check_counts_map = {}
    
    # 获取每个用户的检查项详情
    user_checks_map = {}
    try:
        uc_rows = query('SELECT id, user_id, mine_name, category, check_name FROM user_checks') or []
        for r in uc_rows:
            uid = int(r[1])
            if uid not in user_checks_map:
                user_checks_map[uid] = []
            user_checks_map[uid].append({
                'id': r[0],
                'mine_name': r[2],
                'category': r[3],
                'check_name': r[4]
            })
    except Exception as e:
        print(f'[获取用户检查项失败]: {e}')
        user_checks_map = {}
    
    # Attach mines list
    users = []
    for r in rows:
        uid, uname, rrole, mine_name, can_upload = r
        mrows = []
        try:
            col = _user_mine_col()
            mrows = query(f'SELECT {col} FROM user_mines WHERE user_id=%s', (uid,))
        except Exception:
            mrows = []
        mines = [mr[0] for mr in mrows] or ([mine_name] if mine_name else [])
        users.append({
            'id': uid, 
            'username': uname, 
            'role': rrole, 
            'mine_name': mine_name, 
            'mines': mines, 
            'can_upload_checklist': bool(can_upload), 
            'check_count': int(check_counts_map.get(uid, 0)),
            'checks': user_checks_map.get(uid, [])
        })
    # Filter per role
    if perm.is_admin():
        data = users
    elif perm.is_mine_admin():
        umines = set(user.get('mines') or [])
        data = [u for u in users if (u['username'] == user.get('username')) or (u['role'] != 'admin' and bool(umines & set(u['mines'])))]
    else:
        data = [u for u in users if u['username'] == user.get('username')]
    return jsonify({'success': True, 'users': data})


@bp_users.post('/')
@login_required
def create_user():
    user = current_user() or {}
    perm = Permission(user)
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '').strip()
    new_role = (data.get('role') or '').strip()
    can_upload = data.get('can_upload_checklist')
    # Accept multiple mines
    mine_names = data.get('mine_names')
    if isinstance(mine_names, str):
        mine_names = [x.strip() for x in mine_names.split(',') if x.strip()]
    if mine_names is None:
        m_single = (data.get('mine_name') or '').strip()
        mine_names = ([m_single] if m_single else [])
    if not username or not password or not new_role:
        return jsonify({'success': False, 'error': '缺少必要参数'}), 400
    if perm.is_uploader():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    if perm.is_mine_admin():
        # Mine admin can only create mine_admin/uploader within own mine; cannot create admin
        if new_role == 'admin':
            return jsonify({'success': False, 'error': '无权创建管理员'}), 403
        umines = set(user.get('mines') or [])
        if not mine_names:
            mine_names = list(umines)
        else:
            if not set(mine_names).issubset(umines):
                return jsonify({'success': False, 'error': '仅可在本矿区范围创建用户'}), 403
    try:
        # Insert with role_id if schema has this column
        if _has_role_id_column():
            execute('INSERT INTO users (username,password_hash,role,mine_name,role_id) VALUES (%s,%s,%s,%s,%s)', (
                username, _hash_password(password), new_role, (mine_names[0] if mine_names else None), _role_to_id(new_role)
            ))
        else:
            execute('INSERT INTO users (username,password_hash,role,mine_name) VALUES (%s,%s,%s,%s)', (username, _hash_password(password), new_role, (mine_names[0] if mine_names else None)))
        rows = query('SELECT id,username,role,mine_name FROM users WHERE username=%s LIMIT 1', (username,))
        if rows:
            r = rows[0]
            # insert mines mapping
            uid = r[0]
            col = _user_mine_col()
            for mn in mine_names:
                # 解析主表的矿区ID（不存在则创建）
                mid = _get_mine_id_by_name(mn)
                if mid is None:
                    mid = _ensure_mine_exists(mn)
                try:
                    if mid is not None:
                        execute(f'INSERT IGNORE INTO user_mines (user_id,mine_id,{col}) VALUES (%s,%s,%s)', (uid, mid, mn))
                    else:
                        execute(f'INSERT IGNORE INTO user_mines (user_id,{col}) VALUES (%s,%s)', (uid, mn))
                except Exception:
                    try:
                        execute(f'INSERT IGNORE INTO user_mines (user_id,{col}) VALUES (%s,%s)', (uid, mn))
                    except Exception:
                        pass
            # set checklist upload permission (only admin can grant)
            if can_upload is not None and (user.get('role') == 'admin'):
                try:
                    execute('UPDATE users SET can_upload_checklist=%s WHERE id=%s', (1 if bool(can_upload) else 0, uid))
                except Exception:
                    pass
            return jsonify({'success': True, 'user': {'id': r[0], 'username': r[1], 'role': r[2], 'mine_name': r[3]}})
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_users.patch('/<int:uid>')
@login_required
def update_user(uid: int):
    user = current_user() or {}
    data = request.get_json(silent=True) or {}
    rows = query('SELECT id,username,role,mine_name FROM users WHERE id=%s LIMIT 1', (uid,))
    if not rows:
        return jsonify({'success': False, 'error': '用户不存在'}), 404
    target = {'id': rows[0][0], 'username': rows[0][1], 'role': rows[0][2], 'mine_name': rows[0][3]}
    if not _can_manage(user, target):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    # Apply changes
    new_role = data.get('role')
    new_mine = data.get('mine_name')
    new_mines = data.get('mine_names')
    can_upload = data.get('can_upload_checklist')
    if isinstance(new_mines, str):
        new_mines = [x.strip() for x in new_mines.split(',') if x.strip()]
    new_password = data.get('password')
    # Mine admin cannot set admin or change to other mine
    perm = Permission(user)
    if perm.is_mine_admin():
        if new_role == 'admin':
            return jsonify({'success': False, 'error': '无权提升为管理员'}), 403
        if new_mines:
            if not set(new_mines).issubset(set(user.get('mines') or [])):
                return jsonify({'success': False, 'error': '仅可修改为本矿区范围'}), 403
        elif new_mine and new_mine != (user.get('mines') or [None])[0]:
            return jsonify({'success': False, 'error': '仅可修改为本矿区'}), 403
    try:
        if new_role is not None:
            execute('UPDATE users SET role=%s WHERE id=%s', (new_role, uid))
            if _has_role_id_column():
                try:
                    execute('UPDATE users SET role_id=%s WHERE id=%s', (_role_to_id(new_role), uid))
                except Exception:
                    pass
        # Only admin can change checklist upload permission
        if can_upload is not None and perm.is_admin():
            try:
                execute('UPDATE users SET can_upload_checklist=%s WHERE id=%s', (1 if bool(can_upload) else 0, uid))
            except Exception:
                pass
        if new_mine is not None:
            execute('UPDATE users SET mine_name=%s WHERE id=%s', (new_mine, uid))
        if new_mines is not None:
            try:
                execute('DELETE FROM user_mines WHERE user_id=%s', (uid,))
                col = _user_mine_col()
                for mn in new_mines:
                    mid = _get_mine_id_by_name(mn)
                    if mid is None:
                        mid = _ensure_mine_exists(mn)
                    try:
                        if mid is not None:
                            execute(f'INSERT IGNORE INTO user_mines (user_id,mine_id,{col}) VALUES (%s,%s,%s)', (uid, mid, mn))
                        else:
                            execute(f'INSERT IGNORE INTO user_mines (user_id,{col}) VALUES (%s,%s)', (uid, mn))
                    except Exception:
                        execute(f'INSERT IGNORE INTO user_mines (user_id,{col}) VALUES (%s,%s)', (uid, mn))
            except Exception:
                pass
        if new_password:
            execute('UPDATE users SET password_hash=%s WHERE id=%s', (_hash_password(new_password), uid))
        rows = query('SELECT id,username,role,mine_name FROM users WHERE id=%s LIMIT 1', (uid,))
        r = rows[0]
        return jsonify({'success': True, 'user': {'id': r[0], 'username': r[1], 'role': r[2], 'mine_name': r[3]}})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_users.delete('/<int:uid>')
@login_required
def delete_user(uid: int):
    user = current_user() or {}
    rows = query('SELECT id,username,role,mine_name FROM users WHERE id=%s LIMIT 1', (uid,))
    if not rows:
        return jsonify({'success': False, 'error': '用户不存在'}), 404
    target = {'id': rows[0][0], 'username': rows[0][1], 'role': rows[0][2], 'mine_name': rows[0][3]}
    if not _can_manage(user, target):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    # Prevent deleting admin by non-admin
    if target['role'] == 'admin' and user.get('role') != 'admin':
        return jsonify({'success': False, 'error': '无权删除管理员'}), 403
    try:
        # 先删除关联表中的记录（外键约束）
        try:
            execute('DELETE FROM user_checks WHERE user_id=%s', (uid,))
            print(f'[删除用户] 已删除 user_checks 关联记录: user_id={uid}')
        except Exception as e:
            print(f'[删除用户-警告] user_checks 删除失败: {e}')
        
        try:
            execute('DELETE FROM user_mines WHERE user_id=%s', (uid,))
            print(f'[删除用户] 已删除 user_mines 关联记录: user_id={uid}')
        except Exception as e:
            print(f'[删除用户-警告] user_mines 删除失败: {e}')
        
        # 删除用户记录
        execute('DELETE FROM users WHERE id=%s', (uid,))
        print(f'[删除用户] 已删除用户: id={uid}, username={target["username"]}')
        return jsonify({'success': True})
    except Exception as e:
        import traceback
        print(f'[删除用户-错误] 删除失败: {e}')
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
def _has_role_id_column() -> bool:
    try:
        cols = query("SHOW COLUMNS FROM users LIKE 'role_id'")
        return bool(cols)
    except Exception:
        return False

def _role_to_id(role: str):
    """根据角色名称动态解析数据库 roles.id；若不存在则返回None。"""
    if not role:
        return None
    try:
        rows = query("SELECT id FROM roles WHERE name=%s LIMIT 1", (role,))
        return rows[0][0] if rows else None
    except Exception:
        return None

def _user_mine_col() -> str:
    """Return the column name used for mine in user_mines table (mine_name or mine)."""
    try:
        cols = query("SHOW COLUMNS FROM user_mines LIKE 'mine_name'")
        if cols:
            return 'mine_name'
    except Exception:
        pass
    return 'mine'

def _get_mine_id_by_name(name: str):
    """根据矿区名称返回主数据表中的ID，仅返回active状态。"""
    if not name:
        return None
    try:
        rows = query("SELECT id FROM mines WHERE name=%s AND (status IS NULL OR status=1) LIMIT 1", (name,))
        return (rows[0][0] if rows else None)
    except Exception:
        return None

def _ensure_mine_exists(name: str):
    """如果矿区不存在，则在主数据表中创建并返回ID。"""
    if not name:
        return None
    try:
        rows = query("SELECT id FROM mines WHERE name=%s LIMIT 1", (name,))
        if rows:
            return rows[0][0]
        execute("INSERT IGNORE INTO mines (name,status) VALUES (%s,%s)", (name, 1))
        rows2 = query("SELECT id FROM mines WHERE name=%s LIMIT 1", (name,))
        return (rows2[0][0] if rows2 else None)
    except Exception:
        return None

@bp_users.get('/mines')
@login_required
def list_mines():
    """返回主数据 mines 表中的矿区名称列表（仅active）。"""
    try:
        rows = query("SELECT name FROM mines WHERE status IS NULL OR status=1 ORDER BY id")
        names = [r[0] for r in rows]
        return jsonify({'success': True, 'mines': names})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'mines': []}), 500
