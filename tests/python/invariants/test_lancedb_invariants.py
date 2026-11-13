"""
tests/python/invariants/test_lancedb_invariants.py
=================================================
Automated pytest suite for LanceDB schema & business rule invariant verification (Milestone 3 Target #3).
"""
import json
import os
from datetime import datetime, timezone
import lancedb
import pyarrow as pa
import pytest

from tests.python.invariants import check_invariants, VALID_EVENT_STATUSES


@pytest.fixture
def temp_lancedb(tmp_path):
    db_path = str(tmp_path / "lancedb_invariants")
    return lancedb.connect(db_path)


def test_invariants_nonexistent_path(tmp_path):
    ghost_path = str(tmp_path / "ghost_db")
    violations = check_invariants(ghost_path)
    assert len(violations) == 1
    assert "does not exist" in violations[0]


def test_invariants_empty_db(temp_lancedb):
    violations = check_invariants(temp_lancedb)
    assert violations == []


def test_invariants_table_names_deprecation_eliminated(temp_lancedb, monkeypatch):
    """Verify check_invariants uses list_tables_defensive without calling deprecated table_names."""
    def _forbidden_table_names():
        raise RuntimeError("table_names() was invoked! Must use list_tables_defensive.")

    monkeypatch.setattr(temp_lancedb, "table_names", _forbidden_table_names, raising=False)
    violations = check_invariants(temp_lancedb)
    assert violations == []


def test_invariants_runtime_events_info_status_accepted(temp_lancedb):
    assert "info" in VALID_EVENT_STATUSES
    assert "INFO" in VALID_EVENT_STATUSES
    schema = pa.schema([
        ("event_id", pa.string()),
        ("kind", pa.string()),
        ("status", pa.string()),
        ("timestamp", pa.string()),
        ("metadata_json", pa.string()),
    ])
    table = temp_lancedb.create_table("aja_runtime_events", schema=schema)
    now = datetime.now(timezone.utc).isoformat()
    table.add([
        {"event_id": "ev-1", "kind": "telemetry", "status": "info", "timestamp": now, "metadata_json": "{}"},
        {"event_id": "ev-2", "kind": "telemetry", "status": "INFO", "timestamp": now, "metadata_json": "{}"},
        {"event_id": "ev-3", "kind": "telemetry", "status": "success", "timestamp": now, "metadata_json": "{}"},
    ])
    violations = check_invariants(temp_lancedb)
    assert violations == []


def test_invariants_detects_violations(temp_lancedb):
    task_schema = pa.schema([
        ("task_id", pa.string()),
        ("title", pa.string()),
        ("status", pa.string()),
        ("created_at", pa.string()),
        ("metadata_json", pa.string()),
    ])
    table = temp_lancedb.create_table("aja_tasks", schema=task_schema)
    table.add([
        {
            "task_id": "T-BAD",
            "title": "Bad Task",
            "status": "illegal_status_val",
            "created_at": "not-an-iso-date",
            "metadata_json": "{invalid json}",
        }
    ])
    violations = check_invariants(temp_lancedb)
    assert len(violations) >= 2
    assert any("[aja_tasks]" in v and "status" in v for v in violations)
    assert any("[aja_tasks]" in v and "created_at" in v for v in violations)
