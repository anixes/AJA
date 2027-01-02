import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from aja.memory.manager import get_memory_manager


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()
_reserve_lock = threading.Lock()


class ToolGuard:
    """SQLite-backed idempotency guard and result cache for tool executions."""

    def __init__(
        self,
        run_id: str,
        tool_name: str,
        args: dict,
        step: str = "main",
        task_id: str = "unknown",
    ):
        self.tool_name = tool_name
        self.step = step
        self.task_id = task_id
        args_hash = hashlib.sha256(
            json.dumps(args, sort_keys=True).encode()
        ).hexdigest()
        self.args_hash = args_hash
        self.idempotency_key = f"{run_id}:{tool_name}:{step}:{args_hash}"

    def reserve(self) -> Optional[Dict]:
        now = datetime.now(timezone.utc).isoformat()
        with _reserve_lock:
            cursor = _manager.db.execute(
                """
                INSERT OR IGNORE INTO core_tool_executions (
                    execution_id, task_id, tool_name, args_json, status,
                    output_summary, created_at
                )
                VALUES (?, ?, ?, ?, 'RUNNING', '', ?)
                """,
                (
                    self.idempotency_key,
                    self.task_id,
                    self.tool_name,
                    json.dumps({"args_hash": self.args_hash}, sort_keys=True),
                    now,
                ),
            )
            if cursor.rowcount == 0:
                existing = _manager.db.fetchone(
                    "SELECT status, output_summary FROM core_tool_executions "
                    "WHERE execution_id = ? LIMIT 1",
                    (self.idempotency_key,),
                )
                if existing:
                    if existing["status"] == "COMPLETED":
                        print(
                            f"[ToolGuard][OK] Coalescing {self.tool_name}:{self.step} -- returning cached result."
                        )
                        return {"result": existing["output_summary"]}
                    return {"status": existing["status"]}
            return None

    def complete(self, result: str) -> None:
        _manager.db.execute(
            "UPDATE core_tool_executions SET status = 'COMPLETED', output_summary = ? "
            "WHERE execution_id = ?",
            (str(result), self.idempotency_key),
        )
        print(f"[ToolGuard][{self.idempotency_key}] Completed successfully.")

    def fail(self, error: str, error_type: str = "RETRYABLE") -> None:
        status = f"FAILED_{error_type}"
        _manager.db.execute(
            "UPDATE core_tool_executions SET status = ?, output_summary = ? "
            "WHERE execution_id = ?",
            (status, str(error), self.idempotency_key),
        )
        print(f"[ToolGuard][{self.idempotency_key}] Failed ({error_type}): {error}")


def cleanup_old_entries(ttl_days: int = 30) -> None:
    """Prune tool execution logs older than ``ttl_days``."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    _manager.db.execute(
        "DELETE FROM core_tool_executions WHERE created_at < ?",
        (cutoff,),
    )
    print(f"[Maintenance] Pruned tool executions older than {cutoff}")


class PermanentError(Exception):
    pass


class RetryableError(Exception):
    pass
