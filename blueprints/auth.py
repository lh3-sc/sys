from flask import Blueprint, request, session, jsonify
import hashlib
from sys.db import query, execute
from sys.services.permission_service import Permission

def _user_mine_col() -> str:
    try:
        cols = query("SHOW COLUMNS FROM user_mines LIKE 'mine_name'")
        if cols:
            return 'mine_name'
    except Exception:
        pass
    return 'mine'

bp_auth = Blueprint('auth', __name__, url_prefix='/api/auth')


def _refresh_user_session(user_id: int) -> dict:
    """
    刷新指定用户的session数据（矿区、检查权限、操作权限）
    返回更新后的用户数据字典
    """
    try:
        # 获取用户基本信息
        rows = query('SELECT id,username,role,mine_name,can_upload_checklist FROM users WHERE id=%s LIMIT 1', (user_id,))
        if not rows:
            return None
        
        uid, uname, role, mine_name, can_upload = rows[0]
        
        # 加载矿区列表
        mines = []
        try:
            col = _user_mine_col()
            mrows = query(f'SELECT {col} FROM user_mines WHERE user_id=%s', (uid,))
            seen = set()
            for r in mrows:
                name = (r[0] or '').strip()
                if name and name not in seen:
                    seen.add(name)
            mines = list(seen)
        except Exception:
            mines = []
        
        if not mines and mine_name:
            nm = (mine_name or '').strip()
            if nm:
                mines = [nm]
        
        # 管理员加载所有矿区
        temp_user = {'role': role}
        perm = Permission(temp_user)
        if perm.is_admin():
            try:
                mines = _all_mines() or mines
            except Exception:
                pass
        
        # 加载检查权限
        checks = []
        try:
            crows = query('''
                SELECT uc.mine_name, uc.check_name, uc.mine_id, uc.check_id, c.category
                FROM user_checks uc
                LEFT JOIN checks c ON uc.check_id = c.id
                WHERE uc.user_id=%s
            ''', (uid,))
            for r in (crows or []):
                m = (r[0] or '').strip()
                ck = (r[1] or '').strip()
                mid = r[2]
                cid = r[3]
                cat = (r[4] or '').strip() if len(r) > 4 else ''
                if m and ck:
                    checks.append({
                        'mine': m, 
                        'check': ck, 
                        'category': cat,
                        'mine_id': mid, 
                        'check_id': cid
                    })
        except Exception as e:
            print(f'[刷新Session] 加载检查权限失败: {e}')
            checks = []
        
        # 加载操作权限
        permissions = []
        try:
            perm_rows = query('''
                SELECT p.name 
                FROM role_permissions rp
                JOIN permissions p ON rp.permission_id = p.id
                JOIN roles r ON rp.role_id = r.id
                WHERE r.name = %s AND rp.granted = 1
            ''', (role,))
            permissions = [row[0] for row in (perm_rows or [])]
        except Exception as e:
            print(f'[刷新Session] 加载操作权限失败: {e}')
            permissions = []
        
        return {
            'id': uid,
            'username': uname,
            'role': role,
            'mines': mines,
            'checks': checks,
            'permissions': permissions,
            'can_upload_checklist': ('upload_checklist' in permissions)
        }
    except Exception as e:
        print(f'[刷新Session] 失败: {e}')
        return None


def _all_mines() -> list:
    """Return a deduplicated list of all known mines from master table, fallback to user_mines and users."""
    mines = set()
    # Prefer master table
    try:
        rows = query("SELECT name FROM mines WHERE status=1")
        for r in rows:
            name = (r[0] or '').strip()
            if name:
                mines.add(name)
    except Exception:
        pass
    try:
        col = _user_mine_col()
        rows = query(f"SELECT DISTINCT {col} FROM user_mines WHERE {col} IS NOT NULL AND {col}!=''")
        for r in rows:
            name = (r[0] or '').strip()
            if name:
                mines.add(name)
    except Exception:
        pass
    try:
        rows = query("SELECT DISTINCT mine_name FROM users WHERE mine_name IS NOT NULL AND mine_name!=''")
        for r in rows:
            name = (r[0] or '').strip()
            if name:
                mines.add(name)
    except Exception:
        pass
    return sorted(mines)


