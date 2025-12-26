import os
import re
import time
import pandas as pd
import xlrd
from openpyxl import load_workbook
from typing import Tuple, Optional, List, Dict, Any

from sys.config import CHECKLIST_ROOT, TMP_UPLOAD_FOLDER, ALLOWED_CHECKLIST_EXTENSIONS
from sys.services.fs_service import sanitize_name, allowed_file
from sys.db import query, execute


def _extract_date_tag(original_filename: str) -> str:
    m = re.search(r'(\d{2}\.\d{1,2}\.\d{1,2})', original_filename)
    return m.group(1) if m else ""


def _ensure_mine_record(mine_name: str) -> None:
    name = (mine_name or '').strip()
    if not name:
        return
    try:
        rows = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (name,))
    except Exception:
        rows = []
    if not rows:
        try:
            affected = execute('INSERT IGNORE INTO mines (name,status) VALUES (%s,%s)', (name, 1))
            if affected and affected > 0:
                # 自动授权给所有系统管理员
                try:
                    admin_users = query("SELECT id FROM users WHERE role='admin'") or []
                    for (user_id,) in admin_users:
                        execute('INSERT IGNORE INTO user_mines (user_id, mine) VALUES (%s, %s)', 
                               (user_id, name))
                    print(f'[矿区自动授权] 已将矿区 {name} 授权给 {len(admin_users)} 个系统管理员')
                except Exception as e:
                    print(f'[矿区自动授权失败] {e}')
        except Exception:
            pass


def _ensure_folder_record(path: str, mine: Optional[str], category: Optional[str], title: Optional[str]) -> Optional[int]:
    try:
        rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (path,))
        if rows:
            return rows[0][0]
        execute('INSERT INTO folders(path, mine, category, title) VALUES (%s,%s,%s,%s)', (path, mine, category, title))
        rows2 = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (path,))
        return rows2[0][0] if rows2 else None
    except Exception:
        return None


def _get_mine_id_by_name(name: Optional[str]) -> Optional[int]:
    n = (name or '').strip()
    if not n:
        return None
    try:
        rows = query('SELECT id FROM mines WHERE name=%s LIMIT 1', (n,))
        return rows[0][0] if rows else None
    except Exception:
        return None


def _read_sheet_rows(file_path: str, sheet_name_or_index) -> List[List[str]]:
    """读取表格类文件的所有行，返回二维字符串列表。
    支持 .xls/.xlsx（Excel）、.doc/.docx（Word表格）、.pdf（PDF表格）。
    """
    ext = os.path.splitext(file_path)[1].lower()
    rows: List[List[str]] = []

    # 直接输出到控制台，确保能看到
    print(f"="*80)
    print(f"[READ_SHEET] 文件: {file_path}, 扩展名: {ext}")
    print(f"="*80)

    if ext == '.xls':
        # 使用 xlrd 读取 .xls
        print(f"[READ_SHEET] 使用xlrd读取.xls文件")
        book = xlrd.open_workbook(file_path, formatting_info=False)

        # 尝试读取指定的sheet
        if isinstance(sheet_name_or_index, int):
            sheet = book.sheet_by_index(sheet_name_or_index)
        else:
            sheet = book.sheet_by_name(sheet_name_or_index)

        print(f"[READ_SHEET] Sheet索引: {sheet_name_or_index}, 名称: {sheet.name}, 行数: {sheet.nrows}, 列数: {sheet.ncols}")

        # 如果第一个sheet为空，自动尝试后续sheet
        if sheet.nrows == 0 and isinstance(sheet_name_or_index, int) and sheet_name_or_index == 0:
            print(f"[READ_SHEET_WARN] 第一个sheet为空，尝试读取其他sheet...")
            for i in range(1, book.nsheets):
                alt_sheet = book.sheet_by_index(i)
                print(f"[READ_SHEET] 尝试Sheet索引: {i}, 名称: {alt_sheet.name}, 行数: {alt_sheet.nrows}")
                if alt_sheet.nrows > 0:
                    sheet = alt_sheet
                    print(f"[READ_SHEET_OK] 使用Sheet索引 {i}（{sheet.name}），包含 {sheet.nrows} 行")
                    break

        for row_idx in range(sheet.nrows):
            row_data = []
            for col_idx in range(sheet.ncols):
                cell = sheet.cell(row_idx, col_idx)
                val = str(cell.value).strip() if cell.value else ''
                row_data.append(val)
            rows.append(row_data)

    elif ext == '.xlsx':
        # 使用 openpyxl 读取 .xlsx
        print(f"[READ_SHEET] 使用openpyxl读取.xlsx文件")
        wb = load_workbook(file_path, data_only=True)

        if isinstance(sheet_name_or_index, int):
            sheet = wb.worksheets[sheet_name_or_index]
        else:
            sheet = wb[sheet_name_or_index]

        # 检查是否为空并尝试其他sheet
        temp_rows = list(sheet.iter_rows(values_only=True))
        if len(temp_rows) == 0 and isinstance(sheet_name_or_index, int) and sheet_name_or_index == 0:
            print(f"[READ_SHEET_WARN] 第一个sheet为空，尝试读取其他sheet...")
            for i, alt_sheet in enumerate(wb.worksheets[1:], 1):
                alt_rows = list(alt_sheet.iter_rows(values_only=True))
                print(f"[READ_SHEET] 尝试Sheet索引: {i}, 名称: {alt_sheet.title}, 行数: {len(alt_rows)}")
                if len(alt_rows) > 0:
                    temp_rows = alt_rows
                    print(f"[READ_SHEET_OK] 使用Sheet索引 {i}（{alt_sheet.title}），包含 {len(alt_rows)} 行")
                    break

        for row in temp_rows:
            row_data = [str(cell).strip() if cell else '' for cell in row]
            rows.append(row_data)

        print(f"[READ_SHEET] 读取了 {len(rows)} 行")

    elif ext in ('.docx', '.doc'):
        # 解析Word中的所有表格，每个表格作为一个level1
        print(f"[READ_SHEET] 使用python-docx读取Word表格")
        try:
            from docx import Document  # type: ignore
        except Exception as e:
            raise ImportError('缺少python-docx，请安装后重试') from e

        try:
            doc = Document(file_path)
        except Exception as e:
            raise ValueError('Word文件无法读取，可能已损坏或格式不受支持') from e

        if not doc.tables:
            raise ValueError('Word文件中未找到表格')
        
        # 遍历所有表格
        for tbl_idx, table in enumerate(doc.tables):
            temp_rows: List[List[str]] = []
            for row in table.rows:
                cells = [cell.text.strip() if cell.text else '' for cell in row.cells]
                # Word/PDF 不再将横向合并内容折叠为独占行，保留原始列分布
                temp_rows.append(cells)
            
            # 跳过空表格
            if not any(any(c for c in r) for r in temp_rows):
                print(f"[READ_SHEET] 跳过空表格{tbl_idx+1}")
                continue
            
            # 检查第一行是否为独占行（优先处理，与Excel逻辑一致）
            table_title = None
            first_row_is_title = False
            if temp_rows:
                first_row = temp_rows[0]
                first_cell = _first_non_empty(first_row)
                # 如果第一行是独占行，作为标题
                if _count_non_empty(first_row) == 1 and first_cell:
                    table_title = first_cell
                    temp_rows.pop(0)  # 从数据中移除标题行
                    first_row_is_title = True
                    print(f"[READ_SHEET] 表格{tbl_idx+1}第一行为独占行标题：{table_title}")
            
            # 如果第一行不是标题，尝试获取表格前面的段落作为标题
            if not first_row_is_title:
                try:
                    tbl_element = table._tbl
                    prev_element = tbl_element.getprevious()
                    while prev_element is not None:
                        if prev_element.tag.endswith('}p'):
                            # 只获取直接文本内容，避免重复
                            # Word段落结构：<w:p> -> <w:r> -> <w:t>text</w:t>
                            ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                            text_nodes = prev_element.findall('.//w:t', ns)
                            para_text = ''.join(t.text or '' for t in text_nodes).strip()
                            if para_text:
                                table_title = para_text
                                print(f"[READ_SHEET] 表格{tbl_idx+1}从外部段落获取标题：{table_title}")
                                break
                        prev_element = prev_element.getprevious()
                except Exception as e:
                    print(f"[READ_SHEET] 获取表格{tbl_idx+1}外部标题失败：{e}")
            
            # 如果有标题，插入为第一行（独占行作为level1）
            if table_title:
                max_cols = max(len(row) for row in temp_rows) if temp_rows else 1
                title_row = [table_title] + [''] * (max_cols - 1)
                temp_rows.insert(0, title_row)
            
            rows.extend(temp_rows)
            print(f"[READ_SHEET] 表格{tbl_idx+1}添加了{len(temp_rows)}行")

        if not rows:
            raise ValueError('Word文件中未找到非空表格')
        
        print(f"[READ_SHEET] 从Word共读取了 {len(rows)} 行")

    elif ext == '.pdf':
        # 使用 pdfplumber 读取PDF所有表格
        print(f"[READ_SHEET] 使用pdfplumber读取PDF表格")
        try:
            import pdfplumber  # type: ignore
        except Exception as e:
            raise ImportError('缺少pdfplumber，请运行: pip install pdfplumber') from e

        try:
            # 记录已见过的表头，用于跨页表格的表头去重
            seen_header = None
            
            with pdfplumber.open(file_path) as pdf:
                # 遍历所有页面的所有表格
                for page_num, page in enumerate(pdf.pages, 1):
                    found_tables = page.find_tables()
                    if not found_tables:
                        continue
                    
                    tables = []
                    for tbl_idx, found_table in enumerate(found_tables):
                        bbox = found_table.bbox  # (x0, y0, x1, y1)
                        
                        # 策略：混合text和lines
                        # 1. 先用text策略在扩展区域提取，获取第一列和最后一列的边界
                        # 2. 再用explicit策略，结合text的首尾边界 + lines的中间竖线
                        
                        # 扩展bbox左右各100像素
                        expanded_bbox = (max(0, bbox[0] - 100), bbox[1], min(page.width, bbox[2] + 100), bbox[3])
                        expanded_cropped = page.within_bbox(expanded_bbox)
                        
                        # 第一步：用text策略提取，获取所有列的边界
                        text_settings = {"vertical_strategy": "text"}
                        text_table = expanded_cropped.extract_table(text_settings)
                        
                        # 从text策略结果获取第一列和最后一列的x坐标范围
                        table_left = None
                        table_right = None
                        
                        if text_table and len(text_table) > 0:
                            # 提取所有单元格的字符坐标
                            chars = expanded_cropped.chars
                            if chars:
                                # 找最左边和最右边的字符
                                all_x0 = [c['x0'] for c in chars]
                                all_x1 = [c['x1'] for c in chars]
                                table_left = expanded_bbox[0] + min(all_x0) - 5  # 留5px边距
                                table_right = expanded_bbox[0] + max(all_x1) + 5
                        
                        # 如果text策略失败，使用bbox边界
                        if table_left is None:
                            table_left = expanded_bbox[0]
                            table_right = expanded_bbox[2]
                        
                        # 第二步：获取中间的竖线（从原始found_table的lines策略）
                        vertical_lines = [table_left]
                        
                        if hasattr(found_table, 'cells') and found_table.cells:
                            x_coords = set()
                            for cell in found_table.cells:
                                x_coords.add(cell[0])
                                x_coords.add(cell[2])
                            
                            # 添加中间的竖线（过滤掉与首尾太接近的）
                            for x in sorted(x_coords):
                                if abs(x - table_left) > 10 and abs(x - table_right) > 10:
                                    vertical_lines.append(x)
                        
                        vertical_lines.append(table_right)
                        vertical_lines = sorted(set(vertical_lines))
                        
                        # 第三步：用explicit策略提取
                        table_settings = {
                            "vertical_strategy": "explicit",
                            "explicit_vertical_lines": [x - expanded_bbox[0] for x in vertical_lines],
                            "horizontal_strategy": "lines",
                        }
                        
                        single_table = expanded_cropped.extract_table(table_settings)
                        
                        # 如果仍然失败，直接使用text策略结果
                        if not single_table or len(single_table) == 0:
                            single_table = text_table
                        
                        # 写入调试日志
                        debug_path = os.path.join(os.path.dirname(file_path) if os.path.dirname(file_path) else '.', 'bbox_debug.txt')
                        cropped = page.within_bbox(bbox)  # 用于调试
                        with open(debug_path, 'a', encoding='utf-8') as df:
                            if single_table and len(single_table) > 0:
                                df.write(f"第{page_num}页表{tbl_idx+1}: {len(single_table[0])}列\n")
                                df.write(f"  原bbox: {bbox}, 扩展后: {expanded_bbox}\n")
                                df.write(f"  横线范围: ({table_left:.1f}, {table_right:.1f})\n")
                                df.write(f"  列边界: {[f'{x:.1f}' for x in vertical_lines]}\n")
                                df.write(f"  第一行: {single_table[0]}\n")
                            else:
                                df.write(f"第{page_num}页表{tbl_idx+1}: 提取失败\n")
                        
                        if single_table:
                            tables.append(single_table)
                    
                    if not tables:
                        # 回退到默认提取
                        tables = page.extract_tables()
                    
                    print(f"[READ_SHEET] PDF第{page_num}页提取到{len(tables)}个表格")
                    
                    for tbl_idx, table in enumerate(tables):
                        temp_rows: List[List[str]] = []
                        for row_idx, row in enumerate(table):
                            cells = [str(cell).strip() if cell else '' for cell in row]
                            temp_rows.append(cells)
                        
                        # 保留原始行列分布，避免将横向合并内容折叠为独占行
                        
                        # 跳过空表格
                        if not any(any(c for c in r) for r in temp_rows):
                            print(f"[READ_SHEET] 跳过空表格：第{page_num}页表格{tbl_idx+1}")
                            continue
                        
                        # 先检查第一行是否为独占行标题（优先处理，与Excel逻辑一致）
                        table_title = None
                        first_row_is_title = False
                        if temp_rows:
                            first_row = temp_rows[0]
                            first_cell = _first_non_empty(first_row)
                            # 如果第一行是独占行，作为标题
                            if _count_non_empty(first_row) == 1 and first_cell:
                                table_title = first_cell
                                temp_rows.pop(0)  # 从数据中移除标题行
                                first_row_is_title = True
                                # 新表格开始，重置seen_header
                                seen_header = None
                                print(f"[READ_SHEET] PDF第{page_num}页表格{tbl_idx+1}第一行为独占行标题：{table_title}，重置seen_header")
                        
                        # 如果第一行不是标题，尝试提取表格上方的文本作为标题
                        if not first_row_is_title:
                            try:
                                if tbl_idx < len(found_tables):
                                    table_bbox = found_tables[tbl_idx].bbox
                                    # 确定表格上方区域的边界
                                    if tbl_idx == 0:
                                        # 第一个表格：从页面顶部到表格顶部
                                        top_y = 0
                                    else:
                                        # 后续表格：从上一个表格底部到当前表格顶部
                                        prev_bbox = found_tables[tbl_idx - 1].bbox
                                        top_y = prev_bbox[3]  # 上一个表格的底部y坐标
                                    
                                    bottom_y = table_bbox[1]  # 当前表格的顶部y坐标
                                    
                                    if bottom_y > top_y:
                                        top_region = page.within_bbox((0, top_y, page.width, bottom_y))
                                        if top_region:
                                            top_text = top_region.extract_text() or ''
                                            lines = [l.strip() for l in top_text.split('\n') if l.strip()]
                                            if lines:
                                                table_title = lines[-1]
                                                # 如果获取到新的外部标题，重置seen_header
                                                if table_title and ('表' in table_title or '标准化' in table_title):
                                                    seen_header = None
                                                    print(f"[READ_SHEET] PDF第{page_num}页表格{tbl_idx+1}从外部文本获取标题：{table_title}，重置seen_header")
                                                else:
                                                    print(f"[READ_SHEET] PDF第{page_num}页表格{tbl_idx+1}从外部文本获取标题：{table_title}")
                            except Exception as e:
                                print(f"[READ_SHEET] 获取PDF表格外部标题失败：{e}")
                        
                        # 在确定标题并重置seen_header后，再检查第一行是否为重复的表头（跨页表格的延续）
                        if seen_header and temp_rows and temp_rows[0] == seen_header:
                            print(f"[READ_SHEET] PDF第{page_num}页表格{tbl_idx+1}检测到重复表头，跳过第一行：{temp_rows[0][:3]}...")
                            temp_rows.pop(0)
                            if not temp_rows:
                                print(f"[READ_SHEET] 移除表头后表格为空，跳过")
                                continue
                        
                        # 记录第一个非独占行作为表头（用于后续表格的重复检测）
                        if temp_rows and not seen_header:
                            for row in temp_rows:
                                if _count_non_empty(row) > 1:  # 非独占行
                                    seen_header = row
                                    print(f"[READ_SHEET] 记录表头用于跨页检测：{row[:3]}...")
                                    break
                        
                        # 如果有标题，插入为第一行（独占行作为level1）
                        if table_title:
                            max_cols = max(len(row) for row in temp_rows) if temp_rows else 1
                            title_row = [table_title] + [''] * (max_cols - 1)
                            temp_rows.insert(0, title_row)
                        
                        rows.extend(temp_rows)
                        print(f"[READ_SHEET] 第{page_num}页表格{tbl_idx+1}添加了{len(temp_rows)}行")
                
                if not rows:
                    raise ValueError('PDF文件中未找到非空表格，z')
                
                print(f"[READ_SHEET] 从PDF共读取了 {len(rows)} 行")
                
                # PDF后处理：暂不做列修复，直接使用原始数据
                # rows = _fix_pdf_columns(rows)
        
        except Exception as e:
            if 'pdfplumber' in str(e):
                raise
            raise ValueError(f'PDF文件读取失败：{str(e)}')

    else:
        raise ValueError('不支持的文件类型')

    return rows


