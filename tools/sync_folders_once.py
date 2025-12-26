import os
import importlib.util


def load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore
    return mod


def _rel_from_base(path: str, base_path: str) -> str:
    try:
        base = os.path.realpath(base_path)
        real = os.path.realpath(path)
        if real.startswith(base):
            rel = real[len(base):].lstrip('\\/')
            return rel
    except Exception:
        pass
    return os.path.basename(path)


def main():
    base_dir = os.path.dirname(os.path.dirname(__file__))  # d:\HX\sys
    # 动态加载配置与数据库工具
    import sys as pysys
    config = load_module('sys_config', os.path.join(base_dir, 'config.py'))
    # 为 db.py 内部的 `from sys.config import ...` 提供别名
    pysys.modules['sys.config'] = config
    db = load_module('sys_db', os.path.join(base_dir, 'db.py'))

    root = getattr(config, 'CHECKLIST_ROOT', None) or getattr(config, 'BASE_CHECK_PATH', None)
    if not root:
        print('[ERROR] 未配置 CHECKLIST_ROOT 或 BASE_CHECK_PATH')
        return

    scanned = 0
    inserted = 0
    updated = 0
    real_base = os.path.realpath(root)
    print(f'[INFO] 从检查根目录同步: {root}')

    for r, dirs, files in os.walk(root):
        scanned += 1
        try:
            rel = _rel_from_base(r, real_base)
            parts = [p for p in rel.split('\\') if p]
            mine = parts[0] if parts else None
            category = parts[1] if len(parts) > 1 else None
            title = os.path.basename(r)

            try:
                db.execute('INSERT IGNORE INTO folders(path) VALUES (%s)', (r,))
                inserted += 1
            except Exception:
                pass
            try:
                db.execute('UPDATE folders SET mine=%s, category=%s, title=%s WHERE path=%s', (mine, category, title, r))
                updated += 1
            except Exception:
                pass
        except Exception:
            continue

    print(f'[DONE] 扫描目录: {scanned}, 记录纳入: {inserted}, 字段更新: {updated}')


if __name__ == '__main__':
    main()
