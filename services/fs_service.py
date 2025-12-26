import os
import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import Dict, List, Tuple

from sys.config import BASE_CHECK_PATH

# 延迟导入以避免依赖问题
try:
    import PyPDF2
except:
    PyPDF2 = None

try:
    from docx import Document
except:
    Document = None


def sanitize_name(name: str) -> str:
    if not isinstance(name, str):
        name = str(name) if name is not None else ""
    cleaned = re.sub(r'[\\/:*?"<>|]', '', name).strip()
    return cleaned or "未命名"


def allowed_file(filename: str, allowed_ext: set) -> bool:
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in allowed_ext


def calculate_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def calculate_hierarchical_similarity(content: str, leaf_path: str, base_path: str = None) -> Tuple[float, dict]:
    """
    层级分段匹配：计算内容与叶子目录路径的相似度
    
    Args:
        content: 提取的文件内容或文件名
        leaf_path: 叶子目录的绝对路径
        base_path: 基础路径（用于计算相对路径），默认为BASE_CHECK_PATH
    
    Returns:
        (总得分, 详细信息字典)
    """
    if not content or not leaf_path:
        return 0.0, {}
    
    base = base_path or BASE_CHECK_PATH
    try:
        rel_path = os.path.relpath(leaf_path, base)
    except:
        rel_path = leaf_path
    
    # 拆分路径层级，跳过以_或.开头的目录
    parts = [p for p in rel_path.split(os.sep) if p and not p.startswith('_') and not p.startswith('.')]
    
    if not parts:
        return 0.0, {}
    
    # 计算动态权重：矿井固定40%，其余均分
    n_levels = len(parts)
    MINE_WEIGHT = 0.4
    
    if n_levels == 1:
        weights = [1.0]
    else:
        remaining = 1.0 - MINE_WEIGHT
        other_weight = remaining / (n_levels - 1)
        weights = [MINE_WEIGHT] + [other_weight] * (n_levels - 1)
    
    # 计算每个层级的相似度
    scores = []
    details = {'parts': parts, 'weights': weights, 'scores': []}
    
    for i, (part, weight) in enumerate(zip(parts, weights)):
        similarity = calculate_similarity(sanitize_name(content), sanitize_name(part))
        weighted_score = similarity * weight
        scores.append(weighted_score)
        details['scores'].append({
            'level': i,
            'part': part,
            'similarity': similarity,
            'weight': weight,
            'weighted_score': weighted_score
        })
    
    total_score = sum(scores)
    details['total_score'] = total_score
    
    return total_score, details


def extract_pdf_title(file_stream, max_chars: int = 20) -> str:
    """
    从PDF文件提取标题（第一页前几行有字的内容）
    
    Args:
        file_stream: 文件流对象
        max_chars: 最大字符数
    
    Returns:
        提取的标题文本
    """
    if not PyPDF2:
        return ""
    
    try:
        # 读取内容到 BytesIO，避免 SpooledTemporaryFile 的 seekable() 问题
        try:
            file_stream.seek(0)
        except:
            pass
        
        from io import BytesIO
        content = file_stream.read()
        
        # 重置原始流
        try:
            file_stream.seek(0)
        except:
            pass
        
        # 使用 BytesIO 包装内容
        bio = BytesIO(content)
        reader = PyPDF2.PdfReader(bio)
        
        if len(reader.pages) == 0:
            return ""
        
        # 提取第一页文本
        first_page = reader.pages[0]
        text = first_page.extract_text()
        
        if not text:
            return ""
        
        # 按行分割，找第一行有意义的内容
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        
        if not lines:
            return ""
        
        # 跳过无意义的行：纯数字、过短（<3字符）、页眉页脚常见词
        skip_keywords = {
            'page', 'PAGE', '第', '页', '-', '已打印', '打印', '—', 
            'Page', 'of', 'OF', '共', '总计', '附件', 'Attachment'
        }
        
        title = ""
        for line in lines:
            # 跳过纯数字（页码）
            if line.isdigit():
                continue
            # 跳过过短的行
            if len(line) < 3:
                continue
            # 跳过包含无意义关键词的行
            if any(keyword in line for keyword in skip_keywords):
                continue
            # 跳过看起来像页码的行（如"- 1 -"、"第1页"、"— 9 —"等）
            cleaned = line.replace(' ', '').replace('-', '').replace('—', '')
            if cleaned.isdigit():
                continue
            # 找到有意义的标题（要求至少5个字符）
            if len(line) >= 5:
                title = line[:max_chars]
                break
        
        # 重置流位置
        try:
            file_stream.seek(0)
        except:
            pass
        
        return title.strip()
    except Exception as e:
        print(f"PDF标题提取失败: {e}")
        try:
            file_stream.seek(0)
        except:
            pass
        return ""


