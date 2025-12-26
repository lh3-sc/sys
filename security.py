from functools import wraps
from flask import session, jsonify


def current_user():
    return session.get('user')


def login_required(fn):
    @wraps(fn)
    def _wrap(*args, **kwargs):
        if not current_user():
            return jsonify({'success': False, 'error': '未登录'}), 401
        return fn(*args, **kwargs)
    return _wrap


def role_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def _wrap(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify({'success': False, 'error': '未登录'}), 401
            if roles and user.get('role') not in roles:
                return jsonify({'success': False, 'error': '权限不足'}), 403
            return fn(*args, **kwargs)
        return _wrap
    return decorator