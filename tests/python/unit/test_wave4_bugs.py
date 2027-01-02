"""Regression tests for Wave 4 runtime, execution, planning, and persistence fixes."""

from __future__ import annotations

import asyncio
import json
import random
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from aja.config import DATA_DIR
from aja.planning.dag_validator import DAGValidator
from aja.planning.execution_bridge import ExecutionBridge
from aja.planning.generator import generate_candidate_plans, generate_candidate_plans_async
from aja.planning.models import DoD, PlanGraph, PlanNode
from aja.planning.replanner import Replanner
from aja.runtime.event_bus import EVENTS, bus
from aja.runtime.event_schema import EVENT_SCHEMAS, REDUCERS
from aja.runtime.events import EXECUTION_EVENTS
from aja.runtime.execution.contracts import ExecutionRequest
from aja.runtime.execution.manager import ExecutionManager
from aja.runtime.execution.sequencer import (
    EventSequencer,
    TelemetryEmitter,
    decode_timeline_line,
)
from aja.runtime.execution.workspace import (
    EXEC_WORKSPACE_MARKER,
    WorkspaceManager,
    _validate_session_id,
)


def _frame(payload: dict) -> str:
    raw = json.dumps(payload)
    b = raw.encode("utf-8")
    crc = zlib.crc32(b) & 0xFFFFFFFF
    return f"FRAME:{len(b):08x}:{crc:08x}:{raw}"


# ---------------------------------------------------------------------------
# Part A — WorkspaceManager, session_id validation, timeline decoding, events
# ---------------------------------------------------------------------------


def test_workspace_manager_default_base_dir_is_execution_workspaces(tmp_path: Path):
    wm = WorkspaceManager(project_root=tmp_path)
    assert wm.base_dir == (DATA_DIR / "execution_workspaces").resolve()
    assert wm.base_dir.parent == DATA_DIR.resolve()


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        " leadingspace",
        "trailingspace ",
        ".",
        "..",
        "../escape",
        "sub/dir",
        "sub\\dir",
        "C:drive",
        "C:\\Windows\\System32",
        "/abs/path",
        "bad\x00id",
        "foo..bar",
        "trailingdot.",
    ],
)
def test_validate_session_id_rejects_traversal_and_invalid_ids(bad_id: str, tmp_path: Path):
    with pytest.raises(ValueError):
        _validate_session_id(bad_id)

    wm = WorkspaceManager(project_root=tmp_path, base_dir=tmp_path / "exec_ws")
    with pytest.raises(ValueError):
        wm.create(bad_id)


def test_cleanup_stale_preserves_unrelated_and_registry_dirs(tmp_path: Path):
    ws_base = tmp_path / "execution_workspaces"
    ws_base.mkdir()
    # Unrelated / registered workspace dir (no marker, no exec- prefix)
    registered = ws_base / "project-alpha"
    registered.mkdir()
    (registered / "memory.md").write_text("keep me", encoding="utf-8")

    # Legacy exec- prefixed stale dir
    legacy_exec = ws_base / "exec-old123"
    legacy_exec.mkdir()
    (legacy_exec / "tmp.txt").write_text("stale", encoding="utf-8")

    # Marker-tagged stale dir without exec- prefix
    marked_exec = ws_base / "custom-session-1"
    marked_exec.mkdir()
    (marked_exec / EXEC_WORKSPACE_MARKER).write_text("custom-session-1\n", encoding="utf-8")

    wm = WorkspaceManager(project_root=tmp_path, base_dir=ws_base)
    removed = wm.cleanup_stale()

    assert "exec-old123" in removed
    assert "custom-session-1" in removed
    assert "project-alpha" not in removed
    assert registered.exists()
    assert (registered / "memory.md").exists()
    assert not legacy_exec.exists()
    assert not marked_exec.exists()


