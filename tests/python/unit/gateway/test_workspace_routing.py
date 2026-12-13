"""Regression tests for multi-workspace routing across UnifiedGateway and GoalEngine."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from aja.gateway.base import MessageEvent, MessageType
from aja.gateway.orchestrator import UnifiedGateway
from aja.goals.goal_engine import GoalEngine
from aja.planning.models import PlanGraph, PlanNode
from aja.workspace.context import WorkspaceContext, get_current_workspace, workspace_scope
from aja.workspace.manager import WorkspaceRegistry


def _make_event(text: str) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id="100",
        user_id="42",
        message_type=MessageType.TEXT,
        text=text,
        message_id="m1",
    )


def _make_gateway(reg: WorkspaceRegistry, intent: str = "CHAT"):
    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw.model_id = "copilot:gpt-4o-mini"
    gw.trajectory_manager = None
    gw.context_threshold = 4000
    gw.memory = MagicMock()
    gw.aja_memory = MagicMock()
    gw.aja_memory.get_active_workers.return_value = [{"name": "w1", "pid": 1234}]
    gw.aja_memory.create_mission.return_value = {"mission_id": "M-ws-1"}
    gw.active_telemetry_bridges = set()
    gw._is_telegram_user_authorized = lambda event: True
    gw.gateway_state = MagicMock()
    gw.gateway_state.get_session.return_value = {"history": []}
    gw.telegram_adapter = MagicMock()
    gw.telegram_adapter.send_message = AsyncMock()
    gw.route_intent = AsyncMock(return_value=intent)
    return gw


@pytest.fixture()
def isolated_workspaces(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    front = tmp_path / "frontend"
    back = tmp_path / "backend"
    front.mkdir()
    back.mkdir()
    reg = WorkspaceRegistry(storage_root=storage)
    ws_front = reg.add(front, name="frontend", set_active=True)
    ws_back = reg.add(back, name="backend", set_active=False)
    monkeypatch.setattr("aja.workspace.manager.get_workspace_registry", lambda: reg)
    return reg, ws_front, ws_back


def test_explicit_workspace_prefix_binds_chat_context_and_resets(isolated_workspaces):
    reg, ws_front, ws_back = isolated_workspaces
    gw = _make_gateway(reg, intent="CHAT")
    observed = {}

    async def fake_chat_core(event, text):
        ctx = get_current_workspace()
        observed["name"] = ctx.name if ctx else None
        observed["path"] = ctx.path if ctx else None
        observed["text"] = text
        return "ok"

    gw._chat_via_core = fake_chat_core

    assert get_current_workspace() is None
    asyncio.run(gw.handle_gateway_event(_make_event("@backend inspect database schema")))

    assert observed["name"] == "backend"
    assert observed["path"] == ws_back.resolved_path
    assert observed["text"] == "inspect database schema"
    assert get_current_workspace() is None
    assert reg.get_active().id == ws_front.id  # single-turn override leaves default active unchanged


def test_explicit_workspace_prefix_routes_exec_command(isolated_workspaces, monkeypatch):
    reg, _ws_front, ws_back = isolated_workspaces
    gw = _make_gateway(reg, intent="CHAT")
    observed = {}

    monkeypatch.setattr(
        "aja.security.command_guard.classify_command",
        lambda cmd: {"decision": "allow", "reasons": []},
    )
    fake_store = MagicMock()
    monkeypatch.setattr("aja.security.pending_commands.get_pending_command_store", lambda: fake_store)

    async def fake_execute_async(self, command, cwd=None, workspace_mode="direct"):
        ctx = get_current_workspace()
        observed["cmd"] = command
        observed["ws_path"] = ctx.path if ctx else None
        return {"status": "success", "code": 0, "stdout": "clean", "stderr": ""}

    monkeypatch.setattr(
        "aja.orchestration.tools.executor.ToolExecutor.execute_async",
        fake_execute_async,
    )

    asyncio.run(gw.handle_gateway_event(_make_event("@backend /exec git status")))

    assert observed["cmd"] == "git status"
    assert observed["ws_path"] == ws_back.resolved_path
    assert get_current_workspace() is None


def test_mission_records_target_workspace_metadata(isolated_workspaces):
    reg, _ws_front, ws_back = isolated_workspaces
    gw = _make_gateway(reg, intent="MISSION")

    asyncio.run(gw.handle_gateway_event(_make_event("@backend fix failing migrations")))

    gw.aja_memory.create_mission.assert_called_once_with("fix failing migrations")
    gw.aja_memory.update_mission.assert_called_once()
    mission_id, updates = gw.aja_memory.update_mission.call_args.args
    assert mission_id == "M-ws-1"
    meta = json.loads(updates["metadata_json"])
    assert meta["workspace_id"] == ws_back.id
    assert meta["workspace_name"] == "backend"
    assert meta["workspace_path"] == str(ws_back.resolved_path)


def test_switch_command_changes_default_workspace_for_subsequent_turns(isolated_workspaces):
    reg, _ws_front, ws_back = isolated_workspaces
    gw = _make_gateway(reg, intent="CHAT")
    seen_paths = []

    async def fake_chat_core(event, text):
        ctx = get_current_workspace()
        seen_paths.append(ctx.path if ctx else None)
        return "ok"

    gw._chat_via_core = fake_chat_core

    asyncio.run(gw.handle_gateway_event(_make_event("/switch backend")))
    assert reg.get_active().id == ws_back.id

    asyncio.run(gw.handle_gateway_event(_make_event("summarize recent errors")))
    assert seen_paths == [ws_back.resolved_path]
    assert get_current_workspace() is None


@pytest.mark.anyio
async def test_goal_engine_binds_goal_workspace_metadata(isolated_workspaces, monkeypatch):
    _reg, _ws_front, ws_back = isolated_workspaces
    ge = GoalEngine()
    ge.goals.clear()
    monkeypatch.setattr(ge, "sync_external_missions", lambda: None)
    monkeypatch.setattr("aja.goals.goal_engine.verify_plan", lambda plan, state=None: {"valid": True})
    monkeypatch.setattr("aja.goals.goal_engine.critique_plan", lambda plan, state: {"issues": [], "severity": 0})
    monkeypatch.setattr("aja.goals.goal_engine.critic_score", lambda plan, critique: 1.0)
    monkeypatch.setattr("aja.learning.strategy_store.process_strategy_learning", lambda *a, **k: None)

    observed = {}
    plan = PlanGraph(goal="run migration check", nodes=[PlanNode(id="n1", task="check alembic")])

    async def fake_expand(goal):
        ctx = get_current_workspace()
        observed["planning_path"] = ctx.path if ctx else None
        return plan

    async def fake_execute_direct(self, task_str, *args, **kwargs):
        ctx = get_current_workspace()
        observed["executing_path"] = ctx.path if ctx else None
        return True

    monkeypatch.setattr(ge, "expand_goal_async", fake_expand)
    monkeypatch.setattr("aja.orchestration.swarm.SwarmEngine.execute_direct", fake_execute_direct)

    gid = ge.add_goal("run migration check", priority=1)
    ge.goals = [g for g in ge.goals if g.id == gid]
    goal = ge.goals[0]
    goal.metadata = {
        "workspace_id": ws_back.id,
        "workspace_name": ws_back.name,
        "workspace_path": str(ws_back.resolved_path),
    }

    await ge.run_step()  # PENDING -> PLANNING
    await ge.run_step()  # PLANNING -> EXECUTING
    await ge.run_step()  # Execute n1

    assert observed["planning_path"] == ws_back.resolved_path
    assert observed["executing_path"] == ws_back.resolved_path
    assert get_current_workspace() is None


def test_workspace_scope_none_preserves_outer_context(tmp_path):
    outer_dir = tmp_path / "outer"
    outer_dir.mkdir()
    outer = WorkspaceContext(id="outer", name="outer", path=outer_dir, storage_dir=tmp_path / "outer_s")

    with workspace_scope(outer):
        assert get_current_workspace().id == "outer"
        with workspace_scope(None) as inner_val:
            assert inner_val is None
            assert get_current_workspace().id == "outer"
        assert get_current_workspace().id == "outer"

    assert get_current_workspace() is None
