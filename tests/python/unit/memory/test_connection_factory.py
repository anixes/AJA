"""
Unit tests for the thread-safe LanceDB Singleton Connection Factory.
Verifies handle deduplication, thread concurrency safety, path canonicalization,
and multi-subsystem connection sharing without Windows file-locking conflicts.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest

from aja.memory.manager import (
    get_lancedb_connection,
    reset_lancedb_connections,
    list_tables_defensive,
    MemoryManager,
    get_memory_manager,
    reset_memory_managers,
)
from aja.memory.secretary import AJAMemory, get_aja_memory, reset_aja_memory
from aja.memory.vector import VectorMemory


@pytest.fixture(autouse=True)
def clean_connection_state():
    reset_memory_managers()
    reset_aja_memory()
    yield
    reset_memory_managers()
    reset_aja_memory()


class TestLanceDBSingletonConnectionFactory:

    def test_same_path_returns_identical_connection(self, tmp_path):
        """Calling get_lancedb_connection multiple times with the same path returns the exact same object."""
        db_dir = tmp_path / "shared_db"
        conn1 = get_lancedb_connection(db_dir)
        conn2 = get_lancedb_connection(db_dir)
        assert conn1 is conn2

    def test_canonical_path_normalization(self, tmp_path):
        """String paths, Path objects, and relative/case variants map to identical connection."""
        db_dir = tmp_path / "canonical_db"
        db_dir.mkdir(parents=True, exist_ok=True)

        conn_path = get_lancedb_connection(db_dir)
        conn_str = get_lancedb_connection(str(db_dir))
        assert conn_path is conn_str

        # Test case-insensitivity on Windows
        if os.name == "nt":
            upper_dir = Path(str(db_dir).upper())
            conn_upper = get_lancedb_connection(upper_dir)
            assert conn_path is conn_upper

    def test_concurrent_multithreaded_connection_safety(self, tmp_path):
        """20 concurrent threads calling get_lancedb_connection receive the identical connection."""
        db_dir = tmp_path / "thread_db"
        connections = []

        def worker():
            conn = get_lancedb_connection(db_dir)
            connections.append(conn)

        with ThreadPoolExecutor(max_workers=20) as executor:
            futures = [executor.submit(worker) for _ in range(20)]
            for f in futures:
                f.result()

        assert len(connections) == 20
        first = connections[0]
        assert all(c is first for c in connections)

    def test_memory_manager_and_aja_memory_share_single_handle(self, tmp_path):
        """MemoryManager and AJAMemory share the exact same underlying LanceDB connection handle."""
        db_dir = tmp_path / "unified_db"

        mgr = MemoryManager(db_path=db_dir)
        sec = AJAMemory(db_path=db_dir)

        # Invariant: single underlying DB handle
        assert mgr.db is sec.db

        # Invariant: both subsystems can create and access their tables on the same handle
        tables = list_tables_defensive(mgr.db)
        assert "core_tasks" in tables
        assert "aja_tasks" in tables

    def test_vector_memory_uses_singleton_connection(self, tmp_path, monkeypatch):
        """VectorMemory with explicit db_path uses get_lancedb_connection."""
        monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
        db_dir = tmp_path / "vector_db"

        vm = VectorMemory(table_name="test_singleton_vector", db_path=db_dir)
        expected_conn = get_lancedb_connection(db_dir)
        assert vm.db is expected_conn

    def test_reset_connections_clears_cache(self, tmp_path):
        """reset_lancedb_connections drops cached handles so a new connect occurs."""
        db_dir = tmp_path / "reset_db"
        conn1 = get_lancedb_connection(db_dir)

        reset_lancedb_connections()
        conn2 = get_lancedb_connection(db_dir)

        assert conn1 is not conn2

    def test_list_tables_defensive_handles_errors_gracefully(self):
        """list_tables_defensive returns [] on broken or throwing connection objects."""
        class BrokenDB:
            def list_tables(self):
                raise RuntimeError("disk IO failed")

        result = list_tables_defensive(BrokenDB())
        assert result == []

        class NonTableListDB:
            def list_tables(self):
                return ["table_a", "table_b"]

        result2 = list_tables_defensive(NonTableListDB())
        assert result2 == ["table_a", "table_b"]

    def test_custom_db_injection_in_constructors(self, tmp_path):
        """Passing db directly to MemoryManager and AJAMemory overrides the connection factory."""
        from unittest.mock import MagicMock
        mock_db = MagicMock()
        mock_db.list_tables.return_value = [
            "core_tasks", "core_tool_executions", "core_plans", "core_triggers",
            "aja_tasks", "aja_communications", "aja_approvals", "aja_workers",
            "aja_missions", "aja_chat_history", "aja_territory_knowledge"
        ]
        mgr = MemoryManager(db_path=tmp_path / "custom_mgr", db=mock_db)
        assert mgr.db is mock_db

        sec = AJAMemory(db_path=tmp_path / "custom_sec", db=mock_db)
        assert sec.db is mock_db