def test_decode_timeline_line_valid_corrupt_and_legacy():
    evt = {"sequence": 1, "event_type": "EXECUTION_STATE_CHANGED", "state": "running"}
    valid_frame = _frame(evt)
    assert decode_timeline_line(valid_frame) == evt

    # Corrupt CRC
    parts = valid_frame.split(":", 3)
    bad_crc = f"FRAME:{parts[1]}:deadbeef:{parts[3]}"
    assert decode_timeline_line(bad_crc) is None

    # Wrong length
    bad_len = f"FRAME:00000001:{parts[2]}:{parts[3]}"
    assert decode_timeline_line(bad_len) is None

    # Legacy raw JSON fallback
    assert decode_timeline_line(json.dumps(evt)) == evt

    # Blank / malformed
    assert decode_timeline_line("") is None
    assert decode_timeline_line("{not json") is None
    assert decode_timeline_line("[1, 2, 3]") is None


def test_manager_get_timeline_decodes_framed_journal_and_validates_id(tmp_path: Path):
    base_dir = tmp_path / "executions"
    sess_id = "exec-frame-test"
    sess_dir = base_dir / sess_id
    sess_dir.mkdir(parents=True)
    e0 = {"sequence": 0, "event_type": "EXECUTION_STATE_CHANGED", "state": "starting"}
    e1 = {"sequence": 1, "event_type": "EXECUTION_SESSION_FINISHED", "state": "completed"}
    legacy = {"sequence": 2, "event_type": "EXECUTION_STDOUT", "line": "hi"}
    corrupt_parts = _frame({"sequence": 3}).split(":", 3)
    corrupt = f"FRAME:{corrupt_parts[1]}:00000000:{corrupt_parts[3]}"
    (sess_dir / "timeline.jsonl").write_text(
        "\n".join([_frame(e0), corrupt, _frame(e1), json.dumps(legacy)]) + "\n",
        encoding="utf-8",
    )

    wm = WorkspaceManager(project_root=tmp_path, base_dir=tmp_path / "execution_workspaces")
    mgr = ExecutionManager(project_root=tmp_path, workspace_manager=wm, base_dir=base_dir)
    events = mgr.get_timeline(sess_id)
    assert events == [e0, e1, legacy]

    with pytest.raises(ValueError):
        mgr.get_timeline("../escape")
    with pytest.raises(ValueError):
        mgr.get_diff("../escape")


def test_event_sequencer_and_emitter_thread_safety(tmp_path: Path):
    seq = EventSequencer("exec-threads")
    emitter = TelemetryEmitter(tmp_path / "sess", seq)

    def worker(n: int):
        for i in range(25):
            emitter.emit("EXECUTION_STDOUT", {"worker": n, "i": i})

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    lines = emitter.timeline_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100
    decoded = [decode_timeline_line(line) for line in lines]
    assert all(d is not None for d in decoded)
    seqs = [d["sequence"] for d in decoded]
    assert seqs == list(range(100))


def test_manager_stderr_preserves_streamed_output_on_exception_and_cancel_skips_states(tmp_path: Path):
    async def scenario():
        wm = WorkspaceManager(project_root=tmp_path, base_dir=tmp_path / "execution_workspaces")
        mgr = ExecutionManager(project_root=tmp_path, workspace_manager=wm, base_dir=tmp_path / "executions")

        # cancel() skips terminal and shutdown states without calling _shutdown_process
        called = []

        async def fake_shutdown(session, reason):
            called.append((session.session_id, reason))

        mgr._shutdown_process = fake_shutdown
        for st in ("cleanup_failed", "crashed", "graceful_shutdown", "force_kill", "completed", "failed", "cancelled", "timeout"):
            fake_session = SimpleNamespace(session_id=f"s-{st}", state=st)
            mgr._sessions[fake_session.session_id] = fake_session
            await mgr.cancel(fake_session.session_id)
        assert called == []

        # Streamed stderr is preserved (appended, not overwritten) if an exception occurs after streaming
        req = ExecutionRequest(command="echo test", workspace_mode="direct")
        session = await mgr.start(req)
        await session.task
        # Simulate pre-existing stderr content and trigger exception path in _run_session
        session2 = await mgr.start(ExecutionRequest(command="echo hi", workspace_mode="direct"))
        await session2.task

        # Direct unit check using a failing _command_for_request after stderr exists
        sess_root = mgr.base_dir / "exec-stderr-keep"
        sess_root.mkdir(parents=True, exist_ok=True)
        stderr_file = sess_root / "stderr.log"
        stderr_file.write_text("existing streamed stderr\n", encoding="utf-8")

        def boom(*_args, **_kwargs):
            raise RuntimeError("post-stream boom")

        mgr._command_for_request = boom
        session3 = await mgr.start(ExecutionRequest(command="echo x", workspace_mode="direct", metadata={"session_id": "exec-stderr-keep"}))
        res3 = await mgr.wait(session3.session_id)
        assert res3.state == "failed"
        stderr_text = stderr_file.read_text(encoding="utf-8")
        assert "existing streamed stderr" in stderr_text
        assert "post-stream boom" in stderr_text
        # Avoid duplicate str(exc) line after traceback
        assert stderr_text.count("RuntimeError: post-stream boom") == 1

    asyncio.run(scenario())


