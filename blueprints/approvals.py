"""文件审批上传模块"""
from flask import Blueprint, request, jsonify, render_template
import os
import time
import shutil
import re
import uuid
from werkzeug.utils import secure_filename

from sys.config import TMP_UPLOAD_FOLDER, CHECKLIST_ROOT
from sys.security import login_required, current_user
from sys.services.permission_service import Permission
from sys.services.fs_service import (
    sanitize_name, get_leaf_folders, calculate_similarity, 
    extract_date_from_filename
)
from sys.db import execute, query

bp_approvals = Blueprint('approvals', __name__, url_prefix='/api/approvals')


def get_leaf_folders_from_path(root_path: str) -> list:
    """获取指定路径下的所有叶子目录（没有子目录的目录）"""
    leaf_folders = []
    
    if not os.path.exists(root_path) or not os.path.isdir(root_path):
        return []
    
    def scan_dir(path):
        try:
            entries = os.listdir(path)
            subdirs = [d for d in entries if os.path.isdir(os.path.join(path, d))]
            
            if not subdirs:
                # 没有子目录，是叶子目录
                leaf_folders.append(path)
            else:
                # 有子目录，递归扫描
                for subdir in subdirs:
                    scan_dir(os.path.join(path, subdir))
        except Exception:
            pass
    
    scan_dir(root_path)
    return leaf_folders


