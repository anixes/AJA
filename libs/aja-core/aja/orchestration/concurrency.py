"""
concurrency.py - Safe Concurrent Async Tool Dispatch & Path Conflict Gating.
=============================================================================

Implements the Triad-approved v1 conservative batching model for AJA:
- Turn-level concurrency: parallelizes read-only tool batches with disjoint path scopes.
- Automatic serialization: falls back to strict sequential execution in declared order
  if any tool is mutating, executes code, or has prefix/subtree path overlap.
- Bounded concurrency: throttles parallel execution via asyncio.Semaphore.
- Non-blocking I/O offloading: bridges synchronous tool execution via asyncio.to_thread.
- Event Journal integration: seals tool intents and results to RunJournal with latency
  metrics and error isolation.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import os
from pathlib import Path
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from aja.security.command_ir import VerbClass, parse_command_to_ir
import contextlib

logger = logging.getLogger(__name__)


class BlockingClass(enum.Enum):
    """Categorization of tool execution profile and execution offload."""

    ASYNC_NATIVE = "async_native"
    THREAD_OFFLOAD = "thread_offload"
    PROCESS_OFFLOAD = "process_offload"


class ExecutionMode(enum.Enum):
    """Execution dispatch mode for a batch of tool calls."""

    CONCURRENT = "concurrent"
    SEQUENTIAL = "sequential"


class CancellationToken:
    """Thread-safe cooperative cancellation token for worker threads and tasks."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()


def canonicalize_path(path: Union[str, Path]) -> str:
    """
    Produce a canonical, lowercase, absolute path resolving symlinks
    for reliable cross-platform path comparison.
    """
    try:
        raw = str(path).strip()
        if not raw:
            return ""
        return os.path.realpath(os.path.normcase(os.path.abspath(raw)))
    except Exception:
        return str(path)


def paths_conflict(p1: str, p2: str) -> bool:
    """
    Detect whether two canonical paths conflict.
    A conflict occurs if p1 == p2, or if either path is a parent directory
    or subtree prefix of the other.
    """
    if not p1 or not p2:
        return False
    if p1 == p2:
        return True

    # Check prefix / directory ancestry
    sep = os.sep
    p1_dir = p1 if p1.endswith(sep) else p1 + sep
    p2_dir = p2 if p2.endswith(sep) else p2 + sep

    return p1.startswith(p2_dir) or p2.startswith(p1_dir)


def _looks_like_path(arg: str) -> bool:
    """Helper to detect if a command-line argument represents a filesystem path."""
    if not arg or arg.startswith("-"):
        return False
    # Explicit path separators or Windows drive specifier
    if "/" in arg or "\\" in arg or arg.startswith("~"):
        return True
    if len(arg) >= 2 and arg[1] == ":" and arg[0].isalpha():
        return True
    if arg in (".", "..") or arg.startswith(("./", "../", ".\\", "..\\")):
        return True
    if "." in arg:
        parts = arg.rsplit(".", 1)
        if len(parts) == 2 and parts[1].isalnum() and not parts[0].isdigit():
            return True
    try:
        if os.path.exists(arg):
            return True
    except Exception:
        pass
    return False


def extract_tool_paths(tool_name: str, args: Dict[str, Any]) -> List[str]:
    """Extract and canonicalize target paths touched by a tool call."""
    t_args = args or {}
    paths: List[str] = []

    # Common path parameter names
    for key in (
        "path",
        "file_path",
        "target_path",
        "directory",
        "dir_path",
        "search_path",
        "cwd",
    ):
        val = t_args.get(key)
        if val and isinstance(val, (str, Path)):
            canon = canonicalize_path(val)
            if canon and canon not in paths:
                paths.append(canon)

    # Shell command path extraction (from CommandIR)
    if tool_name.lower() in ("run_shell_command", "exec_command", "run_command", "bash"):
        cmd = t_args.get("command") or t_args.get("cmd") or ""
        if cmd:
            ir = parse_command_to_ir(cmd)
            for a in ir.argv[1:]:
                # If argument looks like an existing or target path
                if _looks_like_path(a):
                    canon = canonicalize_path(a)
                    if canon and canon not in paths:
                        paths.append(canon)

    return paths


