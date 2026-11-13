"""
Unit tests for Baton Pipeline Architecture Unification on Columnar v2 (Milestone 4 Target #2).
Verifies:
1. ColumnarBatonState delegates task-level keys to metadata without KeyError.
2. ColumnarBatonState.with_updates() preserves PyArrow schema and updates attributes.
3. read_baton_ipc(mmap=False) releases OS file handles immediately (preventing [WinError 1224]).
4. BatonManager.capture_task and update_task enforce write-through durability and RAM caching.
5. SwarmEngine produces Columnar v2 batons and returns rich execution artifacts.
6. Worker reads and writes Columnar v2 batons seamlessly.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pyarrow as pa
import pytest

from aja.agents.worker import save_baton, work
from aja.orchestration.swarm import SwarmEngine
from aja.runtime.baton_state import (
    ColumnarBatonState,
    baton_v2_schema,
    build_baton_table,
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

    table = build_baton_table(task_data)
    state = ColumnarBatonState(table)

    # Core properties
    assert state.objective == "Build unit test"
    assert state.run_id == "run-m4-task1"
    assert state["run_id"] == "run-m4-task1"

    # Task attributes delegated to metadata
    assert state["id"] == "task-42"
    assert state["task"] == "Write test cases"
    assert state["status"] == "pending"
    assert state["stage"] == "init"
    assert state["delegated_worker"] == "worker-42"
    assert state["worker_stdout"] == "output log"
    assert state["verification"] == {"passed": True}

    # .get() accessor
    assert state.get("id") == "task-42"
    assert state.get("non_existent", "default_val") == "default_val"
    assert "id" in state
    assert "status" in state

    # Dictionary iteration
    d = dict(state.items())
    assert d["id"] == "task-42"
    assert d["objective"] == "Build unit test"


def test_columnar_baton_state_with_updates():
    """Verify ColumnarBatonState.with_updates returns an updated v2 state."""
    state = ColumnarBatonState(
        build_baton_table({
            "objective": "Initial",
            "run_id": "run-1",
            "status": "pending",
            "metadata": {"trace_id": "tr-1"},
        })
    )
    assert state["status"] == "pending"

    updated = state.with_updates({"status": "completed", "worker_stdout": "Success"})
    assert isinstance(updated, ColumnarBatonState)
    assert updated["status"] == "completed"
    assert updated["worker_stdout"] == "Success"
    assert updated.objective == "Initial"
    assert updated.metadata["trace_id"] == "tr-1"


def test_read_baton_ipc_mmap_false_releases_handle(tmp_path):
    """Verify read_baton_ipc with mmap=False opens and releases OS file handle immediately."""
    baton_path = tmp_path / "test_handle.arrow"
    data = {
        "objective": "Verify file handle release",
        "run_id": "run-fh-1",
        "id": "1",
        "task": "Test lock release",
        "status": "pending",
        "metadata": {"trace_id": "tr-fh"},
    }
    write_baton_v2(baton_path, data)

    # Read with mmap=False
    loaded = read_baton_ipc(baton_path, mmap=False)
    assert loaded["id"] == "1"
    assert loaded["status"] == "pending"

    # Immediately write to the same path (must not raise [WinError 1224])
    updated_data = dict(loaded)
    updated_data["status"] = "completed"
    write_baton_v2(baton_path, updated_data)

    re_read = read_baton_ipc(baton_path, mmap=False)
    assert re_read["status"] == "completed"


def test_baton_manager_capture_and_update_task(tmp_path):
    """Verify BatonManager.capture_task and update_task disk and RAM cache coherence."""
    manager = BatonManager()
    baton_path = tmp_path / "baton_task_1.arrow"
    task_data = {
        "id": "101",
        "task": "Implement feature Y",
        "status": "pending",
        "metadata": {"trace_id": "trace-101"},
    }

    code = manager.capture_task(baton_path, task_data, run_id="run-101")
    assert code is not None
    assert baton_path.exists()
    assert baton_path.with_suffix(".json").exists()

    # Pickup from RAM cache
    cached = manager.pickup(code)
    assert cached is not None
    assert cached["id"] == "101"

    # Update task
    updated = manager.update_task(baton_path, {"status": "in_progress", "worker_stdout": "Working..."})
    assert updated["status"] == "in_progress"
    assert updated["worker_stdout"] == "Working..."

    # Read from disk
    on_disk = read_baton(baton_path, mmap=False)
    assert on_disk["status"] == "in_progress"
    assert on_disk["worker_stdout"] == "Working..."


def test_swarm_engine_plan_and_execute_batons_columnar_v2(tmp_path):
    """Verify SwarmEngine creates Columnar v2 batons and returns execution artifacts."""
    import asyncio

    async def _test():
        engine = SwarmEngine(dry_run=True)
        engine.baton_dir = tmp_path

        # Mock gateway
        engine.gateway = MagicMock()
        engine.gateway.chat = AsyncMock(return_value="Synthesized final report")

        # Plan with 2 tasks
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

        # Verify created baton files on disk conform to Columnar v2 Arrow schema
        for t in artifacts["plan"]:
            arrow_file = tmp_path / f"baton_worker-{t['id']}_{t['id']}.arrow"
            assert arrow_file.exists()
            loaded = read_baton(arrow_file, mmap=False)
            assert isinstance(loaded, ColumnarBatonState)
            assert loaded.schema_version == 2
            assert loaded["status"] == "completed"

    asyncio.run(_test())


def test_worker_reads_and_saves_columnar_v2(tmp_path):
    """Verify Worker.work reads Columnar v2 arrow file and updates it in v2 schema."""
    import asyncio

    async def _test():
        baton_path = tmp_path / "worker_test.arrow"
        initial_data = {
            "id": "test-w",
            "task": "Dummy work",
            "status": "pending",
            "stage": "init",
            "delegated_worker": "swarm-maintenance",
            "metadata": {"trace_id": "tr-w"},
        }
        write_baton_v2(baton_path, initial_data)

        # Mock dispatch_worker
        with patch(
            "aja.orchestration.adapters.dispatch_worker",
            AsyncMock(return_value={"status": "completed", "output": "Worker output test", "tests": "Passed"}),
        ), patch(
            "aja.orchestration.verification_engine.run_verification",
            MagicMock(return_value={"passed": True, "checks": []}),
        ):
            await work(str(baton_path))

        # Read back
        result = read_baton(baton_path, mmap=False)
        assert isinstance(result, ColumnarBatonState)
        assert result["status"] == "completed"
        assert result["output"] == "Worker output test"
        assert result["verification"]["passed"] is True

    asyncio.run(_test())

