import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Optional
from aja.memory.manager import MemoryManager, get_memory_manager

logger = logging.getLogger(__name__)

class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


# Lazy singleton proxy (avoids LanceDB disk I/O at import time)
_manager = _LazyManagerProxy()


def init_db():
    # Tables are initialized in MemoryManager.__init__
    pass


def create_task(payload: dict) -> str:
    table = _manager.get_table("core_tasks")
    tid = f"task-{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()

    task_row = [
        {
            "task_id": tid,
            "run_id": str(uuid.uuid4()),
            "objective": json.dumps(payload),
            "status": "PENDING",
            "retry_count": 0,
            "created_at": now,
            "updated_at": now,
            "metadata_json": "{}",
        }
    ]
    table.add(task_row)
    print(f"[Tasks][{tid}] Created task: PENDING")
    return tid


def _sql_escape(value: str) -> str:
    return str(value).replace("'", "''")


def update_task_status(task_id: str, status: str):
    table = _manager.get_table("core_tasks")
    table.update(
        where=f"task_id = '{_sql_escape(task_id)}'",
        values={"status": status, "updated_at": datetime.now(timezone.utc).isoformat()},
    )
    print(f"[Tasks][{task_id}] Transitioned to {status}")


def fetch_pending_tasks(limit: int = 10) -> List[Dict]:
    table = _manager.get_table("core_tasks")
    # LanceDB query via Arrow — fetch all matching, then prioritize and slice
    try:
        results = (
            table.search()
            .where("status IN ('INTERRUPTED', 'PENDING', 'FAILED')")
            .to_list()
        )
    except Exception as exc:
        logger.debug("fetch_pending_tasks query failed: %s", exc)
        results = []
    # Sort in memory for correct prioritization (INTERRUPTED > PENDING > FAILED)
    priority_map = {"INTERRUPTED": 1, "PENDING": 2, "FAILED": 3}
    results.sort(key=lambda x: (priority_map.get(x.get("status"), 9), str(x.get("updated_at") or "")))
    return results[:limit]


def fetch_recent_tasks(limit: int = 10) -> List[Dict]:
    table = _manager.get_table("core_tasks")
    try:
        results = table.search().to_list()
    except Exception as exc:
        logger.debug("fetch_recent_tasks query failed: %s", exc)
        results = []
    results.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return results[:limit]


def is_logical_task_completed(logical_task_id: str) -> bool:
    # In Pure AJA, we search metadata for logical links
    table = _manager.get_table("core_tasks")
    results = (
        table.search()
        .where(f"status = 'COMPLETED' AND task_id LIKE '%{_sql_escape(logical_task_id)}%'")
        .limit(1)
        .to_list()
    )
    return len(results) > 0


def cleanup_old_tasks(ttl_days: int = 30):
    """
    Prune tasks older than ttl_days to maintain database performance.
    """
    table = _manager.get_table("core_tasks")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    table.delete(f"created_at < '{_sql_escape(cutoff)}'")
    print(f"[Maintenance] Pruned tasks older than {cutoff}")