READ_ONLY_TOOL_NAMES: Set[str] = {
    "read_file",
    "view_file",
    "list_directory",
    "list_dir",
    "grep_search",
    "find_files",
    "get_file_info",
    "file_info",
}


def is_read_only_tool(tool_name: str, args: Dict[str, Any]) -> bool:
    """Determine whether a tool call is guaranteed read-only with no side effects."""
    name_lower = (tool_name or "").lower()

    if name_lower in READ_ONLY_TOOL_NAMES:
        return True

    # Shell commands: query CommandIR
    if name_lower in ("run_shell_command", "exec_command", "run_command", "bash"):
        cmd = (args or {}).get("command") or (args or {}).get("cmd") or ""
        if cmd:
            ir = parse_command_to_ir(cmd)
            return ir.verb_class == VerbClass.READ_ONLY and ir.is_safe_to_probe

    return False


def determine_execution_mode(
    tool_calls: Sequence[Dict[str, Any]],
) -> Tuple[ExecutionMode, str]:
    """
    Conservative v1 Batching Rule:
    - CONCURRENT if and only if:
      1. Batch has >= 2 calls.
      2. 100% of calls are verified READ_ONLY.
      3. No pair of calls touches overlapping or nested paths.
    - Otherwise, strictly SEQUENTIAL in declared order.
    """
    if len(tool_calls) <= 1:
        return ExecutionMode.SEQUENTIAL, "single_call"

    all_paths: List[Tuple[int, str]] = []

    for idx, call in enumerate(tool_calls):
        t_name = call.get("tool") or call.get("name") or ""
        t_args = call.get("args") or {}

        # 1. Any non-read-only tool immediately demotes to sequential
        if not is_read_only_tool(t_name, t_args):
            return (
                ExecutionMode.SEQUENTIAL,
                f"mutating_or_exec_tool_{t_name}_at_index_{idx}",
            )

        # 2. Extract paths for conflict detection
        paths = extract_tool_paths(t_name, t_args)
        for p in paths:
            all_paths.append((idx, p))

    # 3. Check pairwise path conflicts across calls
    for i in range(len(all_paths)):
        for j in range(i + 1, len(all_paths)):
            idx_a, path_a = all_paths[i]
            idx_b, path_b = all_paths[j]
            if idx_a != idx_b and paths_conflict(path_a, path_b):
                return (
                    ExecutionMode.SEQUENTIAL,
                    f"path_conflict_between_call_{idx_a}_and_{idx_b}",
                )

    return ExecutionMode.CONCURRENT, "disjoint_read_only_batch"


