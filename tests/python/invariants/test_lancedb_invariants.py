"""
tests/python/invariants/test_lancedb_invariants.py
=================================================
Automated pytest suite for SQLite schema & business rule invariant verification.
"""
from datetime import datetime, timezone

import pytest

from aja.memory.sqlite_store import SQLiteStore
from tests.python.invariants import VALID_EVENT_STATUSES, check_invariants


@pytest.fixture
def temp_sqlite_db(tmp_path):
    store = SQLiteStore(tmp_path / "invariants.db")
    try:
        yield store
    finally:
        store.close()


def test_invariants_nonexistent_path(tmp_path):
    ghost_path = str(tmp_path / "ghost.db")
    violations = check_invariants(ghost_path)
    assert len(violations) == 1
    assert "does not exist" in violations[0]


def test_invariants_empty_db(temp_sqlite_db):
    violations = check_invariants(temp_sqlite_db)
    assert violations == []


def test_invariants_table_names_deprecation_eliminated(temp_sqlite_db, monkeypatch):
    """Verify check_invariants uses list_tables_defensive without calling deprecated table_names."""
    def _forbidden_table_names():
        raise RuntimeError("table_names() was invoked! Must use list_tables_defensive.")

    monkeypatch.setattr(temp_sqlite_db, "table_names", _forbidden_table_names, raising=False)
    violations = check_invariants(temp_sqlite_db)
    assert violations == []


def test_invariants_runtime_events_info_status_accepted(temp_sqlite_db):
    assert "info" in VALID_EVENT_STATUSES
    assert "INFO" in VALID_EVENT_STATUSES
    temp_sqlite_db.ensure_table("aja_runtime_events")
    now = datetime.now(timezone.utc).isoformat()
    for ev_id, status in (("ev-1", "info"), ("ev-2", "INFO"), ("ev-3", "success")):
        temp_sqlite_db.execute(
            "INSERT INTO aja_runtime_events (event_id, kind, status, timestamp, metadata_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (ev_id, "telemetry", status, now, "{}"),
        )
    violations = check_invariants(temp_sqlite_db)
    assert violations == []


def test_invariants_detects_violations(temp_sqlite_db):
    temp_sqlite_db.ensure_table("aja_tasks")
    temp_sqlite_db.execute(
        "INSERT INTO aja_tasks (task_id, title, status, created_at, metadata_json) "
        "VALUES (?, ?, ?, ?, ?)",
        ("T-BAD", "Bad Task", "illegal_status_val", "not-an-iso-date", "{invalid json}"),
    )
    violations = check_invariants(temp_sqlite_db)
    assert len(violations) >= 2
    assert any("[aja_tasks]" in v and "status" in v for v in violations)
    assert any("[aja_tasks]" in v and "created_at" in v for v in violations)
