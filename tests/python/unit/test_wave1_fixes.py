"""Regression tests for Wave 1 runtime bug fixes and fake-surface cleanup."""

from __future__ import annotations

import asyncio
import json
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------------------------------------------------------------------------
# 1. Scheduler journal full metadata round-trip + dedupe + non-hardcoded success
# ---------------------------------------------------------------------------


def test_scheduler_journal_full_metadata_round_trip_lancedb(tmp_path, monkeypatch):
    """Full LanceDB round-trip: metadata preserved across wipe/rebuild,
    active_run_id cleared, disabled persisted, pause/resume deduped,
    and SCHEDULER_JOB_COMPLETED never hardcodes success=True.
    """
    import aja.config as aja_config
    import aja.runtime.lance_stores as lance_stores
    import aja.runtime.scheduler_journal as sj_mod
    from aja.memory.secretary import AJAMemory
    from aja.runtime.event_schema import EVENT_SCHEMAS

    assert "SCHEDULER_JOB_UPDATED" in EVENT_SCHEMAS
    assert "SCHEDULER_JOB_DISABLED" in EVENT_SCHEMAS

    # Isolate journal dir and LanceDB directory in tmp_path
    fake_data_dir = tmp_path / "data"
    fake_data_dir.mkdir()
    monkeypatch.setattr(sj_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(aja_config, "DATA_DIR", fake_data_dir)

    mem = AJAMemory(db_path=tmp_path / "lancedb")
    monkeypatch.setattr(
        lance_stores,
        "LanceRuntimeStore",
        lambda: types.SimpleNamespace(memory=mem),
    )

    job_id = f"JOB-W1-{uuid.uuid4().hex[:6].upper()}"
    created = mem.create_task(
        {
            "task_id": job_id,
            "context": "daily digest",
            "owner": "scheduler",
            "metadata": {
                "schedule_expr": "0 7 * * *",
                "last_run": 0.0,
                "paused": False,
                "briefing": True,
                "slot": "morning",
                "research": True,
                "one_shot": True,
                "run_at": "2099-01-01T07:00:00",
                "reminder": True,
                "cleanup_after_fire": False,
                "chat_id": "42",
                "platform": "telegram",
            },
        }
    )
    assert created is not None

    # Pause with BOTH status and metadata["paused"] -> must emit PAUSED only once
    meta = json.loads(created["metadata_json"])
    meta["paused"] = True
    mem.update_task(
        job_id,
        {"status": "scheduled_paused", "metadata_json": json.dumps(meta)},
    )

    # Resume with BOTH status and metadata["paused"] -> must emit RESUMED only once
    meta["paused"] = False
    mem.update_task(
        job_id,
        {"status": "scheduled", "metadata_json": json.dumps(meta)},
    )

    # Fire a run
    meta["active_run_id"] = "run-w1-1"
    meta["active_trace_id"] = "trace-w1-1"
    meta["last_run"] = 123456.0
    meta["last_run_tick"] = 7
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    # Complete run WITHOUT explicit success flag, adding last_report
    meta.pop("active_run_id")
    meta.pop("active_trace_id")
    meta["last_report"] = "Digest sent"
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    # Fire and fail a second run with explicit last_success=False
    meta["active_run_id"] = "run-w1-2"
    meta["active_trace_id"] = "trace-w1-2"
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})
    meta.pop("active_run_id")
    meta.pop("active_trace_id")
    meta["last_success"] = False
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    # Disable the job
    mem.update_task(job_id, {"status": "disabled"})

    # Verify journal events
    events = [
        e for e in sj_mod.SchedulerJournal().read_events() if e.get("job_id") == job_id
    ]
    paused_events = [e for e in events if e["event_type"] == "SCHEDULER_JOB_PAUSED"]
    resumed_events = [e for e in events if e["event_type"] == "SCHEDULER_JOB_RESUMED"]
    completed_events = [e for e in events if e["event_type"] == "SCHEDULER_JOB_COMPLETED"]
    disabled_events = [e for e in events if e["event_type"] == "SCHEDULER_JOB_DISABLED"]

    assert len(paused_events) == 1
    assert len(resumed_events) == 1
    assert len(disabled_events) == 1
    assert len(completed_events) == 2
    assert "success" not in completed_events[0]
    assert completed_events[1]["success"] is False

    # Simulate stale active_run_id lingering in DB row, then rebuild
    table = mem.db.open_table("aja_tasks")
    stale_row = mem.get_task(job_id)
    stale_meta = json.loads(stale_row["metadata_json"])
    stale_meta["active_run_id"] = "stale-run"
    stale_meta["active_trace_id"] = "stale-trace"
    table.update(
        where=f"task_id = '{job_id}'",
        values={"metadata_json": json.dumps(stale_meta)},
    )
    sj_mod.rebuild_scheduler_projections(job_id)
    after_stale = json.loads(mem.get_task(job_id)["metadata_json"])
    assert "active_run_id" not in after_stale
    assert "active_trace_id" not in after_stale

    # Simulate total DB row loss and rebuild purely from journal
    table.delete(f"task_id = '{job_id}'")
    assert mem.get_task(job_id) is None

    sj_mod.rebuild_scheduler_projections(job_id)
    rebuilt = mem.get_task(job_id)
    assert rebuilt is not None
    assert rebuilt["status"] == "disabled"
    rmeta = json.loads(rebuilt["metadata_json"])
    assert rmeta["briefing"] is True
    assert rmeta["slot"] == "morning"
    assert rmeta["research"] is True
    assert rmeta["one_shot"] is True
    assert rmeta["run_at"] == "2099-01-01T07:00:00"
    assert rmeta["reminder"] is True
    assert rmeta["cleanup_after_fire"] is False
    assert rmeta["chat_id"] == "42"
    assert rmeta["platform"] == "telegram"
    assert rmeta["last_report"] == "Digest sent"
    assert "active_run_id" not in rmeta
    assert "active_trace_id" not in rmeta


