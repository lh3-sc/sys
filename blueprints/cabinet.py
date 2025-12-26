from flask import Blueprint, request, jsonify
import os
import uuid
import shutil
import time
import json
from datetime import datetime
from werkzeug.utils import secure_filename

from sys.security import login_required, role_required, current_user
from sys.db import query, execute
from sys.config import CABINET_ROOT, TRASH_ROOT

bp_cabinet = Blueprint('cabinet', __name__, url_prefix='/api/cabinet')

# 允许的文件类型
ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'avi'}
ALLOWED_AUDIO_EXTENSIONS = {'mp3', 'wav'}
ALLOWED_CAD_EXTENSIONS = {'dwg', 'dxf'}
ALLOWED_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif'}
ALLOWED_FILE_EXTENSIONS = {'doc', 'docx', 'pdf', 'txt', 'xls', 'xlsx'}

# 搜索命中最小分数阈值（低于此分数不返回）
MIN_MATCH_SCORE = 0.3


def allowed_file(filename, allowed_extensions):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in allowed_extensions


@bp_cabinet.get('/files')
@login_required
def list_files():
    """获取电子信息柜文件列表"""
    user = current_user() or {}
    role = user.get('role')
    
    # 获取路径参数（相对于CABINET_ROOT）
    sub_path = request.args.get('path', '').strip('\\/')
    # 搜索关键词
    keyword = request.args.get('keyword', '').strip()
    # 分页参数
    page = int(request.args.get('page', 1))
    page_size = int(request.args.get('page_size', 18))
    
    try:
        # 确保根目录存在
        if not os.path.exists(CABINET_ROOT):
            os.makedirs(CABINET_ROOT, exist_ok=True)
        
        # 定义模糊匹配函数（支持非连续字符匹配）
        def fuzzy_match(keyword, target):
            """
            模糊匹配：检查keyword的每个字符是否按顺序出现在target中（可以不连续）
            例如："2电" 可以匹配 "2号架线式电机车"
            """
            keyword = keyword.lower()
            target = target.lower()
            k_idx = 0
            for char in target:
                if k_idx < len(keyword) and char == keyword[k_idx]:
                    k_idx += 1
            return k_idx == len(keyword)
        
        # 递归搜索函数（全局搜索时使用）
        def search_all_folders(root_path, base_path=''):
            """递归搜索所有文件夹和文件"""
            all_folders = []
            all_files = []
            
            try:
                for item in os.listdir(root_path):
                    item_path = os.path.join(root_path, item)
                    rel_path = os.path.join(base_path, item).replace('\\', '/') if base_path else item
                    
                    if os.path.isdir(item_path):
                        try:
                            mtime = datetime.fromtimestamp(os.path.getmtime(item_path)).strftime('%Y-%m-%d %H:%M:%S')
                        except:
                            mtime = ''
                        all_folders.append({
                            'name': item,
                            'path': rel_path,
                            'mtime': mtime,
                            'fullPath': rel_path  # 完整相对路径
                        })
                        # 递归搜索子文件夹
                        sub_folders, sub_files = search_all_folders(item_path, rel_path)
                        all_folders.extend(sub_folders)
                        all_files.extend(sub_files)
                    else:
                        # 从数据库获取文件信息
                        normalized_item_path = os.path.normpath(item_path)
                        db_rows = query(
                            'SELECT id, file_name, file_type, file_size, uploader_name, created_at, description FROM cabinet_files WHERE file_path=%s AND is_deleted=0 LIMIT 1',
                            (normalized_item_path,)
                        )
                        if db_rows:
                            row = db_rows[0]
                            all_files.append({
                                'id': row[0],
                                'fileName': row[1],
                                'fileType': row[2],
                                'fileSize': row[3],
                                'filePath': item_path,
                                'uploaderName': row[4],
                                'createdAt': row[5].strftime('%Y-%m-%d %H:%M:%S') if row[5] else '',
                                'description': row[6] or '',
                                'updatedAt': row[5].strftime('%Y-%m-%d %H:%M:%S') if row[5] else '',
                                'folderPath': base_path  # 所在文件夹路径
                            })
                        else:
                            # 文件系统中存在但数据库中没有记录的文件
                            try:
                                file_size = os.path.getsize(item_path)
                                try:
                                    mtime = datetime.fromtimestamp(os.path.getmtime(item_path)).strftime('%Y-%m-%d %H:%M:%S')
                                except:
                                    mtime = ''
                                all_files.append({
                                    'id': None,
                                    'fileName': item,
                                    'fileType': 'unknown',
                                    'fileSize': file_size,
                                    'filePath': item_path,
                                    'uploaderName': '未知',
                                    'createdAt': mtime,
                                    'updatedAt': mtime,
                                    'folderPath': base_path
                                })
                            except Exception:
                                pass
            except Exception as e:
                print(f'[电子信息柜] 读取目录失败 {root_path}: {e}')
            
            return all_folders, all_files
        
        # 如果有搜索关键词，在当前一级目录下搜索
        if keyword:
            # 确定搜索范围：当前一级目录
            if sub_path:
                # 从sub_path提取一级目录
                first_level = sub_path.split('/')[0] if '/' in sub_path else sub_path
            else:
                # 如果没有指定路径，不进行搜索
                return jsonify({
                    'success': True,
                    'currentPath': '',
                    'firstLevelFolders': [],
                    'folders': [],
                    'files': [],
                    'pagination': {'page': 1, 'pageSize': page_size, 'total': 0, 'totalPages': 1}
                })
            
            print(f'[电子信息柜] 在一级目录 "{first_level}" 下搜索关键词: {keyword}')
            keyword_lower = keyword.lower()
            
            # 仅在当前一级目录下递归搜索
            search_root = os.path.join(CABINET_ROOT, first_level)
            if not os.path.exists(search_root) or not os.path.isdir(search_root):
                return jsonify({'success': False, 'error': '搜索目录不存在'}), 404
            
            all_folders, all_files = search_all_folders(search_root, first_level)
            
            # 过滤文件夹（支持关键字匹配和模糊匹配）
            folder_matches = []
            for folder in all_folders:
                folder_name = folder['name']
                # 1. 关键字匹配（连续子串）- 最高优先级
                if keyword_lower in folder_name.lower():
                    folder_matches.append((folder, 1.0))
                # 2. 模糊匹配（非连续字符）
                elif fuzzy_match(keyword, folder_name):
                    folder_matches.append((folder, 0.8))
            
            # 过滤文件（支持文件名和描述的关键字匹配、模糊匹配）
            file_matches = []
            for file in all_files:
                file_name = file['fileName']
                file_desc = file.get('description', '')
                max_score = 0
                
                # 1. 文件名关键字匹配（连续子串）- 最高优先级
                if keyword_lower in file_name.lower():
                    max_score = 1.0
                # 2. 文件名模糊匹配（非连续字符）
                elif fuzzy_match(keyword, file_name):
                    max_score = 0.8
                
                # 3. 描述匹配（支持精确匹配 + 分段匹配）
                if file_desc:
                    desc_lower = file_desc.lower()
                    # 描述关键字匹配（全文精确匹配）
                    if keyword_lower in desc_lower:
                        max_score = max(max_score, 0.9)
                    # 描述分段匹配（优化：更多分隔符 + 限制段落长度）
                    import re
                    # 按多种标点分割（增加-、：、空格等）
                    segments = re.split(r'[。，；、\n\-：\s]+', file_desc)
                    for segment in segments:
                        seg = segment.strip()
                        if not seg or len(seg) < 2:
                            continue
                        # 如果段落过长，按80字符再切分
                        if len(seg) > 80:
                            for i in range(0, len(seg), 80):
                                sub_seg = seg[i:i+80]
                                sub_seg_lower = sub_seg.lower()
                                if keyword_lower in sub_seg_lower:
                                    max_score = max(max_score, 0.85)
                                    break
                                if fuzzy_match(keyword, sub_seg):
                                    max_score = max(max_score, 0.65)
                            if max_score >= 0.65:
                                break
                        else:
                            seg_lower = seg.lower()
                            if keyword_lower in seg_lower:
                                max_score = max(max_score, 0.85)
                                break
                            if fuzzy_match(keyword, seg):
                                max_score = max(max_score, 0.65)

                if max_score >= MIN_MATCH_SCORE:
                    file_matches.append((file, max_score))
            
            # 按相似度排序
            folder_matches.sort(key=lambda x: x[1], reverse=True)
            file_matches.sort(key=lambda x: x[1], reverse=True)
            
            folders = [f[0] for f in folder_matches]
            files = [f[0] for f in file_matches]
            
            print(f'[电子信息柜] 搜索结果: {len(folders)}个文件夹, {len(files)}个文件')
            
        # 如果没有搜索关键词，按原逻辑处理
        else:
            # 如果没有指定路径，返回一级文件夹列表
            if not sub_path:
                first_level_folders = []
                try:
                    for item in os.listdir(CABINET_ROOT):
                        item_path = os.path.join(CABINET_ROOT, item)
                        if os.path.isdir(item_path):
                            first_level_folders.append({
                                'name': item,
                                'path': item
                            })
                except Exception as e:
                    print(f'[电子信息柜] 读取一级目录失败: {e}')
                
                return jsonify({
                    'success': True,
                    'currentPath': '',
                    'firstLevelFolders': first_level_folders,
                    'folders': [],
                    'files': []
                })
            
            # 构建实际文件系统路径
            current_folder = os.path.join(CABINET_ROOT, sub_path)
            
            # 确保路径存在且是目录
            if not os.path.exists(current_folder) or not os.path.isdir(current_folder):
                return jsonify({'success': False, 'error': '文件夹不存在'}), 404
            
            # 列出当前文件夹下的子文件夹和文件
            folders = []
            files = []
            
            try:
                for item in os.listdir(current_folder):
                    item_path = os.path.join(current_folder, item)
                    if os.path.isdir(item_path):
                        try:
                            mtime = datetime.fromtimestamp(os.path.getmtime(item_path)).strftime('%Y-%m-%d %H:%M:%S')
                        except:
                            mtime = ''
                        folders.append({
                            'name': item,
                            'path': os.path.join(sub_path, item).replace('\\', '/') if sub_path else item,
                            'mtime': mtime
                        })
                    else:
                        # 从数据库获取文件信息（标准化路径进行查询）
                        normalized_item_path = os.path.normpath(item_path)
                        db_rows = query(
                            'SELECT id, file_name, file_type, file_size, uploader_name, created_at, description FROM cabinet_files WHERE file_path=%s AND is_deleted=0 LIMIT 1',
                            (normalized_item_path,)
                        )
                        if db_rows:
                            row = db_rows[0]
                            files.append({
                                'id': row[0],
                                'fileName': row[1],
                                'fileType': row[2],
                                'fileSize': row[3],
                                'filePath': item_path,
                                'uploaderName': row[4],
                                'createdAt': row[5].strftime('%Y-%m-%d %H:%M:%S') if row[5] else '',
                                'description': row[6] or '',
                                'updatedAt': row[5].strftime('%Y-%m-%d %H:%M:%S') if row[5] else '',
                                'folderPath': sub_path  # 添加相对路径
                            })
                        else:
                            # 文件系统中存在但数据库中没有记录的文件
                            try:
                                file_size = os.path.getsize(item_path)
                                try:
                                    mtime = datetime.fromtimestamp(os.path.getmtime(item_path)).strftime('%Y-%m-%d %H:%M:%S')
                                except:
                                    mtime = ''
                                files.append({
                                    'id': None,
                                    'fileName': item,
                                    'fileType': 'unknown',
                                    'fileSize': file_size,
                                    'filePath': item_path,
                                    'uploaderName': '未知',
                                    'createdAt': mtime,
                                    'updatedAt': mtime,
                                    'folderPath': sub_path  # 添加相对路径
                                })
                            except Exception:
                                pass
            except Exception as e:
                print(f'[电子信息柜] 读取目录失败: {e}')

        # 分页处理
        total_items = len(folders) + len(files)
        total_pages = (total_items + page_size - 1) // page_size if total_items > 0 else 1
        
        # 先合并，然后分页
        all_items = [{'type': 'folder', 'data': f} for f in folders] + [{'type': 'file', 'data': f} for f in files]
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        page_items = all_items[start_idx:end_idx]
        
        # 分离文件夹和文件
        paged_folders = [item['data'] for item in page_items if item['type'] == 'folder']
        paged_files = [item['data'] for item in page_items if item['type'] == 'file']
        
        # 获取一级文件夹列表（用于左侧导航）
        first_level_folders = []
        try:
            for item in os.listdir(CABINET_ROOT):
                item_path = os.path.join(CABINET_ROOT, item)
                if os.path.isdir(item_path):
                    first_level_folders.append({
                        'name': item,
                        'path': item
                    })
        except Exception as e:
            print(f'[电子信息柜] 读取一级目录失败: {e}')
        
        # 如果是搜索模式，返回的currentPath应该是一级文件夹（根目录）
        response_path = sub_path
        if keyword:
            # 搜索时，返回一级文件夹作为当前路径
            response_path = sub_path.split('/')[0] if sub_path and '/' in sub_path else sub_path
        
        return jsonify({
            'success': True,
            'currentPath': response_path,
            'firstLevelFolders': first_level_folders,
            'folders': paged_folders,
            'files': paged_files,
            'pagination': {
                'page': page,
                'pageSize': page_size,
                'total': total_items,
                'totalPages': total_pages
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'error': f'获取文件列表失败: {str(e)}'}), 500


@bp_cabinet.post('/folder/create')
@role_required('uploader', 'check_admin', 'mine_admin')
def create_folder():
    """创建文件夹"""
    user = current_user() or {}
    
    parent_path = (request.json.get('path') if request.is_json else request.form.get('path')) or ''
    folder_name = (request.json.get('name') if request.is_json else request.form.get('name')) or ''
    
    if not folder_name:
        return jsonify({'success': False, 'error': '缺少文件夹名称'}), 400
    
    # 清理文件夹名称（保留中文）
    folder_name = folder_name.strip()
    if not folder_name or '/' in folder_name or '\\' in folder_name:
        return jsonify({'success': False, 'error': '文件夹名称无效'}), 400
    
    try:
        # 构建文件夹路径
        parent_path = parent_path.strip('\\/')
        
        if parent_path:
            target_folder = os.path.join(CABINET_ROOT, parent_path, folder_name)
        else:
            target_folder = os.path.join(CABINET_ROOT, folder_name)
        
        # 检查文件夹是否已存在
        if os.path.exists(target_folder):
            return jsonify({'success': False, 'error': '文件夹已存在'}), 400
        
        # 创建文件夹
        os.makedirs(target_folder, exist_ok=True)
        
        return jsonify({
            'success': True,
            'message': '文件夹创建成功',
            'folderName': folder_name
        })
    except Exception as e:
        return jsonify({'success': False, 'error': f'创建文件夹失败: {str(e)}'}), 500


@bp_cabinet.post('/upload')
@role_required('uploader', 'check_admin', 'mine_admin')
def upload_file():
    """上传文件（通用接口）"""
    user = current_user() or {}
    
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': '文件名为空'}), 400
    
    # 获取子路径参数和描述，支持targetPath参数用于指定目标目录
    sub_path = request.form.get('targetPath') or request.form.get('path', '')
    sub_path = sub_path.strip('\\/')
    description = request.form.get('description', '').strip()
    overwrite = request.form.get('overwrite', 'false').lower() == 'true'  # 是否覆盖上传
    
    # 限制描述长度，避免超过数据库字段限制
    if description and len(description) > 800:
        description = description[:797] + '...'
    
    if not sub_path:
        return jsonify({'success': False, 'error': '必须指定上传文件夹'}), 400
    
    try:
        # 构建目标文件夹
        target_folder = os.path.join(CABINET_ROOT, sub_path)
        os.makedirs(target_folder, exist_ok=True)
        
        # 标准化路径，移除多余的斜杠和空格
        target_folder = os.path.normpath(target_folder)
        
        # 保留原始文件名（支持中文）
        original_filename = file.filename
        
        # 检测文件类型
        ext = original_filename.rsplit('.', 1)[1].lower() if '.' in original_filename else ''
        if ext in ALLOWED_VIDEO_EXTENSIONS:
            file_type = 'video'
        elif ext in ALLOWED_AUDIO_EXTENSIONS:
            file_type = 'audio'
        elif ext in ALLOWED_CAD_EXTENSIONS:
            file_type = 'cad'
        elif ext in ALLOWED_IMAGE_EXTENSIONS:
            file_type = 'image'
        elif ext in ALLOWED_FILE_EXTENSIONS:
            file_type = 'file'
        else:
            file_type = 'other'
        
        # 检查同一目录下是否存在同名文件
        # 标准化路径用于数据库查询（统一使用反斜杠，并转义用于LIKE查询）
        query_path = target_folder.replace('/', '\\')
        # MySQL LIKE中反斜杠是转义字符，需要双重转义：\ -> \\
        escaped_query_path = query_path.replace('\\', '\\\\')
        existing_files = query(
            '''SELECT id, file_name, file_path FROM cabinet_files 
               WHERE file_name=%s AND file_path LIKE %s AND is_deleted=0''',
            (original_filename, f'{escaped_query_path}\\\\%')
        )
        # 仅检查当前目录，忽略子目录的同名文件，避免误报
        target_folder_norm = os.path.normpath(target_folder)
        existing_files = [row for row in existing_files if os.path.dirname(os.path.normpath(row[2])) == target_folder_norm]
        
        if existing_files and not overwrite:
            # 发现重名文件，需要用户确认
            print(f'[电子信息柜-调试] 检测到重名文件，返回409状态码')
            return jsonify({
                'success': False,
                'error': 'duplicate_file',
                'message': f'文件 "{original_filename}" 已存在，是否覆盖？',
                'existingFileId': existing_files[0][0],
                'needConfirm': True
            }), 409  # 409 Conflict
        
        # 如果是覆盖上传且没有提供新描述，保留旧描述
        old_description = None
        if overwrite and existing_files:
            # 查询旧描述
            old_file_row = query(
                'SELECT description FROM cabinet_files WHERE id=%s',
                (existing_files[0][0],)
            )
            if old_file_row and old_file_row[0]:
                old_description = old_file_row[0][0]
            
            if description:
                print(f'[电子信息柜-覆盖] 使用新描述覆盖旧描述')
            else:
                print(f'[电子信息柜-覆盖] 未提供新描述，保留旧描述: {old_description[:50] if old_description else "无"}...')
        
        # 使用新描述，如果没有则使用旧描述
        final_description = description if description else old_description
        
        # 生成唯一文件名
        unique_filename = f"{uuid.uuid4().hex}_{datetime.now().strftime('%Y%m%d%H%M%S')}.{ext}"
        file_path = os.path.normpath(os.path.join(target_folder, unique_filename))
        
        # 保存文件
        file.save(file_path)
        file_size = os.path.getsize(file_path)
        
        # 如果是覆盖上传，删除旧文件
        if overwrite and existing_files:
            old_file_id, old_file_name, old_file_path = existing_files[0]
            try:
                # 删除旧的物理文件
                if os.path.exists(old_file_path):
                    os.remove(old_file_path)
                    print(f'[电子信息柜] 已删除旧文件: {old_file_path}')
                
                # 删除数据库记录
                execute('DELETE FROM cabinet_files WHERE id=%s', (old_file_id,))
                print(f'[电子信息柜] 已覆盖文件: {old_file_name}')
            except Exception as e:
                print(f'[电子信息柜] 删除旧文件失败: {e}')
        
        # 插入数据库记录
        execute(
            '''INSERT INTO cabinet_files (file_name, file_type, file_size, file_path, description, folder_type, 
               uploader_id, uploader_name, created_at) 
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())''',
            (original_filename, file_type, file_size, file_path, final_description if final_description else None, 
             sub_path.split('/')[0] if '/' in sub_path else sub_path, 
             user.get('id'), user.get('username'))
        )
        
        return jsonify({
            'success': True,
            'message': '文件上传成功' if not overwrite else '文件覆盖成功',
            'fileName': original_filename,
            'fileSize': file_size,
            'overwritten': overwrite
        })
    except Exception as e:
        return jsonify({'success': False, 'error': f'上传失败: {str(e)}'}), 500


@bp_cabinet.delete('/files/<int:file_id>')
@role_required('uploader', 'check_admin', 'mine_admin')
def delete_file(file_id):
    """删除文件（直接硬删除）"""
    user = current_user() or {}
    
    try:
        # 查询文件信息
        rows = query(
            'SELECT file_name, file_path FROM cabinet_files WHERE id=%s AND is_deleted=0',
            (file_id,)
        )
        
        if not rows:
            return jsonify({'success': False, 'error': '文件不存在'}), 404
        
        file_name, file_path = rows[0]
        
        # 物理删除文件
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                print(f'[电子信息柜] 已删除文件: {file_path}')
            except Exception as e:
                print(f'[电子信息柜] 删除文件失败: {e}')
        
        # 从数据库删除记录
        execute('DELETE FROM cabinet_files WHERE id=%s', (file_id,))
        
        return jsonify({'success': True, 'message': '文件删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': f'删除失败: {str(e)}'}), 500


@bp_cabinet.post('/folder/delete')
@role_required('uploader', 'check_admin', 'mine_admin')
def delete_folder():
    """删除文件夹（直接硬删除）"""
    user = current_user() or {}
    
    data = request.get_json() or {}
    folder_path = data.get('path', '').strip('\\/')
    
    if not folder_path:
        return jsonify({'success': False, 'error': '缺少文件夹路径'}), 400
    
    try:
        # 构建文件夹路径
        target_folder = os.path.join(CABINET_ROOT, folder_path)
        
        # 检查文件夹是否存在
        if not os.path.exists(target_folder) or not os.path.isdir(target_folder):
            return jsonify({'success': False, 'error': '文件夹不存在'}), 404
        
        # 删除该文件夹下所有文件的数据库记录
        try:
            # 标准化路径（统一使用反斜杠）
            folder_prefix = os.path.normpath(target_folder)
            # MySQL LIKE中反斜杠是转义字符，需要双重转义：\ -> \\
            escaped_folder = folder_prefix.replace('\\', '\\\\')
            # 匹配该文件夹及其所有子文件夹下的文件
            like_pattern = f'{escaped_folder}\\\\%'
            
            deleted_count = execute("DELETE FROM cabinet_files WHERE file_path LIKE %s", (like_pattern,))
            print(f'[电子信息柜] 已删除文件夹 {folder_path} 的 {deleted_count} 条数据库记录')
        except Exception as e:
            print(f'[电子信息柜] 删除文件夹数据库记录失败: {e}')
            import traceback
            traceback.print_exc()
        
        # 物理删除文件夹
        shutil.rmtree(target_folder)
        print(f'[电子信息柜] 已删除文件夹: {target_folder}')
        
        return jsonify({'success': True, 'message': '文件夹删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'error': f'删除失败: {str(e)}'}), 500

@bp_cabinet.get('/download/<int:file_id>')
@login_required
def download_file(file_id):
    """下载文件"""
    user = current_user() or {}
    role = user.get('role')
    
    try:
        from flask import send_file
        
        # 查询文件信息
        rows = query(
            'SELECT file_name, file_path FROM cabinet_files WHERE id=%s AND is_deleted=0',
            (file_id,)
        )
        
        if not rows:
            return jsonify({'success': False, 'error': '文件不存在'}), 404
        
        file_name, file_path = rows[0]
        
        if not os.path.exists(file_path):
            return jsonify({'success': False, 'error': '文件不存在于服务器'}), 404
        
        return send_file(file_path, as_attachment=True, download_name=file_name)
    except Exception as e:
        return jsonify({'success': False, 'error': f'下载失败: {str(e)}'}), 500


@bp_cabinet.get('/preview/<int:file_id>')
@login_required
def preview_file(file_id):
    """预览文件（在浏览器中直接打开，不下载）"""
    user = current_user() or {}
    
    try:
        from flask import send_file
        
        # 查询文件信息
        rows = query(
            'SELECT file_name, file_path FROM cabinet_files WHERE id=%s AND is_deleted=0',
            (file_id,)
        )
        
        if not rows:
            return jsonify({'success': False, 'error': '文件不存在'}), 404
        
        file_name, file_path = rows[0]
        
        if not os.path.exists(file_path):
            return jsonify({'success': False, 'error': '文件不存在于服务器'}), 404
        
        # as_attachment=False 表示在浏览器中预览，而不是下载
        return send_file(file_path, as_attachment=False, download_name=file_name)
    except Exception as e:
        return jsonify({'success': False, 'error': f'预览失败: {str(e)}'}), 500


@bp_cabinet.post('/file/rename')
@role_required('uploader', 'check_admin', 'mine_admin')
def rename_file():
    """重命名文件"""
    user = current_user() or {}
    
    data = request.get_json() or {}
    file_id = data.get('id')
    new_name = data.get('name', '').strip()
    
    if not file_id or not new_name:
        return jsonify({'success': False, 'error': '参数不完整'}), 400
        
    # 检查文件名合法性
    if '/' in new_name or '\\' in new_name:
        return jsonify({'success': False, 'error': '文件名包含非法字符'}), 400
        
    try:
        # 查询文件信息
        rows = query(
            'SELECT file_name, file_path FROM cabinet_files WHERE id=%s AND is_deleted=0',
            (file_id,)
        )
        
        if not rows:
            return jsonify({'success': False, 'error': '文件不存在'}), 404
            
        old_name, old_path = rows[0]
        
        # 保持扩展名
        old_ext = old_name.rsplit('.', 1)[1] if '.' in old_name else ''
        new_ext = new_name.rsplit('.', 1)[1] if '.' in new_name else ''
        
        # 如果新名字没有扩展名，自动补全
        if not new_ext and old_ext:
            new_name = f"{new_name}.{old_ext}"
        
        # 构建新路径
        folder_path = os.path.dirname(old_path)
        new_path = os.path.join(folder_path, new_name)
        
        if os.path.exists(new_path):
             return jsonify({'success': False, 'error': '文件名已存在'}), 400
             
        # 重命名文件
        os.rename(old_path, new_path)
        
        # 更新数据库
        execute(
            'UPDATE cabinet_files SET file_name=%s, file_path=%s WHERE id=%s',
            (new_name, new_path, file_id)
        )
        
        return jsonify({'success': True, 'message': '重命名成功'})
        
    except Exception as e:
        return jsonify({'success': False, 'error': f'重命名失败: {str(e)}'}), 500


@bp_cabinet.post('/folder/rename')
@role_required('uploader', 'check_admin', 'mine_admin')
def rename_folder():
    """重命名文件夹"""
    user = current_user() or {}
    
    data = request.get_json() or {}
    path = data.get('path', '').strip('\\/')
    new_name = data.get('name', '').strip()
    
    if not path or not new_name:
        return jsonify({'success': False, 'error': '参数不完整'}), 400
        
    if '/' in new_name or '\\' in new_name:
        return jsonify({'success': False, 'error': '文件夹名包含非法字符'}), 400
        
    try:
        # 构建旧路径
        old_full_path = os.path.join(CABINET_ROOT, path)
        
        if not os.path.exists(old_full_path) or not os.path.isdir(old_full_path):
            return jsonify({'success': False, 'error': '文件夹不存在'}), 404
            
        # 构建新路径
        parent_dir = os.path.dirname(old_full_path)
        new_full_path = os.path.join(parent_dir, new_name)
        
        if os.path.exists(new_full_path):
            return jsonify({'success': False, 'error': '文件夹已存在'}), 400
            
        # 重命名文件夹
        os.rename(old_full_path, new_full_path)
        
        # 更新数据库中该文件夹下所有文件的路径
        # 标准化旧路径
        old_path_normalized = os.path.normpath(old_full_path)
        new_path_normalized = os.path.normpath(new_full_path)
        
        # MySQL LIKE中反斜杠是转义字符，需要双重转义：\ -> \\
        old_path_escaped = old_path_normalized.replace('\\', '\\\\')
        old_path_pattern = f'{old_path_escaped}\\\\%'
        
        # 获取受影响的文件
        files = query("SELECT id, file_path FROM cabinet_files WHERE file_path LIKE %s", (old_path_pattern,))
        
        updated_count = 0
        for file_id, file_path in files:
            # 标准化文件路径
            file_path_normalized = os.path.normpath(file_path)
            # 替换路径前缀
            if file_path_normalized.startswith(old_path_normalized):
                rel_path = file_path_normalized[len(old_path_normalized):]
                new_file_path = new_path_normalized + rel_path
                execute('UPDATE cabinet_files SET file_path=%s WHERE id=%s', (new_file_path, file_id))
                updated_count += 1
        
        print(f'[电子信息柜] 文件夹重命名完成: {path} -> {new_name}，更新了 {updated_count} 个文件路径')
        return jsonify({'success': True, 'message': '重命名成功'})
        
    except Exception as e:
        return jsonify({'success': False, 'error': f'重命名失败: {str(e)}'}), 500


@bp_cabinet.post('/recommend-folder')
@role_required('uploader', 'check_admin', 'mine_admin')
def recommend_folder():
    """推荐上传目录 - 每个文件独立推荐（仿照检查文件逻辑）"""
    user = current_user() or {}
    
    # 接收所有文件
    files = request.files.getlist('files') if 'files' in request.files else []
    # 接收每个文件的独立描述（JSON数组）
    descriptions_json = request.form.get('descriptions', '[]').strip()
    try:
        descriptions = json.loads(descriptions_json)
    except:
        descriptions = []
    
    current_folder = request.form.get('currentFolder', '').strip('\\/')
    
    if not files:
        return jsonify({'success': False, 'error': '未提供文件'}), 400
    
    file_plans = []  # 每个文件的独立计划
    
    try:
        # 创建临时文件夹
        from sys.config import TMP_UPLOAD_FOLDER
        os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
        
        # 导入相似度计算服务
        import sys as sys_module
        sys_module.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
        from services.fs_service import calculate_similarity, sanitize_name
        from services.cabinet_ai_service import semantic_folder_match
        
        # 阈值常量（bge-small-zh-v1.5 语义相似度：0.75+高度相关，0.55-0.75中等相关，0.35-0.55弱相关）
        CONTENT_EXTRACT_THRESHOLD = 0.4  # 触发内容提取的阈值
        FINAL_THRESHOLD = 0.2            # 兜底阈值（低于此使用默认目录）
        
        # 收集所有叶子目录（没有子文件夹的目录）
        all_folders = []
        
        def collect_leaf_folders(root_path, base_path=''):
            """递归收集所有叶子目录"""
            try:
                has_subfolder = False
                for item in os.listdir(root_path):
                    item_path = os.path.join(root_path, item)
                    if os.path.isdir(item_path):
                        has_subfolder = True
                        rel_path = os.path.join(base_path, item) if base_path else item
                        collect_leaf_folders(item_path, rel_path)
                
                # 如果没有子文件夹，则当前目录是叶子目录
                if not has_subfolder and base_path:
                    all_folders.append({
                        'path': base_path.replace('\\', '/'),
                        'full_path': root_path,
                        'displayName': ' > '.join([p for p in base_path.replace('\\', '/').split('/') if p])
                    })
            except Exception as e:
                print(f'[推荐目录] 读取目录失败 {root_path}: {e}')
        
        collect_leaf_folders(CABINET_ROOT)
        
        # 语义匹配目录（优先使用）
        def calculate_folder_similarity_semantic(candidate_text, folders):
            """使用语义模型计算目录相似度"""
            results = semantic_folder_match(candidate_text, folders, top_k=None)
            if results:
                return results
            # 回退到传统匹配
            return calculate_folder_similarity_fallback(candidate_text, folders)
        
        # 传统匹配（回退方案）
        def calculate_folder_similarity_fallback(candidate_text, folders):
            import re
            candidate_numbers = re.findall(r'\d+', candidate_text)
            
            results = []
            for folder in folders:
                rel_path = folder['path']
                path_parts = [p for p in rel_path.split('/') if p]
                path_text = ' '.join([sanitize_name(p) for p in path_parts])
                last_folder_name = sanitize_name(path_parts[-1]) if path_parts else ''
                
                score = 0.0
                
                # 完全包含匹配
                if candidate_text.lower() in path_text.lower():
                    score = 1.0
                else:
                    # 基础序列相似度（主要匹配）
                    base_score = calculate_similarity(candidate_text, path_text)
                    score = base_score
                    
                    # 数字匹配作为加分项（仅当基础相似度 > 0.15 时才考虑数字加分）
                    if base_score > 0.15 and candidate_numbers:
                        folder_numbers = re.findall(r'\d+', path_text)
                        last_folder_numbers = re.findall(r'\d+', last_folder_name)
                        if folder_numbers:
                            matching_numbers = [n for n in candidate_numbers if n in folder_numbers]
                            if matching_numbers:
                                number_match_ratio = len(matching_numbers) / len(candidate_numbers)
                                # 数字匹配作为加分，最多加0.2分
                                if any(n in last_folder_numbers for n in matching_numbers):
                                    score = min(1.0, score + number_match_ratio * 0.2)
                                else:
                                    score = min(1.0, score + number_match_ratio * 0.1)
                
                results.append({
                    'path': rel_path,
                    'full_path': folder['full_path'],
                    'displayName': folder['displayName'],
                    'score': round(score, 3)
                })
            
            results.sort(key=lambda x: x['score'], reverse=True)
            return results
        
        # 使用语义匹配作为主要方法
        calculate_folder_similarity = calculate_folder_similarity_semantic
        
        # 遍历每个文件，独立处理
        for idx, file in enumerate(files):
            original_filename = file.filename
            base_name = os.path.splitext(original_filename)[0]
            ext = original_filename.rsplit('.', 1)[1].lower() if '.' in original_filename else ''
            
            # 获取该文件对应的描述
            description = descriptions[idx] if idx < len(descriptions) else ''
            description = description.strip() if description else ''
            
            # 保存临时文件
            temp_id = uuid.uuid4().hex
            temp_filename = f"temp_upload_{temp_id}.{ext}" if ext else f"temp_upload_{temp_id}"
            temp_path = os.path.join(TMP_UPLOAD_FOLDER, temp_filename)
            file.save(temp_path)
            print(f'[推荐目录] 已保存临时文件: {original_filename} -> {temp_path}')
            
            # 第一阶段：基于文件名匹配
            filename_candidate = sanitize_name(base_name)
            print(f'[推荐目录] 处理文件: {original_filename}, 候选文本: {filename_candidate}, 描述: {description[:50] if description else "无"}')
            
            folder_scores = calculate_folder_similarity(filename_candidate, all_folders)
            max_score = folder_scores[0]['score'] if folder_scores else 0
            
            # 第二阶段：如果文件名匹配 < 阈值 且有描述，直接用描述匹配
            if max_score < CONTENT_EXTRACT_THRESHOLD and description:
                print(f'[推荐目录] 文件名匹配度 {max_score} < {CONTENT_EXTRACT_THRESHOLD}，使用描述匹配')
                # 截取前200字符避免长文本稀释关键信息
                desc_for_matching = description[:200] if len(description) > 200 else description
                desc_candidate = sanitize_name(desc_for_matching)
                print(f'[推荐目录] 描述长度: {len(description)}, 用于匹配: {len(desc_for_matching)} 字符')
                folder_scores = calculate_folder_similarity(desc_candidate, all_folders)
                max_score = folder_scores[0]['score'] if folder_scores else 0
            
            # 第三阶段：如果还是 < 阈值 且没有描述，尝试内容提取
            content_extracted = False
            generated_desc = ''
            
            if max_score < CONTENT_EXTRACT_THRESHOLD and not description:
                print(f'[推荐目录] 匹配度 {max_score} < {CONTENT_EXTRACT_THRESHOLD}，尝试内容提取')
                
                if ext in {'jpg', 'jpeg', 'png', 'gif', 'mp4', 'avi', 'mp3', 'wav', 'doc', 'docx', 'pdf', 'xls', 'xlsx', 'txt'}:
                    try:
                        from services.cabinet_ai_service import (
                            generate_image_description,
                            generate_video_description,
                            generate_audio_description,
                            generate_document_description,
                        )
                        
                        if ext in {'jpg', 'jpeg', 'png', 'gif'}:
                            generated_desc = generate_image_description(temp_path)
                        elif ext in {'mp4', 'avi'}:
                            generated_desc = generate_video_description(temp_path)
                        elif ext in {'mp3', 'wav'}:
                            generated_desc = generate_audio_description(temp_path)
                        elif ext in {'doc', 'docx', 'pdf', 'xls', 'xlsx', 'txt'}:
                            generated_desc = generate_document_description(temp_path, original_filename)
                        
                        if generated_desc:
                            content_extracted = True
                            # 截取前200字符避免长文本稀释关键信息
                            content_for_matching = generated_desc[:200] if len(generated_desc) > 200 else generated_desc
                            content_candidate = sanitize_name(content_for_matching)
                            print(f'[推荐目录] AI生成描述: {generated_desc[:80]}...')
                            print(f'[推荐目录] 描述长度: {len(generated_desc)}, 用于匹配: {len(content_for_matching)} 字符')
                            folder_scores = calculate_folder_similarity(content_candidate, all_folders)
                            max_score = folder_scores[0]['score'] if folder_scores else 0
                    except Exception as e:
                        print(f'[推荐目录] 内容提取失败: {e}')
            
            # 选择最佳目录（all_folders 已经是叶子目录）
            warning_message = None
            if folder_scores and folder_scores[0]['score'] >= FINAL_THRESHOLD:
                suggested_path = folder_scores[0]['path']
                similarity_score = folder_scores[0]['score']
            elif current_folder:
                suggested_path = current_folder
                similarity_score = 0
                warning_message = f"未找到高相似度目录（最高: {max_score:.2f}），已使用当前目录"
            else:
                suggested_path = all_folders[0]['path'] if all_folders else ''
                similarity_score = 0
                warning_message = f"未找到高相似度目录（最高: {max_score:.2f}），请手动选择"
            
            print(f'[推荐目录] 推荐: {suggested_path} (分数: {similarity_score})')
            
            # 生成该文件的计划
            file_plan = {
                'temp_id': temp_id,
                'temp_path': temp_path,
                'original_name': original_filename,
                'ext': ext,
                'suggested_path': suggested_path,
                'similarity_score': similarity_score,
                'content_extracted': content_extracted,
                'generated_description': generated_desc,
                'warning': warning_message
            }
            file_plans.append(file_plan)
        
        # 返回所有文件夹供用户选择
        all_folders_list = [{'path': f['path'], 'displayName': f['displayName']} for f in all_folders]
        
        return jsonify({
            'success': True,
            'filePlans': file_plans,  # 每个文件的独立计划
            'allFolders': all_folders_list,
            'currentFolder': current_folder
        })
    
    except Exception as e:
        print(f"目录推荐失败: {str(e)}")
        import traceback
        traceback.print_exc()
        # 发生错误时清理临时文件
        for plan in file_plans:
            if os.path.exists(plan.get('temp_path', '')):
                try:
                    os.remove(plan['temp_path'])
                except:
                    pass
        return jsonify({'success': False, 'error': f'推荐失败: {str(e)}'}), 500


@bp_cabinet.post('/confirm-upload')
@role_required('uploader', 'check_admin', 'mine_admin')
def confirm_upload():
    """确认上传：将单个临时文件移动到目标目录"""
    user = current_user() or {}
    
    data = request.get_json() or {}
    temp_file_info = data.get('tempFile', {})  # 单个文件
    target_path = data.get('targetPath', '').strip('\\/')
    description = data.get('description', '').strip()
    overwrite = data.get('overwrite', False)
    
    if not temp_file_info:
        return jsonify({'success': False, 'error': '未提供临时文件信息'}), 400
    
    if not target_path:
        return jsonify({'success': False, 'error': '未指定目标路径'}), 400
    
    temp_path = temp_file_info.get('temp_path')
    original_name = temp_file_info.get('original_name')
    ext = temp_file_info.get('ext')
    
    if not temp_path or not os.path.exists(temp_path):
        return jsonify({'success': False, 'error': '临时文件不存在'}), 404
    
    try:
        # 创建目标目录
        full_target_path = os.path.join(CABINET_ROOT, target_path)
        os.makedirs(full_target_path, exist_ok=True)
        
        # 检查同一目录下是否存在同名文件
        query_path = full_target_path.replace('/', '\\')
        escaped_query_path = query_path.replace('\\', '\\\\')
        existing_files = query(
            '''SELECT id, file_name, file_path FROM cabinet_files 
               WHERE file_name=%s AND file_path LIKE %s AND is_deleted=0''',
            (original_name, f'{escaped_query_path}\\\\%')
        )
        # 仅检查当前目录，忽略子目录的同名文件，避免误报
        full_target_path_norm = os.path.normpath(full_target_path)
        existing_files = [row for row in existing_files if os.path.dirname(os.path.normpath(row[2])) == full_target_path_norm]
        
        if existing_files and not overwrite:
            # 发现重名文件，返回409让前端确认
            print(f'[确认上传] 检测到重名文件: {original_name}')
            return jsonify({
                'success': False,
                'error': 'duplicate_file',
                'message': f'文件 "{original_name}" 已存在，是否覆盖？',
                'existingFileId': existing_files[0][0],
                'needConfirm': True
            }), 409
        
        # 如果是覆盖模式，处理描述字段
        old_description = None
        if overwrite and existing_files:
            # 查询旧描述
            old_file_row = query(
                'SELECT description FROM cabinet_files WHERE id=%s',
                (existing_files[0][0],)
            )
            if old_file_row and old_file_row[0]:
                old_description = old_file_row[0][0]
            
            if description:
                print(f'[确认上传-覆盖] 使用新描述覆盖旧描述')
            else:
                print(f'[确认上传-覆盖] 未提供新描述，保留旧描述: {old_description[:50] if old_description else "无"}...')
        
        # 使用新描述，如果没有则使用旧描述
        final_description = description if description else old_description
        
        # 如果是覆盖模式，删除旧文件
        if overwrite and existing_files:
            old_file_id, old_file_name, old_file_path = existing_files[0]
            try:
                if os.path.exists(old_file_path):
                    os.remove(old_file_path)
                    print(f'[确认上传] 已删除旧文件: {old_file_path}')
                execute('DELETE FROM cabinet_files WHERE id=%s', (old_file_id,))
                print(f'[确认上传] 已覆盖文件: {old_file_name}')
            except Exception as e:
                print(f'[确认上传] 删除旧文件失败: {e}')
        
        # 文件类型映射
        file_type_mapping = {
            'mp4': 'video', 'avi': 'video',
            'mp3': 'audio', 'wav': 'audio',
            'dwg': 'cad', 'dxf': 'cad',
            'jpg': 'image', 'jpeg': 'image', 'png': 'image', 'gif': 'image',
            'doc': 'file', 'docx': 'file', 'pdf': 'file', 'txt': 'file',
            'xls': 'file', 'xlsx': 'file'
        }
        
        # 生成唯一文件名
        unique_filename = f"{uuid.uuid4().hex}_{datetime.now().strftime('%Y%m%d%H%M%S')}.{ext}"
        final_path = os.path.normpath(os.path.join(full_target_path, unique_filename))
        
        # 移动文件
        shutil.move(temp_path, final_path)
        
        # 插入数据库记录
        execute('''
            INSERT INTO cabinet_files (file_name, file_type, file_size, file_path, description, folder_type,
                                      uploader_id, uploader_name, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ''', (
            original_name,
            file_type_mapping.get(ext, 'other'),
            os.path.getsize(final_path),
            final_path,
            final_description if final_description else None,
            target_path.split('/')[0] if '/' in target_path else target_path,
            user.get('id'),
            user.get('username')
        ))
        
        print(f'[确认上传] 成功: {original_name} -> {final_path}')
        
        return jsonify({
            'success': True,
            'message': '文件上传成功',
            'fileName': original_name,
            'overwritten': overwrite
        })
        
    except Exception as e:
        print(f"确认上传失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'确认上传失败: {str(e)}'}), 500


@bp_cabinet.post('/delete-temp-file')
@role_required('uploader', 'check_admin', 'mine_admin')
def delete_temp_file():
    """删除临时文件（用于跳过上传）"""
    try:
        data = request.get_json()
        temp_file_info = data.get('tempFile')
        
        if not temp_file_info:
            return jsonify({'success': False, 'error': '缺少临时文件信息'}), 400
        
        temp_path = temp_file_info.get('temp_path')
        if not temp_path or not os.path.exists(temp_path):
            return jsonify({'success': False, 'error': '临时文件不存在'}), 404
        
        # 删除临时文件
        os.remove(temp_path)
        print(f'[删除临时文件] 已删除: {temp_path}')
        
        return jsonify({
            'success': True,
            'message': '临时文件已删除'
        })
        
    except Exception as e:
        print(f"删除临时文件失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'删除临时文件失败: {str(e)}'}), 500


@bp_cabinet.post('/generate-description')
@role_required('uploader', 'check_admin', 'mine_admin')
def generate_file_description():
    """生成文件描述（AI）- 支持批量"""
    user = current_user() or {}
    
    # 支持单个文件和多个文件
    files = request.files.getlist('files') if 'files' in request.files else []
    if not files and 'file' in request.files:
        files = [request.files['file']]
    
    if not files:
        return jsonify({'success': False, 'error': '未上传文件'}), 400
    
    file_type = request.form.get('fileType', '').strip().lower()
    is_batch = request.form.get('isBatch', 'false').lower() == 'true'
    
    # 统一文档类型
    doc_exts = {'doc', 'docx', 'pdf', 'xls', 'xlsx', 'txt', 'document'}
    if file_type in doc_exts:
        file_type = 'document'
    
    if file_type not in ['video', 'image', 'audio', 'document', 'mixed']:
        return jsonify({'success': False, 'error': '不支持的文件类型'}), 400
    
    temp_file_paths = []
    original_filenames = []  # 保存原始文件名
    file_exts = []  # 保存文件扩展名
    
    # 文件扩展名到类型的映射
    ext_to_type = {
        'jpg': 'image', 'jpeg': 'image', 'png': 'image', 'gif': 'image',
        'mp4': 'video', 'avi': 'video',
        'mp3': 'audio', 'wav': 'audio',
        'doc': 'document', 'docx': 'document', 'pdf': 'document', 
        'txt': 'document', 'xls': 'document', 'xlsx': 'document',
        'dwg': 'cad', 'dxf': 'cad'
    }
    
    try:
        # 创建临时文件夹
        from sys.config import TMP_UPLOAD_FOLDER
        os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
        
        # 处理所有文件（不限制数量）
        files_to_process = files
        
        # 保存临时文件
        for file in files_to_process:
            if file.filename:
                ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else 'tmp'
                temp_path = os.path.join(TMP_UPLOAD_FOLDER, f'temp_ai_{uuid.uuid4().hex}.{ext}')
                file.save(temp_path)
                temp_file_paths.append(temp_path)
                original_filenames.append(file.filename)  # 记录原始文件名
                file_exts.append(ext)
        
        if not temp_file_paths:
            return jsonify({'success': False, 'error': '没有有效的文件'}), 400
        
        # 导入AI服务
        import sys as sys_module
        sys_module.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
        from services.cabinet_ai_service import (
            generate_image_description,
            generate_video_description,
            generate_audio_description,
            generate_document_description,
        )
        
        # 每个文件单独生成描述
        descriptions = []
        for i, temp_file_path in enumerate(temp_file_paths):
            ext = file_exts[i]
            original_filename = original_filenames[i] if i < len(original_filenames) else None
            detected_type = ext_to_type.get(ext, 'unknown')
            
            try:
                if detected_type == 'image':
                    desc = generate_image_description(temp_file_path)
                elif detected_type == 'video':
                    desc = generate_video_description(temp_file_path)
                elif detected_type == 'audio':
                    desc = generate_audio_description(temp_file_path)
                elif detected_type == 'document':
                    desc = generate_document_description(temp_file_path, original_filename)
                else:
                    # CAD等不支持AI描述的类型，使用文件名
                    desc = f"文件：{original_filename}" if original_filename else ''
                
                if desc:
                    descriptions.append(desc)
                    print(f'[AI描述] 文件 {original_filename} ({detected_type}): {desc[:50]}...')
            except Exception as e:
                print(f'[AI描述] 文件 {original_filename} 描述生成失败: {e}')
        
        # 合并所有描述
        description = '\n'.join(descriptions) if descriptions else ''
        
        # 限制描述长度
        if len(description) > 800:
            description = description[:797] + "..."
        
        return jsonify({
            'success': True,
            'description': description,
            'filesProcessed': len(temp_file_paths)
        })
    
    except Exception as e:
        print(f"AI描述生成失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f'AI处理失败: {str(e)}'}), 500
    
    finally:
        # 清理所有临时文件
        for temp_path in temp_file_paths:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except:
                    pass