@bp_auth.post('/login')
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '').strip()
    if not username or not password:
        return jsonify({'success': False, 'error': '请填写用户名和密码'}), 400
    # Strict DB authentication
    try:
        rows = query('SELECT id,username,password_hash,role,mine_name,can_upload_checklist FROM users WHERE username=%s LIMIT 1', (username,))
    except Exception as e:
        print(f'[登录] 查询用户失败: {e}')
        rows = []
    if not rows:
        return jsonify({'success': False, 'error': '用户不存在或密码错误'}), 401
    uid, uname, phash, role, mine_name, can_upload = rows[0]
    if not phash or hashlib.sha256(password.encode('utf-8')).hexdigest() != phash:
        return jsonify({'success': False, 'error': '用户不存在或密码错误'}), 401
    # Load multiple mines and validate selected mine
    mines = []
    try:
        col = _user_mine_col()
        mrows = query(f'SELECT {col} FROM user_mines WHERE user_id=%s', (uid,))
        # normalize: trim whitespace, drop empties, dedupe
        seen = set()
        for r in mrows:
            name = (r[0] or '').strip()
            if name and name not in seen:
                seen.add(name)
        mines = list(seen)
    except Exception:
        mines = []
    # fallback to single mine_name column if list is empty
    if not mines and mine_name:
        nm = (mine_name or '').strip()
        if nm:
            mines = [nm]
    # Admin should be assigned all known mines
    temp_user = {'role': role}
    perm = Permission(temp_user)
    if perm.is_admin():
        try:
            mines = _all_mines() or mines
        except Exception:
            pass
        # persist admin's mines to DB for visibility and consistency
        try:
            col = _user_mine_col()
            for mn in mines:
                if (mn or '').strip():
                    execute(f'INSERT IGNORE INTO user_mines (user_id,{col}) VALUES (%s,%s)', (uid, mn.strip()))
        except Exception:
            pass
    # Non-admin users must have at least one assigned mine
    else:
        if not mines:
            return jsonify({'success': False, 'error': '该用户未分配矿区，无法登录，请联系系统管理员'}), 403
    # 加载用户的检查权限（三级目录），包含可用的 ID
    checks = []
    try:
        # 联查 checks 表获取 category 信息（三级权限需要：mine/category/check）
        crows = query('''
            SELECT uc.mine_name, uc.check_name, uc.mine_id, uc.check_id, c.category
            FROM user_checks uc
            LEFT JOIN checks c ON uc.check_id = c.id
            WHERE uc.user_id=%s
        ''', (uid,))
        for r in (crows or []):
            m = (r[0] or '').strip()
            ck = (r[1] or '').strip()
            mid = r[2]
            cid = r[3]
            cat = (r[4] or '').strip() if len(r) > 4 else ''
            if m and ck:
                checks.append({
                    'mine': m, 
                    'check': ck, 
                    'category': cat,  # 添加类别信息
                    'mine_id': mid, 
                    'check_id': cid
                })
    except Exception as e:
        print(f'[登录] 加载用户权限失败: {e}')
        checks = []
    
    # 加载用户的操作权限（基于角色的权限）
    permissions = []
    try:
        # 查询角色对应的操作权限
        perm_rows = query('''
            SELECT p.name 
            FROM role_permissions rp
            JOIN permissions p ON rp.permission_id = p.id
            JOIN roles r ON rp.role_id = r.id
            WHERE r.name = %s AND rp.granted = 1
        ''', (role,))
        permissions = [row[0] for row in (perm_rows or [])]
    except Exception as e:
        print(f'[登录] 加载操作权限失败: {e}')
        permissions = []
    
    session['user'] = {
        'id': uid,
        'username': uname,
        'role': role,
        'mines': mines,
        'checks': checks,
        'permissions': permissions,  # 新增：用户的操作权限列表
        'can_upload_checklist': ('upload_checklist' in permissions)
    }
    return jsonify({'success': True, 'user': session['user']})


@bp_auth.get('/me')
def me():
    u = session.get('user')
    return jsonify({'success': True, 'user': u})


@bp_auth.post('/refresh')
def refresh_session():
    """
    刷新当前用户的session数据
    用于权限变更后立即生效，无需重新登录
    """
    current_user = session.get('user')
    if not current_user:
        return jsonify({'success': False, 'error': '未登录'}), 401
    
    user_id = current_user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '用户ID无效'}), 400
    
    # 刷新session
    updated_user = _refresh_user_session(user_id)
    if updated_user:
        session['user'] = updated_user
        print(f'[刷新Session] 用户 {updated_user.get("username")} 的session已更新')
        print(f'[刷新Session] 矿区数量: {len(updated_user.get("mines", []))}')
        print(f'[刷新Session] 检查权限数量: {len(updated_user.get("checks", []))}')
        return jsonify({'success': True, 'user': updated_user})
    else:
        return jsonify({'success': False, 'error': '刷新失败'}), 500