@bp_approvals.post('/preview')
@login_required
def preview_upload():
    """预览上传：分析文件名并推荐路径"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 只有上传员可以预览
    if not perm.is_uploader():
        return jsonify({'success': False, 'error': '仅上传员可以上传'}), 403
    
    # 获取文件和选中的检查路径
    files = request.files.getlist('files[]')
    selected_check_path = (request.form.get('selected_path') or '').strip()
    
    if not files or len(files) == 0:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    
    if not selected_check_path or not selected_check_path.startswith(CHECKLIST_ROOT):
        return jsonify({'success': False, 'error': '未选择有效的检查目录'}), 400
    
    # 解析检查路径
    try:
        rel = os.path.relpath(selected_check_path, CHECKLIST_ROOT)
        parts = [p for p in rel.split(os.sep) if p]
        mine_name = parts[0] if len(parts) >= 1 else None
        category = parts[1] if len(parts) >= 2 else None
        check_name = parts[2] if len(parts) >= 3 else None
        
        if not mine_name or not category or not check_name:
            return jsonify({'success': False, 'error': '选中路径必须是完整的：矿区/类别/检查'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'路径解析失败: {str(e)}'}), 400
    
    # 检查用户是否有权限上传到该矿区
    user_mines = set(user.get('mines') or [])
    if mine_name not in user_mines:
        return jsonify({'success': False, 'error': f'您无权上传到矿区：{mine_name}'}), 403
    
    # 获取检查目录下的所有叶子目录
    try:
        leaf_folders = get_leaf_folders_from_path(selected_check_path)
        if not leaf_folders:
            return jsonify({'success': False, 'error': '选中的检查目录下没有可用的叶子目录'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'获取叶子目录失败: {str(e)}'}), 400
    
    # 创建上传计划
    plan_id = str(uuid.uuid4())
    items = []
    
    for file in files:
        if not file or not file.filename:
            continue
        
        # 保存原始文件名（支持中文）
        orig_name = file.filename
        
        # 创建临时文件名（使用UUID避免冲突，不依赖原始文件名）
        timestamp = int(time.time() * 1000)
        file_ext = os.path.splitext(orig_name)[1]  # 保留扩展名
        tmp_name = f"{plan_id}_{timestamp}{file_ext}"
        tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
        os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
        file.save(tmp_path)
        file_size = os.path.getsize(tmp_path)
        
        # 从文件名提取日期
        date_str = extract_date_from_filename(orig_name)
        
        # 计算与叶子目录的相似度，推荐最佳路径
        best_folder = None
        best_score = 0.0
        
        for leaf_path in leaf_folders:
            leaf_name = os.path.basename(leaf_path)
            # 计算相似度（使用原始文件名）
            score = calculate_similarity(orig_name, leaf_name)
            if score > best_score:
                best_score = score
                best_folder = leaf_path
        
        # 如果没有找到合适的，使用第一个叶子目录
        suggested_path = best_folder if best_folder else leaf_folders[0]
        
        items.append({
            'orig_name': orig_name,  # 保存原始文件名（支持中文）
            'tmp_name': tmp_name,
            'file_size': file_size,
            'suggested_path': suggested_path,
            'date_str': date_str,
            'similarity_score': best_score
        })
    
    if not items:
        return jsonify({'success': False, 'error': '没有有效的文件'}), 400
    
    # 保存计划到临时文件
    import json
    plan_data = {
        'plan_id': plan_id,
        'mine_name': mine_name,
        'category': category,
        'check_name': check_name,
        'check_path': selected_check_path,
        'items': items,
        'leaf_folders': leaf_folders,
        'created_at': time.time()
    }
    
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"approval_plan_{plan_id}.json")
    with open(plan_path, 'w', encoding='utf-8') as f:
        json.dump(plan_data, f, ensure_ascii=False, indent=2)
    
    return jsonify({
        'success': True,
        'plan': plan_data
    })


@bp_approvals.post('/confirm')
@login_required
def confirm_upload():
    """确认上传：用户确认路径后正式提交审批"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 只有上传员可以提交审批
    if not perm.is_uploader():
        return jsonify({'success': False, 'error': '仅上传员可以提交审批申请'}), 403
    
    # 获取plan_id和用户确认的路径映射
    import json
    data = request.get_json(silent=True) or {}
    plan_id = data.get('plan_id')
    path_mapping = data.get('path_mapping') or {}  # {tmp_name: confirmed_path}
    approval_type = data.get('approval_type', 'check_admin')  # 'check_admin' 或 'mine_admin'
    target_mine_admin_id = data.get('target_mine_admin_id')  # 仅当 approval_type='mine_admin' 时需要
    
    if not plan_id:
        return jsonify({'success': False, 'error': '缺少plan_id'}), 400
    
    # 读取计划文件
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"approval_plan_{plan_id}.json")
    if not os.path.exists(plan_path):
        return jsonify({'success': False, 'error': '计划文件不存在或已过期'}), 404
    
    try:
        with open(plan_path, 'r', encoding='utf-8') as f:
            plan_data = json.load(f)
    except Exception as e:
        return jsonify({'success': False, 'error': f'读取计划失败: {str(e)}'}), 500
    
    mine_name = plan_data.get('mine_name')
    category = plan_data.get('category')
    check_name = plan_data.get('check_name')
    items = plan_data.get('items') or []
    
    # 检查用户是否有权限上传到该矿区
    user_mines = set(user.get('mines') or [])
    if mine_name not in user_mines:
        return jsonify({'success': False, 'error': f'您无权上传到矿区：{mine_name}'}), 403
    
    # 获取上传人ID
    uploader_id = None
    try:
        rows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (user.get('username'),))
        uploader_id = rows[0][0] if rows else None
    except Exception:
        pass
    
    # 验证审批类型和目标审批人
    if approval_type not in ['check_admin', 'mine_admin']:
        return jsonify({'success': False, 'error': '审批类型无效'}), 400
    
    # 如果选择矿区管理员审批，必须指定目标矿区管理员
    target_mine_admin_name = None
    if approval_type == 'mine_admin':
        if not target_mine_admin_id:
            return jsonify({'success': False, 'error': '请选择目标矿区管理员'}), 400
        
        # 验证目标矿区管理员是否存在且有权限
        try:
            admin_rows = query('''
                SELECT u.id, u.username
                FROM users u
                JOIN user_mines um ON u.id = um.user_id
                WHERE u.id = %s AND u.role = 'mine_admin' AND um.mine = %s
            ''', (target_mine_admin_id, mine_name))
            
            if not admin_rows:
                return jsonify({'success': False, 'error': '选择的矿区管理员无效或无权限'}), 400
            
            target_mine_admin_name = admin_rows[0][1]
        except Exception as e:
            return jsonify({'success': False, 'error': f'验证矿区管理员失败: {str(e)}'}), 500
    
    # 获取该检查的检查管理员（自动分配第一个）
    check_admin_id = None
    check_admin_name = None
    try:
        check_admin_rows = query('''
            SELECT DISTINCT u.id, u.username
            FROM users u
            JOIN user_checks uc ON u.id = uc.user_id
            WHERE u.role = 'check_admin'
              AND uc.mine_name = %s
              AND uc.check_name = %s
            LIMIT 1
        ''', (mine_name, check_name))
        
        if not check_admin_rows:
            return jsonify({'success': False, 'error': f'未找到检查 {check_name} 的检查管理员'}), 400
        
        check_admin_id = check_admin_rows[0][0]
        check_admin_name = check_admin_rows[0][1]
            
    except Exception as e:
        return jsonify({'success': False, 'error': f'查询检查管理员失败: {str(e)}'}), 500
    
    # 批量插入审批记录（每个文件一条记录，不指定具体审批人）
    success_count = 0
    approval_ids = []
    
    try:
        for item in items:
            tmp_name = item.get('tmp_name')
            orig_name = item.get('orig_name')
            file_size = item.get('file_size')
            suggested_path = item.get('suggested_path')
            
            # 获取用户确认的路径，如果没有则使用推荐路径
            target_path = path_mapping.get(tmp_name, suggested_path)
            
            # 验证target_path是叶子目录
            if os.path.exists(target_path) and os.path.isdir(target_path):
                # 检查是否有子目录
                subdirs = [d for d in os.listdir(target_path) 
                          if os.path.isdir(os.path.join(target_path, d))]
                if subdirs:
                    # 不是叶子目录，跳过
                    continue
            
            # 验证target_path在检查路径下
            if not target_path.startswith(plan_data.get('check_path', '')):
                continue
            
            temp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
            if not os.path.exists(temp_path):
                continue
            
            # 创建一条审批记录，分配给检查管理员
            execute('''
                INSERT INTO file_approvals 
                (file_name, file_size, temp_path, target_path, mine_name, category, check_name, 
                 uploader_id, uploader_name, 
                 check_admin_id, check_admin_name,
                 target_mine_admin_id, target_mine_admin_name,
                 approval_type, current_stage, status) 
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            ''', (orig_name, file_size, temp_path, target_path, mine_name, category, 
                  check_name, uploader_id, user.get('username'),
                  check_admin_id, check_admin_name,
                  target_mine_admin_id, target_mine_admin_name,
                  approval_type, 1))
            
            # 获取插入的ID
            try:
                rows = query('SELECT LAST_INSERT_ID()')
                approval_id = rows[0][0] if rows else None
                if approval_id:
                    approval_ids.append(approval_id)
            except Exception:
                pass
            
            success_count += 1
        
        # 删除计划文件
        try:
            os.remove(plan_path)
        except Exception:
            pass
        
        return jsonify({
            'success': True, 
            'message': f'已提交 {success_count} 个文件的审批申请',
            'count': success_count,
            'approval_ids': approval_ids
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': f'提交失败: {str(e)}'}), 500


@bp_approvals.post('/submit')
@login_required
def submit_for_approval():
    """旧的提交接口，保持兼容性"""
    return jsonify({'success': False, 'error': '请使用新的上传流程'}), 400


@bp_approvals.get('/list')
@login_required
def list_approvals():
    """获取审批列表
    - 上传员：只看自己提交的
    - 检查管理员：看自己负责的检查的审批
    - 矿区管理员：看自己矿区的审批
    - 系统管理员：看所有审批
    
    特殊处理：
    - status=pending: 只返回待审批
    - status=approved/rejected: 返回对应状态
    - status为空或history: 返回所有已审批（approved+rejected，排除pending）
    """
    user = current_user() or {}
    perm = Permission(user)
    
    # 获取状态过滤
    status_filter = (request.args.get('status') or '').strip()
    
    try:
        if perm.is_uploader():
            # 上传员只看自己的
            sql = '''
                SELECT id, file_name, file_size, target_path, mine_name, category, check_name,
                       uploader_name, status, 
                       approval_type, current_stage,
                       check_admin_name, check_admin_comment, check_admin_approved_at,
                       target_mine_admin_name, 
                       final_approver_name, final_approver_comment, final_approved_at,
                       created_at
                FROM file_approvals 
                WHERE uploader_name=%s
            '''
            params = [user.get('username')]
            
            # 处理状态过滤
            if status_filter == 'pending':
                sql += " AND status IN ('pending', 'check_approved')"
            elif status_filter in ('approved', 'rejected'):
                sql += ' AND status=%s'
                params.append(status_filter)
            elif not status_filter or status_filter == 'history':
                # 空字符串或history：只返回已审批的（排除pending和check_approved）
                sql += " AND status IN ('approved', 'rejected')"
            
            sql += ' ORDER BY created_at DESC'
            rows = query(sql, tuple(params))
            
        elif perm.is_check_admin() or perm.is_mine_admin():
            # 新视图逻辑：
            # 矿区管理员：查看其管理矿区的全部审批记录（所有阶段、所有指派情况）
            # 检查管理员：查看其负责检查的所有审批记录（包括未指派给自己、所有阶段）；仅审批动作受限
            # 双角色：并集（矿区内全部 + 负责检查的全部）
            user_id = None
            try:
                rows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (user.get('username'),))
                user_id = rows[0][0] if rows else None
            except Exception:
                pass
            if not user_id:
                return jsonify({'success': True, 'approvals': []})
            conditions = []
            params = []
            # 矿区管理员条件：mine_name IN (其矿区集合)
            if perm.is_mine_admin():
                user_mines = set(user.get('mines') or [])
                if user_mines:
                    placeholders = ','.join(['%s'] * len(user_mines))
                    conditions.append(f"mine_name IN ({placeholders})")
                    params.extend(list(user_mines))
            # 检查管理员条件：枚举其负责的 (mine_name, check_name)
            if perm.is_check_admin():
                user_checks = user.get('checks') or []
                check_subconds = []
                for ck in user_checks:
                    m = ck.get('mine')
                    c = ck.get('check')
                    if m and c:
                        check_subconds.append('(mine_name=%s AND check_name=%s)')
                        params.append(m)
                        params.append(c)
                if check_subconds:
                    conditions.append(f"({' OR '.join(check_subconds)})")
            if not conditions:
                return jsonify({'success': True, 'approvals': []})
            sql = f"""
                SELECT id, file_name, file_size, target_path, mine_name, category, check_name,
                       uploader_name, status,
                       approval_type, current_stage,
                       check_admin_name, check_admin_comment, check_admin_approved_at,
                       target_mine_admin_name,
                       final_approver_name, final_approver_comment, final_approved_at,
                       created_at
                FROM file_approvals
                WHERE ({' OR '.join(conditions)})
            """
            # 不再限制阶段：检查管理员也可看到后续阶段状态（但无法审批第二阶段）
            # 状态过滤
            if status_filter == 'pending':
                sql += " AND status IN ('pending', 'check_approved')"  # 待处理含第一与等待第二阶段
            elif status_filter in ('approved', 'rejected'):
                sql += ' AND status=%s'
                params.append(status_filter)
            elif not status_filter or status_filter == 'history':
                sql += " AND status IN ('approved', 'rejected')"  # 历史仅最终结果
            sql += ' ORDER BY created_at DESC'
            rows = query(sql, tuple(params))
            
        else:
            # 系统管理员
            sql = '''
                SELECT id, file_name, file_size, target_path, mine_name, category, check_name,
                       uploader_name, status, 
                       approval_type, current_stage,
                       check_admin_name, check_admin_comment, check_admin_approved_at,
                       target_mine_admin_name, 
                       final_approver_name, final_approver_comment, final_approved_at,
                       created_at
                FROM file_approvals 
                WHERE 1=1
            '''
            params = []
            
            # 处理状态过滤
            if status_filter == 'pending':
                sql += " AND status IN ('pending', 'check_approved')"
            elif status_filter in ('approved', 'rejected'):
                sql += ' AND status=%s'
                params.append(status_filter)
            elif not status_filter or status_filter == 'history':
                # 空字符串或history：只返回已审批的（排除pending和check_approved）
                sql += " AND status IN ('approved', 'rejected')"
                
            sql += ' ORDER BY created_at DESC'
            rows = query(sql, tuple(params) if params else None)
        
        # 格式化结果
        approvals = []
        for r in rows:
            approvals.append({
                'id': r[0],
                'file_name': r[1],
                'file_size': r[2],
                'target_path': r[3],
                'mine_name': r[4],
                'category': r[5],
                'check_name': r[6],
                'uploader_name': r[7],
                'status': r[8],
                'approval_type': r[9],
                'current_stage': r[10],
                'check_admin_name': r[11],
                'check_admin_comment': r[12],
                'check_admin_approved_at': str(r[13]) if r[13] else None,
                'target_mine_admin_name': r[14],
                'final_approver_name': r[15],
                'final_approver_comment': r[16],
                'final_approved_at': str(r[17]) if r[17] else None,
                'created_at': str(r[18]) if r[18] else None
            })
        
        return jsonify({'success': True, 'approvals': approvals})
        
    except Exception as e:
        return jsonify({'success': False, 'error': f'查询失败: {str(e)}'}), 500


@bp_approvals.post('/approve')
@login_required
def approve_file():
    """管理员审批文件"""
    user = current_user() or {}
    perm = Permission(user)
    
    # 只有管理员可以审批
    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin()):
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    data = request.get_json() or {}
    approval_id = data.get('id')
    action = data.get('action')  # 'approve' or 'reject'
    comment = (data.get('comment') or '').strip()
    
    if not approval_id or action not in ['approve', 'reject']:
        return jsonify({'success': False, 'error': '参数错误'}), 400
    
    try:
        # 查询审批记录
        rows = query('''
            SELECT id, file_name, temp_path, target_path, mine_name, category, check_name, 
                   uploader_id, uploader_name, status,
                   approval_type, current_stage, check_admin_id, target_mine_admin_id
            FROM file_approvals WHERE id=%s
        ''', (approval_id,))
        
        if not rows:
            return jsonify({'success': False, 'error': '审批记录不存在'}), 404
        
        approval = rows[0]
        approval_status = approval[9]
        approval_type = approval[10]
        current_stage = approval[11]
        check_admin_id = approval[12]
        target_mine_admin_id = approval[13]
        
        if approval_status not in ['pending', 'check_approved']:
            return jsonify({'success': False, 'error': '该申请已处理'}), 400
        
        mine_name = approval[4]
        category = approval[5]
        check_name = approval[6]
        
        # 获取当前用户ID
        approver_id = None
        try:
            rows = query('SELECT id FROM users WHERE username=%s LIMIT 1', (user.get('username'),))
            approver_id = rows[0][0] if rows else None
        except Exception:
            pass
        
        if not approver_id:
            return jsonify({'success': False, 'error': '用户信息不完整'}), 400
        
        # 权限验证：根据审批类型和阶段检查权限
        has_permission = False
        
        if current_stage == 1:
            # 第一阶段：检查管理员审批
            # 只允许被指派的检查管理员审批
            if perm.is_check_admin() and approver_id == check_admin_id:
                has_permission = True
        
        elif current_stage == 2:
            # 第二阶段：矿区管理员审批（仅限 approval_type='mine_admin'）
            # 只允许被指派的矿区管理员审批
            if perm.is_mine_admin() and approver_id == target_mine_admin_id:
                has_permission = True
        
        # 系统管理员可以审批任何阶段
        if perm.is_admin():
            has_permission = True
        
        if not has_permission:
            return jsonify({'success': False, 'error': '无权审批此文件（未被指派）'}), 403
        
        if action == 'approve':
            temp_path = approval[2]
            target_path = approval[3]
            file_name = approval[1]
            
            if not os.path.exists(temp_path):
                return jsonify({'success': False, 'error': '临时文件不存在'}), 404
            
            # 根据阶段和审批类型决定操作
            if current_stage == 1 and approval_type == 'mine_admin':
                # 第一阶段检查管理员审批通过，进入第二阶段
                execute('''
                    UPDATE file_approvals 
                    SET status='check_approved', current_stage=2,
                        check_admin_comment=%s, check_admin_approved_at=NOW()
                    WHERE id=%s
                ''', (comment or '检查管理员审批通过', approval_id))
                
                return jsonify({'success': True, 'message': '检查管理员审批通过，已转给矿区管理员审批'})
            
            elif (current_stage == 1 and approval_type == 'check_admin') or \
                 (current_stage == 2 and approval_type == 'mine_admin'):
                # 最终审批通过：移动文件到目标目录
                
                # 确保目标目录存在
                os.makedirs(target_path, exist_ok=True)
                
                # 移动文件
                final_path = os.path.join(target_path, file_name)
                
                # 如果目标文件已存在，添加时间戳
                if os.path.exists(final_path):
                    base, ext = os.path.splitext(file_name)
                    timestamp = int(time.time())
                    final_path = os.path.join(target_path, f"{base}_{timestamp}{ext}")
                
                import shutil
                shutil.move(temp_path, final_path)
                
                # 更新审批状态，填入最终审批人信息
                execute('''
                    UPDATE file_approvals 
                    SET status='approved', final_approver_id=%s, final_approver_name=%s, 
                        final_approver_comment=%s, final_approved_at=NOW()
                    WHERE id=%s
                ''', (approver_id, user.get('username'), comment or '审批通过', approval_id))
                
                # 写入 files 表
                try:
                    file_size = os.path.getsize(final_path)
                    folder_id = None
                    
                    # 获取 folder_id
                    try:
                        folder_rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target_path,))
                        folder_id = folder_rows[0][0] if folder_rows else None
                    except Exception:
                        pass
                    
                    # 插入文件记录
                    execute('''
                        INSERT INTO files (folder_id, name, path, size, uploader_id) 
                        VALUES (%s, %s, %s, %s, %s)
                    ''', (folder_id, os.path.basename(final_path), final_path, file_size, 
                          approval[7]))
                except Exception as e:
                    print(f'[审批] 写入files表失败: {e}')
                    import traceback
                    traceback.print_exc()
                
                return jsonify({'success': True, 'message': '审批通过，文件已上传'})
            
        else:  # reject
            # 审批拒绝：删除临时文件
            temp_path = approval[2]
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            
            # 更新审批状态（任何阶段拒绝都是最终拒绝）
            if current_stage == 1:
                # 第一阶段拒绝
                execute('''
                    UPDATE file_approvals 
                    SET status='rejected', check_admin_comment=%s, check_admin_approved_at=NOW()
                    WHERE id=%s
                ''', (comment or '检查管理员拒绝', approval_id))
            else:
                # 第二阶段拒绝
                execute('''
                    UPDATE file_approvals 
                    SET status='rejected', final_approver_id=%s, final_approver_name=%s,
                        final_approver_comment=%s, final_approved_at=NOW()
                    WHERE id=%s
                ''', (approver_id, user.get('username'), comment or '矿区管理员拒绝', approval_id))
            
            return jsonify({'success': True, 'message': '已拒绝该申请'})
            
    except Exception as e:
        return jsonify({'success': False, 'error': f'审批失败: {str(e)}'}), 500


