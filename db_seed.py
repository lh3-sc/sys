import os
import hashlib
import importlib.util


def load_module(name: str, file_path: str):
    spec = importlib.util.spec_from_file_location(name, file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore
    return module


def _hash(pw: str) -> str:
    return hashlib.sha256((pw or '').encode('utf-8')).hexdigest()


def seed_users():
    base_dir = os.path.dirname(__file__)
    # Prepare module aliasing to satisfy 'from sys.config import ...' within db.py
    import sys as pysys
    config = load_module('sys_config', os.path.join(base_dir, 'config.py'))
    pysys.modules['sys.config'] = config
    db = load_module('sys_db', os.path.join(base_dir, 'db.py'))
    pysys.modules['sys.db'] = db
    try:
        db.init_schema_if_needed()
    except Exception:
        pass

    # Attempt to retrofit existing users table to include required columns
    for ddl in (
        'ALTER TABLE users ADD COLUMN password_hash VARCHAR(128) NULL',
        "ALTER TABLE users ADD COLUMN role VARCHAR(32) NULL",
        'ALTER TABLE users ADD COLUMN mine_name VARCHAR(128) NULL',
    ):
        try:
            db.execute(ddl)
        except Exception:
            pass

    # Detect optional role_id column used by existing schema
    needs_role_id = False
    try:
        cols = db.query("SHOW COLUMNS FROM users LIKE 'role_id'")
        needs_role_id = bool(cols)
    except Exception:
        needs_role_id = False

    def upsert(username: str, password: str, role: str, mine_name: str | None = None):
        rows = []
        try:
            rows = db.query('SELECT id FROM users WHERE username=%s LIMIT 1', (username,))
        except Exception:
            pass
        try:
            if rows:
                if needs_role_id:
                    role_map = {'uploader':1,'mine_admin':2,'admin':3}
                    db.execute('UPDATE users SET password_hash=%s, role=%s, mine_name=%s, role_id=%s WHERE id=%s', (_hash(password), role, mine_name, role_map.get(role,1), rows[0][0]))
                else:
                    db.execute('UPDATE users SET password_hash=%s, role=%s, mine_name=%s WHERE id=%s', (_hash(password), role, mine_name, rows[0][0]))
            else:
                if needs_role_id:
                    role_map = {'uploader':1,'mine_admin':2,'admin':3}
                    db.execute('INSERT INTO users (username,password_hash,role,mine_name,role_id) VALUES (%s,%s,%s,%s,%s)', (username, _hash(password), role, mine_name, role_map.get(role,1)))
                else:
                    db.execute('INSERT INTO users (username,password_hash,role,mine_name) VALUES (%s,%s,%s,%s)', (username, _hash(password), role, mine_name))
            # map mines (single)
            try:
                urows = db.query('SELECT id FROM users WHERE username=%s LIMIT 1', (username,))
                uid = urows[0][0]
                if mine_name:
                    db.execute('INSERT IGNORE INTO user_mines (user_id,mine_name) VALUES (%s,%s)', (uid, mine_name))
            except Exception:
                pass
        except Exception as e:
            print('Seed user failed:', username, e)

    # Default accounts
    upsert('admin', '123456', 'admin', None)
    upsert('m_wobei', '123456', 'mine_admin', '涡北矿')
    upsert('u_001', '123456', 'uploader', '涡北矿')
    upsert('u_002', '123456', 'uploader', '涡北矿')
    upsert('m_haizi', '123456', 'mine_admin', '海孜西部井')
    upsert('u_hz_01', '123456', 'uploader', '海孜西部井')

    print('Users seeded successfully.')


if __name__ == '__main__':
    seed_users()