class ConcurrentToolBatcher:
    """
    Orchestrates turn-level tool execution with concurrency gating,
    asyncio.to_thread bridging, and RunJournal telemetry.
    """

    def __init__(self, max_concurrency: int = 4) -> None:
        self.max_concurrency = max(1, max_concurrency)
        self._semaphore = asyncio.Semaphore(self.max_concurrency)

    async def execute_call(
        self,
        call: Dict[str, Any],
        dispatch_fn: Callable[[Dict[str, Any]], Any],
        journal: Optional[Any] = None,
        run_id: Optional[str] = None,
        step_index: int = 0,
        token: Optional[CancellationToken] = None,
    ) -> Any:
        """
        Execute an individual tool call, optionally recording intent and result to journal.
        """
        t_name = call.get("tool") or call.get("name") or "unknown"
        t_args = call.get("args") or {}

        # 1. Emit tool_intent to RunJournal if active
        if journal and run_id:
            try:
                journal.append_event(
                    run_id=run_id,
                    event_type="tool_intent",
                    step_index=step_index,
                    payload={"tool": t_name, "args": t_args},
                )
            except Exception as e:
                logger.debug("Failed to emit tool_intent to journal: %s", e)

        start_time = time.monotonic()
        error_msg: Optional[str] = None
        result: Any = None

        try:
            # Check if dispatch_fn is an async coroutine function
            if asyncio.iscoroutinefunction(dispatch_fn):
                result = await dispatch_fn(call)
            else:
                # Wrap synchronous tool execution in thread pool
                result = await asyncio.to_thread(dispatch_fn, call)
        except Exception as e:
            error_msg = str(e)
            result = SimpleNamespace(
                tool=t_name,
                success=False,
                error=error_msg,
                data=None,
                stderr=error_msg,
            )

        duration_ms = (time.monotonic() - start_time) * 1000.0

        # 2. Emit tool_result to RunJournal if active
        if journal and run_id:
            try:
                success = bool(getattr(result, "success", True))
                if error_msg is not None:
                    success = False
                journal.append_event(
                    run_id=run_id,
                    event_type="tool_result",
                    step_index=step_index,
                    payload={
                        "tool": t_name,
                        "success": success,
                        "duration_ms": round(duration_ms, 2),
                        "error": error_msg,
                    },
                )
            except Exception as e:
                logger.debug("Failed to emit tool_result to journal: %s", e)

        return result

    async def execute_batch(
        self,
        tool_calls: Sequence[Dict[str, Any]],
        dispatch_fn: Callable[[Dict[str, Any]], Any],
        journal: Optional[Any] = None,
        run_id: Optional[str] = None,
        step_index: int = 0,
    ) -> List[Any]:
        """
        Execute a batch of tool calls using conservative concurrency gating.
        Preserves the original declared order in the returned results list.
        """
        if not tool_calls:
            return []

        mode, reason = determine_execution_mode(tool_calls)
        logger.debug(
            "[ConcurrentToolBatcher] Batch of %d calls dispatched via %s mode (%s)",
            len(tool_calls),
            mode.value,
            reason,
        )

        # 1. Concurrent Execution
        if mode == ExecutionMode.CONCURRENT:
            token = CancellationToken()

            async def bounded_exec(c: Dict[str, Any]) -> Any:
                async with self._semaphore:
                    return await self.execute_call(
                        call=c,
                        dispatch_fn=dispatch_fn,
                        journal=journal,
                        run_id=run_id,
                        step_index=step_index,
                        token=token,
                    )

            # Gather with exception isolation: one failing tool does not cancel siblings
            results = await asyncio.gather(
                *[bounded_exec(call) for call in tool_calls],
                return_exceptions=True,
            )

            # Normalize any uncaught BaseExceptions
            clean_results = []
            for idx, r in enumerate(results):
                if isinstance(r, BaseException):
                    call = tool_calls[idx]
                    t_name = call.get("tool") or call.get("name") or "unknown"
                    clean_results.append(
                        SimpleNamespace(
                            tool=t_name,
                            success=False,
                            error=str(r),
                            data=None,
                            stderr=str(r),
                        )
                    )
                else:
                    clean_results.append(r)
            return clean_results

        # 2. Strict Sequential Execution (in declared order)
        sequential_results: List[Any] = []
        for call in tool_calls:
            res = await self.execute_call(
                call=call,
                dispatch_fn=dispatch_fn,
                journal=journal,
                run_id=run_id,
                step_index=step_index,
            )
            sequential_results.append(res)

        return sequential_results


# =============================================================================
# Milestone 5 Target 2: Explicit DAG Concurrency Engine & Subtask Dispatcher
# =============================================================================

class CyclicDependencyError(ValueError):
    """Raised when the planned subtasks contain cyclic dependencies."""

    def __init__(self, cycle_path: Sequence[Any]):
        self.cycle_path = [str(x) for x in cycle_path]
        super().__init__(f"Cyclic dependency detected in task plan: {' -> '.join(self.cycle_path)}")


class MissingDependencyError(KeyError):
    """Raised when a subtask declares a dependency ID that does not exist in the plan."""

    def __init__(self, task_id: str, missing_dep_id: str):
        self.task_id = str(task_id)
        self.missing_dep_id = str(missing_dep_id)
        super().__init__(f"Task '{self.task_id}' depends on non-existent task '{self.missing_dep_id}'")