def test_execution_event_registries_aligned():
    for ev in (
        "EXECUTION_STDIN_FAILED",
        "EXECUTION_WORKSPACE_DIFF",
        "EXECUTION_WORKSPACE_DIFF_FAILED",
        "EXECUTION_WORKSPACE_CLEANED",
        "EXECUTION_WORKSPACE_CLEANUP_FAILED",
    ):
        assert ev in EVENT_SCHEMAS
    assert ("EXECUTION_STDIN_FAILED", "1.0") in REDUCERS
    assert ("EXECUTION_ACTIVITY", "1.0") in REDUCERS
    assert "EXECUTION_STDIN_FAILED" in EXECUTION_EVENTS
    assert "EXECUTION_ERROR" in EVENTS
    assert "EXECUTION_STDIN_FAILED" in EVENTS


def test_exec_cmd_rejects_traversal_and_send_stdin_emits_failure(tmp_path: Path):
    from aja.cli.commands import exec_cmd
    from aja.runtime.execution.contracts import ExecutionSession

    errors = []
    with patch.object(exec_cmd, "print_error", side_effect=lambda m: errors.append(m)):
        exec_cmd.cmd_exec(["show", "../escape"])
        exec_cmd.cmd_exec(["timeline", "C:\\Windows\\System32"])
        exec_cmd.cmd_exec(["diff", "foo/bar"])
        exec_cmd.cmd_exec(["replay", ".."])
    assert len(errors) == 4

    async def scenario():
        wm = WorkspaceManager(project_root=tmp_path, base_dir=tmp_path / "execution_workspaces")
        mgr = ExecutionManager(project_root=tmp_path, workspace_manager=wm, base_dir=tmp_path / "executions")

        class BrokenStdin:
            def write(self, _data):
                raise BrokenPipeError("pipe closed")

            async def drain(self):
                pass

        sess_root = mgr.base_dir / "exec-stdin-fail"
        sess_root.mkdir(parents=True, exist_ok=True)
        sess = ExecutionSession(
            session_id="exec-stdin-fail",
            request=ExecutionRequest(command="cat"),
            state="running",
            trace_id="t1",
            run_id="r1",
            root=sess_root,
            manifest_path=sess_root / "manifest.json",
            stdout_path=sess_root / "stdout.log",
            stderr_path=sess_root / "stderr.log",
            process=SimpleNamespace(stdin=BrokenStdin()),
        )
        mgr._sessions[sess.session_id] = sess
        ok = await mgr.send_stdin(sess.session_id, "hello\n")
        assert ok is False
        events = mgr.get_timeline(sess.session_id)
        assert any(e["event_type"] == "EXECUTION_STDIN_FAILED" for e in events)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Part B — PlanNode, ExecutionBridge, Verifier, Planner/Generator, Replanner, DAGValidator
# ---------------------------------------------------------------------------


