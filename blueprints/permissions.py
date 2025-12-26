"""
权限管理 API
提供权限和角色的查询、配置功能
"""

from flask import Blueprint, request, jsonify
from sys.security import login_required, current_user
from sys.services.permission_service import Permission
from sys.services.fs_service import _is_subpath
from sys.config import CHECKLIST_ROOT
import os
from sys.db import query, execute

bp_permissions = Blueprint('permissions', __name__, url_prefix='/api/permissions')


@bp_permissions.get('/list')
@login_required
def list_permissions():
    """获取所有权限列表"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 只有管理员可以查看权限列表
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 获取所有权限
        rows = query("""
            SELECT id, name, display_name, description, category 
            FROM permissions 
            ORDER BY category, id
        """)
        
        permissions = []
        for row in rows:
            perm_id, name, display_name, description, category = row
            permissions.append({
                'id': perm_id,
                'name': name,
                'display_name': display_name,
                'description': description,
                'category': category
            })
        
        return jsonify({
            'success': True,
            'permissions': permissions
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/categories')
@login_required
def get_check_categories():
    """获取检查类别（从 folders 或 checks 表的 category 字段）
    支持按矿区过滤：?mine_name=xxx
    """
    try:
        mine_name = request.args.get('mine_name', '').strip()
        
        if mine_name:
            # 优先从 checks 表获取（更准确）
            rows = query("""
                SELECT DISTINCT category 
                FROM checks 
                WHERE mine_name = %s AND category IS NOT NULL AND category != '' AND status = 1
                ORDER BY category
            """, (mine_name,))
            
            # 如果 checks 表没有数据，回退到 folders 表
            if not rows:
                rows = query("""
                    SELECT DISTINCT category 
                    FROM folders 
                    WHERE mine = %s AND category IS NOT NULL AND category != ''
                    ORDER BY category
                """, (mine_name,))
        else:
            # 没有指定矿区，返回所有类别
            rows = query("""
                SELECT DISTINCT category 
                FROM checks 
                WHERE category IS NOT NULL AND category != '' AND status = 1
                ORDER BY category
            """)
            
            # 如果 checks 表没有数据，回退到 folders 表
            if not rows:
                rows = query("""
                    SELECT DISTINCT category 
                    FROM folders 
                    WHERE category IS NOT NULL AND category != ''
                    ORDER BY category
                """)
        
        categories = [row[0].strip() for row in rows if row[0] and row[0].strip()]
        
        return jsonify({
            'success': True,
            'categories': categories
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/by-category')
@login_required
def permissions_by_category():
    """按分类获取权限列表"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        rows = query("""
            SELECT id, name, display_name, description, category 
            FROM permissions 
            ORDER BY category, id
        """)
        
        # 按分类组织权限
        permissions_by_cat = {}
        for row in rows:
            perm_id, name, display_name, description, category = row
            if category not in permissions_by_cat:
                permissions_by_cat[category] = []
            
            permissions_by_cat[category].append({
                'id': perm_id,
                'name': name,
                'display_name': display_name,
                'description': description,
                'category': category
            })
        
        return jsonify({
            'success': True,
            'permissions': permissions_by_cat
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/roles')
@login_required
def list_roles():
    """获取所有角色及其权限"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 获取角色列表
        role_rows = query("SELECT id, name, description FROM roles ORDER BY id")
        
        roles = []
        for role_row in role_rows:
            role_id, role_name, role_desc = role_row
            
            # 获取该角色的权限
            perm_rows = query("""
                SELECT p.id, p.name, p.display_name, p.category, p.description
                FROM role_permissions rp
                JOIN permissions p ON rp.permission_id = p.id
                WHERE rp.role_id = %s AND rp.granted = 1
                ORDER BY p.category, p.id
            """, (role_id,))
            
            permissions = []
            for perm_row in perm_rows:
                perm_id, perm_name, perm_display, perm_cat, perm_desc = perm_row
                permissions.append({
                    'id': perm_id,
                    'name': perm_name,
                    'display_name': perm_display,
                    'category': perm_cat,
                    'description': perm_desc
                })
            
            roles.append({
                'id': role_id,
                'name': role_name,
                'description': role_desc,
                'permissions': permissions,
                'permission_count': len(permissions)
            })
        
        return jsonify({
            'success': True,
            'roles': roles
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/role/<role_name>')
@login_required
def get_role_permissions(role_name):
    """获取指定角色的权限"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 获取角色信息
        role_row = query("SELECT id, name, description FROM roles WHERE name = %s", (role_name,))
        if not role_row:
            return jsonify({'success': False, 'error': '角色不存在'}), 404
        
        role_id, name, description = role_row[0]
        
        # 获取该角色的权限
        perm_rows = query("""
            SELECT p.id, p.name, p.display_name, p.description, p.category
            FROM role_permissions rp
            JOIN permissions p ON rp.permission_id = p.id
            WHERE rp.role_id = %s AND rp.granted = 1
            ORDER BY p.category, p.id
        """, (role_id,))
        
        permissions = []
        for row in perm_rows:
            perm_id, perm_name, perm_display, perm_desc, perm_cat = row
            permissions.append({
                'id': perm_id,
                'name': perm_name,
                'display_name': perm_display,
                'description': perm_desc,
                'category': perm_cat
            })
        
        return jsonify({
            'success': True,
            'role': {
                'id': role_id,
                'name': name,
                'description': description,
                'permissions': permissions
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.post('/role/<role_name>/permissions')
@login_required
def update_role_permissions(role_name):
    """更新角色权限"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 只有管理员可以修改权限
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    permission_ids = data.get('permission_ids', [])
    
    try:
        # 获取角色ID
        role_row = query("SELECT id FROM roles WHERE name = %s", (role_name,))
        if not role_row:
            return jsonify({'success': False, 'error': '角色不存在'}), 404
        
        role_id = role_row[0][0]
        
        # 删除现有权限
        execute("DELETE FROM role_permissions WHERE role_id = %s", (role_id,))
        
        # 添加新权限
        for perm_id in permission_ids:
            execute("""
                INSERT INTO role_permissions (role_id, permission_id, granted)
                VALUES (%s, %s, 1)
            """, (role_id, perm_id))
        
        return jsonify({
            'success': True,
            'message': f'成功更新角色 {role_name} 的权限'
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/user/<int:user_id>/permissions')
@login_required
def get_user_permissions(user_id):
    """获取用户的实际权限（通过角色）"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 权限检查：系统管理员可查看所有，矿区管理员可查看其管理范围内的用户，普通用户只能查看自己
    if not perm.is_admin():
        if user.get('id') != user_id:
            # 矿区管理员可以查看其管理范围内的用户
            if perm.is_mine_admin():
                # 获取目标用户信息
                target_user_row = query("SELECT role, mine_name FROM users WHERE id = %s", (user_id,))
                if not target_user_row:
                    return jsonify({'success': False, 'error': '用户不存在'}), 404
                target_role, target_mine_name = target_user_row[0]
                
                # 矿区管理员不能查看系统管理员的权限
                if target_role == 'admin':
                    return jsonify({'success': False, 'error': '权限不足'}), 403
                
                # 检查是否在同一矿区
                user_mines = set(user.get('mines') or [])
                target_mines_row = query("SELECT mine FROM user_mines WHERE user_id = %s", (user_id,))
                target_mines = set([row[0] for row in target_mines_row] if target_mines_row else ([target_mine_name] if target_mine_name else []))
                
                # 必须有交集才能查看
                if not (user_mines & target_mines):
                    return jsonify({'success': False, 'error': '权限不足'}), 403
            else:
                return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 获取用户角色
        user_row = query("SELECT username, role, role_id FROM users WHERE id = %s", (user_id,))
        if not user_row:
            return jsonify({'success': False, 'error': '用户不存在'}), 404
        
        username, role_name, role_id = user_row[0]
        # 优先通过角色名称解析 role_id，确保权限统计准确
        try:
            if role_name:
                rid_row = query("SELECT id FROM roles WHERE name=%s LIMIT 1", (role_name,))
                if rid_row:
                    role_id = rid_row[0][0]
        except Exception:
            pass
        
        # 获取角色权限
        perm_rows = query("""
            SELECT p.id, p.name, p.display_name, p.category
            FROM role_permissions rp
            JOIN permissions p ON rp.permission_id = p.id
            WHERE rp.role_id = %s AND rp.granted = 1
            ORDER BY p.category, p.id
        """, (role_id,))
        
        permissions = []
        for row in perm_rows:
            perm_id, perm_name, perm_display, perm_cat = row
            permissions.append({
                'id': perm_id,
                'name': perm_name,
                'display_name': perm_display,
                'category': perm_cat
            })
        
        return jsonify({
            'success': True,
            'user': {
                'id': user_id,
                'username': username,
                'role': role_name
            },
            'permissions': permissions
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.get('/check')
@login_required
def check_permission():
    """检查当前用户是否有指定权限"""
    user = current_user() or {}
    perm_name = request.args.get('permission')
    
    if not perm_name:
        return jsonify({'success': False, 'error': '缺少权限名称'}), 400
    
    perm = Permission(user)
    has_perm = perm.has_permission(perm_name)
    
    return jsonify({
        'success': True,
        'has_permission': has_perm,
        'permission': perm_name
    })


# ============ 角色管理 API ============

@bp_permissions.post('/roles')
@login_required
def create_role():
    """创建新角色"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    display_name = data.get('display_name', '').strip()
    description = data.get('description', '').strip()
    permission_ids = data.get('permission_ids', [])
    
    if not name:
        return jsonify({'success': False, 'error': '角色标识不能为空'}), 400
    
    try:
        # 检查角色是否已存在
        existing = query("SELECT id FROM roles WHERE name = %s", (name,))
        if existing:
            return jsonify({'success': False, 'error': '角色标识已存在'}), 400
        
        # 创建角色
        execute("INSERT INTO roles (name, description) VALUES (%s, %s)", (name, description))
        
        # 获取新创建的角色ID
        role_row = query("SELECT id FROM roles WHERE name = %s", (name,))
        role_id = role_row[0][0]
        
        # 分配权限
        for perm_id in permission_ids:
            execute("""
                INSERT INTO role_permissions (role_id, permission_id, granted)
                VALUES (%s, %s, 1)
            """, (role_id, perm_id))
        
        return jsonify({'success': True, 'message': '角色创建成功', 'role_id': role_id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.route('/roles/<int:role_id>', methods=['PATCH'])
@login_required
def update_role(role_id):
    """更新角色信息"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    description = data.get('description', '').strip()
    permission_ids = data.get('permission_ids', [])
    
    try:
        # 检查角色是否存在
        role_row = query("SELECT name FROM roles WHERE id = %s", (role_id,))
        if not role_row:
            return jsonify({'success': False, 'error': '角色不存在'}), 404
        
        # 更新描述
        if description is not None:
            execute("UPDATE roles SET description = %s WHERE id = %s", (description, role_id))
        
        # 更新权限
        execute("DELETE FROM role_permissions WHERE role_id = %s", (role_id,))
        for perm_id in permission_ids:
            execute("""
                INSERT INTO role_permissions (role_id, permission_id, granted)
                VALUES (%s, %s, 1)
            """, (role_id, perm_id))
        
        return jsonify({'success': True, 'message': '角色更新成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.route('/roles/<int:role_id>', methods=['DELETE'])
@login_required
def delete_role(role_id):
    """删除角色"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 检查角色是否存在
        role_row = query("SELECT name FROM roles WHERE id = %s", (role_id,))
        if not role_row:
            return jsonify({'success': False, 'error': '角色不存在'}), 404
        
        role_name = role_row[0][0]
        
        # 不允许删除admin角色
        if role_name == 'admin':
            return jsonify({'success': False, 'error': '不能删除系统管理员角色'}), 403
        
        # 检查是否有用户使用该角色
        users_with_role = query("SELECT COUNT(*) FROM users WHERE role_id = %s", (role_id,))
        if users_with_role and users_with_role[0][0] > 0:
            return jsonify({'success': False, 'error': f'有 {users_with_role[0][0]} 个用户正在使用此角色，无法删除'}), 400
        
        # 删除角色权限关联
        execute("DELETE FROM role_permissions WHERE role_id = %s", (role_id,))
        
        # 删除角色
        execute("DELETE FROM roles WHERE id = %s", (role_id,))
        
        return jsonify({'success': True, 'message': '角色删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============ 权限管理 API ============

@bp_permissions.post('/permissions')
@login_required
def create_permission():
    """创建新权限"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    display_name = data.get('display_name', '').strip()
    category = data.get('category', 'system').strip()
    description = data.get('description', '').strip()
    
    if not name or not display_name:
        return jsonify({'success': False, 'error': '权限标识和名称不能为空'}), 400
    
    try:
        # 检查权限是否已存在
        existing = query("SELECT id FROM permissions WHERE name = %s", (name,))
        if existing:
            return jsonify({'success': False, 'error': '权限标识已存在'}), 400
        
        # 创建权限
        execute("""
            INSERT INTO permissions (name, display_name, category, description)
            VALUES (%s, %s, %s, %s)
        """, (name, display_name, category, description))
        
        # 获取新创建的权限ID
        perm_row = query("SELECT id FROM permissions WHERE name = %s", (name,))
        perm_id = perm_row[0][0]
        
        return jsonify({'success': True, 'message': '权限创建成功', 'permission_id': perm_id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.route('/permissions/<int:perm_id>', methods=['PATCH'])
@login_required
def update_permission(perm_id):
    """更新权限信息"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    display_name = data.get('display_name', '').strip()
    category = data.get('category', '').strip()
    description = data.get('description', '').strip()
    role_ids = data.get('role_ids', None)  # 新增：角色ID列表
    
    try:
        # 检查权限是否存在
        perm_row = query("SELECT name FROM permissions WHERE id = %s", (perm_id,))
        if not perm_row:
            return jsonify({'success': False, 'error': '权限不存在'}), 404
        
        # 更新权限信息
        execute("""
            UPDATE permissions 
            SET display_name = %s, category = %s, description = %s
            WHERE id = %s
        """, (display_name, category, description, perm_id))
        
        # 如果提供了角色ID列表，更新角色权限关系
        if role_ids is not None:
            # 删除该权限的所有角色关联
            execute("DELETE FROM role_permissions WHERE permission_id = %s", (perm_id,))
            
            # 添加新的角色权限关联
            for role_id in role_ids:
                execute("""
                    INSERT INTO role_permissions (role_id, permission_id)
                    VALUES (%s, %s)
                """, (role_id, perm_id))
        
        return jsonify({'success': True, 'message': '权限更新成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ============ 检查项与用户检查权限 API ============

@bp_permissions.get('/checks')
@login_required
def list_checks():
    """获取检查项：管理员可查看全部，矿区管理员仅可查看所属矿区"""
    user = current_user() or {}
    perm = Permission(user)
    mine_param = (request.args.get('mine_name') or '').strip()
    category_param = (request.args.get('category') or '').strip()

    allowed_mines = set((user.get('mines') or []))
    is_admin = perm.is_admin()
    is_mine_admin = perm.is_mine_admin()

    if not (is_admin or is_mine_admin):
        return jsonify({'success': False, 'error': '权限不足'}), 403

    if is_mine_admin and mine_param and mine_param not in allowed_mines:
        return jsonify({'success': False, 'error': '超出授权矿区范围'}), 403

    try:
        conds = []
        params: list = []

        if mine_param:
            conds.append('mine_name=%s')
            params.append(mine_param)
        elif is_mine_admin:
            if not allowed_mines:
                return jsonify({'success': True, 'checks': []})
            placeholders = ','.join(['%s'] * len(allowed_mines))
            conds.append(f"mine_name IN ({placeholders})")
            params.extend(sorted(allowed_mines))

        if category_param:
            conds.append('category=%s')
            params.append(category_param)

        where_clause = f" WHERE {' AND '.join(conds)}" if conds else ''
        order_clause = ' ORDER BY mine_name, category, name'
        rows = query(
            f"SELECT id,name,mine_name,mine_id,category,description,status FROM checks{where_clause}{order_clause}",
            tuple(params)
        ) or []

        checks = [{
            'id': r[0],
            'name': r[1],
            'mine_name': r[2],
            'mine_id': r[3],
            'category': r[4],
            'description': r[5],
            'status': r[6],
        } for r in rows]
        return jsonify({'success': True, 'checks': checks})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.post('/checks/sync-folders')
@login_required
def sync_checks_from_folders():
    """将 folders 第三层目录（矿区/分类/标题）同步到 checks 表（仅管理员）。可选按矿区、分类筛选。"""
    user = current_user() or {}
    perm = Permission(user)
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    mfilter = (data.get('mine_name') or '').strip()
    cfilter = (data.get('category') or '').strip()
    try:
        # 读取 folders 中的第三层条目
        conds = ["title IS NOT NULL", "TRIM(title)!=''", "mine IS NOT NULL", "TRIM(mine)!=''", "category IS NOT NULL", "TRIM(category)!=''"]
        params = []
        if mfilter:
            conds.append("mine=%s")
            params.append(mfilter)
        if cfilter:
            conds.append("category=%s")
            params.append(cfilter)
        where = ' WHERE ' + ' AND '.join(conds)
        rows = query(f"SELECT DISTINCT path, TRIM(title) AS name, TRIM(mine) AS mine_name, TRIM(category) AS category FROM folders{where}", tuple(params)) or []
        inserted = 0
        total = 0
        for r in rows:
            path = (r[0] or '').strip()
            name, mine_name, category = (r[1] or '').strip(), (r[2] or '').strip(), (r[3] or '').strip()
            # 仅同步 CHECKLIST_ROOT 下的第三级目录
            if not path or not _is_subpath(path, CHECKLIST_ROOT):
                continue
            rel = os.path.relpath(path, CHECKLIST_ROOT)
            parts = [p for p in rel.split(os.sep) if p]
            if len(parts) != 3:
                continue
            total += 1
            if not name or not mine_name or not category:
                continue
            # 解析矿区ID
            mid = None
            try:
                mrow = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine_name,))
                mid = mrow[0][0] if mrow else None
                if mid is None:
                    execute('INSERT IGNORE INTO mines(name,status) VALUES(%s,1)', (mine_name,))
                    mrow2 = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine_name,))
                    mid = mrow2[0][0] if mrow2 else None
            except Exception:
                mid = None
            # 先尝试扩展字段写入，不支持则回退仅写 name
            try:
                affected = execute('INSERT IGNORE INTO checks(name,mine_name,mine_id,category,status) VALUES(%s,%s,%s,%s,1)', (name, mine_name, mid, category))
                inserted += (1 if affected else 0)
            except Exception:
                try:
                    affected2 = execute('INSERT IGNORE INTO checks(name) VALUES(%s)', (name,))
                    inserted += (1 if affected2 else 0)
                except Exception:
                    pass
        return jsonify({'success': True, 'inserted': inserted, 'total': total})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.post('/checks')
@login_required
def create_check():
    """创建检查项（管理员）"""
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    mine_name = (data.get('mine_name') or '').strip()
    category = (data.get('category') or '').strip()
    description = (data.get('description') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': '检查项名称不能为空'}), 400
    if perm.is_mine_admin():
        allowed = set((user.get('mines') or []))
        if not mine_name or mine_name not in allowed:
            return jsonify({'success': False, 'error': '仅可在所属矿区创建检查项'}), 403
    try:
        # 解析矿区ID
        mid = None
        if mine_name:
            try:
                mrow = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (mine_name,))
                mid = mrow[0][0] if mrow else None
            except Exception:
                mid = None
        execute("INSERT IGNORE INTO checks(name,mine_name,mine_id,category,description,status) VALUES(%s,%s,%s,%s,%s,1)", (name, mine_name or None, mid, category or None, description))
        # 精确查回当前记录
        if mine_name and category:
            row = query("SELECT id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1", (name, mine_name, category))
        elif mine_name:
            row = query("SELECT id FROM checks WHERE name=%s AND mine_name=%s LIMIT 1", (name, mine_name))
        else:
            row = query("SELECT id FROM checks WHERE name=%s LIMIT 1", (name,))
        return jsonify({'success': True, 'check_id': (row[0][0] if row else None)})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


def _normalize_mine_and_check(entry: dict) -> tuple:
    """将输入的矿区与检查项规格化为 (mine_name, mine_id, check_name, check_id)。"""
    mine_id = entry.get('mine_id')
    mine_name = (entry.get('mine_name') or '').strip()
    check_id = entry.get('check_id')
    check_name = (entry.get('check_name') or '').strip()
    # 补全 mine_name/mine_id
    if mine_id and not mine_name:
        rows = query('SELECT name FROM mines WHERE id=%s', (mine_id,))
        mine_name = (rows[0][0] if rows else None)
    if mine_name and not mine_id:
        rows = query('SELECT id FROM mines WHERE name=%s', (mine_name,))
        mine_id = (rows[0][0] if rows else None)
    # 补全 check_name/check_id
    if check_id and not check_name:
        rows = query('SELECT name FROM checks WHERE id=%s', (check_id,))
        check_name = (rows[0][0] if rows else None)
    if check_name and not check_id:
        rows = query('SELECT id FROM checks WHERE name=%s', (check_name,))
        check_id = (rows[0][0] if rows else None)
    return (mine_name, mine_id, check_name, check_id)


@bp_permissions.get('/user-checks')
@login_required
def list_user_checks():
    """查看某用户的检查项授权（管理员或矿区管理员查看）。"""
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    uid = request.args.get('user_id', type=int)
    if not uid:
        return jsonify({'success': False, 'error': '缺少 user_id'}), 400
    try:
        rows = query(
            'SELECT id, mine_name, category, mine_id, check_name, check_id FROM user_checks WHERE user_id=%s ORDER BY mine_name, category, check_name',
            (uid,)
        )
        data = [{
            'id': r[0], 'mine_name': r[1], 'category': r[2], 'mine_id': r[3], 'check_name': r[4], 'check_id': r[5]
        } for r in (rows or [])]
        return jsonify({'success': True, 'user_id': uid, 'items': data})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.post('/user-checks/assign')
@login_required
def assign_user_checks():
    """为用户分配检查项（管理员；矿区管理员仅能在自己的矿区范围内分配）。"""
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    uid = data.get('user_id')
    entries = data.get('items') or []
    if not uid or not isinstance(entries, list) or not entries:
        return jsonify({'success': False, 'error': 'user_id 或 items 不合法'}), 400
    try:
        # 如果是矿区管理员，限制在自身矿区范围内
        allowed_mines = set(user.get('mines') or []) if perm.is_mine_admin() else None
        inserted = 0
        for e in entries:
            mname, mid, cname, cid = _normalize_mine_and_check(e or {})
            if not mname or not cname:
                continue
            if allowed_mines is not None and mname not in allowed_mines:
                continue
            # 仅允许分配已存在于 checks 表（第三层目录）中的检查项；不存在则跳过
            crow = None
            try:
                category = e.get('category') or None
                if mname and category is not None:
                    crow = query('SELECT id, category FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', (cname, mname, category))
                elif mname:
                    crow = query('SELECT id, category FROM checks WHERE name=%s AND mine_name=%s LIMIT 1', (cname, mname))
                else:
                    crow = query('SELECT id, category FROM checks WHERE name=%s LIMIT 1', (cname,))
            except Exception:
                crow = query('SELECT id, category FROM checks WHERE name=%s LIMIT 1', (cname,))
            # 强制使用查询结果的 check_id，确保矿区和类别匹配
            cid = (crow[0][0] if crow else None) or cid
            # 获取 category（如果用户没有提供，从数据库查询结果中获取）
            if not category and crow and len(crow[0]) > 1:
                category = crow[0][1]
            if not cid:
                # 未找到合法第三层检查项，不计入授权
                continue
            # 写入 user_checks（幂等），仅记录合法检查项
            execute(
                'INSERT IGNORE INTO user_checks(user_id,mine_name,category,mine_id,check_name,check_id) VALUES(%s,%s,%s,%s,%s,%s)',
                (uid, mname, category, mid, cname, cid)
            )
            inserted += 1
        return jsonify({'success': True, 'affected': inserted})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.post('/user-checks/remove')
@login_required
def remove_user_checks():
    """移除用户的检查项授权（管理员或矿区管理员）。支持按条目 id 或 (mine,check)。"""
    user = current_user() or {}
    perm = Permission(user)
    if not (perm.is_admin() or perm.is_mine_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    data = request.get_json(silent=True) or {}
    uid = data.get('user_id')
    items = data.get('items') or []
    if not uid or not items:
        return jsonify({'success': False, 'error': 'user_id 或 items 不能为空'}), 400
    try:
        removed = 0
        allowed_mines = set(user.get('mines') or []) if perm.is_mine_admin() else None
        for it in items:
            rid = it.get('id')
            if rid:
                # 如果是矿区管理员，确保该记录属于其矿区
                if allowed_mines is not None:
                    rows = query('SELECT mine_name FROM user_checks WHERE id=%s AND user_id=%s', (rid, uid))
                    if not rows or (rows[0][0] or '') not in allowed_mines:
                        continue
                removed += execute('DELETE FROM user_checks WHERE id=%s AND user_id=%s', (rid, uid))
            else:
                mname, mid, cname, cid = _normalize_mine_and_check(it or {})
                category = it.get('category')
                if not mname or not cname:
                    continue
                if allowed_mines is not None and mname not in allowed_mines:
                    continue
                # 如果没有提供 category，查询所有匹配的记录
                if category:
                    removed += execute('DELETE FROM user_checks WHERE user_id=%s AND mine_name=%s AND category=%s AND check_name=%s', (uid, mname, category, cname))
                else:
                    removed += execute('DELETE FROM user_checks WHERE user_id=%s AND mine_name=%s AND check_name=%s', (uid, mname, cname))
        return jsonify({'success': True, 'affected': removed})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_permissions.route('/permissions/<int:perm_id>', methods=['DELETE'])
@login_required
def delete_permission(perm_id):
    """删除权限"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_admin():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 检查权限是否存在
        perm_row = query("SELECT name FROM permissions WHERE id = %s", (perm_id,))
        if not perm_row:
            return jsonify({'success': False, 'error': '权限不存在'}), 404
        
        # 删除角色权限关联
        execute("DELETE FROM role_permissions WHERE permission_id = %s", (perm_id,))
        
        # 删除权限
        execute("DELETE FROM permissions WHERE id = %s", (perm_id,))
        
        return jsonify({'success': True, 'message': '权限删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
