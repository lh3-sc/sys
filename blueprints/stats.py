import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, date

from flask import Blueprint, jsonify, request

from sys.config import CHECKLIST_ROOT
from sys.security import login_required, current_user
from sys.services.permission_service import Permission
from sys.db import query

bp_stats = Blueprint('stats', __name__, url_prefix='/api/stats')

_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'}


@bp_stats.get('/trend7')
@login_required
def trend7():
    """Default trend endpoint (still demo for non-uploader roles)."""
    today = datetime.today()
    labels = [f"{(today - timedelta(days=6-i)).strftime('%m-%d')}" for i in range(7)]
    data = [2, 3, 4, 6, 5, 3, 4]
    return jsonify({'success': True, 'labels': labels, 'data': data})


@bp_stats.get('/completion')
@login_required
def completion():
    # Demo completion rate for categories in the user's mine
    mine = request.args.get('mine') or None
    items = [
        {'label': '机电运输检查', 'rate': 72},
        {'label': '质量标准化检查', 'rate': 65}
    ]
    return jsonify({'success': True, 'mine': mine, 'items': items})


@bp_stats.get('/missing')
@login_required
def missing():
    # Demo missing counts per mine/category; TODO: derive from filesystem gaps
    return jsonify({'success': True, 'items': [
        {'mine': '涡北矿', 'category': '机电运输检查', 'missing': 2},
        {'mine': '涡北矿', 'category': '质量标准化检查', 'missing': 1}
    ]})

def _is_check_folder(name: str) -> bool:
    if not name:
        return False
    if re.search(r'\d', name):
        return True
    return any(token in name for token in ('年', '月', '日', '检查', '评估'))


def _extract_check_name(parts: list[str], display_mine: str) -> str | None:
    """Extract level3 check folder name from rel path parts.

    Expect structure: mine / category / check / leaf ...
    Fall back to parent folder when path depth is shallow.
    """
    if not parts:
        return None
    if len(parts) >= 3:
        name = parts[2].strip()
        if name and name != display_mine:
            return name
    if len(parts) >= 2:
        name = parts[-2].strip()
        if name and name != display_mine:
            return name
    return None


def _iter_leaf_dirs(root_path: str):
    """Yield absolute leaf folder paths (directories without subdirs)."""
    for current, subdirs, files in os.walk(root_path):
        if not subdirs:
            yield current, files


def _gather_leaf_targets(user: dict, perm: Permission, requested_mine: str = '', allow_uploader: bool = False, include_all_admin: bool = False):
    requested_mine = (requested_mine or '').strip()
    if not CHECKLIST_ROOT or not os.path.isdir(CHECKLIST_ROOT):
        return []

    targets = []
    seen = set()

    def add_target(mine_name: str | None, path: str | None):
        mine_key = (mine_name or '').strip()
        if not mine_key or not path or not os.path.isdir(path):
            return
        if requested_mine and mine_key != requested_mine:
            return
        real = os.path.realpath(path)
        key = (mine_key, real)
        if key in seen:
            return
        seen.add(key)
        targets.append((mine_key, path))

    # Admins / mine admins / optionally uploader (based on allow flag)
    if perm.is_admin() or perm.is_mine_admin() or (allow_uploader and perm.is_uploader()):
        mines = (user.get('mines') or [])
        if perm.is_admin() and (include_all_admin or not mines):
            try:
                mines = [name for name in os.listdir(CHECKLIST_ROOT)
                         if os.path.isdir(os.path.join(CHECKLIST_ROOT, name))]
            except Exception:
                mines = []
        for mine in mines:
            mine = (mine or '').strip()
            if not mine:
                continue
            add_target(mine, os.path.join(CHECKLIST_ROOT, mine))

    # Check admins limited to assigned checks
    if perm.is_check_admin():
        for ck in user.get('checks') or []:
            mine = (ck.get('mine') or '').strip()
            category = (ck.get('category') or '').strip()
            check = (ck.get('check') or '').strip()
            if not (mine and category and check):
                continue
            path = os.path.join(CHECKLIST_ROOT, mine, category, check)
            add_target(mine, path)

    return targets


