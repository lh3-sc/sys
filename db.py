import os
import re
from urllib.parse import urlparse, unquote
from typing import Any, List, Dict, Optional, Tuple

_pool_import_error = None
try:
    import pymysql
    try:
        # 优先使用标准包名（大小写可能因平台而异）
        from DBUtils.PooledDB import PooledDB  # type: ignore
    except Exception:
        from dbutils.pooled_db import PooledDB  # type: ignore
    HAS_POOL = True
except Exception as e:
    _pool_import_error = e
    try:
        import pymysql
        HAS_POOL = False
    except Exception:
        pymysql = None
        HAS_POOL = False

from sys.config import MDOCS_DB_URI

# 全局连接池
_connection_pool = None
_pool_warned = False  # 避免频繁输出


def _parse_mysql_uri(uri: str) -> Dict[str, Any]:
    # Expect format: mysql+pymysql://user:pass@host/db
    parsed = urlparse(uri.replace('mysql+pymysql', 'mysql'))
    return {
        'host': parsed.hostname or 'localhost',
        'port': parsed.port or 3306,
        'user': parsed.username or 'root',
        'password': unquote(parsed.password) if parsed.password else '',
        'database': (parsed.path or '/').lstrip('/') or 'mine_docs'
    }


def _init_connection_pool():
    """初始化连接池"""
    global _connection_pool
    if _connection_pool is None and pymysql is not None and HAS_POOL:
        cfg = _parse_mysql_uri(MDOCS_DB_URI)
        _connection_pool = PooledDB(
            creator=pymysql,
            maxconnections=50,  # 最大连接数（增加到50）
            mincached=5,        # 初始化时至少创建的空闲连接（增加到5）
            maxcached=20,       # 连接池中最多闲置的连接（增加到20）
            maxshared=10,       # 最大共享连接数
            blocking=True,      # 连接池中如果没有可用连接后，是否阻塞等待
            maxusage=0,         # 单个连接最大复用次数，0表示无限制
            setsession=[],      # 连接前执行的命令列表
            ping=1,             # 使用连接前检查连接是否有效（1=默认检查）
            host=cfg['host'],
            port=cfg['port'],
            user=cfg['user'],
            password=cfg['password'],
            database=cfg['database'],
            charset='utf8mb4',
            autocommit=True
        )
    return _connection_pool


def get_conn():
    if pymysql is None:
        raise RuntimeError('PyMySQL not available')
    
    # 如果有连接池，使用连接池
    if HAS_POOL:
        pool = _init_connection_pool()
        return pool.connection()
    
    # 否则使用普通连接（会有端口耗尽风险）
    global _pool_warned
    if not _pool_warned:
        _pool_warned = True
        import sys
        print('[DB] 未启用连接池（可能缺少 DBUtils）。当前解释器:', sys.executable)
        if _pool_import_error:
            print(f"[DB] 导入DBUtils失败原因: {_pool_import_error}")
        # 打印当前 sys.path 便于排查包路径
        try:
            print('[DB] sys.path =', sys.path)
        except Exception:
            pass
        print('[DB] 每次都会新建连接，可能导致端口耗尽。建议在上述解释器中执行: python -m pip install DBUtils')
    cfg = _parse_mysql_uri(MDOCS_DB_URI)
    return pymysql.connect(
        host=cfg['host'], port=cfg['port'], user=cfg['user'],
        password=cfg['password'], database=cfg['database'], charset='utf8mb4',
        autocommit=True
    )


def execute(sql: str, params: Optional[Tuple[Any, ...]] = None) -> int:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return cur.rowcount
    finally:
        conn.close()


def query(sql: str, params: Optional[Tuple[Any, ...]] = None) -> List[Tuple[Any, ...]]:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return cur.fetchall()
    finally:
        conn.close()