def _read_word_tables(file_path: str) -> List[Dict[str, Any]]:
    """读取Word文档的所有表格，每个表格独立返回
    
    返回：
    [
        {'index': 0, 'title': '表1标题', 'rows': [[...], [...]]},
        {'index': 1, 'title': '表2标题', 'rows': [[...], [...]]},
    ]
    """
    print(f"[READ_WORD] 开始读取Word文档的表格：{file_path}")
    try:
        from docx import Document  # type: ignore
    except Exception as e:
        raise ImportError('缺少python-docx，请安装后重试') from e

    try:
        doc = Document(file_path)
    except Exception as e:
        raise ValueError('Word文件无法读取，可能已损坏或格式不受支持') from e

    if not doc.tables:
        raise ValueError('Word文件中未找到表格')
    
    tables_data = []
    
    # 遍历所有表格
    for tbl_idx, table in enumerate(doc.tables):
        temp_rows: List[List[str]] = []
        for row in table.rows:
            # 使用单元格ID去重，处理横向合并单元格
            seen_cells = set()
            cells = []
            for cell in row.cells:
                cell_id = id(cell._element)  # 使用XML元素ID作为唯一标识
                if cell_id not in seen_cells:
                    seen_cells.add(cell_id)
                    cells.append(cell.text.strip() if cell.text else '')
                    
                    # 检查gridSpan属性（横向合并的列数）
                    tc = cell._element
                    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                    grid_span_elem = tc.find('.//w:gridSpan', ns)
                    if grid_span_elem is not None:
                        # 获取合并的列数
                        span = int(grid_span_elem.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val', '1'))
                        # 插入 (span-1) 个空占位符，保持列数一致
                        for _ in range(span - 1):
                            cells.append('')
                # 如果是重复的合并单元格，不添加（跳过）
            
            # 保留原始列分布，不再将横向合并内容折叠为独占行
            temp_rows.append(cells)
        
        # 跳过空表格
        if not any(any(c for c in r) for r in temp_rows):
            print(f"[READ_WORD] 跳过空表格{tbl_idx+1}")
            continue
        
        # 检查第一行是否为独占行（优先处理）
        table_title = None
        first_row_is_title = False
        if temp_rows:
            first_row = temp_rows[0]
            first_cell = _first_non_empty(first_row)
            # 如果第一行是独占行，作为标题
            if _count_non_empty(first_row) == 1 and first_cell:
                table_title = first_cell
                temp_rows.pop(0)  # 从数据中移除标题行
                first_row_is_title = True
                print(f"[READ_WORD] 表格{tbl_idx+1}第一行为独占行标题：{table_title}")
        
        # 如果第一行不是标题，尝试获取表格前面的段落作为标题
        if not first_row_is_title:
            try:
                tbl_element = table._tbl
                prev_element = tbl_element.getprevious()
                while prev_element is not None:
                    if prev_element.tag.endswith('}p'):
                        # 只获取直接文本内容，避免重复
                        ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                        text_nodes = prev_element.findall('.//w:t', ns)
                        para_text = ''.join(t.text or '' for t in text_nodes).strip()
                        if para_text:
                            table_title = para_text
                            print(f"[READ_WORD] 表格{tbl_idx+1}从外部段落获取标题：{table_title}")
                            break
                    prev_element = prev_element.getprevious()
            except Exception as e:
                print(f"[READ_WORD] 获取表格{tbl_idx+1}外部标题失败：{e}")
        
        # 方案B：仍然插入为独占行（保持现有逻辑）
        if table_title:
            max_cols = max(len(row) for row in temp_rows) if temp_rows else 1
            title_row = [table_title] + [''] * (max_cols - 1)
            temp_rows.insert(0, title_row)
            print(f"[READ_WORD] 表格{tbl_idx+1}标题已插入为独占行")
        
        # 存储表格数据
        table_data = {
            'index': tbl_idx,
            'title': table_title,
            'rows': temp_rows
        }
        tables_data.append(table_data)
        print(f"[READ_WORD] 表格{tbl_idx+1}读取完成，共{len(temp_rows)}行")
    
    if not tables_data:
        raise ValueError('Word文件中未找到非空表格')
    
    print(f"[READ_WORD] Word文档共读取{len(tables_data)}个表格")
    return tables_data


def _clean_text(text):
    """清理文本：去除换行符和多余空格"""
    if not text:
        return ''
    return str(text).replace('\n', '').replace('\r', '').strip()


def _try_extract_left_column(page, found_table, table: List[List[str]]) -> List[List[str]]:
    """检测并提取PDF表格的左侧无边框列（level2列）
    
    参数：
        page: pdfplumber的Page对象
        found_table: pdfplumber的Table对象
        table: 已提取的表格数据（二维列表）
    
    返回：
        处理后的表格数据（如果检测到左侧列，会在第0列插入）
    
    检测逻辑：
    1. 找最左侧横线的x0坐标（reference_x0）
    2. 找最左侧竖线的x坐标（leftmost_vertical_x）
    3. 如果 leftmost_vertical_x - reference_x0 > threshold，说明存在左侧无边框列
    4. 使用完整横线（x0 ≈ reference_x0）识别level2边界
    5. 用cell的bbox匹配每行属于哪个level2区域
    6. 提取level2文本并插入到第0列
    """
    try:
        import sys
        debug_log = open('D:/HX/left_col_debug.txt', 'a', encoding='utf-8')
        
        def log_debug(msg):
            print(msg)
            debug_log.write(msg + '\n')
            debug_log.flush()
        
        log_debug(f"\n[LEFT_COL] ===== 开始检测左侧无边框列 =====")
        log_debug(f"[LEFT_COL] 表格行数={len(table) if table else 0}")
        
        if not table:
            log_debug(f"[LEFT_COL] 表格为空，跳过")
            debug_log.close()
            return table
        
        table_bbox = found_table.bbox
        # 使用 page.edges 代替 page.lines
        # edges 包含 lines 和 rects 转换后的边缘，覆盖更多PDF表格类型
        # 有些PDF表格用lines绘制，有些用rects绘制
        edges = page.edges
        
        log_debug(f"[LEFT_COL] table_bbox={table_bbox}")
        log_debug(f"[LEFT_COL] 原始edges数量={len(edges)}, lines={len(page.lines)}, rects={len(page.rects)}")
        
        # 过滤表格范围内的横线和竖线
        horizontal_lines = [
            l for l in edges 
            if abs(l['y0'] - l['y1']) < 2  # 横线
            and l['top'] >= table_bbox[1] - 5 
            and l['top'] <= table_bbox[3] + 5
        ]
        vertical_lines = [
            l for l in edges 
            if abs(l['x0'] - l['x1']) < 2  # 竖线
            and l['x0'] >= table_bbox[0] - 5 
            and l['x0'] <= table_bbox[2] + 5
        ]
        
        log_debug(f"[LEFT_COL] 找到横线{len(horizontal_lines)}条，竖线{len(vertical_lines)}条")
        
        if not horizontal_lines or not vertical_lines:
            log_debug(f"[LEFT_COL] 横线或竖线不足，跳过")
            debug_log.close()
            return table
        
        # Step 1: 检测是否有左侧无边框列
        leftmost_vertical_x = min(l['x0'] for l in vertical_lines)
        reference_x0 = min(l['x0'] for l in horizontal_lines)  # 最左侧横线的x0
        
        diff = leftmost_vertical_x - reference_x0
        threshold = 10  # 10像素阈值
        
        log_debug(f"[LEFT_COL] leftmost_vertical_x={leftmost_vertical_x:.2f}, reference_x0={reference_x0:.2f}, diff={diff:.2f}")
        
        if diff <= threshold:
            log_debug(f"[LEFT_COL] 无左侧无边框列，差值={diff:.2f}px <= {threshold}px")
            debug_log.close()
            return table
        
        log_debug(f"[LEFT_COL] 检测到左侧无边框列，差值={diff:.2f}px > {threshold}px")
        
        # Step 2: 识别level2边界（横线必须跨越左侧列的完整宽度）
        tolerance = 5
        left_col_width = leftmost_vertical_x - reference_x0
        log_debug(f"[LEFT_COL] 前10条横线x0: {[round(l['x0'], 1) for l in horizontal_lines[:10]]}")
        log_debug(f"[LEFT_COL] reference_x0={reference_x0:.1f}, leftmost_vertical_x={leftmost_vertical_x:.1f}, left_col_width={left_col_width:.1f}")
        
        level2_boundary_lines = [
            l for l in horizontal_lines
            if abs(l['x0'] - reference_x0) < tolerance  # 从最左侧开始
            and l['x1'] >= leftmost_vertical_x - tolerance  # 至少延伸到第一条竖线（跨越左侧列）
            and table_bbox[1] + 10 < l['top'] < table_bbox[3] - 10  # 排除顶底边框
        ]
        level2_boundary_lines.sort(key=lambda l: l['top'])
        log_debug(f"[LEFT_COL] 找到{len(level2_boundary_lines)}条level2边界线，y坐标: {[round(l['top'], 1) for l in level2_boundary_lines]}")
        
        if len(level2_boundary_lines) < 1:
            log_debug(f"[LEFT_COL] 无level2边界线，跳过")
            debug_log.close()
            return table
        
        # Step 3: 定义level2区域并提取文本
        level2_regions = []
        
        # 第一个区域从表格顶部到第一条边界线 = 表头区域（永远标记为表头）
        y_start = table_bbox[1]
        y_end = level2_boundary_lines[0]['top']
        region_bbox = (reference_x0, y_start, leftmost_vertical_x, y_end)
        region_crop = page.crop(region_bbox)
        text = region_crop.extract_text() or ''
        text = text.strip()
        
        # 区域0永远是表头，text设为空（表头不作为level2值）
        level2_regions.append({
            'y_start': y_start,
            'y_end': y_end,
            'text': '',  # 表头区域的text为空
            'is_header': True,
            'original_text': text,  # 保留原始文本用于调试
            'bbox': region_bbox
        })
        log_debug(f"[LEFT_COL] level2区域0(表头): y∈[{y_start:.1f}, {y_end:.1f}], 原始文本='{text}'")
        
        # 后续区域：相邻边界线之间
        for i in range(len(level2_boundary_lines) - 1):
            y_start = level2_boundary_lines[i]['top']
            y_end = level2_boundary_lines[i+1]['top']
            region_bbox = (reference_x0, y_start, leftmost_vertical_x, y_end)
            
            # 提取这个区域的文本
            region_crop = page.crop(region_bbox)
            text = region_crop.extract_text() or ''
            text = text.strip()
            
            level2_regions.append({
                'y_start': y_start,
                'y_end': y_end,
                'text': text,
                'bbox': region_bbox
            })
            log_debug(f"[LEFT_COL] level2区域{i+1}: y∈[{y_start:.1f}, {y_end:.1f}], bbox={region_bbox}, 文本='{text}'")
        
        # 最后一个区域：从最后一条边界线到表格底部
        y_start = level2_boundary_lines[-1]['top']
        y_end = table_bbox[3]
        region_bbox = (reference_x0, y_start, leftmost_vertical_x, y_end)
        region_crop = page.crop(region_bbox)
        text = region_crop.extract_text() or ''
        text = text.strip()
        if text:  # 只有非空才添加
            level2_regions.append({
                'y_start': y_start,
                'y_end': y_end,
                'text': text,
                'bbox': region_bbox
            })
            log_debug(f"[LEFT_COL] level2区域{len(level2_boundary_lines)}(到表格底部): y∈[{y_start:.1f}, {y_end:.1f}], bbox={region_bbox}, 文本='{text}'")
        else:
            # 空区域也添加，后面会处理
            level2_regions.append({
                'y_start': y_start,
                'y_end': y_end,
                'text': '',
                'bbox': region_bbox
            })
        
        # 检查：如果所有数据区域（跳过表头）的文本都是空的，则不进行左侧列提取
        data_regions = [r for r in level2_regions if not r.get('is_header', False)]
        non_empty_regions = [r for r in data_regions if r['text']]
        if not non_empty_regions:
            log_debug(f"[LEFT_COL] 所有数据区域文本为空，但检测到左侧列，插入空列以便跨页合并")
            # 仍然需要在第0列插入空值，以便跨页合并时继承上一页的level2
            for row in table:
                row.insert(0, '')
            debug_log.close()
            return table
        
        # 空值向前填充：如果某个区域为空，继承上一个有效值
        # （PDF表格中，合并单元格只在第一行显示文字，后续行为空）
        # 注意：跨页时第一个区域可能为空，保持空以便后续跨页合并处理
        last_valid_text = ''
        for i in range(len(level2_regions)):
            if level2_regions[i].get('is_header', False):
                continue  # 跳过表头
            if level2_regions[i]['text']:
                last_valid_text = level2_regions[i]['text']
            elif last_valid_text:
                # 当前区域为空，继承上一个有效值
                level2_regions[i]['text'] = last_valid_text
                log_debug(f"[LEFT_COL] 区域{i}为空，向前继承值'{_clean_text(last_valid_text)[:20]}...'")
            # 如果last_valid_text也为空，则保持当前区域为空（跨页第一个区域）
        
        # Step 4: 使用cell信息匹配每一行
        cells = found_table.cells
        if not cells:
            log_debug(f"[LEFT_COL] 无cell信息，使用等分法")
            # 备用方案：等分法
            table_height = table_bbox[3] - table_bbox[1]
            num_rows = len(table)
            avg_row_height = table_height / num_rows
            
            for row_idx, row in enumerate(table):
                cell_y = table_bbox[1] + (row_idx + 0.5) * avg_row_height
                level2_value = _find_level2_for_y(cell_y, level2_regions)
                row.insert(0, level2_value)
                log_debug(f"[LEFT_COL] 行{row_idx}: cell_y={cell_y:.1f}, level2='{level2_value}'")
        else:
            log_debug(f"[LEFT_COL] 使用cell信息匹配，共{len(cells)}个cells")
            
            # cells是bbox列表: (x0, y0, x1, y1)
            # 按y坐标分组cells，每个唯一的y0代表一行
            y_to_cells = {}
            for cell_bbox in cells:
                y0 = cell_bbox[1]  # y坐标起点
                if y0 not in y_to_cells:
                    y_to_cells[y0] = []
                y_to_cells[y0].append(cell_bbox)
            
            # 按y坐标排序，得到行的顺序
            sorted_y = sorted(y_to_cells.keys())
            log_debug(f"[LEFT_COL] 找到{len(sorted_y)}个不同的y坐标（行）: {sorted_y[:5]}...")
            
            # 为每一行分配level2值
            for row_idx, row in enumerate(table):
                if row_idx < len(sorted_y):
                    # 找到该行的第一个cell，计算中心y坐标
                    row_y0 = sorted_y[row_idx]
                    first_cell = y_to_cells[row_y0][0]
                    cell_y = (first_cell[1] + first_cell[3]) / 2  # y中心
                    level2_value = _find_level2_for_y(cell_y, level2_regions)
                    log_debug(f"[LEFT_COL] 行{row_idx}: y0={row_y0:.1f}, cell_y={cell_y:.1f}, level2='{level2_value}'")
                else:
                    level2_value = ''
                    log_debug(f"[LEFT_COL] 行{row_idx}: 超出cells范围，level2=''")
                row.insert(0, level2_value)
        
        # Step 5: 处理合并单元格（空值继承上一行）
        current_level2 = ''
        for row in table:
            if row[0]:  # 第0列非空
                current_level2 = row[0]
            else:
                row[0] = current_level2  # 继承
        
        log_debug(f"[LEFT_COL] 完成左侧列提取，共{len(table)}行")
        log_debug(f"[LEFT_COL] 前3行示例: {table[:3]}")
        debug_log.close()
        return table
        
    except Exception as e:
        log_debug(f"[LEFT_COL] 提取失败：{e}")
        import traceback
        log_debug(traceback.format_exc())
        debug_log.close()
        return table  # 出错时返回原表格


def _find_level2_for_y(y: float, level2_regions: List[Dict]) -> str:
    """根据y坐标找到对应的level2文本"""
    for region in level2_regions:
        if region['y_start'] <= y < region['y_end']:
            return region['text']
    return ''


def _read_pdf_tables_ppstructure(file_path: str) -> List[Dict[str, Any]]:
    """使用PaddleOCR TableRecognitionPipelineV2读取PDF文档的表格标题
    
    对于扫描版PDF，由于跨页合并单元格难以准确处理，只提取表格标题（level1）
    
    返回：
    [
        {'index': 0, 'title': '表1标题', 'rows': [['表1标题']]},
        {'index': 1, 'title': '表2标题', 'rows': [['表2标题']]},
    ]
    """
    print(f"[READ_PDF_PP] 开始使用PP-Structure(V2)读取PDF文档（仅提取表格标题）：{file_path}")
    
    try:
        import pymupdf  # 新版PyMuPDF导入方式
    except ImportError as e:
        raise ImportError('缺少PyMuPDF，请运行: pip install PyMuPDF') from e
    
    try:
        from paddlex import create_pipeline  # 使用paddlex的pipeline
    except ImportError as e:
        raise ImportError('缺少PaddleX，请运行: pip install paddlex') from e
    
    try:
        import tempfile
        import os
    except ImportError as e:
        raise ImportError('缺少标准库') from e
    
    try:
        # 初始化table_recognition_v2 pipeline
        pipeline = create_pipeline(pipeline='table_recognition_v2')
        print("[READ_PDF_PP] table_recognition_v2 pipeline初始化成功")
    except Exception as e:
        raise ImportError(f'table_recognition_v2 pipeline初始化失败: {e}') from e
    
    tables_data = []
    seen_titles = set()  # 用于去重
    
    # 创建临时目录存放页面图片
    temp_dir = tempfile.mkdtemp(prefix='pdf_pages_')
    
    try:
        # 打开PDF文件
        pdf_doc = pymupdf.open(file_path)
        total_pages = len(pdf_doc)
        print(f"[READ_PDF_PP] PDF共{total_pages}页")
        
        for page_num in range(total_pages):
            page = pdf_doc[page_num]
            
            # 将PDF页面转换为图像（2倍缩放确保OCR准确率）
            mat = pymupdf.Matrix(2.0, 2.0)
            pix = page.get_pixmap(matrix=mat)
            
            # 保存为临时PNG文件
            temp_img_path = os.path.join(temp_dir, f'page_{page_num}.png')
            pix.save(temp_img_path)
            
            print(f"[READ_PDF_PP] 第{page_num + 1}页图像已保存: {pix.width}x{pix.height}")
            
            # 运行table_recognition_v2进行表格识别
            result = pipeline.predict(temp_img_path)
            
            for res in result:
                table_res_list = res.get('table_res_list', [])
                layout_det_res = res.get('layout_det_res', {})
                overall_ocr_res = res.get('overall_ocr_res', {})
                
                # 从版面检测中提取table_title区域
                layout_boxes = layout_det_res.get('boxes', [])
                table_title_regions = []
                for box in layout_boxes:
                    if box.get('label') == 'table_title':
                        coord = box.get('coordinate', [])
                        if len(coord) >= 4:
                            table_title_regions.append({
                                'y_top': float(coord[1]),
                                'y_bottom': float(coord[3]),
                                'x_left': float(coord[0]),
                                'x_right': float(coord[2])
                            })
                
                # 从OCR结果中提取table_title区域的文字
                ocr_texts = overall_ocr_res.get('rec_texts', [])
                ocr_polys = overall_ocr_res.get('rec_polys', [])
                
                # 构建按y坐标排序的OCR文本列表，用于合并相邻的标题部分
                ocr_items = []
                for text, poly in zip(ocr_texts, ocr_polys):
                    if len(poly) >= 3:
                        y_center = (float(poly[0][1]) + float(poly[2][1])) / 2
                        ocr_items.append({'text': text, 'y': y_center})
                ocr_items.sort(key=lambda x: x['y'])
                
                def _extract_title_from_region(table_bbox):
                    """从table_title区域提取位于表格上方的标题文字"""
                    if not table_title_regions or not ocr_texts:
                        return None
                    
                    # 找到表格上方最近的table_title区域
                    table_top = table_bbox[1] if table_bbox and len(table_bbox) > 1 else float('inf')
                    best_region = None
                    best_distance = float('inf')
                    
                    for region in table_title_regions:
                        if region['y_bottom'] < table_top:  # 在表格上方
                            distance = table_top - region['y_bottom']
                            if distance < best_distance:
                                best_distance = distance
                                best_region = region
                    
                    if not best_region:
                        return None
                    
                    # 在该区域内收集OCR文字
                    title_texts = []
                    for text, poly in zip(ocr_texts, ocr_polys):
                        if len(poly) >= 3:
                            y_center = (poly[0][1] + poly[2][1]) / 2
                            if best_region['y_top'] <= y_center <= best_region['y_bottom']:
                                title_texts.append(text)
                    
                    return ''.join(title_texts) if title_texts else None
                
                def _is_valid_table_title(title):
                    """判断是否是有效的表格标题
                    
                    有效的表格标题通常以"表"开头，如"表1xxx"、"表2xxx"等
                    排除注释、章节标题、页码等
                    """
                    if not title:
                        return False
                    title = title.strip()
                    # 必须以"表"开头
                    if not title.startswith('表'):
                        return False
                    # 排除纯数字页码（如"—70—"）
                    import re
                    if re.match(r'^[—\-\d]+$', title):
                        return False
                    # 去除"表"和数字序号后，必须还有中文内容（实际标题）
                    # 例如："表1-1" → 无效（只有序号）
                    #       "表1-1 井工煤矿..." → 有效（有实际内容）
                    cleaned = re.sub(r'^表\s*[\d\-\.\·、]+\s*', '', title)
                    if not cleaned or len(cleaned) < 2:
                        return False
                    # 必须包含中文字符（确保不是纯符号）
                    if not re.search(r'[\u4e00-\u9fa5]', cleaned):
                        return False
                    return True
                
                # 遍历每个表格，提取标题
                for tbl in table_res_list:
                    table_bbox = tbl.get('bbox', [])
                    neighbor_texts = tbl.get('neighbor_texts', '')
                    
                    table_title = None
                    
                    # 优先：从table_title区域提取（只提取表格上方的文本，更准确）
                    if table_title_regions:
                        tbl_boxes = layout_det_res.get('boxes', [])
                        tbl_coord = None
                        for box in tbl_boxes:
                            if box.get('label') == 'table':
                                coord = box.get('coordinate', [])
                                # 找与当前表格bbox匹配的table区域
                                if table_bbox and len(coord) >= 4 and len(table_bbox) >= 4:
                                    # 简单匹配：检查坐标是否接近
                                    if abs(coord[0] - table_bbox[0]) < 50 and abs(coord[1] - table_bbox[1]) < 50:
                                        tbl_coord = coord
                                        break
                                elif not tbl_coord:
                                    tbl_coord = coord
                        
                        if tbl_coord:
                            extracted_title = _extract_title_from_region(tbl_coord)
                            if extracted_title:
                                table_title = extracted_title
                                print(f"[READ_PDF_PP] 从table_title区域提取：{table_title}")
                    
                    # 备用：使用neighbor_texts（可能包含表格下方的文本）
                    if not table_title and neighbor_texts:
                        # neighbor_texts可能包含多段文本，找以"表"开头的那段
                        import re
                        title_parts = neighbor_texts.split(';')
                        for part in title_parts:
                            part = part.strip()
                            if part.startswith('表'):
                                # 检查是否只是表序号（如"表1-2"）
                                if re.match(r'^表\s*[\d\-\.\·、]+\s*$', part):
                                    # 只是序号，尝试从OCR结果中找紧接着的标题内容
                                    table_num = part  # 保存表序号
                                    # 在OCR结果中找到这个序号，然后获取紧接着的文本
                                    for i, item in enumerate(ocr_items):
                                        if item['text'].strip() == part.strip():
                                            # 找到了序号，检查下一个OCR文本是否是标题内容
                                            if i + 1 < len(ocr_items):
                                                next_item = ocr_items[i + 1]
                                                # 检查y坐标是否接近（同一行或相邻行）
                                                if abs(next_item['y'] - item['y']) < 50:  # 相邻行
                                                    next_text = next_item['text'].strip()
                                                    # 检查是否是有效的标题内容（中文，非注释）
                                                    if re.search(r'[\u4e00-\u9fa5]', next_text) and not next_text.startswith('（'):
                                                        table_title = f"{table_num} {next_text}"
                                                        print(f"[READ_PDF_PP] 合并表序号和标题：{table_title}")
                                                        break
                                            break
                                    if table_title:
                                        break
                                else:
                                    # 包含完整标题
                                    table_title = part
                                    break
                    
                    # 验证并添加有效的表格标题
                    if table_title and _is_valid_table_title(table_title) and table_title not in seen_titles:
                        seen_titles.add(table_title)
                        tables_data.append({
                            'index': len(tables_data),
                            'title': table_title,
                            'rows': [[table_title]]  # 只有一行，即标题本身
                        })
                        print(f"[READ_PDF_PP] 第{page_num + 1}页发现表格标题：{table_title}")
        
        pdf_doc.close()
        
        if not tables_data:
            raise ValueError('PDF文件中未找到表格标题（PP-Structure）')
        
        print(f"[READ_PDF_PP] PP-Structure共提取{len(tables_data)}个表格标题")
        return tables_data
        
    except Exception as e:
        print(f"[READ_PDF_PP] PP-Structure处理失败：{e}")
        import traceback
        traceback.print_exc()
        raise ValueError(f'PP-Structure PDF读取失败：{str(e)}')
    
    finally:
        # 清理临时文件
        import shutil
        if 'temp_dir' in dir() and temp_dir and os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except Exception:
                pass


def _parse_html_table(html: str) -> List[List[str]]:
    """解析PP-Structure返回的HTML表格，提取为二维数组
    
    正确处理rowspan和colspan，确保合并单元格的值被正确填充到所有相关行
    """
    try:
        from html.parser import HTMLParser
        
        class TableHTMLParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.rows = []
                self.current_row = []
                self.current_cell = ''
                self.in_td = False
                self.in_th = False
                self.colspan = 1
                self.current_rowspan = 1
                # rowspan_tracker[col_index] = (remaining_rows, value)
                # 跟踪哪些列被上方的rowspan占据
                self.rowspan_tracker = {}
                self.current_col = 0  # 当前正在填充的列索引
            
            def handle_starttag(self, tag, attrs):
                if tag == 'tr':
                    self.current_row = []
                    self.current_col = 0
                    
                elif tag in ('td', 'th'):
                    self.in_td = (tag == 'td')
                    self.in_th = (tag == 'th')
                    self.current_cell = ''
                    self.colspan = 1
                    self.current_rowspan = 1
                    for attr_name, attr_value in attrs:
                        if attr_name == 'colspan':
                            try:
                                self.colspan = int(attr_value)
                            except:
                                pass
                        elif attr_name == 'rowspan':
                            try:
                                self.current_rowspan = int(attr_value)
                            except:
                                pass
                    
                    # 在处理当前单元格之前，先填充所有被rowspan占据的位置
                    while self.current_col in self.rowspan_tracker:
                        remaining, value = self.rowspan_tracker[self.current_col]
                        self.current_row.append(value)
                        if remaining > 1:
                            self.rowspan_tracker[self.current_col] = (remaining - 1, value)
                        else:
                            del self.rowspan_tracker[self.current_col]
                        self.current_col += 1
            
            def handle_endtag(self, tag):
                if tag in ('td', 'th'):
                    cell_value = self.current_cell.strip()
                    
                    # 添加单元格（考虑colspan）
                    for i in range(self.colspan):
                        # 先跳过被rowspan占据的位置
                        while self.current_col in self.rowspan_tracker:
                            remaining, value = self.rowspan_tracker[self.current_col]
                            self.current_row.append(value)
                            if remaining > 1:
                                self.rowspan_tracker[self.current_col] = (remaining - 1, value)
                            else:
                                del self.rowspan_tracker[self.current_col]
                            self.current_col += 1
                        
                        self.current_row.append(cell_value)
                        
                        # 如果有rowspan，记录到tracker
                        if self.current_rowspan > 1:
                            self.rowspan_tracker[self.current_col] = (self.current_rowspan - 1, cell_value)
                        
                        self.current_col += 1
                    
                    self.in_td = False
                    self.in_th = False
                    
                elif tag == 'tr':
                    # 行结束时，填充剩余的rowspan占位符
                    while self.current_col in self.rowspan_tracker:
                        remaining, value = self.rowspan_tracker[self.current_col]
                        self.current_row.append(value)
                        if remaining > 1:
                            self.rowspan_tracker[self.current_col] = (remaining - 1, value)
                        else:
                            del self.rowspan_tracker[self.current_col]
                        self.current_col += 1
                    
                    if self.current_row:
                        self.rows.append(self.current_row)
            
            def handle_data(self, data):
                if self.in_td or self.in_th:
                    self.current_cell += data
        
        parser = TableHTMLParser()
        parser.feed(html)
        
        # 后处理：确保所有行列数一致
        if parser.rows:
            max_cols = max(len(row) for row in parser.rows)
            for row in parser.rows:
                while len(row) < max_cols:
                    row.append('')
        
        return parser.rows
        
    except Exception as e:
        print(f"[PARSE_HTML] HTML表格解析失败: {e}")
        return []


def _read_pdf_tables(file_path: str) -> List[Dict[str, Any]]:
    """读取PDF文档的所有表格，智能识别跨页表格并合并
    
    返回：
    [
        {'index': 0, 'title': '表1标题', 'rows': [[...], [...]]},
        {'index': 1, 'title': '表2标题', 'rows': [[...], [...]]},
    ]
    """
    print(f"[READ_PDF] 开始读取PDF文档的表格：{file_path}")
    try:
        import pdfplumber  # type: ignore
    except Exception as e:
        raise ImportError('缺少pdfplumber，请运行: pip install pdfplumber') from e

    try:
        tables_data = []  # 逻辑表格列表
        current_table = None  # 当前正在构建的表格
        
        with pdfplumber.open(file_path) as pdf:
            # 遍历所有页面
            for page_num, page in enumerate(pdf.pages, 1):
                found_tables = page.find_tables()
                if not found_tables:
                    continue
                
                print(f"[READ_PDF] 第{page_num}页找到{len(found_tables)}个物理表格")
                
                # 逐个提取每个物理表格（不能用page.extract_table，那会合并整页）
                page_tables = []
                for tbl_idx, found_table in enumerate(found_tables):
                    try:
                        # 直接使用found_table.extract()提取特定表格
                        # 注意：不能用page.extract_table()，它会提取整页并合并多个表格
                        single_table = found_table.extract()
                        
                        if single_table:
                            print(f"[READ_PDF] 第{page_num}页表格{tbl_idx+1}提取成功，行数={len(single_table)}")
                            page_tables.append((found_table, single_table))
                    except Exception as e:
                        print(f"[READ_PDF] 第{page_num}页表格{tbl_idx+1}提取失败：{e}")
                
                # 处理这一页的所有表格
                for tbl_idx, (found_table, table) in enumerate(page_tables):
                    print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}准备检测左侧列，表格行数={len(table)}")
                    # 检测并提取左侧无边框列
                    table = _try_extract_left_column(page, found_table, table)
                    print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}检测完成，表格行数={len(table)}")
                    
                    temp_rows: List[List[str]] = []
                    for row in table:
                        cells = [str(cell).strip() if cell else '' for cell in row]
                        temp_rows.append(cells)
                    
                    # 过滤无效行（所有列都为空，或只有非第一列有零散内容的行）
                    # 保留：1) 有效数据行  2) 第一列非空的独占行
                    filtered_rows = []
                    for row in temp_rows:
                        # 跳过全空行
                        if not any(c for c in row):
                            continue
                        
                        # 如果第一列非空，保留（可能是独占行或数据行）
                        if row[0]:
                            filtered_rows.append(row)
                        # 如果第一列为空，但有多个非空列，保留（可能是数据行）
                        elif sum(1 for c in row if c) >= 2:
                            filtered_rows.append(row)
                        # 其他情况（第一列空，只有1个非空列）：跳过（溢出文本）
                        # else: 跳过
                    
                    temp_rows = filtered_rows
                    
                    # 跳过空表格
                    if not temp_rows:
                        continue
                    
                    # 提取标题（优先：独占行，备用：上方文本）
                    table_title = None
                    first_row_is_title = False
                    
                    if temp_rows:
                        first_row = temp_rows[0]
                        # 独占行判断：第一列非空，其他列全空
                        first_cell = first_row[0] if first_row else ''
                        other_cells_empty = all(not c for c in first_row[1:])
                        
                        if first_cell and other_cells_empty:
                            table_title = first_cell
                            temp_rows.pop(0)
                            first_row_is_title = True
                            print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}第一行为独占行标题：{table_title}")
                    
                    # 尝试从表格上方提取标题
                    if not first_row_is_title:
                        try:
                            table_bbox = found_table.bbox
                            if tbl_idx == 0:
                                top_y = 0
                            else:
                                prev_bbox = page_tables[tbl_idx - 1][0].bbox
                                top_y = prev_bbox[3]
                            
                            bottom_y = table_bbox[1]
                            if bottom_y > top_y:
                                top_region = page.within_bbox((0, top_y, page.width, bottom_y))
                                if top_region:
                                    top_text = top_region.extract_text() or ''
                                    lines = [l.strip() for l in top_text.split('\n') if l.strip()]
                                    if lines:
                                        table_title = lines[-1]
                                        print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}从外部文本获取标题：{table_title}")
                        except Exception as e:
                            print(f"[READ_PDF] 获取外部标题失败：{e}")
                    
                    # 判断是否为现有表格的延续
                    is_continuation = False
                    if current_table is not None:
                        # 判断依据：
                        # 1. 无新标题 OR 标题相同
                        # 2. 第一行是表头（与当前表格的表头相同）
                        # 3. 列数相同
                        
                        same_title = (not table_title) or (table_title == current_table['title'])
                        same_header = False
                        same_cols = False
                        
                        if temp_rows and current_table.get('header'):
                            # 检查第一行是否为重复表头
                            # 注意：第0列（level2列）可能因为空值填充而不同，所以比较时忽略第0列
                            curr_first = temp_rows[0]
                            prev_header = current_table['header']
                            # 比较第1列及之后的内容（忽略第0列的level2值）
                            curr_compare = curr_first[1:] if len(curr_first) > 1 else curr_first
                            prev_compare = prev_header[1:] if len(prev_header) > 1 else prev_header
                            
                            # 方法1：精确匹配
                            if curr_compare == prev_compare:
                                same_header = True
                            # 方法2：包含匹配 - 只在列数不同时使用（说明可能有左侧无边框列问题）
                            elif len(curr_first) != len(prev_header):
                                # 只要新行包含原表头的所有非空值就判定为表头
                                # 适用于：左侧无边框列导致列数不一致的情况
                                prev_non_empty = [str(v).strip() for v in prev_compare if v and str(v).strip()]
                                curr_all = [str(v).strip() for v in curr_compare]
                                if prev_non_empty and all(v in curr_all for v in prev_non_empty):
                                    # 额外检查：至少有2个非空值匹配，避免误判
                                    if len(prev_non_empty) >= 2:
                                        same_header = True
                                        print(f"[READ_PDF] 表头包含匹配成功(列数不同): prev_cols={len(prev_header)}, curr_cols={len(curr_first)}, 匹配值={prev_non_empty}")
                            # 注意：不在这里移除表头，等确定是跨页延续后再移除
                        
                        # 检查列数
                        if temp_rows and current_table['rows']:
                            curr_cols = len(temp_rows[0]) if temp_rows else 0
                            prev_cols = len(current_table['rows'][-1]) if current_table['rows'] else 0
                            same_cols = (curr_cols == prev_cols)
                            # 允许列数差1（左侧列提取可能失败）
                            close_cols = abs(curr_cols - prev_cols) <= 1
                        
                        # 判断是否延续：无新标题 + (表头相同 OR 列数相同 OR 列数接近)
                        if same_title and (same_header or same_cols or close_cols):
                            is_continuation = True
                            print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}判定为表格延续 (same_header={same_header}, same_cols={same_cols}, close_cols={close_cols})")
                    
                    if is_continuation:
                        # 确定是跨页延续，现在移除重复表头
                        if same_header and temp_rows:
                            removed_header = temp_rows.pop(0)
                            print(f"[READ_PDF] 第{page_num}页表{tbl_idx+1}移除重复表头: {removed_header[:3]}...")
                        
                        # 合并到当前表格
                        # 如果列数不同，需要补齐
                        if temp_rows and current_table['rows']:
                            prev_cols = len(current_table['rows'][-1])
                            curr_cols = len(temp_rows[0])
                            if curr_cols < prev_cols:
                                # 跨页表格少一列（可能是左侧列提取失败），在左边补空列
                                diff = prev_cols - curr_cols
                                print(f"[READ_PDF] 跨页表格列数少{diff}列，补齐左侧空列")
                                for row in temp_rows:
                                    for _ in range(diff):
                                        row.insert(0, '')
                            elif curr_cols > prev_cols:
                                # 当前表格列数更多，可能需要扩展之前的行（较少见）
                                print(f"[READ_PDF] 警告：跨页表格列数多{curr_cols - prev_cols}列")
                        
                        # 跨页level2修复：检测level2为空的行，继承上一页的level2
                        # 问题：跨页后，新页的第一个level2区域可能为空（没有向前继承的来源）
                        # 这些行应该继承上一页最后一行的level2值
                        if temp_rows and current_table['rows'] and len(temp_rows[0]) > 0:
                            prev_row = current_table['rows'][-1]
                            prev_level2 = prev_row[0] if prev_row else ''
                            prev_level2_clean = _clean_text(str(prev_level2)) if prev_level2 else ''
                            
                            if prev_level2_clean:
                                # 遍历新页的行，如果level2为空则继承上一页的level2
                                for i, row in enumerate(temp_rows):
                                    if len(row) > 0:
                                        row_level2 = row[0] if row else ''
                                        row_level2_clean = _clean_text(str(row_level2)) if row_level2 else ''
                                        
                                        if not row_level2_clean:
                                            # level2为空，继承上一页的level2
                                            row[0] = prev_level2
                                            row_level3 = row[1] if len(row) > 1 else ''
                                            row_level3_short = str(row_level3)[:15].replace('\n', ' ') if row_level3 else '(空)'
                                            print(f"[READ_PDF] 跨页行{i} level2为空，继承'{prev_level2_clean[:20]}...', level3='{row_level3_short}'")
                                        else:
                                            # 遇到非空的level2，更新继承值
                                            # 后续空行应该继承这个新的level2
                                            prev_level2 = row_level2
                                            prev_level2_clean = row_level2_clean
                        
                        current_table['rows'].extend(temp_rows)
                        print(f"[READ_PDF] 合并{len(temp_rows)}行到当前表格")
                    else:
                        # 保存旧表格，开始新表格
                        if current_table is not None:
                            # 插入标题为独占行
                            if current_table['title']:
                                max_cols = max(len(row) for row in current_table['rows']) if current_table['rows'] else 1
                                title_row = [current_table['title']] + [''] * (max_cols - 1)
                                current_table['rows'].insert(0, title_row)
                            
                            tables_data.append(current_table)
                            print(f"[READ_PDF] 保存表格{len(tables_data)}：{current_table['title']}，共{len(current_table['rows'])}行")
                        
                        # 创建新表格
                        current_table = {
                            'index': len(tables_data),
                            'title': table_title,
                            'rows': temp_rows.copy(),
                            'header': None  # 用于跨页检测
                        }
                        
                        # 记录表头（第一个非独占行）
                        for row in temp_rows:
                            if _count_non_empty(row) > 1:
                                current_table['header'] = row
                                print(f"[READ_PDF] 记录表头用于跨页检测：{row[:3]}...")
                                break
            
            # 保存最后一个表格
            if current_table is not None:
                if current_table['title']:
                    max_cols = max(len(row) for row in current_table['rows']) if current_table['rows'] else 1
                    title_row = [current_table['title']] + [''] * (max_cols - 1)
                    current_table['rows'].insert(0, title_row)
                
                tables_data.append(current_table)
                print(f"[READ_PDF] 保存最后一个表格{len(tables_data)}：{current_table['title']}，共{len(current_table['rows'])}行")
        
        if not tables_data:
            raise ValueError('PDF文件中未找到非空表格')
        
        print(f"[READ_PDF] PDF文档共读取{len(tables_data)}个逻辑表格")
        return tables_data
        
    except Exception as e:
        if 'pdfplumber' in str(e):
            raise
        raise ValueError(f'PDF文件读取失败：{str(e)}')


