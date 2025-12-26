from flask import Blueprint, request, jsonify, send_file
import os
import base64
import uuid
from datetime import datetime
from werkzeug.utils import secure_filename

from sys.security import login_required, current_user
from sys.db import query, execute
from sys.config import CHECKLIST_ROOT, CABINET_ROOT, AI_REFERENCE_ROOT

bp_ai_qa = Blueprint('ai_qa', __name__, url_prefix='/api/ai_qa')

# 确保AI参考文档目录存在
os.makedirs(AI_REFERENCE_ROOT, exist_ok=True)

# 允许的文件类型
ALLOWED_EXTENSIONS = {'pdf', 'doc', 'docx', 'txt', 'jpg', 'jpeg', 'png', 'gif', 'bmp'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@bp_ai_qa.get('/documents')
@login_required
def list_documents():
    """获取系统中可用的文档列表（用于AI问答参考）"""
    user = current_user() or {}
    role = user.get('role')
    
    # admin角色不可访问
    if role == 'admin':
        return jsonify({'success': False, 'error': '系统管理员无权访问AI文档问答'}), 403
    
    try:
        documents = []
        
        # 从AI参考文档表获取
        reference_docs = query("""
            SELECT id, file_name, file_path, file_size, created_at, uploader_name
            FROM ai_reference_documents 
            WHERE is_deleted = 0
            ORDER BY created_at DESC
        """)
        
        for doc in reference_docs:
            documents.append({
                'id': f"reference_{doc[0]}",
                'name': doc[1],
                'path': doc[2],
                'size': doc[3],
                'date': doc[4],
                'source': 'AI参考文档',
                'type': 'reference',
                'uploader': doc[5]
            })
        
        return jsonify({
            'success': True,
            'documents': documents
        })
    
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_ai_qa.delete('/history/batch')
@login_required
def batch_delete_history():
    """批量删除历史记录"""
    user = current_user() or {}
    
    try:
        data = request.json
        ids = data.get('ids', [])
        
        if not ids:
            return jsonify({'success': False, 'error': '请选择要删除的记录'}), 400
        
        # 验证所有记录都属于当前用户
        placeholders = ','.join(['%s'] * len(ids))
        records = query(
            f'SELECT id FROM ai_qa_history WHERE id IN ({placeholders}) AND user_id = %s',
            (*ids, user.get('id'))
        )
        
        valid_ids = [r[0] for r in records]
        
        if len(valid_ids) != len(ids):
            return jsonify({'success': False, 'error': '部分记录不存在或无权删除'}), 403
        
        # 批量删除
        execute(
            f'DELETE FROM ai_qa_history WHERE id IN ({placeholders})',
            tuple(valid_ids)
        )
        
        return jsonify({'success': True, 'message': f'成功删除 {len(valid_ids)} 条记录'})
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'删除失败: {str(e)}'}), 500


@bp_ai_qa.get('/history')
@login_required
def get_history():
    """获取当前用户的AI问答历史"""
    user = current_user() or {}
    role = user.get('role')
    
    # admin角色不可访问
    if role == 'admin':
        return jsonify({'success': False, 'error': '系统管理员无权访问AI文档问答'}), 403
    
    try:
        page = int(request.args.get('page', 1))
        page_size = int(request.args.get('page_size', 20))
        offset = (page - 1) * page_size
        
        # 获取总数
        total_result = query(
            'SELECT COUNT(*) FROM ai_qa_history WHERE user_id = %s',
            (user.get('id'),)
        )
        total = total_result[0][0] if total_result else 0
        
        # 获取历史记录（按时间倒序）
        history_records = query(
            '''SELECT id, document_id, document_name, question, answer, created_at
               FROM ai_qa_history 
               WHERE user_id = %s
               ORDER BY created_at DESC
               LIMIT %s OFFSET %s''',
            (user.get('id'), page_size, offset)
        )
        
        history = []
        for record in history_records:
            history.append({
                'id': record[0],
                'documentId': record[1],
                'documentName': record[2],
                'question': record[3],
                'answer': record[4],
                'createdAt': record[5].strftime('%Y-%m-%d %H:%M:%S') if record[5] else ''
            })
        
        return jsonify({
            'success': True,
            'history': history,
            'pagination': {
                'page': page,
                'pageSize': page_size,
                'total': total,
                'totalPages': (total + page_size - 1) // page_size if total > 0 else 1,
                'hasMore': page * page_size < total
            }
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'获取历史记录失败: {str(e)}'}), 500


