#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人中心 API
提供用户个人信息、电子签名管理、矿区/检查/权限查询
"""
import os
from flask import Blueprint, jsonify, request, send_file
from werkzeug.utils import secure_filename
from sys.security import login_required, current_user
from sys.db import query, execute
from sys.config import SIGNATURE_DIR

bp_profile = Blueprint('profile', __name__, url_prefix='/api/profile')

# 确保签名目录存在
os.makedirs(SIGNATURE_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@bp_profile.get('')
@login_required
def get_profile():
    """获取用户完整个人信息"""
    user = current_user() or {}
    user_id = user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '未登录'}), 401

    try:
        # 获取用户基本信息（包括 signature 和 created_at）
        user_info = query('SELECT signature, created_at FROM users WHERE id=%s LIMIT 1', (user_id,))
        signature_filename = user_info[0][0] if user_info and user_info[0][0] else None
        created_at = user_info[0][1] if user_info and len(user_info[0]) > 1 else None

        # 获取所属矿区列表（从user_mines表）
        mines_data = query('SELECT mine FROM user_mines WHERE user_id=%s ORDER BY mine', (user_id,))
        user_mines = [row[0] for row in (mines_data or [])]

        # 获取检查项目列表（从user_checks表，包含mine_name, category, check_name）
        checks_data = query(
            'SELECT mine_name, category, check_name FROM user_checks WHERE user_id=%s ORDER BY mine_name, category, check_name',
            (user_id,)
        )
        checks = [
            {'mine_name': row[0], 'category': row[1], 'check_name': row[2]}
            for row in (checks_data or [])
        ]

        # 获取用户角色
        role = user.get('role', '')
        is_admin = (role == 'admin')
        
        # 获取权限列表（通过 role_permissions 获取 permission_id，再从 permissions 获取详情）
        permissions_data = query('''
            SELECT DISTINCT p.name, p.display_name, p.description, p.category
            FROM role_permissions rp
            JOIN permissions p ON rp.permission_id = p.id
            WHERE rp.role_id = (SELECT id FROM roles WHERE name=%s LIMIT 1)
            AND rp.granted = 1
            ORDER BY p.category, p.name
        ''', (role,))
        permissions = [
            {'name': row[0], 'display_name': row[1], 'description': row[2], 'category': row[3]}
            for row in (permissions_data or [])
        ]

        # 生成签名URL
        signature_url = ''
        if signature_filename and not is_admin:
            signature_path = os.path.join(SIGNATURE_DIR, signature_filename)
            if os.path.exists(signature_path):
                signature_url = f'/api/profile/signature/{signature_filename}'

        return jsonify({
            'success': True,
            'data': {
                'user_mines': user_mines,
                'checks': checks,
                'permissions': permissions,
                'signature_url': signature_url,
                'created_at': created_at.isoformat() if created_at else None
            }
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_profile.post('/signature')
@login_required
def upload_signature():
    """上传或手绘电子签名"""
    user = current_user() or {}
    user_id = user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '未登录'}), 401

    if 'signature' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400

    file = request.files['signature']
    if file.filename == '':
        return jsonify({'success': False, 'error': '文件名为空'}), 400

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': '不支持的文件格式，仅支持: png, jpg, jpeg, gif, webp'}), 400

    try:
        # 生成安全的文件名
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = f'signature_{user_id}.{ext}'
        filepath = os.path.join(SIGNATURE_DIR, filename)

        # 保存文件
        file.save(filepath)

        # 更新数据库
        execute('UPDATE users SET signature=%s WHERE id=%s', (filename, user_id))

        return jsonify({
            'success': True,
            'signature_url': f'/api/profile/signature/{filename}'
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_profile.delete('/signature')
@login_required
def delete_signature():
    """清除电子签名"""
    user = current_user() or {}
    user_id = user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '未登录'}), 401

    try:
        # 获取当前签名文件名
        user_info = query('SELECT signature FROM users WHERE id=%s LIMIT 1', (user_id,))
        signature_filename = user_info[0][0] if user_info and user_info[0][0] else None

        # 删除文件
        if signature_filename:
            filepath = os.path.join(SIGNATURE_DIR, signature_filename)
            if os.path.exists(filepath):
                os.remove(filepath)

        # 更新数据库
        execute('UPDATE users SET signature=NULL WHERE id=%s', (user_id,))

        return jsonify({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_profile.get('/signature/<filename>')
def serve_signature(filename):
    """获取签名图片文件"""
    try:
        filepath = os.path.join(SIGNATURE_DIR, secure_filename(filename))
        if not os.path.exists(filepath):
            return jsonify({'success': False, 'error': '文件不存在'}), 404
        return send_file(filepath)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_profile.put('/username')
@login_required
def update_username():
    """修改用户名"""
    user = current_user() or {}
    user_id = user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '未登录'}), 401

    data = request.get_json(silent=True) or {}
    new_username = (data.get('username') or '').strip()

    if not new_username:
        return jsonify({'success': False, 'error': '用户名不能为空'}), 400

    # 验证用户名格式
    import re
    if not re.match(r'^[a-zA-Z0-9_]{3,20}$', new_username):
        return jsonify({'success': False, 'error': '用户名格式不正确，长度为3-20个字符，只能包含字母、数字、下划线'}), 400

    try:
        # 检查用户名是否已存在
        existing = query('SELECT id FROM users WHERE username=%s AND id!=%s LIMIT 1', (new_username, user_id))
        if existing:
            return jsonify({'success': False, 'error': '用户名已存在'}), 400

        # 更新用户名
        execute('UPDATE users SET username=%s WHERE id=%s', (new_username, user_id))

        return jsonify({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_profile.put('/password')
@login_required
def update_password():
    """修改密码"""
    user = current_user() or {}
    user_id = user.get('id')
    if not user_id:
        return jsonify({'success': False, 'error': '未登录'}), 401

    data = request.get_json(silent=True) or {}
    old_password = data.get('old_password') or ''
    new_password = data.get('new_password') or ''

    if not old_password or not new_password:
        return jsonify({'success': False, 'error': '密码不能为空'}), 400

    if len(new_password) < 6:
        return jsonify({'success': False, 'error': '新密码长度至少6个字符'}), 400

    try:
        # 验证旧密码
        from sys.security import check_password
        user_data = query('SELECT password_hash FROM users WHERE id=%s LIMIT 1', (user_id,))
        if not user_data:
            return jsonify({'success': False, 'error': '用户不存在'}), 404

        stored_hash = user_data[0][0]
        if not check_password(old_password, stored_hash):
            return jsonify({'success': False, 'error': '当前密码错误'}), 400

        # 加密新密码
        from sys.security import hash_password
        new_hash = hash_password(new_password)

        # 更新密码
        execute('UPDATE users SET password_hash=%s WHERE id=%s', (new_hash, user_id))

        return jsonify({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