def _count_non_empty(row: List[str]) -> int:
    """统计行中非空单元格数量"""
    return sum(1 for c in row if c and c.strip())


def _is_single_col_row(row: List[str]) -> bool:
    """判定是否仅首列有值、其余列全空"""
    if not row:
        return False
    first_non_empty = bool(row[0] and row[0].strip())
    others_empty = all((not c or not str(c).strip()) for c in row[1:])
    return first_non_empty and others_empty


def _first_non_empty(row: List[str]) -> str:
    """返回行中第一个非空单元格的值"""
    for c in row:
        if c and c.strip():
            return c.strip()
    return ''


def _is_all_columns_filled(row: List[str]) -> bool:
    """判断是否所有列都有值（用于识别表头）"""
    if not row:
        return False
    return all(c and c.strip() for c in row)


def _contains_digit(value: str) -> bool:
    """判断字符串是否为纯数字（用于跳过序号列），支持阿拉伯数字和中文数字"""
    if not value:
        return False
    
    value = value.strip()
    
    # 检查是否为纯阿拉伯数字（如"1"、"2.0"、"3-1"）
    cleaned = value.replace('.', '').replace('-', '').replace(' ', '')
    if cleaned.isdigit():
        return True
    
    # 检查是否为纯中文数字（一、二、三、四、五、六、七、八、九、十、百、千、万）
    chinese_digits = '一二三四五六七八九十百千万'
    if all(c in chinese_digits for c in value):
        return True
    
    return False


