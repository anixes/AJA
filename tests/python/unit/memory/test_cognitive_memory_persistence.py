"""
tests/python/unit/memory/test_cognitive_memory_persistence.py
=============================================================
Unit tests validating persistent CoALA Cognitive Memory (Milestone 3 Target #2).
Tests experience_store and failure_memory across process/instance recreation in temporary LanceDB databases.
"""

import pytest
import time
from pathlib import Path
from aja.memory.experience_store import ExperienceStore
from aja.memory.failure_memory import FailureMemory
from aja.memory.manager import reset_lancedb_connections, list_tables_defensive


@pytest.fixture(autouse=True)
def _reset_connections():
    yield
    reset_lancedb_connections()


def test_experience_store_persistence_across_recreation(tmp_path):
    db_dir = tmp_path / "lancedb_exp_test"
    store1 = ExperienceStore(db_path=db_dir)

    exp_id = store1.save(
        goal="Deploy kubernetes cluster on bare metal",
        plan={"steps": ["kubeadm init", "install cni", "join nodes"]},
        result={"success": True},
        metrics={"latency": 1.45},
        reward=0.95,
        reflection="Cluster healthy with Calico CNI configured cleanly.",
    )
    assert exp_id
    assert store1.count() == 1
    assert len(store1.store) == 1

    # Simulate process restart / new instance creation on same database
    store2 = ExperienceStore(db_path=db_dir)
    assert store2.count() == 1
    assert len(store2.store) == 0  # In-memory list is empty until sync

    # Query persistent LanceDB storage via retrieve_similar_experiences
    results = store2.retrieve_similar_experiences("Deploy kubernetes cluster", limit=2)
    assert len(results) == 1
    hit = results[0]
    assert hit["experience_id"] == exp_id
    assert hit["goal"] == "Deploy kubernetes cluster on bare metal"
    assert hit["success"] is True
    assert hit["reward"] == 0.95
    assert "Calico CNI" in hit["reflection"]
    assert "score" in hit

    # Test sync_from_db hydrates in-memory store
    synced = store2.sync_from_db()
    assert synced == 1
    assert len(store2.store) == 1
    assert store2.store[0]["experience_id"] == exp_id


def test_experience_store_filtering_and_min_reward(tmp_path):
    db_dir = tmp_path / "lancedb_exp_filter"
    store = ExperienceStore(db_path=db_dir)

    store.save(
        goal="Run fast test suite",
        plan=["pytest"],
        result={"success": True},
        metrics={"latency": 0.5},
        reward=1.0,
    )
    store.save(
        goal="Run flaky integration test",
        plan=["pytest -m integration"],
        result={"success": False, "error": "TimeoutError"},
        metrics={"latency": 45.0},
        reward=0.0,
    )
    assert store.count() == 2

    # Query with min_reward
    high_reward = store.retrieve_similar_experiences("Run test", limit=5, min_reward=0.8)
    assert len(high_reward) == 1
    assert high_reward[0]["success"] is True
    assert high_reward[0]["reward"] == 1.0

    # Query with filter_str
    failed_only = store.retrieve_similar_experiences("Run test", limit=5, filter_str="success = false")
    assert len(failed_only) == 1
    assert failed_only[0]["success"] is False


def test_failure_memory_persistence_across_recreation(tmp_path):
    db_dir = tmp_path / "lancedb_fail_test"
    fm1 = FailureMemory(db_path=db_dir)

    fail_id = fm1.update(
        goal="Migrate PostgreSQL schema",
        failed_node="apply_migration_step_4",
        error="PermissionError: [WinError 5] Access is denied: 'pg_data'",
        system_state={"role": "readonly_user", "env": "staging"},
        plan={"steps": ["alter table", "create index"]},
        suggested_mitigation="Grant ALTER TABLE privileges to execution role.",
    )
    assert fail_id
    assert fm1.count() == 1
    assert len(fm1.records) == 1

    # Simulate process restart
    fm2 = FailureMemory(db_path=db_dir)
    assert fm2.count() == 1
    assert len(fm2.records) == 0

    # Query matching failures via LanceDB
    matches = fm2.find_matching_failures("PostgreSQL schema", limit=2)
    assert len(matches) == 1
    m = matches[0]
    assert m["failure_id"] == fail_id
    assert m["root_cause"] == "AUTH_ERROR"
    assert m["failed_node"] == "apply_migration_step_4"
    assert "Grant ALTER TABLE" in m["suggested_mitigation"]
    assert m["state"]["role"] == "readonly_user"

    # Sync into memory
    synced = fm2.sync_from_db()
    assert synced == 1
    assert len(fm2.records) == 1
    assert fm2.records[0]["failure_id"] == fail_id


def test_failure_memory_similarity_to_failed_plans(tmp_path):
    db_dir = tmp_path / "lancedb_fail_penalty"
    fm1 = FailureMemory(db_path=db_dir)

    bad_plan = {"action": "drop_database", "target": "production"}
    fm1.update(
        goal="Clean database",
        failed_node="drop_db_node",
        error="RuntimeError: Disaster recovery prevented database drop",
        system_state={},
        plan=bad_plan,
    )

    # Fresh instance without in-memory records
    fm2 = FailureMemory(db_path=db_dir)
    assert len(fm2.records) == 0

    penalty = fm2.similarity_to_failed_plans(bad_plan)
    assert penalty > 0.0, "Should retrieve non-zero similarity penalty from LanceDB"


def test_stores_clear_method(tmp_path):
    db_dir = tmp_path / "lancedb_clear"
    exp_store = ExperienceStore(db_path=db_dir)
    fail_store = FailureMemory(db_path=db_dir)

    exp_store.save("goal 1", ["step1"], {"success": True}, {})
    fail_store.update("goal 2", "node2", "TimeoutError", {}, ["step2"])

    assert exp_store.count() == 1
    assert fail_store.count() == 1

    exp_store.clear()
    fail_store.clear()

    assert exp_store.count() == 0
    assert len(exp_store.store) == 0
    assert fail_store.count() == 0
    assert len(fail_store.records) == 0
