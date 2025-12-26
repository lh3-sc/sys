from flask import Blueprint, request, jsonify
import os
import re

from sys.config import BASE_CHECK_PATH, CHECKLIST_ROOT
from sys.services.fs_service import _is_subpath
from sys.services.permission_service import Permission
from sys.db import query
from sys.security import login_required, current_user
import os.path as _path

bp_search = Blueprint('search', __name__, url_prefix='/api/search')


def _base_for(p):
    try:
        real = _path.realpath(p)
        cb = _path.realpath(CHECKLIST_ROOT) if CHECKLIST_ROOT else None
        bb = _path.realpath(BASE_CHECK_PATH) if BASE_CHECK_PATH else None
        if cb and real.startswith(cb):
            return CHECKLIST_ROOT
        if bb and real.startswith(bb):
            return BASE_CHECK_PATH
    except Exception:
        return None
    return None

def _rel_from_base(p, base):
    try:
        b = _path.realpath(base)
        r = _path.realpath(p)
        if r.startswith(b):
            return r[len(b):].lstrip('\\/')
    except Exception:
        pass
    return p

def _infer_mine(rel):
    parts = rel.split('\\') if rel else []
    if not parts:
        return None
    if '检查' in (parts[0] or ''):
        return parts[1] if len(parts) > 1 else None
    return parts[0]

def _infer_check(rel):
    parts = rel.split('\\') if rel else []
    if len(parts) >= 3:
        return parts[2]
    return None

def _has_check_access(user: dict, mine: str | None, check: str | None) -> bool:
    role = (user or {}).get('role')
    if role != 'check_admin':
        return True
    if not mine or not check:
        return False
    for it in (user.get('checks') or []):
        if (it.get('mine') or '').strip() == (mine or '').strip() and (it.get('check') or '').strip() == (check or '').strip():
            return True
    return False


@bp_search.get('/files')
@login_required
def search_files():
    q = (request.args.get('q') or '').strip()
    month = (request.args.get('month') or '').strip()
    uploader = (request.args.get('uploader') or '').strip()
    ftype = (request.args.get('type') or '').strip().lower()

    results = []
    for root, dirs, files in os.walk(BASE_CHECK_PATH):
        for name in files:
            path = os.path.join(root, name)
            if q and q not in name:
                continue
            if ftype and not name.lower().endswith(ftype):
                continue
            # month filter: YYYY-MM
            if month:
                try:
                    from datetime import datetime
                    ts = os.path.getmtime(path)
                    d = datetime.fromtimestamp(ts)
                    if f"{d.year}-{str(d.month).zfill(2)}" != month:
                        continue
                except Exception:
                    pass
            results.append({'name': name, 'path': path, 'size': os.path.getsize(path), 'mtime': os.path.getmtime(path)})
            if len(results) >= 2000:
                break
        if len(results) >= 2000:
            break
    return jsonify({'success': True, 'results': results})