@bp_ai_qa.post('/ask')
@login_required
def ask_question():
    """使用AI模型回答问题"""
    user = current_user() or {}
    role = user.get('role')
    
    # admin角色不可访问
    if role == 'admin':
        return jsonify({'success': False, 'error': '系统管理员无权访问AI文档问答'}), 403
    
    try:
        data = request.json
        question = data.get('question', '').strip()
        document_id = data.get('document_id', '').strip()
        
        if not question:
            return jsonify({'success': False, 'error': '问题不能为空'}), 400
        
        if not document_id:
            return jsonify({'success': False, 'error': '请选择参考文档'}), 400
        
        # 解析文档ID获取文件路径
        doc_type, doc_id = document_id.split('_', 1)
        
        if doc_type == 'reference':
            file_info = query("SELECT file_path, file_name FROM ai_reference_documents WHERE id = %s AND is_deleted = 0", (doc_id,))
            if not file_info:
                return jsonify({'success': False, 'error': '文档不存在'}), 404
            file_path = os.path.join(AI_REFERENCE_ROOT, file_info[0][0])
            file_name = file_info[0][1]
        elif doc_type == 'check':
            file_info = query("SELECT file_path, file_name FROM check_files WHERE id = %s AND is_deleted = 0", (doc_id,))
            if not file_info:
                return jsonify({'success': False, 'error': '文档不存在'}), 404
            file_path = os.path.join(CHECKLIST_ROOT, file_info[0][0])
            file_name = file_info[0][1]
        elif doc_type == 'cabinet':
            file_info = query("SELECT file_path, file_name, folder_type FROM cabinet_files WHERE id = %s AND is_deleted = 0", (doc_id,))
            if not file_info:
                return jsonify({'success': False, 'error': '文档不存在'}), 404
            file_path = os.path.join(CABINET_ROOT, file_info[0][2], file_info[0][0])
            file_name = file_info[0][1]
        else:
            return jsonify({'success': False, 'error': '无效的文档类型'}), 400
        
        if not os.path.exists(file_path):
            return jsonify({'success': False, 'error': '文件不存在于服务器'}), 404
        
        # 调用AI服务进行问答
        try:
            import importlib.util
            import sys as pysys
            ai_service_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'services', 'ai_service.py')
            spec = importlib.util.spec_from_file_location('ai_service_module', ai_service_path)
            ai_service = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ai_service)
            ask_document_question = ai_service.ask_document_question
        except Exception as import_error:
            return jsonify({'success': False, 'error': f'AI服务加载失败: {str(import_error)}'}), 500
        
        answer = ask_document_question(file_path, question)
        
        # 保存问答记录到数据库
        try:
            execute(
                '''INSERT INTO ai_qa_history (user_id, user_name, document_id, document_name, question, answer, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, NOW())''',
                (user.get('id'), user.get('username'), document_id, file_name, question, answer)
            )
        except Exception as save_error:
            print(f'[保存问答历史失败] {save_error}')
        
        return jsonify({
            'success': True,
            'answer': answer,
            'document': file_name
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'AI问答出错: {str(e)}'}), 500


@bp_ai_qa.post('/reference/upload')
@login_required
def upload_reference():
    """上传AI问答参考文档"""
    user = current_user() or {}
    role = user.get('role')
    
    if role == 'admin':
        return jsonify({'success': False, 'error': '系统管理员无权访问AI文档问答'}), 403
    
    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': '未选择文件'}), 400
        
        file = request.files['file']
        
        if file.filename == '':
            return jsonify({'success': False, 'error': '未选择文件'}), 400
        
        if not allowed_file(file.filename):
            return jsonify({'success': False, 'error': '不支持的文件类型'}), 400
        
        # 保留原始文件名（支持中文）
        original_filename = file.filename
        
        # 检查文件名是否有效
        if not original_filename or '.' not in original_filename:
            return jsonify({'success': False, 'error': '无效的文件名'}), 400
        
        # 检查是否已存在同名文件（去重）
        existing_file = query("""
            SELECT id, file_name FROM ai_reference_documents 
            WHERE file_name = %s AND is_deleted = 0
        """, (original_filename,))
        
        if existing_file:
            return jsonify({
                'success': False, 
                'error': f'文件"{original_filename}"已存在，请勿重复上传或修改文件名后重试'
            }), 400
        
        # 获取文件扩展名
        parts = original_filename.rsplit('.', 1)
        if len(parts) < 2:
            return jsonify({'success': False, 'error': '文件名缺少扩展名'}), 400
        
        ext = parts[1].lower()
        
        # 使用UUID生成唯一的存储文件名，避免冲突和安全问题
        unique_name = f"{uuid.uuid4().hex}.{ext}"
        file_path = os.path.join(AI_REFERENCE_ROOT, unique_name)
        
        # 保存文件
        file.save(file_path)
        file_size = os.path.getsize(file_path)
        
        # 获取文件类型
        if ext in ['jpg', 'jpeg', 'png', 'gif', 'bmp']:
            file_type = 'image'
        elif ext == 'pdf':
            file_type = 'pdf'
        elif ext in ['doc', 'docx']:
            file_type = 'docx'
        elif ext == 'txt':
            file_type = 'txt'
        else:
            file_type = 'other'
        
        # 保存到数据库（使用原始中文文件名）
        execute("""
            INSERT INTO ai_reference_documents 
            (file_name, file_path, file_size, file_type, uploader_id, uploader_name, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            original_filename,
            unique_name,
            file_size,
            file_type,
            user.get('id'),
            user.get('username'),
            datetime.now()
        ))
        
        return jsonify({
            'success': True,
            'message': '参考文档上传成功'
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'上传失败: {str(e)}'}), 500


@bp_ai_qa.delete('/reference/<int:doc_id>')
@login_required
def delete_reference(doc_id):
    """删除AI问答参考文档"""
    user = current_user() or {}
    role = user.get('role')
    
    if role == 'admin':
        return jsonify({'success': False, 'error': '系统管理员无权访问AI文档问答'}), 403
    
    try:
        # 检查文档是否存在
        doc = query("SELECT id, file_path, uploader_id FROM ai_reference_documents WHERE id = %s AND is_deleted = 0", (doc_id,))
        
        if not doc:
            return jsonify({'success': False, 'error': '文档不存在'}), 404
        
        # 检查权限（只有上传者或管理员可以删除）
        if doc[0][2] != user.get('id') and role not in ['check_admin', 'mine_admin']:
            return jsonify({'success': False, 'error': '无权删除此文档'}), 403
        
        # 删除物理文件
        file_path = os.path.join(AI_REFERENCE_ROOT, doc[0][1])
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception as e:
                print(f"删除物理文件失败: {e}")
        
        # 直接从数据库删除记录
        execute("DELETE FROM ai_reference_documents WHERE id = %s", (doc_id,))
        
        return jsonify({
            'success': True,
            'message': '文档删除成功'
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'删除失败: {str(e)}'}), 500