def test_scheduler_journal_edge_cases_reg_last_run_and_null_clear(tmp_path, monkeypatch):
    """Covers:
    - Updating metadata while active_run_id is unchanged does NOT re-emit FIRED.
    - Clearing active_run_id by setting it to None emits COMPLETED and does not resurrect stale run.
    - SCHEDULER_JOB_REGISTERED metadata last_run/last_run_tick survive rebuild.
    - Contradictory SCHEDULER_JOB_UPDATED status vs metadata['paused'] keeps both in sync.
    """
    import aja.config as aja_config
    import aja.runtime.lance_stores as lance_stores
    import aja.runtime.scheduler_journal as sj_mod
    from aja.memory.secretary import AJAMemory

    fake_data_dir = tmp_path / "data2"
    fake_data_dir.mkdir()
    monkeypatch.setattr(sj_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(aja_config, "DATA_DIR", fake_data_dir)

    mem = AJAMemory(db_path=tmp_path / "lancedb2")
    monkeypatch.setattr(
        lance_stores,
        "LanceRuntimeStore",
        lambda: types.SimpleNamespace(memory=mem),
    )

    job_id = f"JOB-EDGE-{uuid.uuid4().hex[:6].upper()}"
    created = mem.create_task(
        {
            "task_id": job_id,
            "context": "edge case job",
            "owner": "scheduler",
            "metadata": {
                "schedule_expr": "0 8 * * *",
                "last_run": 1700000000.0,
                "last_run_tick": 42,
                "paused": False,
            },
        }
    )
    table = mem.db.open_table("aja_tasks")
    table.delete(f"task_id = '{job_id}'")
    sj_mod.rebuild_scheduler_projections(job_id)
    rebuilt_reg = json.loads(mem.get_task(job_id)["metadata_json"])
    assert rebuilt_reg["last_run"] == 1700000000.0
    assert rebuilt_reg["last_run_tick"] == 42

    # Fire a run
    meta = dict(rebuilt_reg)
    meta["active_run_id"] = "run-edge-1"
    meta["active_trace_id"] = "trace-edge-1"
    meta["last_run"] = 1700000100.0
    meta["last_run_tick"] = 43
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    # Unrelated metadata edit while active_run_id is unchanged must NOT emit a second FIRED
    meta["last_report"] = "intermediate"
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    # Clear active_run_id via None (not pop) -> must emit COMPLETED and not resurrect on rebuild
    meta["active_run_id"] = None
    meta["active_trace_id"] = None
    meta["last_status"] = "failed"
    mem.update_task(job_id, {"metadata_json": json.dumps(meta)})

    sj_mod.rebuild_scheduler_projections(job_id)
    after_null_clear = json.loads(mem.get_task(job_id)["metadata_json"])
    assert "active_run_id" not in after_null_clear
    assert "active_trace_id" not in after_null_clear

    events = [
        e for e in sj_mod.SchedulerJournal().read_events() if e.get("job_id") == job_id
    ]
    fired = [e for e in events if e["event_type"] == "SCHEDULER_JOB_FIRED"]
    completed = [e for e in events if e["event_type"] == "SCHEDULER_JOB_COMPLETED"]
    assert len(fired) == 1
    assert len(completed) == 1
    assert completed[0]["success"] is False

    # Contradictory status vs metadata["paused"] in SCHEDULER_JOB_UPDATED reducer
    reducer = sj_mod.SchedulerReducer()
    state = reducer.reduce(
        [
            {"event_type": "SCHEDULER_JOB_REGISTERED", "job_id": "J-C", "goal": "g"},
            {
                "event_type": "SCHEDULER_JOB_UPDATED",
                "job_id": "J-C",
                "status": "scheduled_paused",
                "metadata": {"paused": False},
            },
        ]
    )
    assert state["J-C"].paused is True
    assert state["J-C"].metadata["paused"] is True


def test_cron_scheduler_loads_meta_for_research_flag_on_non_keyword_goal(monkeypatch):
    """research=True in metadata triggers research path even without keywords in goal."""
    from aja.scheduler.cron_scheduler import CronScheduler

    class MemStore:
        def __init__(self):
            self._tasks = {}

        def create_task(self, data):
            tid = data["task_id"]
            self._tasks[tid] = {
                "task_id": tid,
                "context": data["context"],
                "owner": "scheduler",
                "status": "scheduled",
                "metadata_json": json.dumps(data.get("metadata", {})),
            }
            return dict(self._tasks[tid])

        def get_task(self, tid):
            row = self._tasks.get(tid)
            return dict(row) if row else None

        def update_task(self, tid, updates):
            self._tasks[tid].update(updates)
            return dict(self._tasks[tid])

    contract_calls = []
    plain_calls = []

    class FakeEngine:
        async def execute_direct(self, objective, output_contract=None):
            if output_contract:
                contract_calls.append(objective)
                return {"status": "completed", "result": {"summary": "done"}}
            plain_calls.append(objective)
            return {"status": "completed"}

    monkeypatch.setattr("aja.orchestration.swarm.SwarmEngine", FakeEngine)
    import aja.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "CONFIG",
        types.SimpleNamespace(swarm_settings=types.SimpleNamespace(direct_execution=True)),
    )

    store = MemStore()
    sink = types.SimpleNamespace(events=[], emit=lambda p: sink.events.append(p))
    sched = CronScheduler(store=store, event_sink=sink)
    job = sched.add_job("weekly ops digest", "* * * * *", research=True)

    # Guard against real bus publishing side effects
    monkeypatch.setattr(sched, "_deliver_research_report", lambda *a, **kw: None)

    asyncio.run(sched._execute_job(job["task_id"], "weekly ops digest", "r1", "t1"))

    assert contract_calls == ["weekly ops digest"]
    assert plain_calls == []