def init_schema_if_needed():
    """Create minimal tables if they don't exist."""
    if pymysql is None:
        return
    ddl_statements = [
        '''CREATE TABLE IF NOT EXISTS checks (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            mine_name VARCHAR(128),
            mine_id INT NULL,
            category VARCHAR(128),
            description VARCHAR(255),
            status TINYINT NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uniq_mine_cat_name (mine_name, category, name),
            INDEX idx_status (status),
            INDEX idx_mine_id (mine_id),
            INDEX idx_mine_name (mine_name),
            INDEX idx_category (category)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS mines (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE,
            code VARCHAR(32) UNIQUE,
            short_name VARCHAR(50),
            status TINYINT NOT NULL DEFAULT 1,
            parent_id INT NULL,
            region VARCHAR(100),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_parent (parent_id),
            INDEX idx_status (status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS users (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(64) UNIQUE NOT NULL,
            password_hash VARCHAR(128) NOT NULL,
            role VARCHAR(32) NOT NULL,
            mine_name VARCHAR(128),
            mine_id INT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS user_mines (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            mine_name VARCHAR(128) NOT NULL,
            mine_id INT NULL,
            UNIQUE KEY uniq_user_mine (user_id, mine_name),
            INDEX idx_user (user_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS files (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(255) NOT NULL,
            path TEXT NOT NULL,
            type VARCHAR(32),
            size BIGINT,
            uploader VARCHAR(64),
            uploader_id INT,
            mine_name VARCHAR(128),
            mine_id INT NULL,
            category VARCHAR(128),
            main_title VARCHAR(255),
            checklist_name VARCHAR(255),
            description TEXT,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_path (name(100))
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS file_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            file_id BIGINT,
            version_num INT,
            path TEXT,
            size BIGINT,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_file (file_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS audit_logs (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            user_id INT,
            username VARCHAR(64),
            action VARCHAR(32),
            target_type VARCHAR(32),
            target_path TEXT,
            detail TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_user (user_id), INDEX idx_action (action)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS user_checks (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            mine_name VARCHAR(128) NOT NULL,
            category VARCHAR(128) DEFAULT NULL,
            mine_id INT NULL,
            check_name VARCHAR(255) NOT NULL,
            check_id INT NULL,
            UNIQUE KEY uniq_user_mine_cat_check (user_id, mine_name, category, check_name),
            INDEX idx_user (user_id),
            INDEX idx_mine (mine_id),
            INDEX idx_mine_name (mine_name),
            INDEX idx_category (category),
            INDEX idx_check_name (check_name),
            INDEX idx_check_id (check_id),
            CONSTRAINT fk_user_checks_check FOREIGN KEY (check_id) REFERENCES checks (id),
            CONSTRAINT fk_user_checks_mine FOREIGN KEY (mine_id) REFERENCES mines (id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;''',
        '''CREATE TABLE IF NOT EXISTS file_approvals (
            id INT AUTO_INCREMENT PRIMARY KEY,
            file_name VARCHAR(255) NOT NULL COMMENT '文件名',
            file_size BIGINT NOT NULL COMMENT '文件大小(字节)',
            temp_path VARCHAR(500) NOT NULL COMMENT '临时文件路径',
            target_path VARCHAR(500) NOT NULL COMMENT '目标文件夹路径',
            mine_name VARCHAR(100) NOT NULL COMMENT '矿区名称',
            category VARCHAR(100) NOT NULL COMMENT '类别',
            check_name VARCHAR(100) NOT NULL COMMENT '检查名称',
            uploader_id INT NOT NULL COMMENT '上传员ID',
            uploader_name VARCHAR(100) NOT NULL COMMENT '上传员姓名',
            status ENUM('pending', 'approved', 'rejected') NOT NULL DEFAULT 'pending' COMMENT '状态',
            approver_id INT COMMENT '审批人ID',
            approver_name VARCHAR(100) COMMENT '审批人姓名',
            approval_comment TEXT COMMENT '审批意见',
            approved_at DATETIME COMMENT '审批时间',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '提交时间',
            INDEX idx_status (status),
            INDEX idx_uploader (uploader_name),
            INDEX idx_mine (mine_name),
            INDEX idx_check (check_name),
            INDEX idx_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='文件审批申请表';''',
    ]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for ddl in ddl_statements:
                cur.execute(ddl)
            # Ensure indexes for foreign keys
            for idx in (
                'CREATE INDEX IF NOT EXISTS idx_users_mine_id ON users(mine_id)',
                'CREATE INDEX IF NOT EXISTS idx_user_mines_mine_id ON user_mines(mine_id)',
                'CREATE INDEX IF NOT EXISTS idx_files_mine_id ON files(mine_id)',
                'CREATE INDEX IF NOT EXISTS idx_user_checks_mine_id ON user_checks(mine_id)',
                'CREATE INDEX IF NOT EXISTS idx_user_checks_check_id ON user_checks(check_id)'
            ):
                try:
                    cur.execute(idx)
                except Exception:
                    pass
            # Attempt to add foreign key constraints (ignore if already exists)
            for fk in (
                'ALTER TABLE users ADD CONSTRAINT fk_users_mine FOREIGN KEY (mine_id) REFERENCES mines(id)',
                'ALTER TABLE user_mines ADD CONSTRAINT fk_user_mines_mine FOREIGN KEY (mine_id) REFERENCES mines(id)',
                'ALTER TABLE files ADD CONSTRAINT fk_files_mine FOREIGN KEY (mine_id) REFERENCES mines(id)',
                'ALTER TABLE user_checks ADD CONSTRAINT fk_user_checks_mine FOREIGN KEY (mine_id) REFERENCES mines(id)',
                'ALTER TABLE user_checks ADD CONSTRAINT fk_user_checks_check FOREIGN KEY (check_id) REFERENCES checks(id)',
                'ALTER TABLE checks ADD CONSTRAINT fk_checks_mine FOREIGN KEY (mine_id) REFERENCES mines(id)'
            ):
                try:
                    cur.execute(fk)
                except Exception:
                    pass
            # Add check_id column for user_checks if not exists
            try:
                cur.execute('ALTER TABLE user_checks ADD COLUMN check_id INT NULL')
            except Exception:
                pass
            # Add mine_name/mine_id/category columns for checks if not exists (best-effort)
            for add_col in (
                'ALTER TABLE checks ADD COLUMN mine_name VARCHAR(128) NULL',
                'ALTER TABLE checks ADD COLUMN mine_id INT NULL',
                'ALTER TABLE checks ADD COLUMN category VARCHAR(128) NULL'
            ):
                try:
                    cur.execute(add_col)
                except Exception:
                    pass
            # Add composite unique key if not exists
            try:
                cur.execute('ALTER TABLE checks ADD CONSTRAINT uniq_mine_cat_name UNIQUE (mine_name, category, name)')
            except Exception:
                pass
            # Add audit_date column for files if not exists
            try:
                cur.execute('ALTER TABLE files ADD COLUMN audit_date DATE NULL')
            except Exception:
                pass
            # Add description column for files if not exists
            try:
                cur.execute('ALTER TABLE files ADD COLUMN description TEXT NULL')
            except Exception:
                pass
            # Add per-user permission for uploading checklist
            try:
                cur.execute("ALTER TABLE users ADD COLUMN can_upload_checklist TINYINT NOT NULL DEFAULT 0")
            except Exception:
                pass
            # Backfill: grant admins by default
            try:
                cur.execute("UPDATE users SET can_upload_checklist=1 WHERE role='admin'")
            except Exception:
                pass
            # Backfill mines master from existing string columns
            for ins in (
                "INSERT IGNORE INTO mines(name) SELECT DISTINCT TRIM(mine_name) FROM users WHERE mine_name IS NOT NULL AND TRIM(mine_name)!=''",
                "INSERT IGNORE INTO mines(name) SELECT DISTINCT TRIM(mine_name) FROM user_mines WHERE mine_name IS NOT NULL AND TRIM(mine_name)!=''",
                "INSERT IGNORE INTO mines(name) SELECT DISTINCT TRIM(mine_name) FROM files WHERE mine_name IS NOT NULL AND TRIM(mine_name)!=''",
                "INSERT IGNORE INTO mines(name) SELECT DISTINCT TRIM(mine_name) FROM user_checks WHERE mine_name IS NOT NULL AND TRIM(mine_name)!=''"
            ):
                try:
                    cur.execute(ins)
                except Exception:
                    pass
            # Backfill mine_id by joining on normalized name
            for upd in (
                "UPDATE users u JOIN mines m ON TRIM(u.mine_name)=m.name SET u.mine_id=m.id WHERE u.mine_name IS NOT NULL AND TRIM(u.mine_name)!='' AND u.mine_id IS NULL",
                "UPDATE user_mines um JOIN mines m ON TRIM(um.mine_name)=m.name SET um.mine_id=m.id WHERE um.mine_name IS NOT NULL AND TRIM(um.mine_name)!='' AND um.mine_id IS NULL",
                "UPDATE files f JOIN mines m ON TRIM(f.mine_name)=m.name SET f.mine_id=m.id WHERE f.mine_name IS NOT NULL AND TRIM(f.mine_name)!='' AND f.mine_id IS NULL",
                "UPDATE user_checks uc JOIN mines m ON TRIM(uc.mine_name)=m.name SET uc.mine_id=m.id WHERE uc.mine_name IS NOT NULL AND TRIM(uc.mine_name)!='' AND uc.mine_id IS NULL",
                "UPDATE user_checks uc JOIN checks ck ON TRIM(uc.check_name)=ck.name SET uc.check_id=ck.id WHERE uc.check_name IS NOT NULL AND TRIM(uc.check_name)!='' AND uc.check_id IS NULL",
                "UPDATE checks c JOIN mines m ON TRIM(c.mine_name)=m.name SET c.mine_id=m.id WHERE c.mine_name IS NOT NULL AND TRIM(c.mine_name)!='' AND c.mine_id IS NULL"
            ):
                try:
                    cur.execute(upd)
                except Exception:
                    pass
    finally:
        conn.close()