def extract_word_title(file_stream, max_chars: int = 20) -> str:
    """
    从Word文档提取标题（第一个非空段落）
    
    Args:
        file_stream: 文件流对象
        max_chars: 最大字符数
    
    Returns:
        提取的标题文本
    """
    if not Document:
        return ""
    
    try:
        # 读取内容到 BytesIO，避免 SpooledTemporaryFile 的 seekable() 问题
        try:
            file_stream.seek(0)
        except:
            pass
        
        from io import BytesIO
        content = file_stream.read()
        
        # 重置原始流
        try:
            file_stream.seek(0)
        except:
            pass
        
        # 使用 BytesIO 包装内容
        bio = BytesIO(content)
        doc = Document(bio)
        
        # 跳过无意义的词：附件、页眉页脚标记等
        skip_keywords = {
            'page', 'PAGE', '第', '页', '-', '已打印', '打印', '—', 
            'Page', 'of', 'OF', '共', '总计', '附件', 'Attachment',
            '目录', 'Contents', '摘要', 'Abstract'
        }
        
        # 遍历段落，找第一个有意义的非空段落
        for para in doc.paragraphs:
            text = para.text.strip()
            if not text:
                continue
                
            # 跳过纯数字（页码）
            if text.isdigit():
                continue
                
            # 跳过过短的行
            if len(text) < 3:
                continue
                
            # 跳过看起来像"附件 2"这样的标记（纯标记词+数字）
            words = text.split()
            if len(words) <= 2:
                # 检查是否是"附件 X"、"Attachment X"模式
                if any(keyword in text for keyword in skip_keywords):
                    # 如果后面只有数字或空格，跳过
                    cleaned = ''.join([c for c in text if c not in skip_keywords and not c.isspace()])
                    if not cleaned or cleaned.isdigit():
                        continue
            
            # 跳过包含页码标记的行（如"- 1 -"、"第1页"、"— 9 —"等）
            cleaned = text.replace(' ', '').replace('-', '').replace('—', '')
            if cleaned.isdigit():
                continue
            
            # 找到有意义的标题（要求至少5个字符）
            if len(text) >= 5:
                title = text[:max_chars]
                return title.strip()
        
        return ""
    except Exception as e:
        print(f"Word标题提取失败: {e}")
        try:
            file_stream.seek(0)
        except:
            pass
        return ""


def get_path_structure(start_path: str) -> Dict[str, List[Dict]]:
    structure = {'folders': [], 'files': []}
    if not os.path.exists(start_path):
        return structure
    for item in os.listdir(start_path):
        item_path = os.path.join(start_path, item)
        if os.path.isdir(item_path):
            sub_structure = get_path_structure(item_path)
            structure['folders'].append({
                'name': item,
                'path': item_path,
                'mtime': os.path.getmtime(item_path),
                'subfolders': sub_structure['folders'],
                'files': sub_structure['files']
            })
        else:
            structure['files'].append({
                'name': item,
                'path': item_path,
                'size': os.path.getsize(item_path),
                'mtime': os.path.getmtime(item_path),
                'extension': os.path.splitext(item)[1].lower() if '.' in item else ''
            })
    return structure


def get_leaf_folders(structure_list: List[Dict]) -> List[Dict]:
    leaf_folders = []
    for struct in structure_list:
        if not struct.get('subfolders'):
            leaf_folders.append(struct)
        else:
            leaf_folders.extend(get_leaf_folders(struct['subfolders']))
    return leaf_folders