def _remove_table_prefix(title: str) -> str:
    """去除表格标题前缀（如'表1.1.1.1 '、'表3-1-1 '、'1.2.3 '、'表2·'、'表 2 '、'表1-1标题'）"""
    if not title:
        return title
    # 匹配：可选"表" + 可选空格 + 数字序列 + 可选分隔符/空格
    # 支持的分隔符：ASCII点号(.)、连字符(-)、中文点号(·)、顿号(、)、空格
    # 例如：表1.1.1.1 、表3-1-1 、1.2.3 、表1 、表2· 、表 2 、表 3-1 、表1-1标题
    import re
    pattern = r'^表?\s*\d+(?:[\.\-·、]\d+)*[\.\-·、\s]*'
    cleaned = re.sub(pattern, '', title)
    return cleaned.strip()


def _clean_parenthetical_digits(text: str) -> str:
    """去掉括号内的阿拉伯数字和“分”，保留其他字符并移除括号本身"""
    if not text:
        return ''

    def _clean_inner(inner: str) -> str:
        # 保留非数字且非“分”的字符，维持原顺序
        filtered = ''.join(ch for ch in inner if not ch.isdigit() and ch != '分')
        # 折叠多余空格
        return ' '.join(filtered.split())

    def _repl(match):
        inner = match.group(1) or match.group(2) or ''
        cleaned = _clean_inner(inner)
        return cleaned

    text = re.sub(r'\(([^)]*)\)|（([^）]*)）', _repl, text)
    # 去除标点两侧的空格并折叠全局空白
    text = re.sub(r'\s*([、，])\s*', r'\1', text)
    text = ' '.join(text.split())
    return text.strip()


