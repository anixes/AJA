"""
AJA Workspace Memory Pool
=========================
Thread-safe, LRU-cached connection pool for per-workspace SQLite instances.
Prevents file descriptor leaks and closes connections cleanly on eviction.
"""

import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional, Tuple

from aja.config import DATA_DIR
from aja.memory.manager import MemoryManager
from aja.memory.sqlite_store import DEFAULT_DB_FILENAME, close_sqlite_store
from aja.workspace.context import get_current_workspace


class WorkspaceMemoryPool:
    """LRU Memory Manager Pool managing per-workspace SQLite connections."""

    def __init__(self, max_connections: int = 16, ttl_seconds: int = 600):
        self.max_connections = max_connections
        self.ttl_seconds = ttl_seconds
        self._pool: OrderedDict[str, Tuple[MemoryManager, float]] = OrderedDict()
        self._lock = threading.Lock()

    def get_manager(
        self, workspace_id: Optional[str] = None, memory_dir: Optional[Path] = None
    ) -> MemoryManager:
        """Get or initialize a ``MemoryManager`` for a specific workspace."""
        if workspace_id is None:
            ctx = get_current_workspace()
            if ctx:
                workspace_id = ctx.id
                memory_dir = ctx.memory_dir
            else:
                workspace_id = "default"
                memory_dir = DATA_DIR

        target_dir = Path(
            memory_dir or (DATA_DIR / "workspaces" / workspace_id / "memory")
        ).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        db_path = target_dir / DEFAULT_DB_FILENAME

        evicted: list[MemoryManager] = []
        with self._lock:
            now = time.time()
            evicted.extend(self._cleanup_expired(now))

            if workspace_id in self._pool:
                mgr, _ = self._pool[workspace_id]
                if not mgr.db._closed:
                    self._pool.move_to_end(workspace_id)
                    self._pool[workspace_id] = (mgr, now)
                    return_mgr = mgr
                else:
                    del self._pool[workspace_id]
                    return_mgr = None
            else:
                return_mgr = None

            if return_mgr is None:
                while len(self._pool) >= self.max_connections:
                    _oldest_id, (oldest_mgr, _) = self._pool.popitem(last=False)
                    evicted.append(oldest_mgr)

                return_mgr = MemoryManager(db_path=db_path)
                self._pool[workspace_id] = (return_mgr, now)

        for old_mgr in evicted:
            self._close_manager(old_mgr)

        return return_mgr

    def _cleanup_expired(self, now: float) -> list[MemoryManager]:
        """Evict idle instances older than ttl_seconds and return them for closing."""
        expired = [
            ws_id
            for ws_id, (_, last_used) in self._pool.items()
            if now - last_used > self.ttl_seconds
        ]
        evicted: list[MemoryManager] = []
        for ws_id in expired:
            mgr, _ = self._pool.pop(ws_id)
            evicted.append(mgr)
        return evicted

    @staticmethod
    def _close_manager(mgr: MemoryManager) -> None:
        if mgr.db_path != ":memory:":
            close_sqlite_store(mgr.db_path)
        else:
            mgr.close()

    def close_all(self) -> None:
        """Close all pooled SQLite connections."""
        with self._lock:
            managers = [mgr for mgr, _ in self._pool.values()]
            self._pool.clear()
        for mgr in managers:
            self._close_manager(mgr)


# Global Singleton Pool
_global_memory_pool: Optional[WorkspaceMemoryPool] = None


def get_workspace_memory_pool() -> WorkspaceMemoryPool:
    global _global_memory_pool
    if _global_memory_pool is None:
        _global_memory_pool = WorkspaceMemoryPool()
    return _global_memory_pool


def get_active_memory_manager() -> MemoryManager:
    """Convenience accessor to get memory manager for active context."""
    return get_workspace_memory_pool().get_manager()