@bp_approvals.get('/mine-admins')
@login_required
def get_mine_admins():
    """获取指定矿区的矿区管理员列表"""
    mine_name = request.args.get('mine_name')
    
    if not mine_name:
        return jsonify({'success': False, 'error': '缺少矿区名称'}), 400
    
    try:
        rows = query('''
            SELECT DISTINCT u.id, u.username
            FROM users u
            JOIN user_mines um ON u.id = um.user_id
            WHERE u.role = 'mine_admin' AND um.mine = %s
            ORDER BY u.username
        ''', (mine_name,))
        
        admins = [{'id': row[0], 'username': row[1]} for row in rows]
        return jsonify({'success': True, 'admins': admins})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_approvals.get('/folders')
@login_required
def get_approval_folders():
    """获取可供审批上传的文件夹树（根据用户权限过滤：矿区/类别/检查）"""
    user = current_user() or {}
    perm = Permission(user)
    
    if not perm.is_uploader():
        return jsonify({'success': False, 'error': '权限不足'}), 403
    
    try:
        # 获取用户的矿区权限
        user_mines = set(user.get('mines') or [])
        if not user_mines:
            return jsonify({'success': True, 'tree': {}})
        
        # 获取用户的检查权限
        user_checks = user.get('checks') or []  # [{mine, check, category}, ...]
        
        # 构建用户有权限的检查映射: {mine: {category: [check_names]}}
        check_permissions = {}
        for ck in user_checks:
            mine = ck.get('mine')
            check = ck.get('check')
            category = ck.get('category')
            if mine and check:
                if mine not in check_permissions:
                    check_permissions[mine] = {}
                if category not in check_permissions[mine]:
                    check_permissions[mine][category] = []
                check_permissions[mine][category].append(check)
        
        # 从 folders 表读取，只返回第三级目录
        rows = query('''
            SELECT DISTINCT f.path, f.mine, f.category, f.title
            FROM folders f
            LEFT JOIN checks c ON f.title = c.name AND f.mine = c.mine_name AND f.category = c.category
            LEFT JOIN mines m ON f.mine = m.name
            WHERE (c.status = 1 OR c.id IS NULL) AND (m.status = 1 OR m.id IS NULL)
        ''')
        
        # 构建三级树（根据权限过滤）
        tree = {}
        for r in rows:
            path, mine, category, title = r
            
            # 验证是否是第三级目录
            try:
                rel = os.path.relpath(path, CHECKLIST_ROOT)
                parts = [p for p in rel.split(os.sep) if p]
                if len(parts) != 3:
                    continue
            except Exception:
                continue
            
            if not mine or mine not in user_mines:
                continue
            
            # 检查用户是否有该检查的权限
            if mine in check_permissions:
                # 用户有该矿区的检查权限，需要验证具体检查
                if category not in check_permissions[mine]:
                    # 该类别不在用户的检查权限中，跳过
                    continue
                if title not in check_permissions[mine][category]:
                    # 该检查不在用户的权限中，跳过
                    continue
            else:
                # 用户没有该矿区的任何检查权限，跳过
                # （只有矿区权限但没有检查权限，不显示检查目录）
                continue
            
            # 添加到树中
            if mine not in tree:
                tree[mine] = {}
            
            if category and category not in tree[mine]:
                tree[mine][category] = []
            
            if category and title:
                tree[mine][category].append({
                    'name': title,
                    'path': path
                })
        
        return jsonify({'success': True, 'tree': tree})
        
    except Exception as e:
        return jsonify({'success': False, 'error': f'查询失败: {str(e)}'}), 500
