#!/usr/bin/env python3
"""
checklist_folder_builder.py

快速测试工具：根据 Excel (xls/xlsx) 中的结构自动推断三级层级并（可选）在磁盘上创建对应的文件夹树。

解析策略（实现了用户描述的规则）：
- 首先检测前 5 行是否存在“独占一行”的行（即该行只有一个非空单元格，通常是合并标题行）。
- 若存在此类行，则按行分割为 level1（子检查1）区域：以该独占行为 level1 标题，找到它下面第一行不再独占的行，然后从该行的下一行开始解析内容。
- 在内容区域中：遇到第 1 列有值的行，创建一个 level2（子检查2）；随后将接下来若干行中第 2 列非空的值作为该 level2 的 level3（子检查3），直到遇到新的第 1 列非空行（表示下一个 level2）或遇到下一个 level1。
- 若在解析到下一个 level1 时，发现之前刚创建的 level2 是孤立的（可选的清理策略），会按约定删除该 level2 及其已收集的 level3（脚本里做了保守处理并记录警告）。

用法示例（PowerShell）：
  python sys\tools\checklist_folder_builder.py "路径\\到\\文件.xlsx" --out "D:\\temp\\out" --dry-run

依赖：openpyxl（如未安装：pip install openpyxl）
"""

from __future__ import annotations

import argparse
import os
import pathlib
import pprint
from typing import List, Dict, Any

try:
    import openpyxl
except Exception:
    openpyxl = None

try:
    import xlrd
except Exception:
    xlrd = None


def read_sheet_rows(path: str, sheet_name_or_index=0) -> List[List[str]]:
    """读取 xls/xlsx 的二维字符串行列表，自动根据扩展名选择解析库。

    支持：
    - .xlsx 使用 openpyxl
    - .xls 使用 xlrd（注意：需要安装旧版 xlrd 支持 xls：pip install xlrd==1.2.0）
    """
    ext = os.path.splitext(path)[1].lower()
    rows: List[List[str]] = []
    if ext == '.xls':
        if xlrd is None:
            raise RuntimeError('读取 .xls 需要安装 xlrd（兼容旧格式），请运行: pip install xlrd==1.2.0')
        book = xlrd.open_workbook(path, formatting_info=False)
        if isinstance(sheet_name_or_index, int):
            sheet = book.sheet_by_index(sheet_name_or_index)
        else:
            sheet = book.sheet_by_name(sheet_name_or_index)
        for r in range(sheet.nrows):
            rv = sheet.row_values(r)
            rows.append([(c.strip() if isinstance(c, str) else (str(c).strip() if c is not None else '')) for c in rv])
        return rows

    # 默认尝试 openpyxl（xlsx）
    if openpyxl is None:
        raise RuntimeError('请先安装 openpyxl: pip install openpyxl')
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if isinstance(sheet_name_or_index, int):
        sheet = wb.worksheets[sheet_name_or_index]
    else:
        sheet = wb[sheet_name_or_index]
    for r in sheet.iter_rows(values_only=True):
        rows.append([(c.strip() if isinstance(c, str) else (str(c).strip() if c is not None else '')) for c in r])
    return rows


def count_non_empty(row: List[str]) -> int:
    return sum(1 for c in row if c and str(c).strip())


def first_non_empty(row: List[str]) -> str:
    for c in row:
        if c and str(c).strip():
            return str(c).strip()
    return ''