def _scan_leaf_stats(targets: list[tuple[str, str]], include_breakdown: bool = True):
    stats = defaultdict(lambda: {'with_photos': 0, 'empty': 0, 'total': 0}) if include_breakdown else None
    mine_summary = defaultdict(lambda: {'with_photos': 0, 'total': 0})

    for mine, root in targets:
        display_mine = mine or '未知矿区'
        for leaf_path, files in _iter_leaf_dirs(root):
            rel = os.path.relpath(leaf_path, CHECKLIST_ROOT)
            parts = [p for p in rel.split(os.sep) if p and p != '.']
            if len(parts) < 2:
                continue

            check_name = _extract_check_name(parts, display_mine)
            if not check_name:
                continue

            has_photo = any(os.path.splitext(fname)[1].lower() in _IMAGE_EXTS for fname in files)

            if include_breakdown and stats is not None:
                label = f"{display_mine}/{check_name}"
                stats[label]['total'] += 1
                if has_photo:
                    stats[label]['with_photos'] += 1
                else:
                    stats[label]['empty'] += 1

            mine_summary[display_mine]['total'] += 1
            if has_photo:
                mine_summary[display_mine]['with_photos'] += 1

    items = []
    if include_breakdown and stats is not None:
        for label, counts in stats.items():
            mine, parent = label.split('/', 1)
            items.append({
                'label': label,
                'mine': mine,
                'parent': parent,
                'with_photos': counts['with_photos'],
                'empty': counts['empty'],
                'total': counts['total']
            })
        items.sort(key=lambda x: (-x['total'], x['mine'], x['parent']))

    summary = []
    total_with = 0
    total_all = 0
    for mine, counts in mine_summary.items():
        total_with += counts['with_photos']
        total_all += counts['total']
        rate = (counts['with_photos'] / counts['total'] * 100) if counts['total'] else 0
        summary.append({
            'mine': mine,
            'with_photos': counts['with_photos'],
            'total': counts['total'],
            'completion_rate': round(rate, 2)
        })
    summary.sort(key=lambda x: x['mine'])
    overall_rate = (total_with / total_all * 100) if total_all else 0

    return items, summary, round(overall_rate, 2)


def _collect_empty_leaf_samples(targets: list[tuple[str, str]], per_mine: int = 3) -> list[dict]:
    """Return up to N empty leaf folder samples per mine."""
    samples: dict[str, list[str]] = defaultdict(list)

    for mine, root in targets:
        display_mine = mine or '未知矿区'
        limit = per_mine if per_mine and per_mine > 0 else 3
        for leaf_path, files in _iter_leaf_dirs(root):
            if any(os.path.splitext(fname)[1].lower() in _IMAGE_EXTS for fname in files):
                continue
            if len(samples[display_mine]) >= limit:
                continue
            rel = os.path.relpath(leaf_path, CHECKLIST_ROOT)
            parts = [p for p in rel.split(os.sep) if p and p != '.']
            if not parts:
                continue
            if len(parts) < 2:
                continue
            check_name = _extract_check_name(parts, display_mine)
            if not check_name:
                continue
            current_samples = samples[display_mine]
            if check_name in current_samples:
                continue
            current_samples.append(check_name)

    items = []
    for mine, rows in sorted(samples.items()):
        if not rows:
            continue
        items.append({'mine': mine, 'samples': rows})
    return items


@bp_stats.get('/leaf-coverage')
@login_required
def leaf_coverage():
    """Return stacked data (with photos vs empty) grouped by parent folder per mine."""
    user = current_user() or {}
    perm = Permission(user)

    # Mine/check admins, sys admin, or uploaders for their scope
    if not (perm.is_mine_admin() or perm.is_check_admin() or perm.is_admin() or perm.is_uploader()):
        return jsonify({'success': True, 'items': []})

    requested_mine = (request.args.get('mine') or '').strip()
    targets = _gather_leaf_targets(
        user,
        perm,
        requested_mine=requested_mine,
        allow_uploader=perm.is_uploader(),
        include_all_admin=perm.is_admin()
    )
    if not targets:
        return jsonify({'success': True, 'items': []})

    items, summary, overall_rate = _scan_leaf_stats(targets, include_breakdown=True)
    return jsonify({
        'success': True,
        'items': items,
        'summary': summary,
        'completion_rate': overall_rate
    })


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _count_rows(sql: str, params: tuple) -> int | None:
    try:
        rows = query(sql, params)
        return int(rows[0][0]) if rows else 0
    except Exception:
        return None