@dataclass
class TaskNode:
    """Represents a scheduled subtask node within an execution DAG."""

    id: str
    task: str
    dependencies: List[str] = field(default_factory=list)
    target_files: List[str] = field(default_factory=list)
    raw_dict: Dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # pending, executing, completed, failed, skipped
    error: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None


@dataclass
class DAGExecutionResult:
    """Summary and details of an executed Baton DAG."""

    run_id: str
    success: bool
    total_tasks: int
    completed_count: int
    failed_count: int
    skipped_count: int
    duration_ms: float
    results: List[Dict[str, Any]]
    subtasks: List[Dict[str, Any]]
    waves: List[List[str]]


def validate_dag(
    tasks: Sequence[Dict[str, Any]],
    strict_dependencies: bool = False,
) -> Tuple[Dict[str, TaskNode], Dict[str, Set[str]], Dict[str, Set[str]]]:
    """
    Validates task graph structure, normalizes IDs to strings, canonicalizes
    target paths, and checks for cycles via Kahn's algorithm.

    Returns:
        nodes: Dict[id, TaskNode]
        adj: Dict[id, Set[dependent_ids]] (forward edges)
        indegree: Dict[id, Set[prerequisite_ids]] (backward edges)
    """
    nodes: Dict[str, TaskNode] = {}

    for raw in tasks:
        t_id = str(raw.get("id") if raw.get("id") is not None else len(nodes) + 1)
        raw_deps = raw.get("dependencies") or raw.get("depends_on") or []
        deps = [str(d) for d in raw_deps if str(d) != t_id]

        raw_targets = raw.get("target_files") or raw.get("paths") or raw.get("files") or []
        canon_targets = [canonicalize_path(p) for p in raw_targets if p]

        node = TaskNode(
            id=t_id,
            task=str(raw.get("task") or raw.get("objective") or ""),
            dependencies=deps,
            target_files=canon_targets,
            raw_dict=raw,
        )
        nodes[t_id] = node

    adj: Dict[str, Set[str]] = {nid: set() for nid in nodes}
    indegree: Dict[str, Set[str]] = {nid: set() for nid in nodes}

    for nid, node in nodes.items():
        cleaned_deps = []
        for dep in node.dependencies:
            if dep not in nodes:
                if strict_dependencies:
                    raise MissingDependencyError(nid, dep)
                else:
                    logger.warning("[DAG] Task '%s' references missing dependency '%s'; ignoring.", nid, dep)
                    continue
            adj[dep].add(nid)
            indegree[nid].add(dep)
            cleaned_deps.append(dep)
        node.dependencies = cleaned_deps

    # Cycle Detection via Kahn's Algorithm
    in_deg_count = {nid: len(indegree[nid]) for nid in nodes}
    queue = [nid for nid, cnt in in_deg_count.items() if cnt == 0]
    visited_count = 0

    while queue:
        curr = queue.pop(0)
        visited_count += 1
        for neighbor in adj[curr]:
            in_deg_count[neighbor] -= 1
            if in_deg_count[neighbor] == 0:
                queue.append(neighbor)

    if visited_count != len(nodes):
        cycle_nodes = [nid for nid, cnt in in_deg_count.items() if cnt > 0]
        raise CyclicDependencyError(cycle_nodes)

    return nodes, adj, indegree


def tasks_have_path_conflict(node_a: TaskNode, node_b: TaskNode) -> bool:
    """Check if two task nodes touch overlapping or nested paths."""
    if not node_a.target_files or not node_b.target_files:
        return False
    for p_a in node_a.target_files:
        for p_b in node_b.target_files:
            if paths_conflict(p_a, p_b):
                return True
    return False


