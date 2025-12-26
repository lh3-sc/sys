from typing import Optional
from sys.db import execute


def log_action(user_id: Optional[int], username: str, action: str, target_type: str, target_path: str, detail: str = ''):
    try:
        execute(
            'INSERT INTO audit_logs (user_id, username, action, target_type, target_path, detail) VALUES (%s,%s,%s,%s,%s,%s)',
            (user_id, username, action, target_type, target_path, detail)
        )
    except Exception:
        # Best-effort logging; ignore failures
        pass