def test_plannode_tool_and_action_fields_and_execution_bridge():
    # Legacy 13-arg positional construction still works
    legacy = PlanNode(
        "n0", "Legacy task", [], "direct", [], {}, {}, {},
        DoD("done", "deterministic"), 0.2, 0.1, "primitive", [],
    )
    assert legacy.tool is None
    assert legacy.action is None

    node = PlanNode(id="n1", task="List notes", tool="obsidian", action="list_notes")
    assert node.tool == "obsidian"
    assert node.action == "list_notes"
    d = node.to_dict()
    assert d["tool"] == "obsidian"
    assert d["action"] == "list_notes"
    assert PlanNode.from_dict(d).action == "list_notes"

    # Dead _cmd_run removed
    import aja.planning.execution_bridge as eb_mod
    assert not hasattr(eb_mod, "_cmd_run")

    # ExecutionBridge uses node.tool/node.action natively and emits NODE_SUCCESS
    class FakeCap:
        def execute(self, action, **kwargs):
            return SimpleNamespace(success=True, output={"action": action}, state_delta={"ok": True}, error=None)

    received = []
    handler = lambda n: received.append(n.id)
    bus.subscribe(EVENTS["NODE_SUCCESS"], handler)
    try:
        graph = PlanGraph(goal="test", nodes=[node])
        bridge = ExecutionBridge(graph)
        with patch("aja.capabilities.registry.registry.get", return_value=FakeCap()):
            ok = bridge.run_node(node)
        assert ok is True
        assert node.status == "COMPLETED"
        assert node.result["action"] == "list_notes"
        assert "n1" in received
    finally:
        bus.unsubscribe(EVENTS["NODE_SUCCESS"], handler)


def test_verifier_scores_and_fails_closed_on_exception(tmp_path: Path):
    from aja.planning import verifier

    plan = PlanGraph(
        goal="test verify",
        nodes=[PlanNode(id="p1", task="do work", dod=DoD("done", "deterministic"))],
    )

    with patch.object(verifier, "DATA_DIR", tmp_path):
        with patch("aja.llm.completion", return_value=json.dumps({"valid": True, "conflicts": [], "missing_preconditions": []})):
            ok_res = verifier.verify_plan(plan)
        assert ok_res["valid"] is True
        assert ok_res["state_consistency"] == 1.0
        assert ok_res["risk_score"] == 0.0

        with patch("aja.llm.completion", side_effect=RuntimeError("llm down")):
            err_res = verifier.verify_plan(plan)
        assert err_res["valid"] is False
        assert err_res["state_consistency"] == 0.0
        assert err_res["risk_score"] == 1.0
        assert "llm down" in err_res["error"]

        async def _async_boom(*_args, **_kwargs):
            raise RuntimeError("async llm down")

        with patch("aja.llm.completion_async", side_effect=_async_boom):
            async_err = asyncio.run(verifier.verify_plan_async(plan))
        assert async_err["valid"] is False
        assert async_err["state_consistency"] == 0.0
        assert async_err["risk_score"] == 1.0
        assert "async llm down" in async_err["error"]


def test_planner_no_beta_as_false_consensus_and_no_global_random_seed():
    from aja.planning.planner import Planner

    p = Planner()
    assert not hasattr(p, "_try_method_plan")

    g1 = PlanGraph(goal="g", nodes=[PlanNode(id="p1", task="task one")])
    g2 = PlanGraph(goal="g", nodes=[PlanNode(id="p1", task="task one")])

    captured = {}

    def fake_update(score, veto, false_consensus):
        captured["false_consensus"] = false_consensus

    with patch("aja.decision.disagreement.update_disagreement_metrics", side_effect=fake_update), \
         patch("aja.decision.critic.critique_plan", return_value={}), \
         patch("aja.decision.critic.critic_score", return_value=0.8), \
         patch("aja.planning.verifier.verify_plan", return_value={"valid": True, "risk_score": 0.1, "state_consistency": 0.9}):
        p._consensus_select([g1, g2], d_score=0.0, conflicts=[], veto=False, has_shared_error=False, current_state={}, beta_active=True)

    # Previously beta_active=True was mistakenly passed as false_consensus=True
    assert captured["false_consensus"] is False

    # _original_decompose must not clobber global random state
    # (also exercises disagreement.is_outlier when plans contain the same object ref)
    random.seed(12345)
    expected_next = random.random()
    random.seed(12345)
    with patch.object(p, "_decompose_single", return_value=g1), \
         patch("aja.decision.critic.compare_reasoning", return_value={"shared_patterns": {}}), \
         patch("aja.decision.critic.critique_plan", return_value={}), \
         patch("aja.decision.critic.critic_score", return_value=0.8), \
         patch("aja.planning.verifier.verify_plan", return_value={"valid": True, "risk_score": 0.1, "state_consistency": 0.9}):
        p._original_decompose("goal")
    assert random.random() == expected_next

    # Duplicate PlanGraph references in beta_active + d_score in (0.3, 0.5] must not ZeroDivisionError
    with patch("aja.decision.disagreement.update_disagreement_metrics"), \
         patch("aja.decision.critic.critique_plan", return_value={}), \
         patch("aja.decision.critic.critic_score", return_value=0.8), \
         patch("aja.planning.scorer.score_plan", return_value=0.5), \
         patch("aja.planning.verifier.verify_plan", return_value={"valid": True, "risk_score": 0.1, "state_consistency": 0.9}):
        chosen, _conf = p._consensus_select(
            [g1, g1], d_score=0.4, conflicts=[], veto=False, has_shared_error=False, current_state={}, beta_active=True
        )
        assert chosen is g1

        chosen_async, _conf_a = asyncio.run(
            p._consensus_select_async(
                [g1, g1], d_score=0.4, conflicts=[], veto=False, has_shared_error=False, current_state={}, beta_active=True
            )
        )
        assert chosen_async is g1