# ---------------------------------------------------------------------------
# 2. remote_control tuple unpacking when gateway=None
# ---------------------------------------------------------------------------


def test_remote_control_unpacks_get_gateway_for_model_tuple(monkeypatch):
    import aja.gateway.remote_control as rc
    import aja.llm as llm_mod
    import aja.orchestration.direct_loop as dl_mod

    fake_gw = object()
    captured = {}

    monkeypatch.setattr(
        llm_mod,
        "get_gateway_for_model",
        lambda model: (fake_gw, "resolved-model-xyz"),
    )

    async def fake_run_direct_loop(objective, **kwargs):
        captured["gateway"] = kwargs.get("gateway")
        captured["model"] = kwargs.get("model")
        return {"status": "completed", "result": {"answer": "ok"}}

    monkeypatch.setattr(dl_mod, "run_direct_loop", fake_run_direct_loop)

    result = asyncio.run(
        rc._run_local_direct_loop(
            "check disk",
            mission_id="m-1",
            trace_id="t-1",
            dry_run=True,
            gateway=None,
            model="alias-model",
        )
    )

    assert result == "ok"
    assert captured["gateway"] is fake_gw
    assert captured["model"] == "resolved-model-xyz"


# ---------------------------------------------------------------------------
# 3. IntentEngine.loop() survival + GoalEngine.execute_goal()
# ---------------------------------------------------------------------------


