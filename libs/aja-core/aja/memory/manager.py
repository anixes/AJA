"""
Unified Memory Manager for Pure AJA (SQLite WAL + FTS5 + numpy).
Consolidates core engine tables and provides a thread-safe singleton connection factory.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from aja.memory.sqlite_store import (
    DEFAULT_DB_FILENAME,
    SQLiteStore,
    get_sqlite_store,
    reset_sqlite_connections,
    resolve_db_path,
)

logger = logging.getLogger(__name__)

# ── Manager Cache Internals ──────────────────────────────────────────────────
_MANAGER_CACHE: Dict[str, MemoryManager] = {}
_MANAGER_LOCK = threading.RLock()
_instance: Optional[MemoryManager] = None  # Backward compatibility

CORE_TABLES = (
    "core_tasks",
    "core_tool_executions",
    "core_plans",
    "core_triggers",
    "core_experiences",
    "core_failures",
)


def list_tables_defensive(db: Any) -> List[str]:
    """Return user table names from a ``SQLiteStore`` (or compatible mock)."""
    try:
        if hasattr(db, "list_tables"):
            tables = db.list_tables()
        elif hasattr(db, "table_names"):
            tables = db.table_names()
        else:
            return []
        if hasattr(tables, "tables"):
            return list(tables.tables)
        if isinstance(tables, (list, tuple, set)):
            return list(tables)
        return list(tables)
    except Exception as exc:
        logger.debug("[list_tables_defensive] Error listing tables: %s", exc)
        return []


class MemoryManager:
    """Unified Memory Manager backed by SQLite (WAL + FTS5 + numpy cosine)."""

    def __init__(
        self,
        db_path: Optional[Union[Path, str]] = None,
        db: Optional[SQLiteStore] = None,
    ):
        if db is not None:
            self.db: SQLiteStore = db
            if db_path is not None:
                _, resolved = resolve_db_path(db_path)
                self.db_path: Union[Path, str] = resolved
            else:
                self.db_path = db.db_path
        else:
            _, target = resolve_db_path(db_path)
            self.db_path = target
            self.db = get_sqlite_store(self.db_path)

        self._init_core_tables()

    def _init_core_tables(self) -> None:
        for table_name in CORE_TABLES:
            self.db.ensure_table(table_name)

    def maintenance(self) -> Dict[str, Any]:
        """Run non-blocking WAL checkpoint and PRAGMA optimize."""
        return self.db.maintenance()

    def compact_table(self, name: str) -> bool:
        """Maintain SQLite storage (WAL checkpoint PASSIVE + PRAGMA optimize)."""
        try:
            if not self.db.table_exists(name):
                return False
            self.db.maintenance()
            return True
        except Exception:
            return False

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self.db.close()


def get_memory_manager(db_path: Optional[Union[str, Path]] = None) -> MemoryManager:
    """Return the thread-safe ``MemoryManager`` singleton for the given path."""
    global _instance
    if db_path is None and _instance is not None and not _instance.db._closed:
        return _instance

    key, target = resolve_db_path(db_path)
    if key == ":memory:":
        return MemoryManager(target)

    mgr = _MANAGER_CACHE.get(key)
    if mgr is not None and not mgr.db._closed:
        return mgr

    with _MANAGER_LOCK:
        if db_path is None and _instance is not None and not _instance.db._closed:
            return _instance
        mgr = _MANAGER_CACHE.get(key)
        if mgr is None or mgr.db._closed:
            mgr = MemoryManager(target)
            _MANAGER_CACHE[key] = mgr
            if db_path is None:
                _instance = mgr
        return mgr


def reset_memory_managers() -> None:
    """Close and reset all manager and SQLite connection caches (test isolation)."""
    global _instance
    with _MANAGER_LOCK:
        _MANAGER_CACHE.clear()
        _instance = None
    reset_sqlite_connections()


# Lightweight transition aliases (no external dependencies)
get_lancedb_connection = get_sqlite_store
reset_lancedb_connections = reset_sqlite_connections

__all__ = [
    "CORE_TABLES",
    "DEFAULT_DB_FILENAME",
    "MemoryManager",
    "SQLiteStore",
    "get_lancedb_connection",
    "get_memory_manager",
    "get_sqlite_store",
    "list_tables_defensive",
    "reset_lancedb_connections",
    "reset_memory_managers",
    "reset_sqlite_connections",
]