def test_generator_honors_planner_instance_and_caller_temperature():
    raw = json.dumps({
        "goal": "g",
        "nodes": [{"id": "P1", "task": "Unique task", "type": "primitive", "dod": {"success_criteria": "done", "validation_type": "deterministic"}}],
    })
    fake_planner = MagicMock()
    fake_planner._call_llm.return_value = raw
    fake_planner._parse_response.return_value = PlanGraph.from_json(raw)

    with patch("aja.planning.generator.retrieve_methods", return_value=[]):
        plans = generate_candidate_plans(
            "g",
            {"retrieved_context": ""},
            k=1,
            config={"temperature": 0.5},
            planner_instance=fake_planner,
        )
    assert len(plans) == 1
    assert fake_planner._call_llm.call_count == 1
    assert fake_planner._call_llm.call_args.kwargs["config"]["temperature"] == pytest.approx(0.5)

    async def fake_call_async(*args, **kwargs):
        return raw

    fake_planner._call_llm_async = MagicMock(side_effect=fake_call_async)
    with patch("aja.planning.generator.retrieve_methods", return_value=[]):
        plans_async = asyncio.run(
            generate_candidate_plans_async(
                "g",
                {"retrieved_context": ""},
                k=1,
                config={"temperature": 0.4},
                planner_instance=fake_planner,
            )
        )
    assert len(plans_async) == 1
    assert fake_planner._call_llm_async.call_args.kwargs["config"]["temperature"] == pytest.approx(0.4)


def test_replanner_skip_status_and_decompose_updates_parent_and_avoids_duplicate_ids():
    n = PlanNode(
        id="step1",
        task="First step to prepare data. Second step to analyze everything carefully.",
        preconditions={"ready": True},
        effects={"done": True},
        tool="obsidian",
        action="read_note",
    )
    existing_collision = PlanNode(id="step1_part_a", task="Pre-existing node.")
    g = PlanGraph(goal="test", nodes=[n, existing_collision])
    r = Replanner(g)
    r._apply_decompose(n)

    assert n.node_type == "compound"
    assert len(n.children) == 2
    assert len({nd.id for nd in g.nodes}) == len(g.nodes)
    child_a = g.node_by_id(n.children[0])
    child_b = g.node_by_id(n.children[1])
    assert child_a.preconditions == {"ready": True}
    assert child_b.effects == {"done": True}
    assert child_a.tool == "obsidian" and child_a.action == "read_note"
    assert child_b.tool == "obsidian" and child_b.action == "read_note"

    skip_node = PlanNode(id="s1", task="skip me", attempt=2, error="boom")
    downstream = PlanNode(id="s2", task="run after skip", dependencies=["s1"])
    r._apply_skip(skip_node)
    assert skip_node.status == "SKIPPED_PERMANENT"

    # Scheduler must treat SKIPPED_PERMANENT as resolved and unblock downstream successors
    from aja.planning.scheduler import Scheduler
    skip_graph = PlanGraph(goal="skip unblock", nodes=[skip_node, downstream])
    sched = Scheduler(skip_graph)
    assert [n.id for n in sched.ready_nodes()] == ["s2"]
    assert [n.id for n in sched.flat_order()] == ["s2"]


