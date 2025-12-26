import os
import re
import uuid
from io import BytesIO
from typing import List, Dict, TYPE_CHECKING

from sys.config import BASE_CHECK_PATH, TMP_UPLOAD_FOLDER, ALLOWED_ARCHIVE_EXTENSIONS

# 类型检查时导入，运行时不导入（避免循环依赖）
if TYPE_CHECKING:
    from sys.services.permission_service import Permission
from sys.services.fs_service import (
    sanitize_name, allowed_file, get_path_structure, get_leaf_folders,
    calculate_similarity, calculate_hierarchical_similarity, parse_date, 
    extract_date_from_filename, normalize_name_without_date,
    extract_pdf_title, extract_word_title
)

# 导入语义匹配（用于目录推荐）
try:
    from services.cabinet_ai_service import semantic_folder_match, get_embedding_model
except Exception:
    semantic_folder_match = None
    get_embedding_model = None

# 延迟导入 Permission 以避免循环依赖
def get_permission_class():
    from sys.services.permission_service import Permission
    return Permission

# 模型导入：优先使用 ai_service，若不可用则回退到其他路径
try:
    from sys.services.ai_service import get_qwen25vl_model  # type: ignore
except Exception:
    get_qwen25vl_model = None  # type: ignore
    try:
        from ai_models import get_qwen25vl_model  # type: ignore
    except Exception:
        try:
            from src.ai_models import get_qwen25vl_model  # type: ignore
        except Exception:
            try:
                from test.ai_models import get_qwen25vl_model  # type: ignore
            except Exception:
                get_qwen25vl_model = None  # type: ignore

# PIL 导入保护，避免缺少依赖导致模块加载失败
try:
    from PIL import Image  # type: ignore
except Exception:
    Image = None  # type: ignore

