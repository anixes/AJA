"""
tests/python/unit/orchestration/test_dag_concurrency.py
========================================================
Unit tests for Explicit DAG Concurrency (Milestone 5 Target 2).
Tests cycle detection, parallel speedup, path conflict wave splitting,
transitive failure cascade skips, and multi-layer diamond graph waves.
"""

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from aja.orchestration.concurrency import (
    CyclicDependencyError,
    DAGExecutionResult,
    MissingDependencyError,
    TaskNode,
    build_execution_waves,
    execute_baton_dag,
    validate_dag,
)


def test_dag_cycle_detection():
    """Verify that cyclic dependencies raise CyclicDependencyError with cycle path details."""
    # Graph with cycle: 1 -> 2 -> 3 -> 1
    tasks = [
        {"id": 1, "task": "Task 1", "dependencies": [3]},
        {"id": 2, "task": "Task 2", "dependencies": [1]},
        {"id": 3, "task": "Task 3", "dependencies": [2]},
    ]
    with pytest.raises(CyclicDependencyError) as exc_info:
        validate_dag(tasks)
    assert len(exc_info.value.cycle_path) > 0


def test_dag_missing_dependency():
    """Verify missing dependency handling in strict vs permissive mode."""
    tasks = [
        {"id": 1, "task": "Task 1", "dependencies": [99]},
    ]
    # Strict mode: raises MissingDependencyError
    with pytest.raises(MissingDependencyError) as exc_info:
        validate_dag(tasks, strict_dependencies=True)
    assert exc_info.value.missing_dep_id == "99"

    # Permissive mode: cleans missing dependency and proceeds
    nodes, adj, indeg = validate_dag(tasks, strict_dependencies=False)
    assert "1" in nodes
    assert nodes["1"].dependencies == []


def test_dag_empty_tasks():
    """Verify that an empty task list yields an empty wave list and success result."""
    assert build_execution_waves([]) == []

    async def _run():
        res = await execute_baton_dag([], lambda t: t)
        assert res.success is True
        assert res.total_tasks == 0
        assert res.completed_count == 0

    asyncio.run(_run())


def test_dag_multi_layer_diamond_graph():
    r"""
    Verify Two-Phase Wave Decomposition for a classic diamond graph:
    Task A (id 1)
     /      \
    Task B   Task C (ids 2, 3)
     \      /
    Task D (id 4)
    Expected 3 waves: Wave 1: [1], Wave 2: [2, 3], Wave 3: [4].
    """
    tasks = [
        {"id": "A", "task": "Root", "dependencies": []},
        {"id": "B", "task": "Left branch", "dependencies": ["A"]},
        {"id": "C", "task": "Right branch", "dependencies": ["A"]},
        {"id": "D", "task": "Join", "dependencies": ["B", "C"]},
    ]
    waves = build_execution_waves(tasks)
    assert len(waves) == 3

    wave_1_ids = [t["id"] for t in waves[0]]
    wave_2_ids = [t["id"] for t in waves[1]]
    wave_3_ids = [t["id"] for t in waves[2]]

    assert wave_1_ids == ["A"]
    assert sorted(wave_2_ids) == ["B", "C"]
    assert wave_3_ids == ["D"]


def test_dag_path_conflict_wave_splitting(tmp_path: Path):
    """
    Verify Phase 2 greedy conflict coloring:
    Two independent tasks (no graph dependencies) touching overlapping or nested paths
    must be split into separate sequential waves.
    """
    file_shared = str((tmp_path / "shared" / "config.py").resolve())
    tasks = [
        {
            "id": "T1",
            "task": "Edit shared config",
            "dependencies": [],
            "target_files": [file_shared],
        },
        {
            "id": "T2",
            "task": "Mutate shared config",
            "dependencies": [],
            "target_files": [file_shared],
        },
        {
            "id": "T3",
            "task": "Disjoint file",
            "dependencies": [],
            "target_files": [str((tmp_path / "other.py").resolve())],
        },
    ]

    waves = build_execution_waves(tasks)
    # T1 and T2 conflict, so they cannot be in the same wave!
    # T3 does not conflict with either, so it can share a wave with T1.
    assert len(waves) == 2

    # Verify that T1 and T2 are NEVER in the same wave
    for wave in waves:
        wave_ids = [t["id"] for t in wave]
        assert not ("T1" in wave_ids and "T2" in wave_ids)


@pytest.mark.anyio
async def test_dag_parallel_speedup():
    """
    Verify that 3 independent tasks run in parallel.
    Total wall-clock duration should be ~ max(Ti) rather than sum(Ti).
    """
    tasks = [
        {"id": "P1", "task": "Task 1", "dependencies": [], "target_files": ["file1.txt"]},
        {"id": "P2", "task": "Task 2", "dependencies": [], "target_files": ["file2.txt"]},
        {"id": "P3", "task": "Task 3", "dependencies": [], "target_files": ["file3.txt"]},
    ]

    async def mock_executor(task_dict: Dict[str, Any]) -> Dict[str, Any]:
        await asyncio.sleep(0.1)  # 100ms
        return {
            "id": task_dict["id"],
            "task": task_dict["task"],
            "status": "completed",
            "baton_code": "baton_ok",
        }

    t0 = time.monotonic()
    result = await execute_baton_dag(tasks, mock_executor, max_concurrency=4)
    elapsed = time.monotonic() - t0

    assert result.success is True
    assert result.completed_count == 3
    assert result.failed_count == 0
    # 3 x 100ms sequential would be >= 300ms. In parallel, it should be < 250ms.
    assert elapsed < 0.28, f"Expected parallel speedup (< 0.28s), took {elapsed:.3f}s"


@pytest.mark.anyio
async def test_dag_partial_failure_cascade_skip():
    """
    Verify transitive failure cascade:
    Task 1 (fails) -> Task 2 (depends on 1, must be skipped) -> Task 4 (depends on 2, skipped).
    Task 3 (independent, depends on nothing) -> must succeed.
    """
    tasks = [
        {"id": "1", "task": "Will fail", "dependencies": []},
        {"id": "2", "task": "Depends on 1", "dependencies": ["1"]},
        {"id": "3", "task": "Independent sibling", "dependencies": []},
        {"id": "4", "task": "Depends on 2", "dependencies": ["2"]},
    ]

    async def mock_executor(task_dict: Dict[str, Any]) -> Dict[str, Any]:
        if task_dict["id"] == "1":
            return {"id": "1", "task": "Will fail", "status": "failed", "error": "Disk I/O error"}
        return {"id": task_dict["id"], "task": task_dict["task"], "status": "completed"}

    result = await execute_baton_dag(tasks, mock_executor, max_concurrency=4)

    assert result.success is False
    assert result.completed_count == 1  # Task 3 completed
    assert result.failed_count == 1     # Task 1 failed
    assert result.skipped_count == 2    # Tasks 2 and 4 skipped

    subtasks_by_id = {st["id"]: st for st in result.subtasks}
    assert subtasks_by_id["3"]["status"] == "completed"
    assert subtasks_by_id["1"]["status"] == "failed"
    assert subtasks_by_id["2"]["status"] == "skipped"
    assert subtasks_by_id["4"]["status"] == "skipped"
    assert "Upstream dependency" in subtasks_by_id["2"]["error"]
    assert "Upstream dependency" in subtasks_by_id["4"]["error"]