def test_dag_validator_heal_avoids_descendant_cycle_and_conflict_overwrite():
    # Node A requires flag=True; Node B depends on A and writes flag=True.
    # Healing A MUST NOT add B as a dependency of A (would create cycle A <-> B).
    a = PlanNode(id="A", task="A", preconditions={"flag": True})
    b = PlanNode(id="B", task="B", dependencies=["A"], effects={"flag": True})
    g = PlanGraph(goal="no cycle", nodes=[a, b])
    healed = DAGValidator.heal(g)
    assert "B" not in healed.node_by_id("A").dependencies

    # Node X sets state=False; Node Y depends on X and expects state=True.
    # Healing Y MUST NOT silently overwrite X's effect.
    x = PlanNode(id="X", task="X", effects={"state": False})
    y = PlanNode(id="Y", task="Y", dependencies=["X"], preconditions={"state": True})
    g2 = PlanGraph(goal="no overwrite", nodes=[x, y])
    DAGValidator.heal(g2)
    assert g2.node_by_id("X").effects["state"] is False

    # Prefer matching non-descendant writer over an earlier wrong-value writer
    w_wrong = PlanNode(id="W0", task="wrong", effects={"flag": False})
    w_right = PlanNode(id="W1", task="right", effects={"flag": True})
    consumer = PlanNode(id="C", task="consume", preconditions={"flag": True})
    g3 = PlanGraph(goal="prefer matching writer", nodes=[w_wrong, w_right, consumer])
    DAGValidator.heal(g3)
    assert g3.node_by_id("C").dependencies == ["W1"]


# ---------------------------------------------------------------------------
# Part C — feedback.py, metrics.py, persistence/tools.py
# ---------------------------------------------------------------------------


def test_metrics_system_latency_increase_bounded_logs_and_separate_failures():
    from aja.observability.metrics import MetricsSystem

    ms = MetricsSystem()
    ms.record_beta_metrics({"diversity_score": 0.5, "plan_variance": 0.2, "latency": 5.0})
    summary = ms.get_summary()
    assert summary["latency_increase"] == 0.0

    ms.record_stable_metrics(2.0)
    assert ms.get_summary()["latency_increase"] == pytest.approx(3.0)

    ms.record_success(latency=0.5, mode="beta")
    ms.record_failure(beta_mode=True)
    ms.record_success(latency=0.2, mode="stable")
    summary2 = ms.get_summary()
    assert summary2["success_rate_beta"] == pytest.approx(0.5)
    assert summary2["success_rate_stable"] == pytest.approx(1.0)

    for i in range(600):
        ms.log_execution({"idx": i})
    assert len(ms.execution_logs) == 500
    assert ms.execution_logs[0]["idx"] == 100


