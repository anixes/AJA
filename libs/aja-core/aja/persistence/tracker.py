import json
import logging
import uuid
from datetime import datetime, timezone

from aja.memory.manager import get_memory_manager

logger = logging.getLogger(__name__)


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()


def log_event(event_type: str, payload: dict) -> None:
    """Log a runtime event into SQLite table ``aja_runtime_events``."""
    try:
        _manager.db.execute(
            """
            INSERT INTO aja_runtime_events (
                event_id, kind, target, status, message, command,
                metadata_json, timestamp
            )
            VALUES (?, ?, ?, ?, ?, '', '{}', ?)
            """,
            (
                uuid.uuid4().hex,
                event_type,
                payload.get("task_id") or payload.get("plan_id") or "system",
                str(payload.get("level") or "info"),
                json.dumps(payload),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except Exception as exc:
        logger.error("[Tracker] Failed to log event: %s", exc)


def get_events_by_task_id(task_id: str) -> list:
    """Retrieve all events related to a specific task ID."""
    try:
        rows = _manager.db.fetchall(
            "SELECT kind, message, timestamp FROM aja_runtime_events"
        )
        results = []
        for row in rows:
            raw_msg = row["message"] or ""
            try:
                data = (
                    json.loads(raw_msg)
                    if isinstance(raw_msg, str) and raw_msg.startswith("{")
                    else {}
                )
            except (ValueError, TypeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            if data.get("task_id") == task_id or data.get("objective") == task_id:
                results.append(
                    {
                        "event_type": row["kind"],
                        "payload": data,
                        "timestamp": row["timestamp"],
                    }
                )
        return results
    except Exception as exc:
        logger.error("[Tracker] Failed to retrieve events: %s", exc)
        return []


def init_db() -> None:
    pass  # Tables initialized in MemoryManager
