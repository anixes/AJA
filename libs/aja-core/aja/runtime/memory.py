import json
import time
import uuid
from typing import Any, Dict, List, Optional

from aja.memory.sqlite_store import get_sqlite_store, validate_ident


class MemoryTree:
    """Unified agent activity memory backed by SQLite + FTS5."""

    def __init__(self, table_name: str = "agent_activity"):
        self.db = get_sqlite_store()
        self.db_path = self.db.db_path
        self.uri = self.db.uri
        self.table_name = validate_ident(table_name)
        self._ensure_table()

    def _ensure_table(self) -> None:
        if self.table_name == "agent_activity":
            self.db.ensure_table(self.table_name)
        else:
            tbl = self.table_name
            self.db.ensure_table(
                tbl,
                ddl=(
                    f"CREATE TABLE IF NOT EXISTS {tbl} ("
                    "id TEXT PRIMARY KEY, "
                    "type TEXT DEFAULT 'activity', "
                    "content TEXT DEFAULT '', "
                    "timestamp REAL DEFAULT 0.0, "
                    "metadata TEXT DEFAULT '{}', "
                    "parent_id TEXT DEFAULT '')"
                ),
                indexes=(
                    f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl}(timestamp)",
                ),
            )

    def add_activity(
        self,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
        parent_id: str = "",
    ) -> str:
        """Add a new activity record with collision-free ID."""
        node_id = f"node_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        self.db.execute(
            f"""
            INSERT INTO {self.table_name} (id, type, content, timestamp, metadata, parent_id)
            VALUES (?, 'activity', ?, ?, ?, ?)
            """,
            (node_id, content, time.time(), json.dumps(metadata or {}), parent_id),
        )
        return node_id

    def search(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Full-text search using FTS5 when available, with parameterized LIKE fallback."""
        rows: List[Dict[str, Any]] = []
        if self.table_name == "agent_activity":
            rows = self.db.fts_search(
                "agent_activity_fts",
                query,
                base_table=self.table_name,
                limit=limit,
                vector_cols=(),
            )
        if not rows:
            escaped = (
                str(query).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            raw = self.db.fetchall(
                f"SELECT content, metadata, timestamp FROM {self.table_name} "
                "WHERE content LIKE ? ESCAPE '\\' ORDER BY timestamp DESC LIMIT ?",
                (f"%{escaped}%", int(limit)),
            )
            rows = [dict(r) for r in raw]

        return [
            {
                "content": row["content"],
                "metadata": json.loads(row["metadata"]) if row.get("metadata") else {},
                "timestamp": row["timestamp"],
            }
            for row in rows
        ]

    def get_recent_history(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieve recent history sorted strictly by descending timestamp."""
        rows = self.db.fetchall(
            f"SELECT type, content, timestamp FROM {self.table_name} "
            "ORDER BY timestamp DESC, rowid DESC LIMIT ?",
            (int(limit),),
        )
        return [
            {
                "type": row["type"],
                "content": row["content"],
                "timestamp": row["timestamp"],
            }
            for row in rows
        ]

    def clear(self) -> None:
        """Wipe the activity table."""
        if self.db.table_exists(self.table_name):
            self.db.execute(f"DELETE FROM {self.table_name}")
        else:
            self._ensure_table()
