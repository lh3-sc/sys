import os
import re
import uuid
from io import BytesIO
from typing import List, Dict

from sys.config import BASE_CHECK_PATH, TMP_UPLOAD_FOLDER, ALLOWED_ARCHIVE_EXTENSIONS
from sys.services.fs_service import (
    sanitize_name, allowed_file, get_path_structure, get_leaf_folders,
    calculate_similarity, parse_date, extract_date_from_filename
)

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

        # 去重
        info = {k: list(set([str(x).strip() for x in v if x is not None])) for k, v in info.items()}
        return info
    except Exception:
        return info


def handle_archive_upload(files: List) -> dict:
    """模仿 test/test.py 的归档流程：
    - 检查扩展名
    - 判断是否需要内容提取（文件名包含“检查”则跳过）
    - 先从图片内容提取矿井名，再回退文件名括号匹配
    - 遍历 BASE_CHECK_PATH 目录结构并选择最佳叶子文件夹（相似度与矿井名约束）
    - 保存临时文件，生成归档计划 JSON，返回给前端确认
    """
    if not files:
        return {'success': False, 'error': '没有选择文件'}
    for f in files:
        if not allowed_file(f.filename, ALLOWED_ARCHIVE_EXTENSIONS):
            return {'success': False, 'error': f'文件类型不允许: {f.filename}'}

    # 判断是否需要图像内容提取：文件名中出现“检查”则不提取
    need_extract_info = True
    for f in files:
        if '检查' in f.filename:
            need_extract_info = False
            break

    extracted = {'device_names': [], 'inspection_dates': [], 'main_titles': [], 'mine_names': []}
    image_files = []
    if need_extract_info:
        image_files = [f for f in files if f.filename.lower().endswith(('.jpg', '.jpeg', '.png'))]
        if image_files:
            extracted = extract_info_from_images(image_files)
    print(f'从图像提取到的信息: {extracted}')

    # 优先矿井名：内容识别优先；仅在非内容归档时才回退文件名
    coal_mine = None
    used_content = bool(image_files) and any(len(extracted[k]) > 0 for k in ['mine_names', 'main_titles', 'device_names', 'inspection_dates'])
    if used_content and extracted.get('mine_names'):
        coal_mine = extracted['mine_names'][0]
    elif not used_content:
        for f in files:
            m = re.search(r'[（(](.*?)[）)]', f.filename)
            if m:
                coal_mine = m.group(1)
                break
    coal_mine = sanitize_name(coal_mine) if coal_mine else None

    # 收集目录结构：基础路径下的一级目录及其子结构
    all_roots = []
    for item in os.listdir(BASE_CHECK_PATH):
        item_path = os.path.join(BASE_CHECK_PATH, item)
        if os.path.isdir(item_path):
            structure = get_path_structure(item_path)
            all_roots.append({
                'name': item,
                'path': item_path,
                'subfolders': structure['folders'],
                'files': structure['files']
            })

    all_leafs = get_leaf_folders(all_roots)

    # 若识别到煤矿名：先匹配顶层矿井目录，再限定其叶子范围
    if coal_mine:
        best_root = None
        best_similarity = 0.0
        for root in all_roots:
            similarity = calculate_similarity(coal_mine, sanitize_name(root['name']))
            if similarity > best_similarity:
                best_similarity = similarity
                best_root = root
        SIMILARITY_THRESHOLD = 0.6
        if best_root and best_similarity >= SIMILARITY_THRESHOLD:
            all_leafs = get_leaf_folders([best_root])

    # 选择最佳叶子目录：用最长文件名与叶子名/路径文本的最大相似度
    # 构建单条候选文本：内容归档时只使用模型提取信息；否则回到文件名
    filenames = [os.path.splitext(f.filename)[0] for f in files]
    longest = max(filenames, key=len) if filenames else ''
    if used_content:
        parts = []
        if coal_mine:
            parts.append(coal_mine)
        if extracted.get('main_titles'):
            parts.append(sanitize_name(extracted['main_titles'][0]))
        if extracted.get('device_names'):
            parts.append(sanitize_name(extracted['device_names'][0]))
        if extracted.get('inspection_dates'):
            parts.append(sanitize_name(extracted['inspection_dates'][0]))
        candidate_text = sanitize_name(' '.join([p for p in parts if p]))
    else:
        candidate_text = sanitize_name(longest) if longest else ''

    best_leaf = None
    best_score = 0.0
    for leaf in all_leafs:
        rel_parts = [p for p in os.path.relpath(leaf['path'], BASE_CHECK_PATH).split(os.sep) if p]
        path_text = ' '.join([sanitize_name(p) for p in rel_parts])
        score = calculate_similarity(candidate_text, path_text) if candidate_text else 0.0
        if score > best_score:
            best_score = score
            best_leaf = leaf

    FINAL_THRESHOLD = 0.0
    target_folder = best_leaf['path'] if (best_leaf and best_score >= FINAL_THRESHOLD) else os.path.join(BASE_CHECK_PATH, 'unarchived')
    os.makedirs(target_folder, exist_ok=True)

    # 保存临时文件并生成计划项：不再在文件名中附加审核日期，日期写入DB
    temp_items = []
    plan_date_obj = None
    os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
    for f in files:
        orig = f.filename
        base, ext = os.path.splitext(orig)
        base_no_date = re.sub(r'_(\d{4}\.\d{1,2}\.\d{1,2})', '', base)
        # 计划日期：优先使用内容识别到的日期，其次文件名中的日期
        content_date_str = (extracted.get('inspection_dates')[0] if extracted.get('inspection_dates') else None)
        filename_date_str = extract_date_from_filename(orig)
        date_obj = parse_date(content_date_str or filename_date_str) if (content_date_str or filename_date_str) else None
        if plan_date_obj is None and date_obj is not None:
            plan_date_obj = date_obj
        # 文件名不附加日期，保持原始文件名
        new_filename = orig

        tmp_id = uuid.uuid4().hex
        tmp_name = f"{tmp_id}{ext}"
        tmp_path = os.path.join(TMP_UPLOAD_FOLDER, tmp_name)
        f.save(tmp_path)
        temp_items.append({
            'tmp_name': tmp_name,
            'orig_name': orig,
            'new_filename': new_filename,
            'extension': ext
        })

    # 计划文件
    plan_id = uuid.uuid4().hex
    pending_plan = {
        'plan_id': plan_id,
        'suggested_path': target_folder,
        'items': temp_items,
        # 向确认端点传递审核日期（若存在），用于写入DB
        'inspection_date': (plan_date_obj.strftime('%Y-%m-%d') if plan_date_obj else None)
    }
    plan_path = os.path.join(TMP_UPLOAD_FOLDER, f"pending_plan_{plan_id}.json")
    try:
        import json
        with open(plan_path, 'w', encoding='utf-8') as fp:
            json.dump(pending_plan, fp, ensure_ascii=False)
    except Exception:
        pass

    return {'success': True, 'pending_archive': True, 'plan': pending_plan}
