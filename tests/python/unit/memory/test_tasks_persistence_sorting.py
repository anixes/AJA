"""Unit tests for task persistence query sorting (Task 3.3 / M3).

Verifies that fetch_recent_tasks and fetch_pending_tasks sort the entire table
before slicing to `limit`, ensuring newer tasks and prioritized statuses
are never missed due to premature query limits.
"""
from __future__ import annotations

from unittest.mock import patch

from aja.memory.sqlite_store import SQLiteStore
from aja.persistence.tasks import fetch_pending_tasks, fetch_recent_tasks


def test_fetch_recent_tasks_sorts_entire_table_before_limit():
    store = SQLiteStore(":memory:")
    try:
        store.ensure_table("core_tasks")
        # Generate 50 tasks with old timestamps
        rows = [
            (f"T-OLD-{i}", "r1", "COMPLETED", f"2026-01-01T00:{i:02d}:00Z", f"2026-01-01T00:{i:02d}:00Z")
            for i in range(50)
        ]
        # Replace index 45, 46, 47 with brand-new tasks
        rows[45] = ("T-NEW-1", "r1", "COMPLETED", "2026-10-05T12:00:00Z", "2026-10-05T12:00:00Z")
        rows[46] = ("T-NEW-2", "r1", "COMPLETED", "2026-10-05T13:00:00Z", "2026-10-05T13:00:00Z")
        rows[47] = ("T-NEW-3", "r1", "COMPLETED", "2026-10-05T14:00:00Z", "2026-10-05T14:00:00Z")
        store.executemany(
            "INSERT INTO core_tasks (task_id, run_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            rows,
        )

        with patch("aja.persistence.tasks._manager.db", store):
            recent = fetch_recent_tasks(limit=3)

        assert len(recent) == 3
        # The 3 newest tasks must be returned in descending order
        assert recent[0]["task_id"] == "T-NEW-3"
        assert recent[1]["task_id"] == "T-NEW-2"
        assert recent[2]["task_id"] == "T-NEW-1"
    finally:
        store.close()


def test_fetch_pending_tasks_prioritizes_before_limit():
    store = SQLiteStore(":memory:")
    try:
        store.ensure_table("core_tasks")
        # 20 FAILED tasks followed by 1 INTERRUPTED task
        rows = [
            (f"T-FAIL-{i}", "r1", "FAILED", "2026-05-01T00:00:00Z")
            for i in range(20)
        ]
        rows.append(("T-INTERRUPTED", "r1", "INTERRUPTED", "2026-05-02T00:00:00Z"))
        store.executemany(
            "INSERT INTO core_tasks (task_id, run_id, status, updated_at) VALUES (?, ?, ?, ?)",
            rows,
        )

        with patch("aja.persistence.tasks._manager.db", store):
            pending = fetch_pending_tasks(limit=1)

        assert len(pending) == 1
        # INTERRUPTED has priority 1, must be returned even though it was at index 20
        assert pending[0]["task_id"] == "T-INTERRUPTED"
    finally:
        store.close()