@bp_auth.post('/logout')
def logout():
    session.pop('user', None)
    return jsonify({'success': True})


@bp_auth.get('/mines')
def get_mines():
    """获取所有可用矿区列表（供注册时选择）"""
    try:
        mines = _all_mines()
        return jsonify({'success': True, 'mines': mines})
    except Exception as e:
        print(f'[获取矿区] 失败: {e}')
        return jsonify({'success': False, 'error': '获取矿区列表失败'}), 500


@bp_auth.post('/register')
def register():
    """用户注册接口"""
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '').strip()
    confirm = (data.get('confirm') or '').strip()
    mine_name = (data.get('mine_name') or '').strip()
    
    # 验证必填字段
    if not username or not password:
        return jsonify({'success': False, 'error': '请填写用户名和密码'}), 400
    
    # 验证矿区是否选择
    if not mine_name:
        return jsonify({'success': False, 'error': '请选择所属矿区'}), 400
    
    # 验证用户名格式（允许中文、字母、数字、下划线，2-20位）
    # 排除特殊字符，但允许中文
    import re
    if not re.match(r'^[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}$', username):
        return jsonify({'success': False, 'error': '用户名格式不正确（2-20位中文、字母、数字或下划线）'}), 400
    
    # 验证密码长度
    if len(password) < 6:
        return jsonify({'success': False, 'error': '密码长度至少为 6 位'}), 400
    
    # 验证确认密码
    if confirm and confirm != password:
        return jsonify({'success': False, 'error': '两次输入的密码不一致'}), 400
    
    # 检查用户名是否已存在
    try:
        rows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (username,))
        if rows:
            return jsonify({'success': False, 'error': '用户名已存在，请更换用户名'}), 409
    except Exception as e:
        return jsonify({'success': False, 'error': f'注册失败: {str(e)}'}), 500
    
    # 获取 uploader 角色的完整信息
    role_id = None
    role_name = None
    try:
        role_rows = query("SELECT id, name FROM roles WHERE name='uploader' LIMIT 1")
        if not role_rows:
            return jsonify({'success': False, 'error': '系统角色配置错误，请联系管理员'}), 500
        role_id, role_name = role_rows[0]
        if not role_id or not role_name:
            return jsonify({'success': False, 'error': '系统角色配置不完整，请联系管理员'}), 500
    except Exception as e:
        print(f'[注册] 获取角色信息失败: {e}')
        return jsonify({'success': False, 'error': f'获取角色信息失败: {str(e)}'}), 500
    
    # 验证矿区是否有效
    try:
        all_mines = _all_mines()
        if mine_name not in all_mines:
            return jsonify({'success': False, 'error': '选择的矿区不存在'}), 400
    except Exception as e:
        print(f'[注册] 验证矿区失败: {e}')
        return jsonify({'success': False, 'error': '验证矿区失败，请重试'}), 500
    
    # 创建新用户（默认角色为 uploader，can_upload_checklist=0）
    try:
        password_hash = hashlib.sha256(password.encode('utf-8')).hexdigest()
        
        # 验证密码 hash 的有效性
        if len(password_hash) != 64:
            return jsonify({'success': False, 'error': '密码处理失败，请重试'}), 500
        
        # 插入用户基本信息
        execute('''
            INSERT INTO users (username, password_hash, role_id, role, mine_name, can_upload_checklist)
            VALUES (%s, %s, %s, %s, %s, 0)
        ''', (username, password_hash, role_id, role_name, mine_name))
        
        # 获取新创建用户的 ID
        user_rows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (username,))
        if user_rows:
            user_id = user_rows[0][0]
            # 将矿区信息同步到 user_mines 表
            try:
                col = _user_mine_col()
                execute(f'INSERT INTO user_mines (user_id, {col}) VALUES (%s, %s)', (user_id, mine_name))
            except Exception as e:
                print(f'[注册] 同步矿区信息失败: {e}')
        
        return jsonify({'success': True, 'message': '注册成功，请登录'})
    except Exception as e:
        print(f'[注册] 创建用户失败: {e}')
        return jsonify({'success': False, 'error': f'注册失败: {str(e)}'}), 500