def parse_hierarchy_from_rows(rows: List[List[str]], header_scan_rows: int = 5) -> List[Dict[str, Any]]:
    """
    按用户描述的规则解析 rows（二维字符串列表）为三级层级结构。

    返回格式：
      [ { 'level1': str, 'children': [ { 'level2': str, 'children': [str, ...] }, ... ] }, ... ]

    关键假设与实现说明见模块顶部 docstring。
    """
    n = len(rows)
    # 1) 检测所有行中的独占行（只有一个非空单元格），但排除第一行（通常是文档总标题）
    # 并且只有包含特定关键词（如"检查清单"）的才作为 level1 分界
    header_rows = []
    for i in range(1, n):  # 从第二行开始扫描（跳过第一行）
        if count_non_empty(rows[i]) == 1:
            val = first_non_empty(rows[i])
            # 只有包含"检查清单"、"清单"等关键词的独占行才作为 level1
            if '检查清单' in val or '清单' in val or '重点检查' in val:
                header_rows.append(i)

    if not header_rows:
        # 没有检测到特殊结构，尝试按第一列/第二列的层级猜测（退化方案）
        return parse_fallback_by_columns(rows)

    hierarchy: List[Dict[str, Any]] = []
    i = 0
    # 遍历表格，寻找 header_rows 作为 level1 分界
    while i < n:
        if i in header_rows:
            level1_title = first_non_empty(rows[i])
            # 向下找到第一行不再独占的那一行（该行通常是 column header 或第一条数据行）
            j = i + 1
            while j < n and count_non_empty(rows[j]) == 1:
                j += 1

            # 按用户描述，从该行的下一行开始扫描作为内容行
            k = j + 1
            level2_list: List[Dict[str, Any]] = []
            while k < n and (k not in header_rows):
                row = rows[k]
                col1 = row[0].strip() if len(row) > 0 and row[0] else ''
                col2 = row[1].strip() if len(row) > 1 and row[1] else ''

                if col1:
                    # 遇到 level2
                    current_level2 = {'level2': col1, 'children': []}
                    level2_list.append(current_level2)
                    # 如果同一行第二列也有值，把它作为该 level2 的第一个 level3
                    if col2:
                        current_level2['children'].append(col2)
                    k += 1
                    # 收集后续行中第二列的内容作为 level3，直到遇到下一行的第1列非空（表示新的 level2）或到达下一个 level1
                    while k < n and (k not in header_rows):
                        r2 = rows[k]
                        f = r2[0].strip() if len(r2) > 0 and r2[0] else ''
                        s = r2[1].strip() if len(r2) > 1 and r2[1] else ''
                        if f:
                            # 下一个 level2，停止收集 level3
                            break
                        if s:
                            current_level2['children'].append(s)
                        k += 1
                    continue
                else:
                    # 当前行第1列为空，可能是 level3 的延续，也可能是空行
                    # 如果第2列有值但尚未建立 level2，则把它归到一个匿名 level2 中
                    if col2:
                        if not level2_list:
                            # 创建一个占位 level2（保守策略），但记录警告
                            placeholder = {'level2': '(未命名)', 'children': [col2]}
                            level2_list.append(placeholder)
                        else:
                            level2_list[-1]['children'].append(col2)
                    k += 1

            # 在遇到下一个 level1 时，按用户要求删除之前生成的那一条子检查2和对应的子检查3
            # 如果已经有 level2 内容，删除最后一个 level2
            if level2_list and k < n and k in header_rows:
                removed = level2_list.pop()
                next_level1_name = first_non_empty(rows[k]) if k < n else '(文档结束)'
                print(f'[INFO] 遇到新的 level1 "{next_level1_name}"，删除前一个 level1 的最后一个 level2: "{removed.get("level2")}" 及其 {len(removed.get("children", []))} 个 level3')

            hierarchy.append({'level1': level1_title, 'children': level2_list})
            i = k
        else:
            i += 1

    # 对最后一个 level1 也删除其最后一个 level2 及其所有 level3
    if hierarchy and hierarchy[-1].get('children'):
        last_level1 = hierarchy[-1]
        if last_level1['children']:
            removed = last_level1['children'].pop()
            print(f'[INFO] 对最后一个 level1 "{last_level1["level1"]}"，删除其最后一个 level2: "{removed.get("level2")}" 及其 {len(removed.get("children", []))} 个 level3')

    return hierarchy