def extract_info_from_images(image_files: List) -> Dict[str, List[str]]:
    """模仿 test/test.py：从前两张图片中提取设备名称、检验日期、大标题、矿井名称。
    返回字典各项为去重后的字符串列表。
    """
    info = {
        'device_names': [],
        'inspection_dates': [],
        'main_titles': [],
        'mine_names': []
    }
    if not image_files or not get_qwen25vl_model or not Image:
        return info
    try:
        processor, model = get_qwen25vl_model()
        for img_file in image_files[:2]:
            try:
                # 安全读取：不破坏后续 save()
                try:
                    img_file.stream.seek(0)
                except Exception:
                    pass
                data = img_file.stream.read()
                img = Image.open(BytesIO(data))
                try:
                    img_file.stream.seek(0)
                except Exception:
                    pass

                prompt = (
                    "请图片中取以下信息：1.设备(或产品)名称 2.检验日期（如果有） 3.大标题名称（图片最上方的两行字） 4.委托单位括号中的矿井名称（如（西部井））。"
                    "日期输出为（年.月.日，如25.1.31）形式，只输出JSON格式结果，不要其他内容。"
                )
                messages = [{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
                text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
                inputs = processor(text=[text], images=[img], return_tensors="pt").to(model.device)
                outputs = model.generate(**inputs, max_new_tokens=200, do_sample=True, temperature=0.7)
                generated = processor.batch_decode(outputs, skip_special_tokens=True)[0]

                # 解析 JSON；失败则使用正则粗提取
                try:
                    import json
                    try:
                        result = json.loads(generated)
                    except Exception:
                        s = generated.find('{')
                        e = generated.rfind('}') + 1
                        result = json.loads(generated[s:e]) if s != -1 and e != 0 else {}

                    def alias_get(obj, keys):
                        for k in keys:
                            if k in obj:
                                return obj.get(k)
                        return None

                    device = alias_get(result, [
                        "设备(或产品)名称","设备或产品名称","设备名称","设备","产品名称","产品","1.设备(或产品)名称","1.设备（或产品）名称"
                    ])
                    if device:
                        if isinstance(device, list):
                            info['device_names'].extend([str(d).strip() for d in device if d is not None])
                        else:
                            info['device_names'].append(str(device).strip())

                    inspection_date = alias_get(result, [
                        "检验日期","检验日期（如果有）","2.检验日期（如果有）","日期"
                    ])
                    if inspection_date:
                        if isinstance(inspection_date, list):
                            info['inspection_dates'].extend([str(d).strip() for d in inspection_date if d is not None])
                        else:
                            info['inspection_dates'].append(str(inspection_date).strip())

                    main_title = alias_get(result, [
                        "大标题名称","3.大标题名称","标题","主标题"
                    ])
                    if main_title:
                        if isinstance(main_title, list):
                            info['main_titles'].extend([str(t).strip() for t in main_title if t is not None])
                        else:
                            info['main_titles'].append(str(main_title).strip())

                    mine_name = alias_get(result, [
                        "委托单位括号中的矿井名称","委托单位括号中的矿井名称（如（西部井））","4.委托单位括号中的矿井名称（如（西部井））"
                    ])
                    if mine_name:
                        if isinstance(mine_name, list):
                            cleaned = [str(m).strip('()（）').strip() for m in mine_name if m is not None]
                            info['mine_names'].extend(cleaned)
                        else:
                            info['mine_names'].append(str(mine_name).strip('()（）').strip())
                except Exception:
                    m = re.search(r'[\(（](.*?)[\)）]', generated)
                    if m:
                        info['mine_names'].append(m.group(1))
                    d = re.search(r'(\d{4}年\d{1,2}月\d{1,2}日|\d{4}\.\d{1,2}\.\d{1,2})', generated)
                    if d:
                        info['inspection_dates'].append(d.group(1))
            except Exception:
                continue

        # 去重并限制字符数
        info = {
            k: [str(x).strip()[:30] for x in list(set([str(y).strip() for y in v if y is not None]))]
            for k, v in info.items()
        }
        return info
    except Exception:
        return info


def _infer_path_info(path: str):
    """从绝对路径推断矿区/类别/检查名称（按 CHECKLIST/BASE 路径层级）。"""
    try:
        rel = os.path.relpath(path, BASE_CHECK_PATH)
    except Exception:
        return None, None, None
    parts = [p for p in rel.split(os.sep) if p]
    mine = category = check = None
    if not parts:
        return None, None, None
    if '检查' in (parts[0] or ''):
        mine = parts[1] if len(parts) > 1 else None
        category = parts[2] if len(parts) > 2 else None
        check = parts[3] if len(parts) > 3 else None
    else:
        mine = parts[0]
        category = parts[1] if len(parts) > 1 else None
        check = parts[2] if len(parts) > 2 else None
    return sanitize_name(mine) if mine else None, sanitize_name(category) if category else None, sanitize_name(check) if check else None


def _mine_allowed(perm: 'Permission', user: dict, mine: str | None) -> bool:
    if perm.is_admin():
        return True
    if not mine:
        return False
    if perm.is_mine_admin():
        return mine in (user.get('mines') or [])
    checks = user.get('checks') or []
    return any((ck.get('mine') or '').strip() == mine for ck in checks)


def _leaf_allowed(perm: 'Permission', user: dict, leaf_path: str) -> bool:
    if perm.is_admin():
        return True
    mine, category, check = _infer_path_info(leaf_path)
    if perm.is_mine_admin():
        return mine in (user.get('mines') or [])
    checks = user.get('checks') or []
    for ck in checks:
        ck_mine = (ck.get('mine') or '').strip()
        ck_category = (ck.get('category') or '').strip()
        ck_check = (ck.get('check') or '').strip()
        if ck_mine != (mine or ''):
            continue
        if category and ck_category and ck_category != category:
            continue
        if check and ck_check and ck_check != check:
            continue
        return True
    return False


def semantic_match_leafs(candidate_text: str, leafs: list, base_path: str = None) -> list:
    """
    使用语义模型匹配叶子目录
    
    Args:
        candidate_text: 文件名/提取内容
        leafs: 叶子目录列表 [{'path': '...', 'name': '...'}]
        base_path: 基础路径（用于计算相对路径）
    
    Returns:
        排序后的匹配结果 [(leaf, score), ...]
    """
    if not semantic_folder_match or not candidate_text or not leafs:
        return None
    
    base = base_path or BASE_CHECK_PATH
    
    # 准备目录信息
    folders = []
    for leaf in leafs:
        leaf_path = leaf.get('path', '')
        try:
            rel_path = os.path.relpath(leaf_path, base)
        except:
            rel_path = leaf_path
        
        # 构建 displayName
        parts = [p for p in rel_path.replace('\\', '/').split('/') if p]
        display_name = ' > '.join(parts) if parts else rel_path
        
        folders.append({
            'path': rel_path.replace('\\', '/'),
            'full_path': leaf_path,
            'displayName': display_name,
            'leaf': leaf  # 保留原始 leaf 对象
        })
    
    # 调用语义匹配
    results = semantic_folder_match(candidate_text, folders, top_k=None)
    
    if results:
        # 转换为 (leaf, score) 格式
        matched = []
        for r in results:
            # 找到对应的原始 leaf
            for f in folders:
                if f['path'] == r['path']:
                    matched.append((f['leaf'], r['score']))
                    break
        return matched
    
    return None


def handle_archive_upload(files: List, user: dict | None = None) -> dict:
    """优化的归档流程（单文件独立处理）：
    1. 收集有权限的叶子目录
    2. 对每个文件单独处理：
       - 文件名初步匹配（阈值0.3）
       - 检测"检查"关键词决定是否提取内容
       - 日期提取（优先文件名，否则从内容提取）
       - 矿井名提取（从文件名或内容）
       - 层级分段匹配（优先语义匹配）
       - 兜底方案（阈值0.05 + 警告提示）
    3. 返回每个文件的独立归档计划
    """
    if not files:
        return {'success': False, 'error': '没有选择文件'}
    for f in files:
        if not allowed_file(f.filename, ALLOWED_ARCHIVE_EXTENSIONS):
            return {'success': False, 'error': f'文件类型不允许: {f.filename}'}

    user = user or {}
    Permission = get_permission_class()
    perm = Permission(user)

    # 步骤1: 收集有权限的叶子目录（所有文件共享）
    all_roots = []
    for item in os.listdir(BASE_CHECK_PATH):
        item_path = os.path.join(BASE_CHECK_PATH, item)
        if os.path.isdir(item_path):
            if not _mine_allowed(perm, user, sanitize_name(item)):
                continue
            structure = get_path_structure(item_path)
            all_roots.append({
                'name': item,
                'path': item_path,
                'subfolders': structure['folders'],
                'files': structure['files']
            })

    all_leafs = [leaf for leaf in get_leaf_folders(all_roots) if _leaf_allowed(perm, user, leaf.get('path'))]
    if not all_leafs:
        return {'success': False, 'error': '未找到有权限的归档目录，请联系管理员分配检查权限'}

    # 常量（bge-small-zh-v1.5 语义相似度参考：0.75+高度相关，0.55-0.75中等相关，0.35-0.55弱相关）
    INITIAL_THRESHOLD = 0.4   # 触发内容提取的阈值
    FINAL_THRESHOLD = 0.2     # 兜底阈值（低于此使用默认目录）
    MINE_THRESHOLD = 0.9      # 矿区名匹配阈值（需要高精度）
    
    os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
    
    # 步骤2: 遍历每个文件，独立处理
    file_plans = []
    
    for file_obj in files:
        print(f"\n处理文件: {file_obj.filename}")
        
        orig_filename = file_obj.filename
        base_name, ext = os.path.splitext(orig_filename)
        
        # 2.1 文件名初步匹配（优先语义匹配）
        initial_best_leaf = None
        initial_best_score = 0.0
        
        # 尝试语义匹配
        semantic_results = semantic_match_leafs(base_name, all_leafs, BASE_CHECK_PATH)
        if semantic_results:
            initial_best_leaf, initial_best_score = semantic_results[0]
            print(f"  [语义匹配] 文件名初步匹配: {initial_best_score:.3f}")
        else:
            # 回退到传统匹配
            for leaf in all_leafs:
                score, _ = calculate_hierarchical_similarity(base_name, leaf['path'])
                if score > initial_best_score:
                    initial_best_score = score
                    initial_best_leaf = leaf
            print(f"  [传统匹配] 文件名初步匹配: {initial_best_score:.3f}")
        
        # 2.2 从文件名提取矿井名
        coal_mine = None
        m = re.search(r'[（(](.*?)[）)]', orig_filename)
        if m:
            coal_mine = m.group(1)
        
        # 2.3 判断是否需要内容提取（不再跳过"检查"关键词）
        need_content_extraction = initial_best_score < INITIAL_THRESHOLD
        if need_content_extraction:
            print(f"  文件名匹配度 {initial_best_score:.2f} < {INITIAL_THRESHOLD}，触发内容提取")
        else:
            print(f"  文件名匹配度 {initial_best_score:.2f} >= {INITIAL_THRESHOLD}，无需内容提取")
        
        extracted_content = ""
        extracted_date = None
        
        # 2.4 日期提取（总是执行）
        filename_date_str = extract_date_from_filename(orig_filename)
        
        # 如果文件名没有日期，尝试从内容提取
        if not filename_date_str:
            print(f"  文件名缺少日期，尝试从内容提取")
            
            # 只从图片提取日期（AI模型可识别）
            if orig_filename.lower().endswith(('.jpg', '.jpeg', '.png')):
                try:
                    file_obj.stream.seek(0)
                except:
                    pass
                img_info = extract_info_from_images([file_obj])
                if img_info.get('inspection_dates'):
                    extracted_date = img_info['inspection_dates'][0]
                    print(f"  从图片提取到日期: {extracted_date}")
                
                # 如果AI提取到矿井名，覆盖文件名提取结果
                if img_info.get('mine_names'):
                    coal_mine = img_info['mine_names'][0]
                    print(f"  从图片提取到矿井名: {coal_mine}")
        
        # 2.5 内容提取（按需执行）
        if need_content_extraction:
            extracted_titles = []
            
            try:
                file_obj.stream.seek(0)
            except:
                pass
            
            # PDF提取
            if orig_filename.lower().endswith('.pdf'):
                title = extract_pdf_title(file_obj.stream, max_chars=20)
                if title:
                    extracted_titles.append(title)
                    print(f"  PDF提取标题: {title}")
            
            # Word提取
            elif orig_filename.lower().endswith(('.doc', '.docx')):
                title = extract_word_title(file_obj.stream, max_chars=20)
                if title:
                    extracted_titles.append(title)
                    print(f"  Word提取标题: {title}")
            
            # 图片AI提取
            elif orig_filename.lower().endswith(('.jpg', '.jpeg', '.png')):
                try:
                    file_obj.stream.seek(0)
                except:
                    pass
                img_info = extract_info_from_images([file_obj])
                
                # 矿井名
                if img_info.get('mine_names') and not coal_mine:
                    coal_mine = img_info['mine_names'][0]
                    print(f"  从图片提取到矿井名: {coal_mine}")
                
                # 设备名和标题
                if img_info.get('device_names'):
                    extracted_titles.extend(img_info['device_names'])
                if img_info.get('main_titles'):
                    extracted_titles.extend(img_info['main_titles'])
                
                # 日期（如果之前没提取到）
                if not extracted_date and img_info.get('inspection_dates'):
                    extracted_date = img_info['inspection_dates'][0]
            
            # 合并提取内容
            unique_titles = list(set([t.strip() for t in extracted_titles if t.strip()]))
            extracted_content = ' '.join(unique_titles)[:30] if unique_titles else ""
            if extracted_content:
                print(f"  提取的内容: {extracted_content}")
        
        # 2.6 矿井名筛选
        filtered_leafs = all_leafs
        if coal_mine:
            coal_mine = sanitize_name(coal_mine)
            best_root = None
            best_root_similarity = 0.0
            
            for root in all_roots:
                similarity = calculate_similarity(coal_mine, sanitize_name(root['name']))
                if similarity > best_root_similarity:
                    best_root_similarity = similarity
                    best_root = root
            
            if best_root and best_root_similarity >= MINE_THRESHOLD:
                filtered_leafs = get_leaf_folders([best_root])
                print(f"  矿井名筛选: {coal_mine} -> {best_root['name']} (相似度: {best_root_similarity:.2f})")
        
        # 2.7 最终匹配（使用语义模型，分别计算文件名和内容相似度，取较大值）
        filename_best_leaf = None
        filename_best_score = 0.0
        
        # 用文件名进行语义匹配
        filename_result = semantic_match_leafs(base_name, filtered_leafs)
        if filename_result:
            # semantic_match_leafs 返回 [(leaf, score), ...]
            filename_best_leaf, filename_best_score = filename_result[0]
            print(f"  文件名语义匹配: {filename_best_score:.2f}")
        else:
            # 语义匹配失败，回退到关键词匹配
            for leaf in filtered_leafs:
                score, details = calculate_hierarchical_similarity(base_name, leaf['path'])
                if score > filename_best_score:
                    filename_best_score = score
                    filename_best_leaf = leaf
            print(f"  文件名关键词匹配(回退): {filename_best_score:.2f}")
        
        # 如果有提取内容，用内容进行语义匹配
        content_best_leaf = None
        content_best_score = 0.0
        
        if extracted_content:
            candidate_text = (coal_mine + " " if coal_mine else "") + extracted_content
            content_result = semantic_match_leafs(candidate_text, filtered_leafs)
            if content_result:
                # semantic_match_leafs 返回 [(leaf, score), ...]
                content_best_leaf, content_best_score = content_result[0]
                print(f"  内容语义匹配: {content_best_score:.2f}")
            else:
                # 语义匹配失败，回退到关键词匹配
                for leaf in filtered_leafs:
                    score, details = calculate_hierarchical_similarity(candidate_text, leaf['path'])
                    if score > content_best_score:
                        content_best_score = score
                        content_best_leaf = leaf
                print(f"  内容关键词匹配(回退): {content_best_score:.2f}")
        
        # 取文件名和内容相似度的较大值
        if content_best_score > filename_best_score:
            final_best_leaf = content_best_leaf
            final_best_score = content_best_score
            print(f"  采用内容匹配结果 (内容: {content_best_score:.2f} > 文件名: {filename_best_score:.2f})")
        else:
            final_best_leaf = filename_best_leaf
            final_best_score = filename_best_score
            print(f"  采用文件名匹配结果 (文件名: {filename_best_score:.2f} >= 内容: {content_best_score:.2f})")
        
        # 2.8 兜底方案
        warning_message = None
        
        if final_best_leaf and final_best_score >= FINAL_THRESHOLD:
            target_folder = final_best_leaf['path']
            print(f"  推荐路径: {os.path.relpath(target_folder, BASE_CHECK_PATH)} (相似度: {final_best_score:.2f})")
        else:
            # 使用第一个有权限的叶子目录 + 警告
            target_folder = all_leafs[0]['path']
            rel_path = os.path.relpath(target_folder, BASE_CHECK_PATH)
            warning_message = f"未找到高相似度目录（最高相似度: {final_best_score:.2f}），已使用默认目录"
            print(f"  警告: {warning_message}")
        
        os.makedirs(target_folder, exist_ok=True)
        
        # 2.9 保存临时文件
        try:
            file_obj.stream.seek(0)
        except:
            pass
        
        tmp_id = uuid.uuid4().hex
        tmp_name = f"{tmp_id}{ext}"
        tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
        file_obj.save(tmp_path)
        
        # 日期优先级：文件名 > 内容提取
        preferred_date_str = filename_date_str or extracted_date
        date_obj = parse_date(preferred_date_str) if preferred_date_str else None
        
        audit_date_str = date_obj.strftime('%Y-%m-%d') if date_obj else None
        normalized_key = normalize_name_without_date(orig_filename)
        
        # 合并提取的内容作为描述（设备名、标题、矿井名等）
        description_parts = []
        if extracted_content:
            description_parts.append(extracted_content)
        description = '; '.join(description_parts) if description_parts else None
        
        # 生成该文件的计划
        file_plan = {
            'tmp_name': tmp_name,
            'orig_name': orig_filename,
            'new_filename': orig_filename,
            'extension': ext,
            'suggested_path': target_folder,
            'suggested_path_rel': os.path.relpath(target_folder, BASE_CHECK_PATH),
            'audit_date': audit_date_str,
            'normalized_key': normalized_key,
            'similarity_score': final_best_score,
            'match_details': None,  # 语义匹配不返回详细信息
            'warning': warning_message,
            'description': description  # 添加描述字段
        }
        
        file_plans.append(file_plan)

    # 生成总归档计划
    plan_id = uuid.uuid4().hex
    pending_plan = {
        'plan_id': plan_id,
        'file_plans': file_plans  # 每个文件的独立计划
    }
    
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"pending_plan_{plan_id}.json")
    try:
        import json
        with open(plan_path, 'w', encoding='utf-8') as fp:
            json.dump(pending_plan, fp, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return {
        'success': True, 
        'pending_archive': True, 
        'plan': pending_plan
    }

