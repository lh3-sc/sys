from flask import Blueprint, request, jsonify

from sys.security import login_required, role_required, current_user
from sys.services.permission_service import Permission
from sys.db import query
from sys.services.checklist_service import handle_checklist_upload
from sys.services.archive_service import handle_archive_upload
from sys.services.audit_service import log_action

bp_upload = Blueprint('upload', __name__, url_prefix='/api/upload')


@bp_upload.post('/checklist')
@login_required
def upload_checklist():
    # 获取当前用户并校验权限：需要具备清单上传权限
    user = current_user() or {}
    if not user.get('can_upload_checklist'):
        return jsonify({'success': False, 'error': '权限不足，仅允许具备清单上传权限的用户上传检查清单'}), 403
    file = request.files.get('checklist_file')
    if not file:
        return jsonify({'success': False, 'error': '缺少检查清单文件'}), 400
    # 用户需选择或创建矿区与检查类型
    mine_name = (request.form.get('mine_name') or '').strip()
    check_type = (request.form.get('check_type') or '').strip()
    check_name = (request.form.get('check_name') or '').strip()
    if not mine_name or not check_type or not check_name:
        return jsonify({'success': False, 'error': '请先选择矿区、检查类型与检查项'}), 400
    role = user.get('role')
    allowed_mines = set((user.get('mines') or []))
    assigned_checks = user.get('checks') or []

    def _check_exists_in_db() -> bool:
        try:
            rows = query('SELECT id FROM checks WHERE mine_name=%s AND category=%s AND name=%s LIMIT 1', (mine_name, check_type, check_name))
            return bool(rows)
        except Exception:
            return False

    if role == 'admin':
        if not _check_exists_in_db():
            return jsonify({'success': False, 'error': '检查项不存在，请先创建'}), 400
    elif role == 'mine_admin':
        if mine_name not in allowed_mines:
            return jsonify({'success': False, 'error': '仅允许上传到所属矿区'}), 403
        if not _check_exists_in_db():
            return jsonify({'success': False, 'error': '该矿区下不存在此检查项，请联系管理员创建'}), 400
    elif role == 'check_admin':
        match = next((ck for ck in assigned_checks if (ck.get('mine') or '').strip() == mine_name and (ck.get('category') or '').strip() == check_type and (ck.get('check') or '').strip() == check_name), None)
        if not match:
            return jsonify({'success': False, 'error': '无权限上传该检查项的清单'}), 403
    else:
        if mine_name not in allowed_mines:
            return jsonify({'success': False, 'error': '仅允许上传到所属矿区'}), 403
        if not _check_exists_in_db():
            return jsonify({'success': False, 'error': '该检查项不存在'}), 400

    result = handle_checklist_upload(file, mine_name=mine_name, check_type=check_type, check_name=check_name, uploader=(user.get('username') or None))
    if result.get('success'):
        log_action(None, user.get('username') or '', 'upload_checklist', 'file', result.get('path') or '', result.get('main_title') or '')
    return jsonify(result)


@bp_upload.post('/archive')
@login_required
def upload_archive():
    user = current_user() or {}
    perm = Permission(user)
    if not perm.has_permission('upload_file'):
        return jsonify({'success': False, 'error': '无上传文件权限'}), 403
    files = request.files.getlist('archive_file')
    if not files:
        return jsonify({'success': False, 'error': '缺少归档文件'}), 400
    result = handle_archive_upload(files, user=user)
    if result.get('success'):
        log_action(None, user.get('username') or '', 'upload_archive', 'file', result.get('plan', {}).get('suggested_path', ''), '')
    return jsonify(result)