def test_intent_engine_loop_survives_capability_unavailable():
    from aja.autonomy.intent_engine import Intent, IntentEngine

    fake_goal_engine = MagicMock(spec=["add_goal", "goals"])
    fake_goal_engine.goals = []
    fake_goal_engine.add_goal.return_value = "g-1"

    engine = IntentEngine(
        goal_engine_instance=fake_goal_engine,
        experience_store_instance=MagicMock(),
        failure_memory_instance=MagicMock(),
    )
    engine.error_backoff_s = 0.0
    intent = Intent("Check system health", "monitor", benefit=0.9, risk=0.05, cost=0.1)
    engine.generate_intents = lambda _state: [intent]

    calls = {"count": 0}
    orig_execute = engine.execute

    def counting_execute(i):
        calls["count"] += 1
        try:
            return orig_execute(i)
        finally:
            engine._running = False

    engine.execute = counting_execute
    engine._running = True

    asyncio.run(engine.loop())

    assert calls["count"] == 1
    assert engine.intent_failures["Check system health"] == 1


def test_goal_engine_execute_goal_honest_states():
    from aja.goals.goal_engine import Goal, GoalEngine

    engine = GoalEngine.__new__(GoalEngine)
    engine.goals = []
    engine.autonomy_enabled = True
    engine.paused_mission_ids = set()
    engine.max_retries = 1
    engine.memory = MagicMock()

    # Missing goal
    res_missing = engine.execute_goal("does-not-exist")
    assert res_missing["success"] is False
    assert res_missing["status"] == "NOT_FOUND"

    # Paused goal
    paused = Goal("paused task", priority=1)
    paused.id = "g-paused"
    engine.goals.append(paused)
    engine.paused_mission_ids.add("g-paused")
    res_paused = engine.execute_goal("g-paused")
    assert res_paused["success"] is False
    assert res_paused["status"] == "PAUSED"

    # Full cycle to DONE using stubbed step methods
    g = Goal("finish task", priority=1)
    g.id = "g-done"
    engine.goals.append(g)

    async def fake_plan(goal):
        goal.status = "PLANNING"

    async def fake_exec(goal):
        goal.status = "VERIFYING"

    async def fake_verify(goal):
        goal.status = "DONE"

    engine._step_planning = fake_plan
    engine._step_executing = fake_exec
    engine._step_verifying = fake_verify
    engine.save_state = lambda: None

    res_done = engine.execute_goal("g-done")
    assert res_done["success"] is True
    assert res_done["status"] == "DONE"

    # Stuck goal hits max_steps -> honestly returns success=False, queued=True
    stuck = Goal("stuck task", priority=1)
    stuck.id = "g-stuck"
    engine.goals.append(stuck)

    async def noop_step(goal):
        pass

    engine._step_planning = noop_step
    res_stuck = engine.execute_goal("g-stuck", max_steps=2)
    assert res_stuck["success"] is False
    assert res_stuck["queued"] is True

    # Transitioning to PAUSED mid-run must report PAUSED without queued=True
    pausing = Goal("pause mid run", priority=1)
    pausing.id = "g-pause-mid"
    engine.goals.append(pausing)

    async def pause_step(goal):
        goal.status = "PAUSED"

    engine._step_planning = pause_step
    res_pause_mid = engine.execute_goal("g-pause-mid", max_steps=5)
    assert res_pause_mid["success"] is False
    assert res_pause_mid["status"] == "PAUSED"
    assert "queued" not in res_pause_mid

    # Disabling autonomy mid-run must report disabled without queued=True
    disabling = Goal("disable mid run", priority=1)
    disabling.id = "g-disable-mid"
    engine.goals.append(disabling)

    async def disable_step(goal):
        engine.autonomy_enabled = False

    engine._step_planning = disable_step
    res_disable_mid = engine.execute_goal("g-disable-mid", max_steps=5)
    assert res_disable_mid["success"] is False
    assert "queued" not in res_disable_mid
    assert "Autonomy is disabled" in res_disable_mid["error"]


