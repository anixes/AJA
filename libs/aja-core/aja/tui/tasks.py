import re
import time
import uuid
from typing import Any, Dict, List

from aja.memory.manager import get_memory_manager

# AJA Canonical Statuses
STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_FAILED = "FAILED"
STATUS_COMPLETED = "COMPLETED"

# Regex to validate task IDs (12 hex chars)
_TASK_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def _validate_task_id(task_id: str) -> str:
    """Guard against malformed task_id inputs."""
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"Invalid task_id format: '{task_id}'. Expected 12 hex chars.")
    return task_id


class TaskManager:
    """SQLite-backed task manager for TUI and Kanban views."""

    def __init__(self):
        self.manager = get_memory_manager()
        self.table_name = "core_tasks"

    def add_task(self, title: str, node_id: str = "") -> str:
        """Add a new mission objective to ``core_tasks``."""
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        task_id = uuid.uuid4().hex[:12]
        self.manager.db.execute(
            """
            INSERT INTO core_tasks (
                task_id, run_id, node_id, objective, status,
                retry_count, created_at, updated_at, metadata_json
            )
            VALUES (?, '', ?, ?, ?, 0, ?, ?, '{}')
            """,
            (task_id, node_id, title, STATUS_PENDING, now, now),
        )
        return task_id

    def get_tasks_by_status(self, status: str) -> List[Dict[str, Any]]:
        """Return tasks matching ``status`` as a list of row dicts."""
        rows = self.manager.db.fetchall(
            "SELECT * FROM core_tasks WHERE status = ?",
            (status,),
        )
        return [dict(r) for r in rows]

    def update_status(self, task_id: str, status: str) -> None:
        """Update task status in SQLite. Validates ``task_id`` first."""
        _validate_task_id(task_id)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.manager.db.execute(
            "UPDATE core_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
            (status, now, task_id),
        )

    def delete_task(self, task_id: str) -> None:
        """Remove task from SQLite. Validates ``task_id`` first."""
        _validate_task_id(task_id)
        self.manager.db.execute(
            "DELETE FROM core_tasks WHERE task_id = ?",
            (task_id,),
        )

    def get_counts(self) -> tuple[int, int]:
        """Return ``(pending, running)`` counts via SQL aggregate query."""
        row = self.manager.db.fetchone(
            """
            SELECT
                SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS running
            FROM core_tasks
            """,
            (STATUS_PENDING, STATUS_RUNNING),
        )
        if not row:
            return 0, 0
        return int(row["pending"] or 0), int(row["running"] or 0)