def _parse_hierarchy_from_rows(rows: List[List[str]], is_word: bool = False, log_file: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    从表格行数据中解析层级结构
    
    新逻辑（2025-12-19）：
    1. Excel/Word统一行模式：
       - 跳过第0行（标题）
       - 扫描独占行（只占一个单元格），连续独占行取最后一个作为level1
       - Word额外：识别第一个所有列有值的行作为表头，存储并跳过后续相同行
    
    2. Level2/Level3解析：
       - 跳过数字列（列中存在任何数字就整列跳过）
       - 第一个非数字列=level2
       - 第二个非数字列=level3
    
    3. Level3过滤：
       - 如果任何level3单元格超过30字，丢弃所有level3（整个表格只保留level1/level2）
    
    参数：
        rows: 表格行数据
        is_word: 是否为Word/PDF模式
        log_file: 可选的共享日志文件路径，如果为None则创建新日志文件
    """
    n = len(rows)
    if n <= 1:
        return []
    
    # 创建或使用共享日志文件
    if log_file is None:
        log_file = os.path.join(TMP_UPLOAD_FOLDER, f'parse_log_{int(time.time())}.txt')
    
    def log_both(msg):
        """同时输出到终端和文件"""
        print(msg)
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(msg + '\n')
        except Exception:
            pass
    
    log_both(f"[PARSE] ==================== 新的解析开始 ====================")
    log_both(f"[PARSE] 日志文件: {log_file}")
    log_both(f"[PARSE] 开始解析，共{n}行，Word/PDF模式={is_word}")
    
    # 调试：打印所有行数据（完整输出）
    log_both(f"[PARSE_DEBUG] ========== 完整表格数据 ==========")
    for i in range(n):
        row_data = rows[i]
        # 同时输出到控制台，确保能看到
        msg = f"[PARSE_DEBUG] 第{i}行: {row_data} (共{len(row_data)}列, {_count_non_empty(row_data)}个非空)"
        print(msg)  # 直接打印到控制台
        log_both(msg)
    
    log_both(f"[PARSE_DEBUG] ========== 开始分析 ==========")
    
    # Step 1: 检测是否存在"某列全空"的情况（除了第一行）
    # 如果某列在所有非第一行都为空，说明这个表格的某列数据缺失，不应该把后续行当作独占行
    max_cols = max(len(row) for row in rows) if rows else 0
    col_all_empty = [True] * max_cols  # 假设所有列都全空
    
    # 检查从第1行开始的所有行（跳过第0行，因为第0行可能是标题或表头）
    for i in range(1, n):
        row = rows[i]
        for col_idx in range(min(len(row), max_cols)):
            if row[col_idx]:  # 如果这一列有值
                col_all_empty[col_idx] = False
    
    # 统计有多少列是全空的（除第一行外）
    empty_cols_count = sum(1 for is_empty in col_all_empty if is_empty)
    has_empty_columns = empty_cols_count > 0
    
    log_both(f"[PARSE] 列全空检测（除第0行）：{col_all_empty}, 全空列数={empty_cols_count}")
    
    # Step 2: Level1 识别
    all_single_cell_rows: List[int] = []
    # Word/PDF：不再使用独占行，固定用标题行（第0行）作为唯一的level1
    # Excel：沿用独占行规则（仅一格非空），并做连续分组取末行
    if is_word:
        title_cell = _first_non_empty(rows[0]) if rows else ''
        level1_rows = [0] if title_cell and ('表' in title_cell) else []
        all_single_cell_rows = level1_rows.copy()
        log_both(f"[PARSE] Word/PDF模式，标题包含'表'才作为Level1：{level1_rows}，标题='{title_cell}'")
    else:
        for i in range(n):
            if _count_non_empty(rows[i]) == 1:
                # 如果存在全空列，只保留第0行的独占行
                if has_empty_columns:
                    if i == 0:
                        all_single_cell_rows.append(i)
                else:
                    all_single_cell_rows.append(i)

        log_both(f"[PARSE] 所有独占行：{all_single_cell_rows}")

        # 连续独占行分组，每组取最后一个作为level1
        level1_rows = []
        if all_single_cell_rows:
            i = 0
            while i < len(all_single_cell_rows):
                # 找连续的独占行
                group_end = i
                while group_end + 1 < len(all_single_cell_rows) and all_single_cell_rows[group_end + 1] == all_single_cell_rows[group_end] + 1:
                    group_end += 1
                # 取这组的最后一个
                level1_rows.append(all_single_cell_rows[group_end])
                i = group_end + 1

        log_both(f"[PARSE] 分组后Level1行索引：{level1_rows}")
    
    if not level1_rows:
        log_both(f"[PARSE] 未找到Level1，返回空")
        return []
    
    # Step 3: 检测数字列（只检查前3列）
    max_cols = max(len(row) for row in rows) if rows else 0
    is_digit_column = [False] * max_cols
    
    # 只检查前3列
    cols_to_check = min(3, max_cols)
    for col_idx in range(cols_to_check):
        for row in rows:
            if col_idx < len(row) and _contains_digit(row[col_idx]):
                is_digit_column[col_idx] = True
                break
    
    log_both(f"[PARSE] 前{cols_to_check}列数字列检测：{is_digit_column[:cols_to_check]}")
    
    # 找出非数字列（只在前3列中找）
    non_digit_cols = [i for i in range(cols_to_check) if not is_digit_column[i]]
    log_both(f"[PARSE] 前{cols_to_check}列非数字列索引：{non_digit_cols}")
    
    if len(non_digit_cols) < 1:
        log_both(f"[PARSE] 前{cols_to_check}列都是数字列，无法解析level2/level3")
        return []
    
    # Level2是第一个非数字列，Level3是第二个非数字列（如果存在）
    level2_col = non_digit_cols[0]
    level3_col = non_digit_cols[1] if len(non_digit_cols) > 1 else None
    log_both(f"[PARSE] Level2列={level2_col}, Level3列={level3_col if level3_col is not None else '无'}")
    
    # Step 4: 解析层级结构
    hierarchy = []
    
    for idx, level1_row_idx in enumerate(level1_rows):
        level1_title = _first_non_empty(rows[level1_row_idx])
        
        # Word/PDF表格：去除标题前缀
        if is_word:
            original_title = level1_title
            level1_title = _remove_table_prefix(level1_title)
            if original_title != level1_title:
                log_both(f"[PARSE] 去除前缀：'{original_title}' → '{level1_title}'")
        
        log_both(f"[PARSE] ========== Level1 #{idx+1} ==========")
        log_both(f"[PARSE] Level1行索引: {level1_row_idx}, 标题='{level1_title}'")
        
        # 确定这个level1的数据范围
        start = level1_row_idx + 1
        end = level1_rows[idx + 1] if idx + 1 < len(level1_rows) else n
        log_both(f"[PARSE] Level1数据范围: 第{start}行到第{end-1}行")
        
        # 在这个level1范围内查找表头（第一个非独占行即为表头）
        local_header_row = None
        local_header_idx = None
        
        for i in range(start, end):
            if i not in all_single_cell_rows:
                local_header_row = rows[i]
                local_header_idx = i
                log_both(f"[PARSE] 检测到表头：第{i}行, 内容={local_header_row}")
                break
        
        if not local_header_row:
            log_both(f"[PARSE] 未检测到表头（level1范围内无非独占行）")
        
        level2_list = []
        current_level2 = None
        
        for row_idx in range(start, end):
            row = rows[row_idx]
            
            # 跳过表头行（与local_header_row内容相同的行）
            if local_header_row and row == local_header_row:
                log_both(f"[PARSE] ❌ 跳过表头行：第{row_idx}行, 内容={row}")
                continue
            
            # 提取level2和level3
            level2_val = row[level2_col].strip() if level2_col < len(row) else ''
            level3_val = row[level3_col].strip() if level3_col is not None and level3_col < len(row) else ''
            
            # 修复：如果level2为空，但level3符合level2格式（如"X、XXX（N分）"），则将其视为level2
            # 这种情况发生在PDF跨页时，合并单元格导致level2被pdfplumber错误地放到level3列
            if not level2_val and level3_val:
                level3_clean = _clean_text(level3_val)
                # 检测level2格式：以"一、"~"十、"等中文数字开头，或包含"（N分）"的格式
                import re as re_local
                level2_pattern = r'^[一二三四五六七八九十]+\s*[、，,]\s*\S+'
                score_pattern = r'[（(]\s*\d+\s*分\s*[)）]'
                if re_local.match(level2_pattern, level3_clean) or re_local.search(score_pattern, level3_clean):
                    log_both(f"[PARSE] ⚡ 检测到level3列包含level2格式内容，修正: '{level3_clean[:30]}' → level2")
                    level2_val = level3_val
                    level3_val = ''  # 清空level3，下一列可能才是真正的level3
                    # 尝试从下一列获取level3
                    next_col = level3_col + 1 if level3_col is not None else 2
                    if next_col < len(row) and row[next_col]:
                        level3_val = row[next_col].strip()
                        log_both(f"[PARSE]    新level3从第{next_col}列获取: '{level3_val[:30] if level3_val else ''}'")
            
            log_both(f"[PARSE] ✓ 处理数据行{row_idx}: level2='{level2_val}', level3='{level3_val}', 完整={row}")
            
            # Level2有值：查找或创建level2
            if level2_val:
                # 查找是否已存在相同的level2
                existing_level2 = None
                for l2 in level2_list:
                    if l2['level2'] == level2_val:
                        existing_level2 = l2
                        break
                
                if existing_level2:
                    current_level2 = existing_level2
                else:
                    current_level2 = {'level2': level2_val, 'children': [], '_long_level3_rows': []}
                    level2_list.append(current_level2)
                
                # 同一行level3也有值，且不重复
                if level3_val and level3_val not in current_level2['children']:
                    current_level2['children'].append(level3_val)
                    if len(level3_val) > 30:
                        current_level2['_long_level3_rows'].append(row_idx)
                        print(f"[PARSE] 检测到超长level3（{len(level3_val)}字）在第{row_idx}行：{level3_val[:20]}...")
            
            # Level2空，level3有值：追加到当前level2（去重）
            elif level3_val and current_level2:
                if level3_val not in current_level2['children']:
                    current_level2['children'].append(level3_val)
                    if len(level3_val) > 30:
                        current_level2['_long_level3_rows'].append(row_idx)
                        print(f"[PARSE] 检测到超长level3（{len(level3_val)}字）在第{row_idx}行：{level3_val[:20]}...")
        
        # 记录这个level1区域的最后一个数据行
        level1_last_row = end - 1
        
        # Step 5: 处理这个level1内超过30字的level3（每个level1单独判断）
        long_rows_in_level1 = []
        for l2 in level2_list:
            long_rows_in_level1.extend(l2.get('_long_level3_rows', []))
        
        if long_rows_in_level1:
            print(f"[PARSE] Level1 '{level1_title}' 内超长level3行：{long_rows_in_level1}，区域最后行：{level1_last_row}")
            
            # 检查是否只有最后一行超过30字
            only_last_row_long = len(long_rows_in_level1) == 1 and long_rows_in_level1[0] == level1_last_row
            
            if only_last_row_long:
                # 只删除这个level1的最后一个level2
                if level2_list:
                    removed = level2_list.pop()
                    print(f"[PARSE] 只有最后一行超过30字，删除level2: {removed.get('level2')}")
            else:
                # 删除这个level1下所有level2的level3
                print(f"[PARSE] 多行超过30字，删除该level1下所有level3")
                for l2 in level2_list:
                    l2['children'] = []
        
        # 清理临时字段
        for l2 in level2_list:
            if '_long_level3_rows' in l2:
                del l2['_long_level3_rows']
        
        hierarchy.append({'level1': level1_title, 'children': level2_list})
        log_both(f"[PARSE] Level1完成，包含{len(level2_list)}个level2")
    
    log_both(f"[PARSE] ==================== 解析完成 ====================")
    log_both(f"[PARSE] 共{len(hierarchy)}个level1")
    log_both(f"[PARSE] 日志已保存到: {log_file}")
    
    return hierarchy


def _parse_word_tables_hierarchy(tables_data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """遍历所有Word表格，分别解析并平铺合并层级结构
    
    参数：
        tables_data: _read_word_tables返回的表格列表
    
    返回：
        合并后的层级结构列表（平铺）
    """
    print(f"[PARSE_WORD] 开始解析{len(tables_data)}个表格的层级结构")
    
    # 创建共享日志文件，所有表格共用
    shared_log_file = os.path.join(TMP_UPLOAD_FOLDER, f'parse_log_{int(time.time())}.txt')
    print(f"[PARSE_WORD] 共享日志文件: {shared_log_file}")
    
    all_hierarchy = []
    
    for table_data in tables_data:
        table_idx = table_data['index']
        table_title = table_data['title']
        rows = table_data['rows']
        
        print(f"[PARSE_WORD] ========== 解析表格{table_idx+1}：{table_title} ==========")
        print(f"[PARSE_WORD] 表格{table_idx+1}共{len(rows)}行数据")
        
        # 特殊处理：如果只有1行且该行就是标题本身（扫描版PDF仅提取标题的情况）
        # 直接将表格标题作为level1，不再尝试解析level2/level3
        if len(rows) == 1 and table_title:
            first_row_content = ''.join(str(cell).strip() for cell in rows[0] if cell)
            # 检查第一行内容是否就是标题（或标题的一部分）
            if first_row_content == table_title or table_title.startswith(first_row_content[:10]) or first_row_content.startswith(table_title[:10]):
                # 去除"表X"前缀，与非扫描版PDF保持一致
                clean_title = _remove_table_prefix(table_title)
                print(f"[PARSE_WORD] 表格{table_idx+1}仅包含标题，直接作为level1（扫描版PDF模式）")
                print(f"[PARSE_WORD] 去除前缀：'{table_title}' → '{clean_title}'")
                all_hierarchy.append({
                    'level1': clean_title,
                    'children': []  # 扫描版PDF不解析level2/level3
                })
                continue
        
        # 对每个表格独立解析（使用局部索引），共享日志文件
        table_hierarchy = _parse_hierarchy_from_rows(rows, is_word=True, log_file=shared_log_file)
        
        if table_hierarchy:
            print(f"[PARSE_WORD] 表格{table_idx+1}解析成功，得到{len(table_hierarchy)}个level1")
            # 平铺合并到总结果
            all_hierarchy.extend(table_hierarchy)
        else:
            print(f"[PARSE_WORD] 表格{table_idx+1}未解析到层级结构")
    
    print(f"[PARSE_WORD] 所有表格解析完成，共{len(all_hierarchy)}个level1")
    return all_hierarchy


def _fix_malformed_level2_names(name: str) -> str:
    """修正已知的错误level2/level3目录名称"""
    # 定义错误名称到正确名称的映射
    corrections = {
        "范五、岗位规": "五、岗位规范",
        "生六产、文明": "六、生产文明",
        "二、基分本）矿图（40": "二、基本矿图",
        "控三制、沉陷观测": "三、沉陷观测控制",
        "防三护、职业健康": "三、职业健康防护",
        "场六所、地面办公": "六、地面办公场所",
        "六、岗分位）规范（5": "六、岗位规范",
        "四、采装设分备）操作管理（19": "四、采装设备操作管理",
        "二管、理运输道路质量": "二、运输道路质量管理",
        "无线通信系统︵15分）": "无线通信系统",
        "人架装空置乘": "乘人架空装置",
        "冲击地压分灾）害防治（10": "冲击地压灾害防治"
    }
    
    # 如果名称在映射中，返回正确的名称
    if name in corrections:
        print(f"[FIX_NAME] 修正错误的目录名: '{name}' -> '{corrections[name]}'")
        return corrections[name]
    
    return name


def _sanitize_folder_name(name: str) -> str:
    """清理文件夹名称，替换非法字符，限制长度"""
    if not name:
        return ''
    name = _clean_parenthetical_digits(name)
    # 替换文件系统不允许的字符
    name = name.replace('/', '_').replace('\\', '_').replace(':', '_')
    name = name.replace('*', '_').replace('?', '_').replace('"', '_')
    name = name.replace('<', '_').replace('>', '_').replace('|', '_')
    # 移除换行符、回车符和制表符（直接删除，不替换为空格）
    name = name.replace('\n', '').replace('\r', '').replace('\t', '')
    # 清理多余的空格和下划线
    # 去除所有空白字符（含全角空格），避免文件夹名出现间隔
    name = re.sub(r'\s+', '', name)
    # 限制长度为50字符（避免路径过长）
    if len(name) > 50:
        name = name[:50]
    return name.strip()


def _create_folders_from_hierarchy(base_path: str, hierarchy: List[Dict[str, Any]], mine_name: str, check_type: str, original_filename: str = '') -> None:
    """根据解析的层级结构创建文件夹并记录到数据库"""
    print(f"[CREATE_FOLDERS] base_path={base_path}, hierarchy有{len(hierarchy)}个level1, original_filename={original_filename}")
    
    # 特殊文件处理：井下电气作业实操标准.pdf
    if '井下电气作业实操标准.pdf' in original_filename or '井下电气作业实操标准' in original_filename:
        print(f"[CREATE_FOLDERS_SPECIAL] 检测到特殊文件：井下电气作业实操标准，创建固定结构")
        # 创建固定的level1和level2结构
        special_structure = [
            {
                'level1': '表K1井下低压电气设备停、送电安全操作考试时间：15分钟',
                'children': [
                    {'level2': '停电准备', 'children': []},
                    {'level2': '停电安全操作', 'children': []},
                    {'level2': '送电安全操作', 'children': []}
                ]
            },
            {
                'level1': '表K2井下风电、甲烷电闭锁接线安全操作考试时间_15分钟',
                'children': [
                    {'level2': '接线前安全检查', 'children': []},
                    {'level2': '闭锁开关接线安全操作', 'children': []},
                    {'level2': '局部通风机控制开关接线安全操作', 'children': []},
                    {'level2': '甲烷监控分站接线安全操作', 'children': []},
                    {'level2': '合计', 'children': []}
                ]
            }
        ]
        # 将特殊结构追加到现有hierarchy
        hierarchy = list(hierarchy) + special_structure
        print(f"[CREATE_FOLDERS_SPECIAL] 已追加特殊结构，现在共有{len(hierarchy)}个level1")
    
    for idx, item in enumerate(hierarchy):
        level1_name = _sanitize_folder_name(item['level1'])
        print(f"[CREATE_L1] #{idx+1} 原始名称: {item['level1']}, 清理后: {level1_name}")
        if not level1_name:
            print(f"[CREATE_L1_SKIP] level1名称为空，跳过")
            continue
        
        # 过滤掉无效的level1名称（完全匹配）
        invalid_level1_names = {"井下电气设备防爆安全检查，见表K6。"}
        if item['level1'] in invalid_level1_names or level1_name in invalid_level1_names:
            print(f"[CREATE_L1_SKIP] 跳过无效的level1名称: '{item['level1']}'")
            continue
        
        level1_path = os.path.join(base_path, level1_name)
        print(f"[CREATE_L1_PATH] {level1_path}")
        try:
            os.makedirs(level1_path, exist_ok=True)
            print(f"[CREATE_L1_SUCCESS] 文件夹创建成功")
        except Exception as e:
            print(f"[CREATE_L1_ERROR] 创建失败: {e}")
            raise
        
        try:
            _ensure_folder_record(level1_path, mine_name, check_type, level1_name)
            print(f"[CREATE_L1_DB] 数据库记录成功")
        except Exception as e:
            print(f"[CREATE_L1_DB_ERROR] 数据库记录失败: {e}")
        
        level2_items = item.get('children', [])
        print(f"[CREATE_L1] 有{len(level2_items)}个level2")
        
        for l2_idx, level2_item in enumerate(level2_items):
            level2_name = _sanitize_folder_name(level2_item.get('level2', ''))
            # 修正已知的错误level2名称
            level2_name = _fix_malformed_level2_names(level2_name)
            if not level2_name:
                continue
            
            # 跳过无效的level2名称（完全匹配）
            invalid_level2_names = {"必备条件", "项目", ".", "得分", "矿井加权得分", "智能信息系统"}
            if level2_name in invalid_level2_names:
                print(f"[CREATE_L2_SKIP] 跳过无效的level2名称: '{level2_name}'")
                continue
            
            level2_path = os.path.join(level1_path, level2_name)
            print(f"[CREATE_L2] #{l2_idx+1} {level2_path}")
            try:
                os.makedirs(level2_path, exist_ok=True)
                _ensure_folder_record(level2_path, mine_name, check_type, level2_name)
            except Exception as e:
                print(f"[CREATE_L2_ERROR] {e}")
            
            level3_items = level2_item.get('children', [])
            for l3_idx, level3_name in enumerate(level3_items):
                level3_name = _sanitize_folder_name(level3_name)
                # 修正已知的错误level3名称
                level3_name = _fix_malformed_level2_names(level3_name)
                if not level3_name:
                    continue
                
                level3_path = os.path.join(level2_path, level3_name)
                print(f"[CREATE_L3] #{l3_idx+1} {level3_path}")
                try:
                    os.makedirs(level3_path, exist_ok=True)
                    _ensure_folder_record(level3_path, mine_name, check_type, level3_name)
                except Exception as e:
                    print(f"[CREATE_L3_ERROR] {e}")
    
    print(f"[CREATE_FOLDERS_DONE] 文件夹创建完成")


def process_checklist_file(file_path: str, original_filename: str, mine_name: Optional[str] = None, check_type: Optional[str] = None, check_name: Optional[str] = None) -> Tuple[str, str]:
    # Strictly use user-provided values; do NOT auto-detect
    check_type = sanitize_name(check_type or '')
    mine_name = sanitize_name(mine_name or '')
    user_defined_title = sanitize_name(check_name or '')
    if not check_type or not mine_name:
        raise ValueError('未提供矿区或检查类型')
    date_tag = _extract_date_tag(original_filename)
    
    # 判断是否为Word或PDF文件
    ext = os.path.splitext(file_path)[1].lower()
    is_word = ext in ('.doc', '.docx', '.pdf')

    # New order: mine -> category -> main_title_date -> sub_checklist
    # 在检查清单根目录下创建结构：矿区 -> 检查类别 -> 主标题 -> 子清单
    mine_root = os.path.join(CHECKLIST_ROOT, mine_name)
    os.makedirs(mine_root, exist_ok=True)
    # Ensure master table has this mine
    _ensure_mine_record(mine_name)
    # 记录矿区根（可选，如不需要可注释）
    _ensure_folder_record(mine_root, mine_name, None, mine_name)

    category_path = os.path.join(mine_root, check_type)
    os.makedirs(category_path, exist_ok=True)
    # 记录检查类别目录
    _ensure_folder_record(category_path, mine_name, check_type, check_type)

    main_title = user_defined_title or None
    
    # 仅对Excel文件提取主标题（从第一个非空单元格）
    if not is_word and not main_title:
        try:
            xls = pd.ExcelFile(file_path)
            for sheet_name in xls.sheet_names:
                try:
                    df = pd.read_excel(xls, sheet_name=sheet_name, header=None)
                    for _, row in df.iterrows():
                        for cell in row:
                            if isinstance(cell, str) and cell.strip():
                                main_title = sanitize_name(cell.strip())
                                break
                        if main_title:
                            break
                    if main_title:
                        break
                except Exception:
                    continue
        except Exception:
            pass

    if not user_defined_title and date_tag and main_title and date_tag not in main_title:
        main_title = f"{main_title}_{date_tag}"
    if not main_title:
        main_title = f"检查清单_{int(time.time())}"

    main_title_path = os.path.join(category_path, main_title)
    os.makedirs(main_title_path, exist_ok=True)
    # 记录主标题目录
    _ensure_folder_record(main_title_path, mine_name, check_type, main_title)
    # 将第三层目录（主标题）作为检查项写入 checks 表，仅第三级
    try:
        mid = _get_mine_id_by_name(mine_name)
        if mid is None:
            _ensure_mine_record(mine_name)
            mid = _get_mine_id_by_name(mine_name)
        # 打印拟插入 checks 表的数据，便于调试
        checks_data = {
            'name': main_title,
            'mine_name': mine_name,
            'mine_id': mid,
            'category': check_type,
            'status': 1,
        }
        print(f"[CHECKS_INSERT_CANDIDATE] {checks_data}")
        try:
            affected = execute(
                'INSERT IGNORE INTO checks(name,mine_name,mine_id,category,status) VALUES(%s,%s,%s,%s,1)',
                (main_title, mine_name, mid, check_type)
            )
            if affected and affected > 0:
                print(f"[CHECKS_INSERT_OK] 新建检查: name={main_title}, mine_name={mine_name}, mine_id={mid}, category={check_type}")
            else:
                print(f"[CHECKS_INSERT_IGNORED] 检查已存在，继续授权: name={main_title}, mine_name={mine_name}, category={check_type}")
            
            # 无论检查是新建还是已存在，都执行授权逻辑（INSERT IGNORE保证幂等）
            try:
                # 获取检查的 ID
                check_id_result = query('SELECT id FROM checks WHERE name=%s AND mine_name=%s AND category=%s LIMIT 1', 
                                       (main_title, mine_name, check_type))
                check_id = check_id_result[0][0] if check_id_result else None
                print(f'[自动授权-查询检查ID] check_id={check_id}, name={main_title}, mine_name={mine_name}, category={check_type}')
                
                if not check_id:
                    print(f'[自动授权-失败] 无法获取检查ID，跳过授权')
                else:
                    # 1. 授权给所有系统管理员
                    admin_users = query("SELECT id FROM users WHERE role='admin'") or []
                    print(f'[自动授权-系统管理员] 找到 {len(admin_users)} 个系统管理员')
                    admin_success = 0
                    for (user_id,) in admin_users:
                        try:
                            aff = execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                   (user_id, mine_name, check_type, mid, main_title, check_id))
                            if aff and aff > 0:
                                admin_success += 1
                                print(f'[自动授权-系统管理员] user_id={user_id} 授权成功')
                            else:
                                print(f'[自动授权-系统管理员] user_id={user_id} 已存在授权记录')
                        except Exception as e_admin:
                            print(f'[自动授权-系统管理员-错误] user_id={user_id}, 错误: {e_admin}')
                    print(f'[自动授权-系统管理员-完成] 新增授权 {admin_success}/{len(admin_users)} 个')
                    
                    # 2. 授权给该矿区的所有矿区管理员
                    print(f'[自动授权-矿区管理员] 查询矿区={mine_name}的矿区管理员')
                    mine_admin_users = query(
                        "SELECT DISTINCT u.id FROM users u "
                        "INNER JOIN user_mines um ON u.id = um.user_id "
                        "WHERE u.role='mine_admin' AND um.mine=%s", 
                        (mine_name,)
                    ) or []
                    print(f'[自动授权-矿区管理员] 找到 {len(mine_admin_users)} 个矿区管理员')
                    mine_admin_success = 0
                    for (user_id,) in mine_admin_users:
                        try:
                            aff = execute('INSERT IGNORE INTO user_checks (user_id, mine_name, category, mine_id, check_name, check_id) VALUES (%s, %s, %s, %s, %s, %s)', 
                                   (user_id, mine_name, check_type, mid, main_title, check_id))
                            if aff and aff > 0:
                                mine_admin_success += 1
                                print(f'[自动授权-矿区管理员] user_id={user_id} 授权成功')
                            else:
                                print(f'[自动授权-矿区管理员] user_id={user_id} 已存在授权记录')
                        except Exception as e_mine:
                            print(f'[自动授权-矿区管理员-错误] user_id={user_id}, 错误: {e_mine}')
                    print(f'[自动授权-矿区管理员-完成] 新增授权 {mine_admin_success}/{len(mine_admin_users)} 个')
                    
                    # 验证写入结果
                    verify_result = query('SELECT COUNT(*) FROM user_checks WHERE check_id=%s', (check_id,))
                    total_count = verify_result[0][0] if verify_result else 0
                    print(f'[自动授权-验证] user_checks表中check_id={check_id}共有{total_count}条授权记录')
                    
            except Exception as e:
                import traceback
                print(f'[自动授权-异常] {e}')
                traceback.print_exc()
        except Exception as e:
            print(f"[CHECKS_INSERT_FALLBACK] 使用简化插入: name={main_title}, 错误: {e}")
            # 回退仅写入名称，兼容最简 checks 表
            try:
                execute('INSERT IGNORE INTO checks(name) VALUES(%s)', (main_title,))
                print(f"[CHECKS_INSERT_NAME_ONLY_OK] name={main_title}")
            except Exception as e2:
                print(f"[CHECKS_INSERT_NAME_ONLY_FAIL] name={main_title}, 错误: {e2}")
    except Exception as e:
        print(f"[CHECKS_INSERT_ERROR] 无法准备插入数据: {e}")

    # 使用新的解析逻辑：基于表格结构解析层级，不再依赖关键字
    print(f"[PARSE_START] ==================== 解析流程开始 ====================")
    print(f"[PARSE_START] 开始解析文件: {file_path}")
    print(f"[PARSE_START] main_title_path={main_title_path}")
    print(f"[PARSE_START] mine_name={mine_name}, check_type={check_type}")
    
    # 在解析前立即创建日志文件测试
    test_log = os.path.join(TMP_UPLOAD_FOLDER, f'upload_test_{int(time.time())}.txt')
    try:
        with open(test_log, 'w', encoding='utf-8') as f:
            f.write(f'测试日志创建成功\n文件: {file_path}\n')
        print(f"[TEST_LOG] 测试日志文件已创建: {test_log}")
    except Exception as e:
        print(f"[TEST_LOG_ERROR] 创建测试日志失败: {e}")
    
    try:
        # Word/PDF文件使用独立表格处理，Excel使用原有逻辑
        if ext in ('.docx', '.doc'):
            print(f"[PARSE_START] Word文档使用独立表格处理逻辑...")
            tables_data = _read_word_tables(file_path)
            print(f"[PARSE_READ] 读取了 {len(tables_data)} 个表格")
            
            hierarchy = _parse_word_tables_hierarchy(tables_data)
            print(f"[PARSE_RESULT] 解析得到 {len(hierarchy) if hierarchy else 0} 个 level1")
        elif ext == '.pdf':
            print(f"[PARSE_START] PDF文档使用智能分流处理逻辑...")
            
            # 智能分流策略：
            # 1. 先检测是否为扫描版PDF
            # 2. 文字版：尝试Camelot（需要Ghostscript）→ pdfplumber
            # 3. 扫描版：PP-Structure（OCR）
            
            tables_data = None
            
            # 检测PDF类型：尝试提取文本判断
            is_scanned = False
            try:
                try:
                    import fitz
                except ImportError:
                    import pymupdf as fitz
                doc = fitz.open(file_path)
                total_pages = len(doc)
                # 检查前3页的文本量
                pages_to_check = min(3, total_pages)
                text_chars = 0
                for page_num in range(pages_to_check):
                    page = doc[page_num]
                    text_chars += len(page.get_text())
                doc.close()
                
                # 如果每页平均少于100个字符，可能是扫描版
                avg_chars = text_chars / pages_to_check if pages_to_check > 0 else 0
                is_scanned = avg_chars < 100
                print(f"[PARSE_PDF] PDF类型检测: 前{pages_to_check}页平均{avg_chars:.0f}字符, {'扫描版' if is_scanned else '文字版'}")
            except Exception as detect_err:
                print(f"[PARSE_PDF] PDF类型检测失败: {detect_err}，假定为文字版")
            
            if is_scanned:
                # 扫描版：使用PP-Structure
                try:
                    print(f"[PARSE_PDF] 扫描版PDF，使用PP-Structure提取表格...")
                    tables_data = _read_pdf_tables_ppstructure(file_path)
                    print(f"[PARSE_PDF] PP-Structure成功，读取了 {len(tables_data)} 个表格")
                except Exception as pp_err:
                    print(f"[PARSE_PDF] PP-Structure失败: {pp_err}")
            
            if tables_data is None:
                # 文字版：使用pdfplumber
                print(f"[PARSE_PDF] 使用pdfplumber提取表格...")
                tables_data = _read_pdf_tables(file_path)
                print(f"[PARSE_PDF] pdfplumber成功，读取了 {len(tables_data)} 个表格")
            
            print(f"[PARSE_READ] 读取了 {len(tables_data)} 个表格")
            
            hierarchy = _parse_word_tables_hierarchy(tables_data)
            print(f"[PARSE_RESULT] 解析得到 {len(hierarchy) if hierarchy else 0} 个 level1")
        else:
            # Excel使用原有逻辑（合并处理）
            print(f"[PARSE_START] 准备读取表格数据...")
            rows = _read_sheet_rows(file_path, 0)
            print(f"[PARSE_READ] 读取了 {len(rows)} 行数据")
            
            hierarchy = _parse_hierarchy_from_rows(rows, is_word=False)
            print(f"[PARSE_RESULT] 解析得到 {len(hierarchy) if hierarchy else 0} 个 level1")
        
        if hierarchy:
            print(f"[PARSE_SUCCESS] 解析成功，共 {len(hierarchy)} 个 level1")
            # 打印解析结果摘要
            for idx, item in enumerate(hierarchy):
                l1 = item.get('level1', '')
                l2_count = len(item.get('children', []))
                print(f"[PARSE_SUMMARY] Level1 #{idx+1}: {l1} ({l2_count}个level2)")
            
            # 根据层级结构创建文件夹
            print(f"[PARSE_CREATE] 开始创建文件夹...")
            _create_folders_from_hierarchy(main_title_path, hierarchy, mine_name, check_type, original_filename)
            print(f"[PARSE_CREATE_DONE] 文件夹创建完成")
        else:
            print(f"[PARSE_EMPTY] 未解析到层级结构，不创建子文件夹")
    except Exception as e:
        import traceback
        print(f"[PARSE_ERROR] 解析失败: {e}")
        traceback.print_exc()
        # 重新抛出异常，让上层知道出错了
        raise

    return main_title_path, main_title


def handle_checklist_upload(file_storage, mine_name: Optional[str] = None, check_type: Optional[str] = None, check_name: Optional[str] = None, uploader: Optional[str] = None) -> dict:
    original_filename = file_storage.filename
    print(f"[UPLOAD_START] 开始处理检查清单上传: {original_filename}")
    print(f"[UPLOAD_PARAMS] mine_name={mine_name}, check_type={check_type}, check_name={check_name}")
    if original_filename == '':
        return {'success': False, 'error': '没有选择文件'}
    if not allowed_file(original_filename, ALLOWED_CHECKLIST_EXTENSIONS):
        return {'success': False, 'error': '不支持的检查清单格式'}
    # 统一使用临时上传目录存放临时文件
    os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
    _, orig_ext = os.path.splitext(original_filename)
    ext_lower = (orig_ext or '').lower()
    tmp_ext = orig_ext if orig_ext else '.xls'
    tmp_path = os.path.join(TMP_UPLOAD_FOLDER, f'__tmp_{int(time.time())}{tmp_ext}')
    file_storage.save(tmp_path)
    try:
        # Require explicit mine and check type when provided
        try:
            target_folder, main_title = process_checklist_file(
                tmp_path,
                original_filename,
                mine_name=mine_name,
                check_type=check_type,
                check_name=check_name,
            )
        except Exception as parse_error:
            # 解析失败，清理临时文件并返回错误
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            error_msg = str(parse_error)
            err_lower = error_msg.lower()

            # 根据扩展名优先选择提示，避免 PDF 命中 Word 的“未找到非空表格”提示
            if ext_lower in ('.xls', '.xlsx') and ('xlrd' in err_lower or 'openpyxl' in err_lower):
                return {'success': False, 'error': '文件格式错误或无法读取Excel文件，请检查文件是否损坏'}
            if ext_lower in ('.pdf',) and ('pdf文件中未找到非空表格' in err_lower or 'pdf文件读取失败' in err_lower or '未找到非空表格' in error_msg):
                return {'success': False, 'error': 'PDF文件未找到可解析的表格，可能是扫描版PDF'}
            if ext_lower in ('.doc', '.docx') and ('python-docx' in err_lower or 'word文件无法读取' in err_lower or '未找到非空表格' in error_msg):
                return {'success': False, 'error': 'Word文件格式错误或未找到表格，请检查文件（可能是扫描版或无表格）'}
            if 'no module named' in err_lower:
                return {'success': False, 'error': '系统配置错误，请联系管理员（缺少Excel处理模块）'}

            return {'success': False, 'error': f'检查清单解析失败：{error_msg}，请检查文件格式是否正确'}
        
        # Move file into main_title_path (keep original name sanitized)
        safe_name = re.sub(r'[\\/*?:"<>|]', '', original_filename) or f"checklist_{int(time.time())}.xls"
        dest_path = os.path.join(target_folder, safe_name)
        # 去重：若同名文件已存在，则不上传，删除临时文件并返回提示
        if os.path.exists(dest_path):
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            return {'success': False, 'error': '同名文件已存在，已跳过上传'}
        # 保存文件
        os.replace(tmp_path, dest_path)
        # 尝试落库：先确保 folders 记录，再插入 files 记录（与 mine_docs 架构一致）
        try:
            size = os.path.getsize(dest_path)
            # 确认/创建 folders 记录
            rows = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target_folder,))
            if rows:
                folder_id = rows[0][0]
            else:
                execute('INSERT INTO folders(path, mine, category, title) VALUES (%s,%s,%s,%s)', (target_folder, mine_name, check_type, main_title))
                # 重新读取以获取自增ID（在 autocommit 环境下更稳妥）
                rows2 = query('SELECT id FROM folders WHERE path=%s LIMIT 1', (target_folder,))
                folder_id = rows2[0][0] if rows2 else None

            # 若同路径文件已存在于 DB，则跳过插入
            existing = query('SELECT id FROM files WHERE path=%s LIMIT 1', (dest_path,))
            if not existing:
                # 解析上传者ID
                uploader_id = None
                if uploader:
                    try:
                        u = query('SELECT id FROM users WHERE username=%s LIMIT 1', (uploader,))
                        uploader_id = u[0][0] if u else None
                    except Exception:
                        uploader_id = None
                # 插入文件记录
                execute('INSERT INTO files(folder_id, name, path, size, uploader_id) VALUES (%s,%s,%s,%s,%s)', (folder_id, os.path.basename(dest_path), dest_path, size, uploader_id))
        except Exception:
            # best-effort，忽略写库错误
            pass
        # 同时返回拟插入 checks 表的数据，方便前端核对
        checks_data = {
            'name': main_title,
            'mine_name': mine_name,
            'mine_id': None,
            'category': check_type,
            'status': 1,
        }
        try:
            checks_data['mine_id'] = _get_mine_id_by_name(mine_name)
        except Exception:
            checks_data['mine_id'] = None
        
        # 返回成功，并标记需要刷新session（因为新增了检查权限）
        return {
            'success': True, 
            'path': target_folder, 
            'main_title': main_title, 
            'checks_candidate': checks_data,
            'need_refresh_session': True  # 提示前端需要刷新session
        }
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return {'success': False, 'error': f'文件处理失败: {str(e)}'}
