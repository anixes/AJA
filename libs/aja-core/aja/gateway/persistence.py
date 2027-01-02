import json
import threading
import time
from typing import Any, Dict

from aja.memory.manager import get_memory_manager


class GatewayState:
    """Manages persistent session state for the AJA Gateway using SQLite."""

    def __init__(self, table_name: str = "gateway_sessions"):
        from aja.memory.sqlite_store import validate_ident

        self.mgr = get_memory_manager()
        self.db = self.mgr.db
        self.table_name = validate_ident(table_name)
        self._lock = threading.Lock()
        self.init_table()

    def init_table(self) -> None:
        """Ensure the gateway session table exists."""
        if self.table_name == "gateway_sessions":
            self.db.ensure_table(self.table_name)
        else:
            self.db.ensure_table(
                self.table_name,
                ddl=(
                    f"CREATE TABLE IF NOT EXISTS {self.table_name} ("
                    "chat_id TEXT PRIMARY KEY, "
                    "session_json TEXT DEFAULT '{}', "
                    "last_updated REAL DEFAULT 0.0)"
                ),
            )

    def get_session(self, chat_id: str) -> Dict[str, Any]:
        """Retrieve session data keyed on ``chat_id``."""
        row = self.db.fetchone(
            f"SELECT session_json FROM {self.table_name} WHERE chat_id = ? LIMIT 1",
            (str(chat_id),),
        )
        if row:
            raw = row["session_json"]
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                parsed.setdefault("history", [])
                parsed.setdefault("metadata", {})
                return parsed
        return {"history": [], "metadata": {}}

    def update_session(self, chat_id: str, update: Dict[str, Any]) -> None:
        """Atomically upsert session data keyed on ``chat_id``."""
        with self._lock:
            session = self.get_session(chat_id)
            session.update(update)
            self.db.execute(
                f"""
                INSERT INTO {self.table_name} (chat_id, session_json, last_updated)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    session_json = excluded.session_json,
                    last_updated = excluded.last_updated
                """,
                (str(chat_id), json.dumps(session), time.time()),
            )

    def append_history(
        self, chat_id: str, entry: Dict[str, Any], max_items: int = 50
    ) -> None:
        """Atomically append a single history turn under lock and cap length."""
        with self._lock:
            session = self.get_session(chat_id)
            history = list(session.get("history") or [])
            history.append(entry)
            if max_items > 0 and len(history) > max_items:
                history = history[-max_items:]
            session["history"] = history
            self.db.execute(
                f"""
                INSERT INTO {self.table_name} (chat_id, session_json, last_updated)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    session_json = excluded.session_json,
                    last_updated = excluded.last_updated
                """,
                (str(chat_id), json.dumps(session), time.time()),
            )