def build_execution_waves(
    tasks: Sequence[Dict[str, Any]],
    conflict_policy: str = "conservative",
) -> List[List[Dict[str, Any]]]:
    """
    Decomposes a list of planned subtasks into ordered execution waves.

    Guarantees:
    1. Dependencies: For every task in wave W_j, all prerequisite tasks belong to waves W_i with i < j.
    2. Conflict Freedom: No two tasks in the same wave touch overlapping/nested target paths.
    """
    if not tasks:
        return []

    nodes, adj, indegree = validate_dag(tasks)

    # Phase 1: Topological Leveling (depth assignment)
    levels: Dict[str, int] = {}

    def get_level(nid: str) -> int:
        if nid in levels:
            return levels[nid]
        deps = indegree[nid]
        if not deps:
            levels[nid] = 0
            return 0
        lvl = 1 + max(get_level(d) for d in deps)
        levels[nid] = lvl
        return lvl

    for nid in nodes:
        get_level(nid)

    max_lvl = max(levels.values()) if levels else 0
    topological_groups: List[List[TaskNode]] = [[] for _ in range(max_lvl + 1)]
    for nid, node in nodes.items():
        topological_groups[levels[nid]].append(node)

    # Phase 2: Intra-Level Conflict Splitting (Greedy Disjoint Sub-Wave Coloring)
    final_waves: List[List[Dict[str, Any]]] = []
    for group in topological_groups:
        sub_waves: List[List[TaskNode]] = []
        for node in group:
            placed = False
            for wave in sub_waves:
                conflict = any(tasks_have_path_conflict(node, existing) for existing in wave)
                if not conflict:
                    wave.append(node)
                    placed = True
                    break
            if not placed:
                sub_waves.append([node])

        for sw in sub_waves:
            final_waves.append([n.raw_dict for n in sw])

    return final_waves