def parse_date(date_str: str):
    if not date_str:
        return None
    
    # 带年份的日期格式
    patterns_with_year = [
        r'(\d{2,4})年(\d{1,2})月(\d{1,2})日',
        r'(\d{2,4})\.(\d{1,2})\.(\d{1,2})',
        r'(\d{2,4})-(\d{1,2})-(\d{1,2})',
        r'(\d{2,4})/(\d{1,2})/(\d{1,2})',
        r'(\d{2,4})\\(\d{1,2})\\(\d{1,2})',
        r'(\d{6,8})',  # yyyymmdd 或 yymmdd 连写
    ]
    
    for pattern in patterns_with_year:
        m = re.search(pattern, date_str)
        if not m:
            continue

        # 6-8 位连写日期特殊处理
        if len(m.groups()) == 1:
            digits = m.group(1)
            if len(digits) == 8:
                year = int(digits[0:4])
                month = int(digits[4:6])
                day = int(digits[6:8])
            elif len(digits) == 6:
                year_str = digits[0:2]
                month = int(digits[2:4])
                day = int(digits[4:6])
                current_year = datetime.now().year
                current_century = current_year // 100
                year = current_century * 100 + int(year_str)
                if year > current_year + 50:
                    year -= 100
            else:
                continue
        else:
            year_str, month, day = m.group(1), int(m.group(2)), int(m.group(3))
            if len(year_str) == 2:
                current_year = datetime.now().year
                current_century = current_year // 100
                year = current_century * 100 + int(year_str)
                if year > current_year + 50:
                    year -= 100
            else:
                year = int(year_str)
        try:
            return datetime(year, month, day)
        except ValueError:
            continue
    
    # 无年份的日期格式（使用当前年份）
    patterns_without_year = [
        r'(\d{1,2})月(\d{1,2})日',
        r'(\d{1,2})\.(\d{1,2})',
        r'(\d{1,2})-(\d{1,2})',
        r'(\d{1,2})/(\d{1,2})',
    ]
    
    current_year = datetime.now().year
    for pattern in patterns_without_year:
        m = re.search(pattern, date_str)
        if m:
            month, day = int(m.group(1)), int(m.group(2))
            try:
                return datetime(current_year, month, day)
            except ValueError:
                continue
    
    return None


def extract_date_from_filename(filename: str) -> str:
    # 优先匹配带年份的格式
    patterns_with_year = [
        r'(\d{2,4}年\d{1,2}月\d{1,2}日)',
        r'(\d{2,4}\.\d{1,2}\.\d{1,2})',
        r'(\d{2,4}-\d{1,2}-\d{1,2})',
        r'(\d{2,4}/\d{1,2}/\d{1,2})',
        r'(\d{2,4}\\\d{1,2}\\\d{1,2})',
        r'(\d{6,8})',  # yyyymmdd / yymmdd 连写格式
    ]
    for pattern in patterns_with_year:
        m = re.search(pattern, filename)
        if m:
            return m.group(1)
    
    # 再匹配无年份格式
    patterns_without_year = [
        r'(\d{1,2}月\d{1,2}日)',
        r'(\d{1,2}\.\d{1,2})(?!\d)',  # 避免匹配到版本号
        r'(\d{1,2}-\d{1,2})(?!\d)',
    ]
    for pattern in patterns_without_year:
        m = re.search(pattern, filename)
        if m:
            return m.group(1)
    
    return None


_DATE_STRIP_PATTERN = re.compile(
    r'(?:\d{2,4}[年\.\-/\\_]\d{1,2}[月\.\-/\\_]\d{1,2}(?:日)?)'  # 含年分隔格式
    r'|(?:\d{6,8})'  # yyyymmdd / yymmdd 连写格式
    r'|(?:\d{1,2}[\.\-]\d{1,2})'  # 月日两段式 12.24 / 12-24
)


def normalize_name_without_date(filename: str) -> str:
    """去掉文件名中的日期信息，返回用于版本比较的归一化键。"""
    if not filename:
        return ''
    base = os.path.splitext(filename)[0]
    cleaned = _DATE_STRIP_PATTERN.sub('', base)
    cleaned = re.sub(r'[\s_\-]+', '', cleaned)
    return cleaned.strip().lower()


def _is_subpath(child: str, parent: str) -> bool:
    try:
        from pathlib import Path
        child_p = Path(child).resolve()
        parent_p = Path(parent).resolve()
        child_p.relative_to(parent_p)
        return True
    except Exception:
        return False


def safe_target_path(selected_path: str) -> str:
    if os.path.isabs(selected_path):
        final_path = os.path.realpath(selected_path)
    else:
        final_path = os.path.realpath(os.path.join(BASE_CHECK_PATH, selected_path))
    if not _is_subpath(final_path, BASE_CHECK_PATH):
        raise ValueError('Invalid target path.')
    return final_path