@bp_stats.get('/my-uploads')
@login_required
def my_upload_count():
    """Return the current user's upload count for the ongoing month."""
    user = current_user() or {}
    username = (user.get('username') or '').strip()
    user_id = user.get('id')
    now = datetime.now()
    month_start, month_end = _month_bounds(now)

    perm = Permission(user)
    count = None
    if perm.is_admin():
        count = _count_rows(
            'SELECT COUNT(*) FROM files WHERE uploaded_at >= %s AND uploaded_at < %s',
            (month_start, month_end)
        )
    else:
        if user_id:
            count = _count_rows(
                'SELECT COUNT(*) FROM files WHERE uploaded_at >= %s AND uploaded_at < %s AND uploader_id=%s',
                (month_start, month_end, user_id)
            )
        if (count is None or count == 0) and username:
            fallback = _count_rows(
                'SELECT COUNT(*) FROM files WHERE uploaded_at >= %s AND uploaded_at < %s AND uploader_id IS NULL AND uploader=%s',
                (month_start, month_end, username)
            )
            if fallback is not None:
                count = fallback
    if count is None:
        count = 0

    return jsonify({
        'success': True,
        'myCount': count,
        'month_start': month_start.strftime('%Y-%m-%d'),
        'month_end': month_end.strftime('%Y-%m-%d')
    })


def _daterange_labels(start_day: date, days: int) -> list[date]:
    return [start_day + timedelta(days=i) for i in range(days)]


def _fetch_user_trend(user_id: int | None, username: str, start_dt: datetime, end_dt: datetime) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    def update(rows):
        for row in rows:
            day_val = row[0]
            qty = row[1] if len(row) > 1 else 0
            if isinstance(day_val, (datetime, date)):
                key = day_val.strftime('%Y-%m-%d')
            else:
                key = str(day_val)
            counts[key] += int(qty or 0)

    if user_id:
        try:
            rows = query(
                "SELECT DATE(uploaded_at) d, COUNT(*) FROM files WHERE uploaded_at >= %s AND uploaded_at < %s AND uploader_id=%s GROUP BY d",
                (start_dt, end_dt, user_id)
            )
            update(rows)
        except Exception:
            pass
    if username:
        try:
            rows = query(
                "SELECT DATE(uploaded_at) d, COUNT(*) FROM files WHERE uploaded_at >= %s AND uploaded_at < %s AND uploader_id IS NULL AND uploader=%s GROUP BY d",
                (start_dt, end_dt, username)
            )
            update(rows)
        except Exception:
            pass
    return counts


@bp_stats.get('/my-trend7')
@login_required
def my_trend7():
    user = current_user() or {}
    if (user.get('role') or '') != 'uploader':
        return jsonify({'success': False, 'error': '仅普通上传员可使用'}), 403

    today = datetime.now().date()
    start_day = today - timedelta(days=6)
    start_dt = datetime.combine(start_day, datetime.min.time())
    end_dt = datetime.combine(today + timedelta(days=1), datetime.min.time())

    counts = _fetch_user_trend(user.get('id'), (user.get('username') or '').strip(), start_dt, end_dt)

    labels = []
    data = []
    for day in _daterange_labels(start_day, 7):
        label = day.strftime('%m-%d')
        labels.append(label)
        data.append(counts.get(day.strftime('%Y-%m-%d'), 0))

    return jsonify({'success': True, 'labels': labels, 'data': data})


@bp_stats.get('/completion-rate')
@login_required
def completion_rate():
    """Provide completion rate summary for mine/check admins and uploaders."""
    user = current_user() or {}
    perm = Permission(user)

    allowed = perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin() or perm.is_uploader()
    if not allowed:
        return jsonify({'success': False, 'error': '角色不支持'}), 403

    requested_mine = (request.args.get('mine') or '').strip()
    targets = _gather_leaf_targets(user, perm, requested_mine=requested_mine, allow_uploader=True, include_all_admin=perm.is_admin())
    if not targets:
        return jsonify({'success': True, 'completion_rate': 0, 'summary': []})

    _, summary, overall_rate = _scan_leaf_stats(targets, include_breakdown=False)
    return jsonify({'success': True, 'summary': summary, 'completion_rate': overall_rate})


@bp_stats.get('/missing-leaves')
@login_required
def missing_leaves():
    """Return sample empty leaf parents for mine/check admins and uploaders."""
    user = current_user() or {}
    perm = Permission(user)

    if not (perm.is_admin() or perm.is_mine_admin() or perm.is_check_admin() or perm.is_uploader()):
        return jsonify({'success': True, 'items': []})

    requested_mine = (request.args.get('mine') or '').strip()
    allow_uploader = perm.is_uploader()
    include_all_admin = perm.is_admin()
    targets = _gather_leaf_targets(user, perm, requested_mine=requested_mine, allow_uploader=allow_uploader, include_all_admin=include_all_admin)
    if not targets:
        return jsonify({'success': True, 'items': []})

    items = _collect_empty_leaf_samples(targets, per_mine=3)
    return jsonify({'success': True, 'items': items})