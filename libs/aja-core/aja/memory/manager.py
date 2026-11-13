"""
Unified Memory Manager for Pure AJA.
Consolidates core engine tables and provides a thread-safe singleton connection factory
to eliminate multi-handle file-lock contention and memory leaks on Windows.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import lancedb
import pyarrow as pa
from aja.config import DATA_DIR, PROJECT_ROOT

logger = logging.getLogger(__name__)

# ── Connection Factory Internals ─────────────────────────────────────────────
_CONNECTION_CACHE: Dict[str, Any] = {}
_CONNECTION_LOCK = threading.RLock()

_MANAGER_CACHE: Dict[str, MemoryManager] = {}
_MANAGER_LOCK = threading.RLock()
_instance: Optional[MemoryManager] = None  # Backward compatibility


def _canonical_path_key(path: Union[str, Path, None]) -> tuple[str, Path]:
    """Resolves path and generates a case-normalized canonical key for Windows safety."""
    if path is None:
        target = (Path(DATA_DIR) / "lancedb").resolve()
    else:
        target = Path(path).resolve()
    return os.path.normcase(str(target)), target


def get_lancedb_connection(db_path: Optional[Union[str, Path]] = None) -> Any:
    """Thread-safe singleton factory for LanceDB database connections.

    Caches connections by canonical resolved path (normalized for Windows path
    case insensitivity) to eliminate multi-handle file contention, lock conflicts,
    and memory leaks.
    """
    key, target = _canonical_path_key(db_path)

    # Fast-path check without acquiring lock
    conn = _CONNECTION_CACHE.get(key)
    if conn is not None:
        return conn

    with _CONNECTION_LOCK:
        # Re-check under lock
        if key not in _CONNECTION_CACHE:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.mkdir(parents=True, exist_ok=True)
            _CONNECTION_CACHE[key] = lancedb.connect(str(target))
        return _CONNECTION_CACHE[key]


def reset_lancedb_connections() -> None:
    """Clears all cached LanceDB connections. Used in hermetic test fixtures."""
    global _CONNECTION_CACHE
    with _CONNECTION_LOCK:
        _CONNECTION_CACHE.clear()


def list_tables_defensive(db: Any) -> List[str]:
    """Returns a list of table names, defensively handling LanceDB TableList objects
    and safely catching any filesystem or schema errors during discovery.
    """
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
    """
    Unified Memory Manager for Pure AJA.
    Consolidates all core engine tables into a high-performance LanceDB/Arrow stack.
    """

    def __init__(
        self,
        db_path: Optional[Union[Path, str]] = None,
        db: Optional[Any] = None,
    ):
        if db is not None:
            self.db = db
            self.db_path = Path(db_path).resolve() if db_path else (Path(DATA_DIR) / "lancedb").resolve()
        else:
            _, target = _canonical_path_key(db_path)
            self.db_path = target
            self.db = get_lancedb_connection(self.db_path)

        self._init_core_tables()

    def _init_core_tables(self):
        existing = list_tables_defensive(self.db)

        # 1. Tasks Table (Core)
        task_schema = pa.schema(
            [
                ("task_id", pa.string()),
                ("run_id", pa.string()),
                ("node_id", pa.string()),  # Link to PlanIR Node ID
                ("objective", pa.string()),
                ("status", pa.string()),
                ("retry_count", pa.int32()),
                ("created_at", pa.string()),
                ("updated_at", pa.string()),
                ("metadata_json", pa.string()),
            ]
        )
        if "core_tasks" not in existing:
            self.db.create_table("core_tasks", schema=task_schema)

        # 2. Tool Executions (The performance bottleneck)
        tool_schema = pa.schema(
            [
                ("execution_id", pa.string()),
                ("task_id", pa.string()),
                ("tool_name", pa.string()),
                ("args_json", pa.string()),
                ("status", pa.string()),
                ("output_summary", pa.string()),
                ("created_at", pa.string()),
            ]
        )
        if "core_tool_executions" not in existing:
            self.db.create_table("core_tool_executions", schema=tool_schema)

        # 3. Plan Store (Semantic)
        plan_schema = pa.schema(
            [
                ("plan_id", pa.string()),
                ("goal", pa.string()),
                ("steps_json", pa.string()),
                ("status", pa.string()),
                ("created_at", pa.string()),
                ("vector", pa.list_(pa.float32(), 384)),
            ]
        )
        if "core_plans" not in existing:
            self.db.create_table("core_plans", schema=plan_schema)

        # 4. Presence Triggers
        trigger_schema = pa.schema(
            [
                ("trigger_id", pa.string()),
                ("event_pattern", pa.string()),
                ("action_json", pa.string()),
                ("status", pa.string()),
                ("created_at", pa.string()),
            ]
        )
        if "core_triggers" not in existing:
            self.db.create_table("core_triggers", schema=trigger_schema)

        # 5. Experience Store (CoALA Cognitive Memory)
        exp_schema = pa.schema(
            [
                ("experience_id", pa.string()),
                ("goal", pa.string()),
                ("action_sequence", pa.string()),
                ("outcome", pa.string()),
                ("success", pa.bool_()),
                ("reward", pa.float64()),
                ("reflection", pa.string()),
                ("timestamp", pa.float64()),
                ("created_at", pa.string()),
                ("embedding_model", pa.string()),
                ("metadata_json", pa.string()),
                ("vector", pa.list_(pa.float32(), 384)),
            ]
        )
        if "core_experiences" not in existing:
            self.db.create_table("core_experiences", schema=exp_schema)

        # 6. Failure Memory (CoALA Cognitive Memory)
        failure_schema = pa.schema(
            [
                ("failure_id", pa.string()),
                ("failure_pattern", pa.string()),
                ("error_signature", pa.string()),
                ("root_cause", pa.string()),
                ("suggested_mitigation", pa.string()),
                ("timestamp", pa.float64()),
                ("created_at", pa.string()),
                ("goal", pa.string()),
                ("failed_node", pa.string()),
                ("error_type", pa.string()),
                ("error_message", pa.string()),
                ("state_json", pa.string()),
                ("plan_json", pa.string()),
                ("vector", pa.list_(pa.float32(), 384)),
            ]
        )
        if "core_failures" not in existing:
            self.db.create_table("core_failures", schema=failure_schema)

    def get_table(self, name: str):
        return self.db.open_table(name)

    def compact_table(self, name: str) -> bool:
        """Compacts table files and cleans up old versions to maintain LanceDB performance."""
        try:
            existing = list_tables_defensive(self.db)
            if name not in existing:
                return False
            table = self.db.open_table(name)
            if hasattr(table, "compact_files"):
                table.compact_files()
            if hasattr(table, "cleanup_old_versions"):
                table.cleanup_old_versions()
            return True
        except Exception:
            return False


def get_memory_manager(db_path: Optional[Union[str, Path]] = None) -> MemoryManager:
    """Returns the thread-safe MemoryManager singleton for the given path."""
    global _instance
    if db_path is None and _instance is not None:
        return _instance

    key, target = _canonical_path_key(db_path)

    mgr = _MANAGER_CACHE.get(key)
    if mgr is not None:
        return mgr

    with _MANAGER_LOCK:
        if db_path is None and _instance is not None:
            return _instance
        if key not in _MANAGER_CACHE:
            _MANAGER_CACHE[key] = MemoryManager(target)
            if db_path is None:
                _instance = _MANAGER_CACHE[key]
        return _MANAGER_CACHE[key]


def reset_memory_managers() -> None:
    """Resets all manager and connection caches for hermetic test isolation."""
    global _instance
    reset_lancedb_connections()
    with _MANAGER_LOCK:
        _MANAGER_CACHE.clear()
        _instance = None