def parse_fallback_by_columns(rows: List[List[str]]) -> List[Dict[str, Any]]:
    """
    当没有检测到"检查清单"关键词的独占行时的退化解析：
    按列解析层级结构（从第三行开始，跳过第一行标题和第二行表头）：
    - 第一列（A列）：level1（子检查1）
    - 第二列（B列）：level2（子检查2）
    - 第三列（C列）：level3（子检查3）
    
    例如：
    - A列"井下组" → level1
    - B列"工作面" → level2
    - C列"848工作面"、"932外工作面"... → level3
    """
    n = len(rows)
    if n <= 2:
        return []
    
    hierarchy: List[Dict[str, Any]] = []
    current_level1: Dict[str, Any] | None = None
    current_level2: Dict[str, Any] | None = None
    
    # 从第三行开始解析（跳过第一行标题和第二行表头）
    for i in range(2, n):
        row = rows[i]
        if len(row) < 3:
            continue
            
        col1 = row[0].strip() if row[0] else ''
        col2 = row[1].strip() if row[1] else ''
        col3 = row[2].strip() if row[2] else ''
        
        # 第一列有值：新的 level1（子检查1）
        if col1:
            # 保存之前的 level1（如果有的话，先删除其最后一个 level2）
            if current_level1 and current_level1.get('children'):
                removed = current_level1['children'].pop()
                print(f'[INFO] 列模式：为 level1 "{current_level1["level1"]}" 删除最后一个 level2: "{removed.get("level2")}" 及其 {len(removed.get("children", []))} 个 level3')
            if current_level1:
                hierarchy.append(current_level1)
            
            current_level1 = {'level1': col1, 'children': []}
            current_level2 = None
            
            # 如果同一行第二列也有值，创建 level2
            if col2:
                current_level2 = {'level2': col2, 'children': []}
                current_level1['children'].append(current_level2)
                # 如果同一行第三列也有值，添加为 level3
                if col3:
                    current_level2['children'].append(col3)
            # 如果第二列空但第三列有值，将第三列作为 level3 添加到当前 level2（如果有）
            elif col3 and current_level2:
                current_level2['children'].append(col3)
        
        # 第一列空，第二列有值：新的 level2（子检查2）
        elif col2:
            # 必须已经有 level1
            if not current_level1:
                continue  # 跳过，等待第一列出现
            
            current_level2 = {'level2': col2, 'children': []}
            current_level1['children'].append(current_level2)
            
            # 如果同一行第三列也有值，添加为 level3
            if col3:
                current_level2['children'].append(col3)
        
        # 第一、二列都空，第三列有值：level3（子检查3）
        elif col3:
            if current_level2:
                current_level2['children'].append(col3)
    
    # 保存最后一个 level1（也要删除其最后一个 level2）
    if current_level1:
        if current_level1.get('children'):
            removed = current_level1['children'].pop()
            print(f'[INFO] 列模式：为最后的 level1 "{current_level1["level1"]}" 删除最后一个 level2: "{removed.get("level2")}" 及其 {len(removed.get("children", []))} 个 level3')
        hierarchy.append(current_level1)
    
    return hierarchy


def make_dirs_from_hierarchy(base: str, hierarchy: List[Dict[str, Any]], dry_run: bool = True) -> None:
    base_path = pathlib.Path(base)
    for lvl1 in hierarchy:
        l1 = sanitize_filename(lvl1.get('level1') or 'level1')
        l1_path = base_path / l1
        if dry_run:
            print(f'[DRY] mkdir {l1_path}')
        else:
            l1_path.mkdir(parents=True, exist_ok=True)
        for lvl2 in lvl1.get('children', []) or []:
            l2 = sanitize_filename(lvl2.get('level2') or 'level2')
            l2_path = l1_path / l2
            if dry_run:
                print(f'    [DRY] mkdir {l2_path}')
            else:
                l2_path.mkdir(parents=True, exist_ok=True)
            for lvl3 in lvl2.get('children', []) or []:
                l3 = sanitize_filename(lvl3 or 'level3')
                l3_path = l2_path / l3
                if dry_run:
                    print(f'        [DRY] mkdir {l3_path}')
                else:
                    l3_path.mkdir(parents=True, exist_ok=True)


def sanitize_filename(name: str) -> str:
    # 简单地替换不可见字符和斜杠，保持中文等原样
    name = name.strip()
    if not name:
        return 'unnamed'
    return name.replace('/', '_').replace('\\', '_')


def main():
    p = argparse.ArgumentParser(description='基于 Excel 结构生成检查清单文件夹树（测试工具）')
    p.add_argument('xlsx', help='要解析的 xls/xlsx 文件路径')
    p.add_argument('--sheet', help='表单名或索引（0-based）', default=0)
    p.add_argument('--out', help='输出目录（用于创建实际目录）', default=None)
    p.add_argument('--dry-run', help='仅打印将创建的目录，不实际创建', action='store_true')
    args = p.parse_args()

    rows = read_sheet_rows(args.xlsx, args.sheet)
    print(f'已读取 {len(rows)} 行')
    hierarchy = parse_hierarchy_from_rows(rows)
    print('\n解析结果（层级树）：')
    pprint.pprint(hierarchy, width=160)

    if args.out:
        dry = args.dry_run or True
        # 如果用户传了 --out 并希望实际创建，请传入 --dry-run 取反
        if args.dry_run:
            print('\n处于 dry-run 模式，不会实际创建文件夹')
        else:
            print('\n开始创建目录...')
        make_dirs_from_hierarchy(args.out, hierarchy, dry_run=args.dry_run)


if __name__ == '__main__':
    main()