def test_goal_engine_execute_goal_inside_running_loop_failure_replan(monkeypatch):
    """execute_goal works inside an active event loop when SwarmEngine fails and triggers retry/replan."""
    import aja.goals.goal_engine as goal_engine_mod
    import aja.orchestration.swarm as swarm_mod
    from aja.goals.goal_engine import Goal, GoalEngine
    from aja.planning.models import PlanGraph, PlanNode

    calls = {"exec": 0, "verify": 0}

    def fake_verify(plan, state):
        calls["verify"] += 1
        return {
            "valid": True,
            "missing_preconditions": [],
            "conflicts": [],
            "state_consistency": 1.0,
            "risk_score": 0.0,
        }

    class FailingSwarm:
        async def execute_direct(self, task_str):
            calls["exec"] += 1
            raise RuntimeError("boom")

    monkeypatch.setattr(goal_engine_mod, "verify_plan", fake_verify)
    monkeypatch.setattr(swarm_mod, "SwarmEngine", FailingSwarm)

    engine = GoalEngine.__new__(GoalEngine)
    engine.goals = []
    engine.autonomy_enabled = True
    engine.paused_mission_ids = set()
    engine.max_retries = 1
    engine.memory = MagicMock()
    engine.save_state = lambda: None
    engine.escalate_to_user = lambda msg, mission_id="system": None

    goal = Goal("read status summary", priority=1)
    goal.id = "g-fail-loop"
    goal.status = "EXECUTING"
    goal.max_replans = 0
    goal.plan = PlanGraph(
        goal="read status summary",
        nodes=[PlanNode(id="n1", task="read status summary", risk=0.1)],
        confidence=0.9,
    )
    engine.goals.append(goal)

    async def _run_inside_loop():
        return engine.execute_goal("g-fail-loop", max_steps=5)

    res = asyncio.run(_run_inside_loop())
    assert res["success"] is False
    assert res["status"] == "FAILED"
    assert calls["exec"] == 2


# ---------------------------------------------------------------------------
# 4. ReflectionEngine chat kwargs + Arrow v2 baton loading
# ---------------------------------------------------------------------------


def test_reflection_engine_chat_kwargs_and_arrow_v2_loading(tmp_path, monkeypatch):
    from aja.autonomy import reflection as refl_mod
    from aja.runtime.baton_state import write_baton_v2

    chat_calls = []

    class FakeGateway:
        async def chat(self, model=None, prompt="", system=""):
            chat_calls.append({"model": model, "prompt": prompt, "system": system})
            if "Merge" in system or "Consolidation" in system:
                return json.dumps({"merges": [], "deletions": []})
            return json.dumps(
                {
                    "is_reusable": True,
                    "name": "arrow-skill",
                    "description": "Extracted from v2 baton",
                    "input_pattern": "arrow.*test",
                    "tool_sequence": ["read_file"],
                    "risk_level": "LOW",
                }
            )

    saved_skills = []

    class FakeSkillStore:
        def save_skill(self, skill):
            saved_skills.append(skill)

        def list_skills(self):
            return [
                {"skill_id": "1", "name": "s1", "description": "d1"},
                {"skill_id": "2", "name": "s2", "description": "d2"},
            ]

    monkeypatch.setattr(refl_mod, "get_gateway", lambda: FakeGateway())
    monkeypatch.setattr(refl_mod, "SkillStore", FakeSkillStore)

    baton_dir = tmp_path / "batons"
    baton_dir.mkdir()
    arrow_path = baton_dir / "baton_ABC123.arrow"
    pointer_path = baton_dir / "baton_ABC123.json"

    write_baton_v2(
        arrow_path,
        {
            "objective": "Extract logs cleanly",
            "run_id": "run-arrow-1",
            "history": [{"role": "assistant", "content": "done"}],
            "metadata": {
                "trace_id": "tr-arrow-1",
                "worker_stdout": "parsed 10 lines",
                "status": "completed",
            },
        },
    )
    pointer_path.write_text(
        json.dumps({"arrow_ref": str(arrow_path), "status": "completed"}),
        encoding="utf-8",
    )

    # Path-traversal pointer must be rejected
    outside = tmp_path / "escape.arrow"
    write_baton_v2(
        outside,
        {"objective": "evil", "run_id": "r-evil", "history": [], "metadata": {}},
    )
    bad_pointer = baton_dir / "baton_BAD.json"
    bad_pointer.write_text(
        json.dumps({"arrow_ref": str(outside), "status": "completed"}),
        encoding="utf-8",
    )

    engine = refl_mod.ReflectionEngine()
    engine.baton_dir = baton_dir

    asyncio.run(engine.reflect_on_completed_tasks())
    asyncio.run(engine.consolidate_skills())

    assert len(saved_skills) == 1
    assert saved_skills[0]["metadata"]["source_baton"] == "Extract logs cleanly"
    assert len(chat_calls) == 2
    assert all(c["model"] is None for c in chat_calls)
    assert "Extract logs cleanly" in chat_calls[0]["prompt"]
    assert "parsed 10 lines" in chat_calls[0]["prompt"]
    assert "s1" in chat_calls[1]["prompt"]
    # Pointer marked reflected, immutable .arrow untouched
    assert json.loads(pointer_path.read_text(encoding="utf-8"))["reflected"] is True
    assert arrow_path.exists()
    assert "reflected" not in json.loads(bad_pointer.read_text(encoding="utf-8"))