def test_feedback_sorts_before_slice_forwards_error_and_ranks_vectors():
    from aja.decision import feedback
    from aja.memory.sqlite_store import SQLiteStore, encode_vector

    store = SQLiteStore(":memory:")
    try:
        store.ensure_table("decision_logs")
        obj_hash = feedback.get_objective_hash("deploy app")
        seed = [
            (obj_hash, "direct", 0.9, "SUCCESS", "t0", "deploy,app", "deploy app", "2026-01-01T00:00:00+00:00", encode_vector([1.0, 0.0] + [0.0] * 382), 384),
            (obj_hash, "direct", 0.3, "FAILURE", "t1", "deploy,app", "deploy app", "2026-01-03T00:00:00+00:00", encode_vector([0.9, 0.1] + [0.0] * 382), 384),
            (obj_hash, "direct", 0.2, "FAILURE", "t2", "deploy,app", "deploy app", "2026-01-02T00:00:00+00:00", encode_vector([0.0, 1.0] + [0.0] * 382), 384),
        ]
        store.executemany(
            "INSERT INTO decision_logs (objective_hash, decision_type, confidence, outcome, task_id, tags, original_objective, created_at, vector, vector_dim) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            seed,
        )

        with patch.object(feedback, "_manager", SimpleNamespace(db=store)):
            recent = feedback.get_recent_decisions("deploy app", limit=1)
            assert len(recent) == 1
            assert recent[0]["created_at"] == "2026-01-03T00:00:00+00:00"
            assert recent[0]["task_id"] == "t1"

            with patch("aja.memory.territory.get_text_embedding", return_value=[1.0, 0.0] + [0.0] * 382):
                # Distinct objective_hash values for deduped cosine ranking check
                store.execute("DELETE FROM decision_logs")
                store.executemany(
                    "INSERT INTO decision_logs (objective_hash, decision_type, confidence, outcome, task_id, tags, original_objective, created_at, vector, vector_dim) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("h1", "direct", 0.9, "SUCCESS", "t0", "deploy,app", "deploy app", "2026-01-01T00:00:00+00:00", encode_vector([1.0, 0.0] + [0.0] * 382), 384),
                        ("h2", "direct", 0.3, "FAILURE", "t1", "deploy,app", "deploy app", "2026-01-03T00:00:00+00:00", encode_vector([0.9, 0.1] + [0.0] * 382), 384),
                        ("h3", "direct", 0.2, "FAILURE", "t2", "deploy,app", "deploy app", "2026-01-02T00:00:00+00:00", encode_vector([0.0, 1.0] + [0.0] * 382), 384),
                    ],
                )
                similar = feedback.get_similar_decisions("deploy app", limit=2)
            assert [r["objective_hash"] for r in similar] == ["h1", "h2"]

            with patch("aja.memory.territory.get_text_embedding", return_value=[0.0] * 384), \
                 patch("aja.decision.feedback.get_feedback_stats", return_value={"direct": {"FAILURE": 3}}), \
                 patch("aja.decision.rules.extract_rule_from_failures") as mock_extract:
                feedback.log_decision_outcome(
                    "deploy app", "direct", 0.2, "FAILURE", task_id="t3", error="401 unauthorized", result="denied"
                )
            mock_extract.assert_called_once()
            args, kwargs = mock_extract.call_args
            assert args[1] == {"error": "401 unauthorized", "result": "denied"}
            assert kwargs["error"] == "401 unauthorized"
            assert kwargs["result"] == "denied"

            # Empty error/result must NOT pollute rule condition_payload with empty strings
            with patch("aja.memory.territory.get_text_embedding", return_value=[0.0] * 384), \
                 patch("aja.decision.feedback.get_feedback_stats", return_value={"direct": {"FAILURE": 3}}), \
                 patch("aja.decision.rules.extract_rule_from_failures") as mock_extract_empty:
                feedback.log_decision_outcome("deploy app", "direct", 0.2, "FAILURE", task_id="t4")
            mock_extract_empty.assert_called_once()
            assert mock_extract_empty.call_args[0][1] == {}
    finally:
        store.close()


def test_tool_guard_writes_valid_args_json_and_handles_merge_race():
    from aja.persistence.tools import ToolGuard

    from aja.memory.sqlite_store import SQLiteStore

    store = SQLiteStore(":memory:")
    try:
        store.ensure_table("core_tool_executions")
        guard_winner = ToolGuard("run1", "shell", {"cmd": "ls"}, task_id="task-42")
        with patch("aja.persistence.tools._manager.db", store):
            assert guard_winner.reserve() is None
            guard_winner.complete("winner")

            # Second reserve on same idempotency key coalesces and returns cached result.
            guard_dup = ToolGuard("run1", "shell", {"cmd": "ls"}, task_id="task-42")
            res = guard_dup.reserve()

        assert res == {"result": "winner"}
        rows = store.fetchall("SELECT task_id, args_json FROM core_tool_executions")
        assert len(rows) == 1
        assert rows[0]["task_id"] == "task-42"
        parsed = json.loads(rows[0]["args_json"])
        assert parsed == {"args_hash": guard_winner.args_hash}
    finally:
        store.close()
