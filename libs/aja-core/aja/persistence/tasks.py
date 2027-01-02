import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from aja.memory.manager import get_memory_manager
from aja.memory.sqlite_store import row_to_dict

logger = logging.getLogger(__name__)


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


# Lazy singleton proxy (avoids SQLite disk I/O at import time)
_manager = _LazyManagerProxy()


def init_db() -> None:
    # Tables are initialized in MemoryManager.__init__
    pass


def create_task(payload: dict) -> str:
    tid = f"task-{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    _manager.db.execute(
        """
        INSERT INTO core_tasks (
            task_id, run_id, node_id, objective, status,
            retry_count, created_at, updated_at, metadata_json
        )
        VALUES (?, ?, '', ?, 'PENDING', 0, ?, ?, '{}')
        """,
        (tid, str(uuid.uuid4()), json.dumps(payload), now, now),
    )
    print(f"[Tasks][{tid}] Created task: PENDING")
    return tid


def update_task_status(task_id: str, status: str) -> None:
    _manager.db.execute(
        "UPDATE core_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
        (status, datetime.now(timezone.utc).isoformat(), task_id),
    )
    print(f"[Tasks][{task_id}] Transitioned to {status}")


def fetch_pending_tasks(limit: int = 10) -> List[Dict]:
    try:
        rows = _manager.db.fetchall(
            """
            SELECT * FROM core_tasks
            WHERE status IN ('INTERRUPTED', 'PENDING', 'FAILED')
            ORDER BY CASE status
                WHEN 'INTERRUPTED' THEN 1
                WHEN 'PENDING' THEN 2
                WHEN 'FAILED' THEN 3
                ELSE 9
            END,
            coalesce(updated_at, '') ASC
            LIMIT ?
            """,
            (int(limit),),
        )
        return [row_to_dict(r, vector_cols=()) for r in rows]
    except Exception as exc:
        logger.debug("fetch_pending_tasks query failed: %s", exc)
        return []


def fetch_recent_tasks(limit: int = 10) -> List[Dict]:
    try:
        rows = _manager.db.fetchall(
            """
            SELECT * FROM core_tasks
            ORDER BY coalesce(updated_at, created_at, '') DESC
            LIMIT ?
            """,
            (int(limit),),
        )
        return [row_to_dict(r, vector_cols=()) for r in rows]
    except Exception as exc:
        logger.debug("fetch_recent_tasks query failed: %s", exc)
        return []


def is_logical_task_completed(logical_task_id: str) -> bool:
    escaped = (
        str(logical_task_id)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    row = _manager.db.fetchone(
        "SELECT 1 FROM core_tasks "
        "WHERE status = 'COMPLETED' AND task_id LIKE ? ESCAPE '\\' LIMIT 1",
        (f"%{escaped}%",),
    )
    return row is not None


def cleanup_old_tasks(ttl_days: int = 30) -> None:
    """Prune tasks older than ``ttl_days``."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    _manager.db.execute(
        "DELETE FROM core_tasks WHERE created_at < ?",
        (cutoff,),
    )
    print(f"[Maintenance] Pruned tasks older than {cutoff}")