def test_reflection_engine_resolves_relative_arrow_ref(tmp_path, monkeypatch):
    from aja.autonomy import reflection as refl_mod
    from aja.runtime.baton_state import write_baton_v2

    class FakeGateway:
        async def chat(self, model=None, prompt="", system=""):
            return json.dumps({"is_reusable": False})

    monkeypatch.setattr(refl_mod, "get_gateway", lambda: FakeGateway())
    monkeypatch.setattr(refl_mod, "SkillStore", lambda: MagicMock())

    baton_dir = tmp_path / "batons"
    baton_dir.mkdir()
    arrow_path = baton_dir / "baton_REL.arrow"
    pointer_path = baton_dir / "baton_REL.json"
    write_baton_v2(
        arrow_path,
        {
            "objective": "Relative baton task",
            "run_id": "run-rel-1",
            "history": [],
            "metadata": {"status": "completed", "worker_stdout": "ok"},
        },
    )
    pointer_path.write_text(
        json.dumps({"arrow_ref": "baton_REL.arrow", "status": "completed"}),
        encoding="utf-8",
    )

    engine = refl_mod.ReflectionEngine()
    engine.baton_dir = baton_dir
    asyncio.run(engine.reflect_on_completed_tasks())

    assert json.loads(pointer_path.read_text(encoding="utf-8"))["reflected"] is True


# ---------------------------------------------------------------------------
# 5. lm_studio provider registered
# ---------------------------------------------------------------------------


def test_lm_studio_provider_adapter_registered():
    from aja.orchestration.providers import get_adapter_class
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter

    assert get_adapter_class("lm_studio") is OpenAICompatAdapter


# ---------------------------------------------------------------------------
# 6. capabilities cleanup, obsidian list_notes, execution_bridge dispatch
# ---------------------------------------------------------------------------


def test_capabilities_excludes_uninitialized_agents():
    from aja.capabilities import registry

    assert "agent.coder" not in registry.capabilities
    assert "agent.browser" not in registry.capabilities
    assert "obsidian" in registry.capabilities
    assert "terminal.exec" in registry.capabilities


def test_obsidian_list_notes_returns_actual_names(tmp_path):
    from aja.capabilities.obsidian import ObsidianCapability

    (tmp_path / "alpha.md").write_text("# Alpha", encoding="utf-8")
    (tmp_path / "beta.md").write_text("# Beta", encoding="utf-8")
    cap = ObsidianCapability(vault_path=str(tmp_path))

    res = asyncio.run(cap.execute("list_notes"))
    assert res.success is True
    assert res.output == ["alpha", "beta"]