@bp_search.get('/items')
@login_required
def search_items():
    """
    重新设计的检索功能：
    - 数据源：从数据库 folders 和 files 表获取数据
    - 权限控制：
      * 文件夹：所有用户都能检索
      * 文件：
        - uploader：只能检索自己上传的
        - check_admin：能看到自己管辖的检查项目中的所有文件
        - mine_admin：能看到所属矿区的所有文件
        - admin：能看到所有文件
    - 检索范围：
      * scope=check（默认）：当前检查项及其子目录
      * scope=mine：当前矿区下用户有权限的所有检查项
    - 支持模糊匹配：可按文件名或上传人检索
    
    参数：
      q: 检索关键词（可以是文件名或上传人，支持模糊匹配）
      path: 当前所在路径（可选，为空则默认从 check 文件夹开始）
      scope: 检索范围（check=当前检查项, mine=当前矿区，默认check）
    
    返回：{ success: bool, results: [...] }
    """
    from sys.config import BASE_CHECK_PATH
    
    q_raw = (request.args.get('q') or '').strip()
    path_param = (request.args.get('path') or '').strip()
    scope = (request.args.get('scope') or 'check').strip().lower()
    
    # 检索关键词必填
    if not q_raw:
        return jsonify({'success': False, 'error': '请输入检索关键词'}), 400
    
    # 获取当前用户信息
    user = current_user() or {}
    role = user.get('role', '')
    username = (user.get('username') or '').strip()
    user_id = user.get('id')
    allowed_mines = list(set(user.get('mines') or []))
    
    # 确定检索起始路径：如果未指定，默认从 check 文件夹开始
    if not path_param:
        path_param = BASE_CHECK_PATH or ''
    
    # 标准化路径（统一使用正斜杠）
    search_base = path_param.replace('\\', '/').rstrip('/')
    
    # 根据 scope 调整检索范围
    if scope == 'mine':
        # 当前矿区模式：推断矿区根路径
        mine_name = _infer_mine(_rel_from_base(path_param, BASE_CHECK_PATH))
        if mine_name:
            # 检索范围：当前矿区根目录
            search_base = os.path.join(BASE_CHECK_PATH, mine_name).replace('\\', '/')
        else:
            # 无法推断矿区，回退到 check 模式
            scope = 'check'
    
    results = []
    
    # ============ 1. 检索文件夹（应用权限过滤） ============
    folder_where = ["1=1"]
    folder_params = []
    
    # 权限控制：参考 archive_service 的 _leaf_allowed 逻辑
    perm = Permission(user)
    if not perm.is_admin():
        if perm.is_mine_admin():
            # 矿区管理员：只能看所属矿区
            if allowed_mines:
                mine_placeholders = ",".join(["%s"] * len(allowed_mines))
                folder_where.append(f"mine IN ({mine_placeholders})")
                folder_params.extend(allowed_mines)
            else:
                folder_where.append("0")  # 无权限
        elif role in ('check_admin', 'uploader'):
            # 检查管理员/上传员：只能看有权限的检查项目
            checks = user.get('checks') or []
            if checks:
                check_conditions = []
                for ck in checks:
                    ck_mine = (ck.get('mine') or '').strip()
                    ck_category = (ck.get('category') or '').strip()
                    ck_check = (ck.get('check') or '').strip()
                    # 使用路径匹配：路径包含 矿区/类别/检查项/ 的文件夹
                    if ck_mine and ck_category and ck_check:
                        check_conditions.append(
                            f"(REPLACE(path, '\\\\', '/') LIKE %s)"
                        )
                        path_pattern = f"%/{ck_mine}/{ck_category}/{ck_check}%"
                        folder_params.append(path_pattern)
                    elif ck_mine and ck_category:
                        check_conditions.append(
                            f"(REPLACE(path, '\\\\', '/') LIKE %s)"
                        )
                        path_pattern = f"%/{ck_mine}/{ck_category}%"
                        folder_params.append(path_pattern)
                    elif ck_mine:
                        check_conditions.append(
                            f"(REPLACE(path, '\\\\', '/') LIKE %s)"
                        )
                        path_pattern = f"%/{ck_mine}%"
                        folder_params.append(path_pattern)
                
                if check_conditions:
                    folder_where.append("(" + " OR ".join(check_conditions) + ")")
                else:
                    folder_where.append("0")  # 无权限
            else:
                folder_where.append("0")  # 无权限
    
    # 智能关键词匹配：支持完整匹配和分词匹配
    like_keyword = f"%{q_raw}%"
    
    if len(q_raw) > 1:
        # 分词匹配：拆分为单个字符
        char_conditions = []
        char_params = []
        for char in q_raw:
            if char.strip():
                char_conditions.append("title LIKE %s")
                char_params.append(f"%{char}%")
        
        if char_conditions:
            # 完整匹配 OR 分词匹配
            folder_where.append(
                f"(title LIKE %s OR category LIKE %s OR "
                f"SUBSTRING_INDEX(REPLACE(path, '\\\\', '/'), '/', -1) LIKE %s OR "
                f"({' AND '.join(char_conditions)}))"
            )
            folder_params.append(like_keyword)
            folder_params.append(like_keyword)
            folder_params.append(like_keyword)
            folder_params.extend(char_params)
        else:
            folder_where.append(
                "(title LIKE %s OR category LIKE %s OR "
                "SUBSTRING_INDEX(REPLACE(path, '\\\\', '/'), '/', -1) LIKE %s)"
            )
            folder_params += [like_keyword, like_keyword, like_keyword]
    else:
        folder_where.append(
            "(title LIKE %s OR category LIKE %s OR "
            "SUBSTRING_INDEX(REPLACE(path, '\\\\', '/'), '/', -1) LIKE %s)"
        )
        folder_params += [like_keyword, like_keyword, like_keyword]
    
    # 路径范围限制：只检索当前路径的子路径（不包括当前文件夹本身）
    if search_base:
        folder_where.append("REPLACE(path,'\\\\','/') LIKE %s")
        folder_params.append(search_base + '/%')
    
    # 注意：文件夹不应用检查项过滤，因为文件夹是导航路径的一部分
    # 检查项权限过滤只在文件检索中应用
    
    sql_folders = (
        "SELECT path, mine, category, title, created_at "
        "FROM folders "
        "WHERE " + " AND ".join(folder_where) + 
        " ORDER BY created_at DESC LIMIT 1000"
    )
    
    try:
        folder_rows = query(sql_folders, tuple(folder_params)) or []
        
        for row in folder_rows:
            pth, mine, category, title, created_at = row[0], row[1], row[2], row[3], row[4]
            
            # 排除当前文件夹本身
            normalized_path = (pth or '').replace('\\', '/')
            if normalized_path == search_base:
                continue
            
            # 名称：优先使用路径的 basename（实际文件夹名），而非 title
            folder_name = os.path.basename(pth or '') or title or category
            
            # 相对路径：显示相对于检索起始路径的路径
            if search_base and normalized_path.startswith(search_base + '/'):
                relative_path = normalized_path[len(search_base) + 1:]
                # 去掉最后的文件夹名，只保留父路径
                parent_path = os.path.dirname(relative_path).replace('\\', '/')
                display_path = parent_path if parent_path else '.'
            else:
                display_path = os.path.dirname(normalized_path).replace('\\', '/') or '.'
            
            results.append({
                'name': folder_name,
                'path': pth,
                'relative_path': display_path,
                'type': 'folder',
                'created_at': str(created_at) if created_at else None,
                'uploaded_at': str(created_at) if created_at else None,
                'mine': mine,
                'category': category
            })
    except Exception:
        pass
    
    # ============ 2. 检索文件（根据角色权限过滤） ============
    file_where = ["1=1"]
    file_params = []
    
    # 定义模糊匹配函数（非连续字符匹配）
    def fuzzy_match_sql(keyword):
        """生成模糊匹配的SQL条件（非连续字符按顺序出现）"""
        # 对于非连续字符匹配，使用多个LIKE条件
        conditions = []
        params = []
        for char in keyword:
            if char.strip():
                conditions.append("f.name LIKE %s")
                params.append(f"%{char}%")
        return conditions, params
    
    def fuzzy_match_desc_sql(keyword):
        """生成描述字段的模糊匹配SQL条件"""
        conditions = []
        params = []
        for char in keyword:
            if char.strip():
                conditions.append("f.description LIKE %s")
                params.append(f"%{char}%")
        return conditions, params
    
    # 智能关键词匹配：支持文件名、上传人、描述（与电子资料柜一致）
    # 1. 文件名关键字匹配（连续子串）- 最高优先级
    # 2. 文件名模糊匹配（非连续字符）
    # 3. 描述匹配（支持连续/非连续）
    # 4. 上传人匹配
    
    if len(q_raw) > 1:
        # 文件名字符分词匹配
        name_char_conditions, name_char_params = fuzzy_match_sql(q_raw)
        # 描述关键字匹配
        desc_char_conditions, desc_char_params = fuzzy_match_desc_sql(q_raw)
        
        match_parts = []
        
        # 1. 文件名完整匹配（最高优先级）
        match_parts.append("f.name LIKE %s")
        file_params.append(like_keyword)
        
        # 2. 文件名模糊匹配（非连续字符）
        if name_char_conditions:
            match_parts.append(f"({' AND '.join(name_char_conditions)})")
            file_params.extend(name_char_params)
        
        # 3. 描述完整匹配
        match_parts.append("f.description LIKE %s")
        file_params.append(like_keyword)
        
        # 4. 描述模糊匹配（非连续字符）
        if desc_char_conditions:
            match_parts.append(f"({' AND '.join(desc_char_conditions)})")
            file_params.extend(desc_char_params)
        
        # 5. 上传人匹配
        match_parts.append("LOWER(u.username) LIKE LOWER(%s)")
        file_params.append(like_keyword)
        
        file_where.append(f"({' OR '.join(match_parts)})")
    else:
        # 单字符匹配
        file_where.append("(f.name LIKE %s OR f.description LIKE %s OR LOWER(u.username) LIKE LOWER(%s))")
        file_params += [like_keyword, like_keyword, like_keyword]
    
    # 路径范围限制：检索当前路径及其子路径的文件（包括所有子目录）
    if search_base:
        normalized_base = search_base.replace('\\', '/')
        file_where.append("(REPLACE(f.path,'\\\\','/') LIKE %s OR REPLACE(f.path,'\\\\','/') = %s)")
        file_params.append(normalized_base + '/%')
        file_params.append(normalized_base)
    
    # 权限控制 - 使用 Permission 类（已包含检查项权限过滤）
    perm = Permission(user)
    perm_where, perm_params = perm.get_file_query_conditions()
    if perm_where:
        file_where += perm_where
        file_params += perm_params
    
    sql_files = (
        "SELECT f.name, f.path, f.size, f.uploaded_at, f.audit_date, "
        "u.username AS uploader, fold.mine, fold.category, fold.title, f.description "
        "FROM files f "
        "LEFT JOIN users u ON f.uploader_id = u.id "
        "LEFT JOIN folders fold ON f.folder_id = fold.id "
        "WHERE " + " AND ".join(file_where) + 
        " ORDER BY f.uploaded_at DESC LIMIT 2000"
    )
    
    try:
        file_rows = query(sql_files, tuple(file_params)) or []
        
        for row in file_rows:
            name, path, size, uploaded_at, audit_date, uploader_name, mine, category, title, description = (
                row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9]
            )
            
            file_name = name
            
            # 相对路径：显示相对于检索起始路径的父目录路径
            normalized_path = (path or '').replace('\\', '/')
            if search_base and normalized_path.startswith(search_base + '/'):
                relative_full = normalized_path[len(search_base) + 1:]
                # 去掉文件名，只保留父路径
                parent_path = os.path.dirname(relative_full).replace('\\', '/')
                display_path = parent_path if parent_path else '.'
            else:
                display_path = os.path.dirname(normalized_path).replace('\\', '/') or '.'
            
            results.append({
                'name': file_name,
                'path': path,
                'relative_path': display_path,
                'type': 'file',
                'size': size,
                'uploaded_at': str(uploaded_at) if uploaded_at else None,
                'audit_date': str(audit_date) if audit_date else None,
                'uploader': uploader_name,
                'mine': mine,
                'category': category,
                'title': title,
                'description': description or ''
            })
    except Exception:
        pass
    
    return jsonify({'success': True, 'results': results})
def _is_direct_child(parent: str, child: str) -> bool:
    """判断 child 是否为 parent 的直接子级（支持 \\ 与 /）。"""
    if not (parent and child):
        return False
    for s in ('\\', '/'):
        if child.startswith(parent + s):
            rel = child[len(parent) + 1:]
            return ('\\' not in rel) and ('/' not in rel) and bool(rel)
    return False
