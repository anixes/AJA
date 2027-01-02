"""
Unit tests for Baton Pipeline Architecture Unification on Unified Atomic JSON v2.
Verifies:
1. ColumnarBatonState delegates task-level keys to metadata without KeyError.
2. ColumnarBatonState.with_updates() preserves v2 schema, envelope, and updates attributes.
3. read_baton_ipc(mmap=False) releases OS file handles immediately (preventing [WinError 1224]).
4. BatonManager.capture_task and update_task enforce single-file atomic JSON durability and RAM caching.
5. SwarmEngine produces single unified v2 JSON batons (no .arrow companion) and returns rich artifacts.
6. Worker reads and writes unified v2 JSON batons seamlessly.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from aja.agents.worker import work
from aja.orchestration.swarm import SwarmEngine
from aja.runtime.baton_state import (
    ColumnarBatonState,
    build_baton_dict,
    read_baton,
    write_baton_v2,
)
from aja.runtime.handover import BatonManager, read_baton_ipc


def test_columnar_baton_state_task_keys_delegation():
    """Verify ColumnarBatonState allows direct access to task keys without KeyError."""
    task_data = {
        "objective": "Build unit test",
        "run_id": "run-m4-task1",
        "id": "task-42",
        "task": "Write test cases",
        "status": "pending",
        "stage": "init",
        "delegated_worker": "worker-42",
        "worker_stdout": "output log",
        "verification": {"passed": True},
        "history": [{"role": "user", "content": "Execute task"}],
        "metadata": {"trace_id": "tr-42"},
    }

    doc = build_baton_dict(task_data)
    state = ColumnarBatonState(doc)

    assert state.objective == "Build unit test"
    assert state.run_id == "run-m4-task1"
    assert state["run_id"] == "run-m4-task1"

    assert state["id"] == "task-42"
    assert state["task"] == "Write test cases"
    assert state["status"] == "pending"
    assert state["stage"] == "init"
    assert state["delegated_worker"] == "worker-42"
    assert state["worker_stdout"] == "output log"
    assert state["verification"] == {"passed": True}

    assert state.get("id") == "task-42"
    assert state.get("non_existent", "default_val") == "default_val"
    assert "id" in state
    assert "status" in state

    d = dict(state.items())
    assert d["id"] == "task-42"
    assert d["objective"] == "Build unit test"


def test_columnar_baton_state_with_updates():
    """Verify ColumnarBatonState.with_updates returns an updated v2 state preserving envelope."""
    state = ColumnarBatonState(
        build_baton_dict(
            {
                "objective": "Initial",
                "run_id": "run-1",
                "status": "pending",
                "metadata": {"trace_id": "tr-1"},
            },
            extra={"code": "ABC123", "timestamp": 100.0, "ttl": 3600},
        )
    )
    assert state["status"] == "pending"

    updated = state.with_updates({"status": "completed", "worker_stdout": "Success"})
    assert isinstance(updated, ColumnarBatonState)
    assert updated["status"] == "completed"
    assert updated["worker_stdout"] == "Success"
    assert updated.objective == "Initial"
    assert updated.metadata["trace_id"] == "tr-1"
    assert updated.envelope["code"] == "ABC123"


def test_read_baton_ipc_mmap_false_releases_handle(tmp_path):
    """Verify read_baton_ipc with mmap=False opens and releases OS file handle immediately."""
    baton_path = tmp_path / "test_handle.json"
    data = {
        "objective": "Verify file handle release",
        "run_id": "run-fh-1",
        "id": "1",
        "task": "Test lock release",
        "status": "pending",
        "metadata": {"trace_id": "tr-fh"},
    }
    write_baton_v2(baton_path, data)

    loaded = read_baton_ipc(baton_path, mmap=False)
    assert loaded["id"] == "1"
    assert loaded["status"] == "pending"

    updated_data = dict(loaded)
    updated_data["status"] = "completed"
    write_baton_v2(baton_path, updated_data)

    re_read = read_baton_ipc(baton_path, mmap=False)
    assert re_read["status"] == "completed"


def test_baton_manager_capture_and_update_task(tmp_path):
    """Verify BatonManager.capture_task and update_task single-file disk and RAM cache coherence."""
    manager = BatonManager()
    baton_path = tmp_path / "baton_task_1.json"
    task_data = {
        "id": "101",
        "task": "Implement feature Y",
        "status": "pending",
        "metadata": {"trace_id": "trace-101"},
    }

    code = manager.capture_task(baton_path, task_data, run_id="run-101")
    assert code is not None
    assert baton_path.exists()
    assert not baton_path.with_suffix(".arrow").exists()
    # Single unified file — never double-counted by *.json globs
    assert list(tmp_path.glob("*.json")) == [baton_path]

    cached = manager.pickup(code)
    assert cached is not None
    assert cached["id"] == "101"

    updated = manager.update_task(baton_path, {"status": "in_progress", "worker_stdout": "Working..."})
    assert updated["status"] == "in_progress"
    assert updated["worker_stdout"] == "Working..."
    assert updated.envelope["code"] == code

    on_disk = read_baton(baton_path, mmap=False)
    assert on_disk["status"] == "in_progress"
    assert on_disk["worker_stdout"] == "Working..."


def test_swarm_engine_plan_and_execute_batons_columnar_v2(tmp_path):
    """Verify SwarmEngine creates single unified v2 JSON batons and returns execution artifacts."""
    import asyncio

    async def _test():
        engine = SwarmEngine(dry_run=True)
        engine.baton_dir = tmp_path

        engine.gateway = MagicMock()
        engine.gateway.chat = AsyncMock(return_value="Synthesized final report")

        with patch.object(
            engine,
            "_planning_recovery_ladder",
            AsyncMock(return_value=[{"id": 1, "task": "Task A"}, {"id": 2, "task": "Task B"}]),
        ):
            artifacts = await engine.plan_and_execute_batons(
                "Complete swarm mission",
                run_id="run-test-v2",
            )

        assert isinstance(artifacts, dict)
        assert "plan" in artifacts
        assert "subtasks" in artifacts
        assert len(artifacts["subtasks"]) == 2
        assert artifacts["subtasks"][0]["status"] == "completed"
        assert "DRY-RUN MOCK STDOUT" in artifacts["subtasks"][0]["worker_stdout"]

        assert len(list(tmp_path.glob("*.arrow"))) == 0
        assert len(list(tmp_path.glob("*.json"))) == 2

        for t in artifacts["plan"]:
            baton_file = tmp_path / f"baton_worker-{t['id']}_{t['id']}.json"
            assert baton_file.exists()
            loaded = read_baton(baton_file, mmap=False)
            assert isinstance(loaded, ColumnarBatonState)
            assert loaded.schema_version == 2
            assert loaded["status"] == "completed"
            assert loaded.envelope["code"]
            assert isinstance(loaded.envelope["timestamp"], (int, float))
            assert loaded.envelope["ttl"] == 3600

    asyncio.run(_test())


def test_read_baton_ipc_preserves_envelope_for_swarm_and_cleanup(tmp_path):
    """Regression: read_baton_ipc -> swarm write_baton must keep envelope keys so expiry and cache work."""
    import json
    import time

    from aja.orchestration.swarm import write_baton as swarm_write_baton
    from aja.runtime.handover import _get_cached_baton

    manager = BatonManager()
    manager.baton_dir = tmp_path
    baton_path = tmp_path / "baton_worker-9_9.json"
    code = manager.capture_task(
        baton_path,
        {"id": "9", "task": "Check envelope", "status": "pending", "stage": "init"},
        run_id="run-env-9",
    )

    raw = json.loads(baton_path.read_text(encoding="utf-8"))
    old_ts = time.time() - 7200
    raw["timestamp"] = old_ts
    raw["reflected"] = True
    baton_path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = read_baton_ipc(baton_path, mmap=False)
    assert loaded["code"] == code
    assert loaded["timestamp"] == old_ts
    assert loaded["ttl"] == 3600
    assert loaded["reflected"] is True

    loaded["status"] = "completed"
    swarm_write_baton(baton_path, loaded)

    rewritten = read_baton(baton_path, mmap=False)
    assert rewritten.envelope == {"code": code, "timestamp": old_ts, "ttl": 3600, "reflected": True}
    assert _get_cached_baton(code) is not None

    manager.cleanup_expired()
    assert not baton_path.exists()
    assert _get_cached_baton(code) is None


def test_worker_reads_and_saves_columnar_v2(tmp_path):
    """Verify Worker.work reads unified v2 JSON file and updates it preserving v2 schema."""
    import asyncio

    async def _test():
        baton_path = tmp_path / "worker_test.json"
        initial_data = {
            "id": "test-w",
            "task": "Dummy work",
            "status": "pending",
            "stage": "init",
            "delegated_worker": "swarm-maintenance",
            "metadata": {"trace_id": "tr-w"},
        }
        write_baton_v2(baton_path, initial_data, extra={"code": "WRK001", "timestamp": 1.0, "ttl": 3600})

        with patch(
            "aja.orchestration.adapters.dispatch_worker",
            AsyncMock(return_value={"status": "completed", "output": "Worker output test", "tests": "Passed"}),
        ), patch(
            "aja.orchestration.verification_engine.run_verification",
            MagicMock(return_value={"passed": True, "checks": []}),
        ):
            await work(str(baton_path))

        result = read_baton(baton_path, mmap=False)
        assert isinstance(result, ColumnarBatonState)
        assert result["status"] == "completed"
        assert result["output"] == "Worker output test"
        assert result["verification"]["passed"] is True
        assert result.envelope["code"] == "WRK001"

    asyncio.run(_test())