def test_execution_bridge_sync_async_dispatch_and_no_coder_fallback():
    from aja.capabilities import registry
    from aja.capabilities.base import Capability, CapabilityResult
    from aja.planning.execution_bridge import ExecutionBridge
    from aja.planning.models import PlanGraph, PlanNode

    class SyncCap(Capability):
        name = "test.wave1.sync"

        def execute(self, inputs: dict) -> CapabilityResult:
            return CapabilityResult(success=True, output={"echo": inputs["task"]})

    class AsyncActionCap(Capability):
        name = "test.wave1.async_action"

        async def execute(self, action: str, **kwargs) -> CapabilityResult:
            return CapabilityResult(
                success=True,
                output={"action": action, "task": kwargs.get("task")},
            )

    registry.register(SyncCap())
    registry.register(AsyncActionCap())
    try:
        # 1. Node without tool fails loudly (no silent fallback to agent.coder)
        n_missing = PlanNode(id="n0", task="no tool")
        bridge = ExecutionBridge(PlanGraph("test", nodes=[n_missing]))
        assert bridge.run_node(n_missing) is False
        assert "does not specify a capability tool" in n_missing.error

        # 2. Sync dict capability
        n_sync = PlanNode(id="n1", task="run sync")
        n_sync.__dict__["tool"] = "test.wave1.sync"
        bridge_sync = ExecutionBridge(PlanGraph("test", nodes=[n_sync]))
        assert bridge_sync.run_node(n_sync) is True
        assert n_sync.result["echo"] == "run sync"

        # 3. Async action-style capability
        n_async = PlanNode(id="n2", task="list items")
        n_async.__dict__["tool"] = "test.wave1.async_action"
        n_async.__dict__["action"] = "list"
        bridge_async = ExecutionBridge(PlanGraph("test", nodes=[n_async]))
        assert bridge_async.run_node(n_async) is True
        assert n_async.result["action"] == "list"
        assert n_async.result["task"] == "list items"
    finally:
        registry.capabilities.pop("test.wave1.sync", None)
        registry.capabilities.pop("test.wave1.async_action", None)


def test_execution_bridge_with_real_obsidian_and_handover_capabilities(tmp_path):
    from aja.capabilities import registry
    from aja.capabilities.obsidian import ObsidianCapability
    from aja.planning.execution_bridge import ExecutionBridge
    from aja.planning.models import PlanGraph, PlanNode

    (tmp_path / "one.md").write_text("# One", encoding="utf-8")
    (tmp_path / "two.md").write_text("# Two", encoding="utf-8")
    orig_obsidian = registry.capabilities.get("obsidian")
    registry.register(ObsidianCapability(vault_path=str(tmp_path)))
    try:
        n_list = PlanNode(id="n-obs-list", task="list vault notes")
        n_list.__dict__["tool"] = "obsidian"
        n_list.__dict__["action"] = "list_notes"
        bridge = ExecutionBridge(PlanGraph("test", nodes=[n_list]))
        assert bridge.run_node(n_list) is True
        assert n_list.result["value"] == ["one", "two"]

        # Failure message in result.output must not be swallowed when result.error is None
        n_missing = PlanNode(id="n-obs-miss", task="read missing note")
        n_missing.__dict__["tool"] = "obsidian"
        n_missing.__dict__["action"] = "read_note"
        bridge_miss = ExecutionBridge(PlanGraph("test", nodes=[n_missing]))
        bridge_miss._build_context = lambda _n: {"name": "does-not-exist"}
        assert bridge_miss.run_node(n_missing) is False
        assert "not found" in n_missing.error.lower()

        # Real HandoverCapability preserves error message on invalid action
        n_ho = PlanNode(id="n-ho", task="bad handover")
        n_ho.__dict__["tool"] = "agent.handover"
        bridge_ho = ExecutionBridge(PlanGraph("test", nodes=[n_ho]))
        bridge_ho._build_context = lambda _n: {"action": "bogus"}
        assert bridge_ho.run_node(n_ho) is False
        assert "Unknown action" in n_ho.error
    finally:
        if orig_obsidian is not None:
            registry.register(orig_obsidian)