async def execute_baton_dag(
    tasks: Sequence[Dict[str, Any]],
    executor_fn: Callable[[Dict[str, Any]], Any],
    max_concurrency: int = 4,
    journal: Optional[Any] = None,
    run_id: Optional[str] = None,
    token: Optional[CancellationToken] = None,
    event_bus: Optional[Any] = None,
) -> DAGExecutionResult:
    """
    Execute a DAG of subtasks concurrently across safe execution waves.
    Provides wave-by-wave execution, bounded concurrency via asyncio.Semaphore,
    and cascading skips for downstream dependents on task failure.
    """
    import inspect
    import uuid

    start_time = time.monotonic()
    run_id = run_id or f"dag-{uuid.uuid4().hex[:8]}"
    token = token or CancellationToken()

    if not tasks:
        return DAGExecutionResult(
            run_id=run_id,
            success=True,
            total_tasks=0,
            completed_count=0,
            failed_count=0,
            skipped_count=0,
            duration_ms=0.0,
            results=[],
            subtasks=[],
            waves=[],
        )

    nodes, adj, indegree = validate_dag(tasks)
    waves = build_execution_waves(tasks)
    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    failed_task_ids: Set[str] = set()
    skipped_task_ids: Set[str] = set()
    completed_task_ids: Set[str] = set()
    task_outputs: Dict[str, Dict[str, Any]] = {}
    wave_id_lists: List[List[str]] = []

    def cascade_skip(failed_id: str, reason: str):
        queue = list(adj.get(failed_id, []))
        while queue:
            curr = queue.pop(0)
            if curr not in skipped_task_ids and curr not in completed_task_ids:
                skipped_task_ids.add(curr)
                node = nodes[curr]
                node.status = "skipped"
                node.error = reason
                queue.extend(list(adj.get(curr, [])))

    for wave_idx, wave in enumerate(waves):
        if token.is_cancelled:
            logger.warning("[DAG] Execution cancelled by token at wave %d", wave_idx)
            break

        wave_ids = [str(t.get("id")) for t in wave]
        wave_id_lists.append(wave_ids)

        if event_bus:
            payload = {
                "mission_id": run_id,
                "wave_index": wave_idx + 1,
                "total_waves": len(waves),
                "task_ids": wave_ids,
                "concurrency": len(wave_ids),
            }
            try:
                from aja.orchestration.telemetry import publish_swarm_event
                publish_swarm_event("SWARM_DAG_WAVE_DISPATCHED", payload, bus=event_bus)
            except Exception:
                with contextlib.suppress(Exception):
                    event_bus.publish("SWARM_DAG_WAVE_DISPATCHED", payload)

        runnable_tasks = []
        for t in wave:
            t_id = str(t.get("id"))
            upstream_failures = [
                dep
                for dep in nodes[t_id].dependencies
                if dep in failed_task_ids or dep in skipped_task_ids
            ]
            if upstream_failures:
                skipped_task_ids.add(t_id)
                nodes[t_id].status = "skipped"
                nodes[t_id].error = f"Upstream dependency '{upstream_failures[0]}' failed or skipped"
                cascade_skip(t_id, nodes[t_id].error)
                task_outputs[t_id] = {
                    "id": t.get("id"),
                    "task": t.get("task"),
                    "status": "skipped",
                    "error": nodes[t_id].error,
                }
            else:
                runnable_tasks.append(t)

        if not runnable_tasks:
            continue

        async def run_single_task(task_dict: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
            t_id = str(task_dict.get("id"))
            nodes[t_id].status = "executing"
            nodes[t_id].started_at = time.monotonic()

            async with semaphore:
                try:
                    res_coro = executor_fn(task_dict)
                    if inspect.isawaitable(res_coro):
                        res = await res_coro
                    else:
                        res = res_coro
                    nodes[t_id].finished_at = time.monotonic()
                    return t_id, res
                except Exception as e:
                    nodes[t_id].finished_at = time.monotonic()
                    return t_id, {
                        "id": task_dict.get("id"),
                        "task": task_dict.get("task"),
                        "status": "failed",
                        "error": str(e),
                    }

        gather_results = await asyncio.gather(
            *(run_single_task(t) for t in runnable_tasks),
            return_exceptions=True,
        )

        for task_dict, item in zip(runnable_tasks, gather_results, strict=False):
            if isinstance(item, BaseException):
                t_id = str(task_dict.get("id"))
                err_msg = f"{type(item).__name__}: {item}"
                status_val = "cancelled" if isinstance(item, asyncio.CancelledError) else "failed"
                nodes[t_id].finished_at = time.monotonic()
                nodes[t_id].status = status_val
                nodes[t_id].error = err_msg
                failed_task_ids.add(t_id)
                task_outputs[t_id] = {
                    "id": task_dict.get("id"),
                    "task": task_dict.get("task"),
                    "status": status_val,
                    "error": err_msg,
                }
                cascade_skip(t_id, f"Upstream dependency '{t_id}' {status_val}.")
                continue
            t_id, res = item
            task_outputs[t_id] = res
            status = res.get("status")
            if status == "completed":
                completed_task_ids.add(t_id)
                nodes[t_id].status = "completed"
            else:
                failed_task_ids.add(t_id)
                nodes[t_id].status = "failed"
                nodes[t_id].error = res.get("error") or "Subtask execution reported failure."
                cascade_skip(t_id, f"Upstream dependency '{t_id}' failed.")

    duration_ms = (time.monotonic() - start_time) * 1000.0
    results_list = []
    subtasks_list = []

    for raw in tasks:
        t_id = str(raw.get("id"))
        out = task_outputs.get(t_id, {})
        status = out.get("status", nodes[t_id].status)
        results_list.append(
            {
                "id": raw.get("id"),
                "status": status,
                "baton_code": out.get("baton_code", ""),
                "baton_path": out.get("baton_path", ""),
            }
        )
        subtasks_list.append(
            {
                "id": raw.get("id"),
                "task": raw.get("task"),
                "status": status,
                "worker_stdout": out.get("worker_stdout", ""),
                "worker_stderr": out.get("worker_stderr", ""),
                "verification": out.get("verification", {}),
                "error": out.get("error", nodes[t_id].error or ""),
            }
        )

    is_overall_success = len(failed_task_ids) == 0 and len(completed_task_ids) > 0

    return DAGExecutionResult(
        run_id=run_id,
        success=is_overall_success,
        total_tasks=len(tasks),
        completed_count=len(completed_task_ids),
        failed_count=len(failed_task_ids),
        skipped_count=len(skipped_task_ids),
        duration_ms=round(duration_ms, 2),
        results=results_list,
        subtasks=subtasks_list,
        waves=wave_id_lists,
    )

