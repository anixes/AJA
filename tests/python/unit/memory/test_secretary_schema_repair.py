"""Regression tests for SQLite schema initialization & journal rebuild in AJAMemory.

Previously tested LanceDB empty-schema crash repair; under SQLite (WAL),
``AJAMemory._init_tables()`` ensures all canonical tables exist idempotently,
rebuilds ``aja_missions`` projections from the JSONL journals (source of truth)
when the table is absent, and leaves unrelated/unknown tables untouched.
"""

import json

import pytest

from aja.memory import secretary as sec_module
from aja.memory.manager import list_tables_defensive
from aja.memory.secretary import AJAMemory
from aja.memory.sqlite_store import (
    SCHEMA_DEFINITIONS,
    SQLiteStore,
    reset_sqlite_connections,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Hermetic DATA_DIR redirect for both module globals the init path
    resolves through (secretary constants + mission journal replay target)."""
    monkeypatch.setattr(sec_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr("aja.runtime.mission_journal.DATA_DIR", tmp_path)
    monkeypatch.setattr(sec_module, "_instance", None)
    yield tmp_path
    reset_sqlite_connections()


def _db_path(env):
    return env / "aja.db"


class TestMissionsInitAndRebuild:
    def test_missing_missions_table_is_created_with_canonical_columns(self, env):
        mem = AJAMemory(db_path=_db_path(env))
        store = SQLiteStore(_db_path(env))
        try:
            assert store.table_exists("aja_missions")
            actual_cols = set(store.table_columns("aja_missions"))
            assert actual_cols.issuperset({"mission_id", "goal", "status", "priority", "metadata_json"})
            assert mem.list_missions(status="PENDING") == []
            assert "aja_missions" in SCHEMA_DEFINITIONS
        finally:
            store.close()

    def test_init_rebuilds_projections_from_journal_when_table_absent(self, env):
        journal_dir = env / "missions"
        journal_dir.mkdir(parents=True)
        events = [
            {
                "event_type": "MISSION_CREATED",
                "event_schema_version": "1.0",
                "mission_id": "wave3test",
                "sequence": 0,
                "timestamp": "2026-08-25T00:00:00+00:00",
                "goal": "restore history after power cut",
                "priority": 2,
                "metadata": {},
            },
            {
                "event_type": "MISSION_STATUS_CHANGED",
                "event_schema_version": "1.0",
                "mission_id": "wave3test",
                "sequence": 1,
                "timestamp": "2026-08-25T00:01:00+00:00",
                "from": "PENDING",
                "to": "ACTIVE",
            },
        ]
        (journal_dir / "mission_wave3test.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
        )

        mem = AJAMemory(db_path=_db_path(env))

        restored = mem.get_mission("wave3test")
        assert restored is not None
        assert restored["goal"] == "restore history after power cut"
        assert restored["status"] == "ACTIVE"
        assert restored["priority"] == 2


class TestInitBoundaries:
    def test_existing_and_unknown_tables_never_dropped(self, env):
        store = SQLiteStore(_db_path(env))
        store.execute("CREATE TABLE aja_unknown (legacy_col TEXT)")
        store.execute("INSERT INTO aja_unknown (legacy_col) VALUES ('keep-me')")
        store.close()

        AJAMemory(db_path=_db_path(env))

        check_store = SQLiteStore(_db_path(env))
        try:
            assert "aja_unknown" in set(list_tables_defensive(check_store))
            assert check_store.table_columns("aja_unknown") == ["legacy_col"]
            row = check_store.fetchone("SELECT legacy_col FROM aja_unknown")
            assert row is not None and row[0] == "keep-me"
        finally:
            check_store.close()

    def test_all_canonical_secretary_tables_created(self, env):
        AJAMemory(db_path=_db_path(env))
        store = SQLiteStore(_db_path(env))
        try:
            tables = set(list_tables_defensive(store))
            for name in ("aja_workers", "aja_missions", "aja_chat_history", "aja_tasks", "aja_approvals"):
                assert name in tables
        finally:
            store.close()


class TestRebuildIsolation:
    def test_journal_rebuild_failure_does_not_block_startup(self, env, monkeypatch):
        called = False

        def _boom(memory=None):
            nonlocal called
            called = True
            raise RuntimeError("simulated journal replay failure")

        monkeypatch.setattr(
            "aja.runtime.mission_journal.rebuild_all_mission_projections",
            _boom,
        )

        # Must not raise despite journal replay blowing up.
        mem = AJAMemory(db_path=_db_path(env))
        assert called is True
        assert mem.list_missions(status="PENDING") == []
        assert mem.db.table_exists("aja_missions")

    def test_isolated_mission_create_and_update_target_own_db(self, env):
        db_a = env / "a.db"
        db_b = env / "b.db"
        mem_a = AJAMemory(db_path=db_a)
        mem_b = AJAMemory(db_path=db_b)

        created = mem_a.create_mission("isolated goal", priority=3)
        mid = created["mission_id"]

        row_a = mem_a.get_mission(mid)
        assert row_a is not None
        assert row_a["goal"] == "isolated goal"
        assert row_a["priority"] == 3
        assert row_a["status"] == "PENDING"
        assert mem_b.get_mission(mid) is None

        mem_a.update_mission(mid, {"status": "DONE", "result_summary": "ok"})
        updated_a = mem_a.get_mission(mid)
        assert updated_a is not None
        assert updated_a["status"] == "DONE"
        assert updated_a["result_summary"] == "ok"
        assert mem_b.get_mission(mid) is None
