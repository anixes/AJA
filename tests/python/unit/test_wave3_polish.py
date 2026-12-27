"""Wave 3 regression tests: VPS scripts, Telegram delivery, bridge approvals, CLI eval, ACP, TUI, and leftovers."""

from __future__ import annotations

import asyncio
import importlib.metadata
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 1. VPS scripts & Dockerfile static checks
# ---------------------------------------------------------------------------


def test_vps_install_script_hardening():
    text = (REPO_ROOT / "scripts/vps/install.sh").read_text(encoding="utf-8")
    assert "--create-home" not in text
    assert ".[all]" not in text
    assert ".[vps,copilot]" in text
    assert "AJA_DATA_DIR=/opt/aja/.data" in text


def test_vps_aja_ctl_hardening():
    text = (REPO_ROOT / "scripts/vps/aja-ctl").read_text(encoding="utf-8")
    assert ".[all]" not in text
    assert ".[vps,copilot]" in text
    assert 'AJA_DATA_DIR="$INSTALL_DIR/.data"' in text
    # Both status and doctor pass AJA_DATA_DIR
    assert text.count('AJA_DATA_DIR="$INSTALL_DIR/.data"') >= 2


def test_vps_logrotate_uses_copytruncate_not_sighup():
    text = (REPO_ROOT / "scripts/vps/logrotate.aja").read_text(encoding="utf-8")
    assert "copytruncate" in text
    assert "SIGHUP" not in text
    assert "-s HUP" not in text


def test_dockerfile_wheel_glob_tightened():
    text = (REPO_ROOT / "docker/Dockerfile").read_text(encoding="utf-8")
    assert "aja-[0-9]*.whl | head -1" in text


# ---------------------------------------------------------------------------
# 2. Telegram MISSION_COMPLETED delivery & startup start_tail()
# ---------------------------------------------------------------------------


def test_tg_tail_events_handles_mission_completed_as_normal_and_history():
    from aja.gateway.tg_client import TelegramAdapter

    adapter = TelegramAdapter({"token": "fake"})
    adapter.is_running = True

    history_entries = []
    sent_notifications = []

    class FakeState:
        def append_history(self, chat_id, entry, limit):
            history_entries.append((chat_id, entry))

    adapter.gateway = SimpleNamespace(gateway_state=FakeState())

    async def fake_send_notification(chat_id, msg, importance="normal"):
        sent_notifications.append((chat_id, msg, importance))
        adapter.is_running = False

    adapter.send_notification = fake_send_notification
    adapter._should_emit_low_priority = lambda chat_id, msg: False  # would throttle low priority!

    async def _run():
        q = adapter._chat_queues.setdefault("42", asyncio.Queue(maxsize=10))
        q.put_nowait(
            {
                "kind": "MISSION_COMPLETED",
                "status": "OK",
                "message": "Morning briefing ready.",
                "target": "job-1",
            }
        )
        await adapter.tail_events("42")

    asyncio.run(_run())
    assert len(history_entries) == 1
    assert "Morning briefing ready." in history_entries[0][1]["text"]
    assert len(sent_notifications) == 1
    assert sent_notifications[0][2] == "normal"


def test_orchestrator_auto_starts_tail_for_allowed_users(monkeypatch):
    from aja.gateway import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "TELEGRAM_ALLOWED_USER_ID", "111, 222")
    monkeypatch.setattr(orch_mod, "MemoryTree", MagicMock)
    monkeypatch.setattr(orch_mod, "VectorMemory", MagicMock)
    monkeypatch.setattr(orch_mod, "BatonManager", MagicMock)
    monkeypatch.setattr(orch_mod, "GatewayState", MagicMock)
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: object())
    monkeypatch.setattr("aja.memory.secretary.get_aja_memory", MagicMock)

    started_tails = []

    class FakeTGAdapter:
        def __init__(self, token):
            self.token = token

        async def start(self, gw):
            pass

        def start_tail(self, chat_id):
            started_tails.append(chat_id)

        async def poll(self):
            if False:
                yield None

    monkeypatch.setattr(orch_mod, "TelegramAdapter", FakeTGAdapter)

    gw = orch_mod.UnifiedGateway()
    assert not hasattr(gw, "acp_bridge")

    asyncio.run(gw.run_telegram_gateway("dummy-token"))
    assert started_tails == ["111", "222"]
    assert {"111", "222"}.issubset(gw.active_telemetry_bridges)


def test_orchestrator_skips_start_tail_when_adapter_not_running(monkeypatch):
    from aja.gateway import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "TELEGRAM_ALLOWED_USER_ID", "111")
    monkeypatch.setattr(orch_mod, "MemoryTree", MagicMock)
    monkeypatch.setattr(orch_mod, "VectorMemory", MagicMock)
    monkeypatch.setattr(orch_mod, "BatonManager", MagicMock)
    monkeypatch.setattr(orch_mod, "GatewayState", MagicMock)
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: object())
    monkeypatch.setattr("aja.memory.secretary.get_aja_memory", MagicMock)

    started_tails = []

    class NotRunningTGAdapter:
        def __init__(self, token):
            self.token = token
            self.is_running = False

        async def start(self, gw):
            pass

        def start_tail(self, chat_id):
            started_tails.append(chat_id)

        async def poll(self):
            if False:
                yield None

    monkeypatch.setattr(orch_mod, "TelegramAdapter", NotRunningTGAdapter)

    gw = orch_mod.UnifiedGateway()
    asyncio.run(gw.run_telegram_gateway("dummy-token"))
    assert started_tails == []
    assert gw.active_telemetry_bridges == set()


# ---------------------------------------------------------------------------
# 3. Bridge /runtime/approvals, /runtime/approve, /runtime/deny
# ---------------------------------------------------------------------------


def test_bridge_approvals_snake_case_and_explicit_id(monkeypatch):
    from fastapi.testclient import TestClient
    from aja.api import bridge

    fake_rows = [
        {
            "approval_id": "appr-1234",
            "status": "pending",
            "description": "rm -rf /tmp/test",
            "created_at": "2026-01-01T00:00:00Z",
            "metadata_json": json.dumps(
                {
                    "risk_level": "CRITICAL",
                    "command_preview": "rm -rf /tmp/test",
                    "operator_reason": "destructive delete",
                    "requester_source": "Telegram",
                    "expires_at": "2026-01-01T00:10:00Z",
                }
            ),
        }
    ]

    class FakeMem:
        def list_approvals(self, statuses=None, limit=10):
            assert statuses == ["pending"]
            return fake_rows

    monkeypatch.setattr(bridge, "get_aja_memory", lambda: FakeMem())
    monkeypatch.setattr(
        bridge,
        "load_runtime_state",
        lambda: {
            "pendingApproval": {
                "id": "appr-fallback",
                "command": "echo fallback",
                "riskLevel": "HIGH",
                "requesterSource": "Dashboard",
            },
            "events": [],
            "tokenStats": None,
        },
    )
    app_calls = []

    async def fake_approve(req_id, user_id=None):
        app_calls.append(("approve", req_id))
        return {"ok": True, "message": f"approved {req_id}"}

    def fake_reject(req_id, user_id=None):
        app_calls.append(("deny", req_id))
        return {"ok": True, "message": f"denied {req_id}"}

    monkeypatch.setattr(bridge, "approve_runtime_approval", fake_approve)
    monkeypatch.setattr(bridge, "reject_runtime_approval", fake_reject)
    bridge.app.dependency_overrides[bridge.verify_token] = lambda: True
    try:
        client = TestClient(bridge.app)
        resp = client.get("/runtime/approvals")
        assert resp.status_code == 200
        body = resp.json()
        assert "approvals" in body
        assert "pending" in body
        item = body["approvals"][0]
        assert item["approval_id"] == "appr-1234"
        assert item["id"] == "appr-1234"
        assert item["risk_level"] == "CRITICAL"
        assert item["command_preview"] == "rm -rf /tmp/test"
        assert item["reason"] == "destructive delete"
        assert item["requester_source"] == "Telegram"
        assert item["expires_at"] == "2026-01-01T00:10:00Z"

        # Explicit id / approval_id bodies
        assert client.post("/runtime/approve", json={"id": "explicit-1"}).status_code == 200
        assert client.post("/runtime/deny", json={"approval_id": "explicit-2"}).status_code == 200
        # Zero-body fallback & empty object fallback
        assert client.post("/runtime/approve").status_code == 200
        assert client.post("/runtime/deny").status_code == 200
        assert client.post("/runtime/approve", json={}).status_code == 200
        # Malformed JSON / non-object / explicit invalid id MUST return 400 (never silently fallback)
        assert (
            client.post(
                "/runtime/approve",
                content=b'{"id": "truncated',
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert client.post("/runtime/approve", json=["not-a-dict"]).status_code == 400
        assert client.post("/runtime/approve", json={"id": ""}).status_code == 400
        assert client.post("/runtime/deny", json={"approval_id": 123}).status_code == 400
        assert app_calls == [
            ("approve", "explicit-1"),
            ("deny", "explicit-2"),
            ("approve", "appr-fallback"),
            ("deny", "appr-fallback"),
            ("approve", "appr-fallback"),
        ]
    finally:
        bridge.app.dependency_overrides.pop(bridge.verify_token, None)


def test_bridge_approvals_camelcase_fallback_and_limit(monkeypatch):
    from fastapi.testclient import TestClient
    from aja.api import bridge

    seen_limits = []

    class EmptyMem:
        def list_approvals(self, statuses=None, limit=10):
            seen_limits.append(limit)
            return []

    monkeypatch.setattr(bridge, "get_aja_memory", lambda: EmptyMem())
    monkeypatch.setattr(
        bridge,
        "load_runtime_state",
        lambda: {
            "pendingApproval": {
                "id": "appr-camel",
                "command": "git pull",
                "commandPreview": "git pull --ff-only",
                "operatorReason": "Sync repo",
                "riskLevel": "medium",
                "level": "MEDIUM",
                "requesterSource": "Telegram",
                "expiresAt": "2026-01-01T00:10:00Z",
            },
            "events": [],
            "tokenStats": None,
        },
    )
    bridge.app.dependency_overrides[bridge.verify_token] = lambda: True
    try:
        client = TestClient(bridge.app)
        resp = client.get("/runtime/approvals")
        assert resp.status_code == 200
        assert seen_limits == [100]
        item = resp.json()["approvals"][0]
        assert item["risk_level"] == "medium"
        assert item["command_preview"] == "git pull --ff-only"
        assert item["reason"] == "Sync repo"
    finally:
        bridge.app.dependency_overrides.pop(bridge.verify_token, None)


# ---------------------------------------------------------------------------
# 4. CLI `aja eval` subcommands, space/= flags, --session, default gate
# ---------------------------------------------------------------------------


def test_cli_eval_dispatch_variants(monkeypatch):
    from aja.cli.registry import CommandRegistry
    from aja.cli.commands import eval_cmd

    calls = []
    monkeypatch.setattr(eval_cmd, "cmd_eval", lambda **kw: calls.append(kw))

    reg = CommandRegistry()
    reg.dispatch(["eval", "run", "clean_run", "--session", "sess-42"])
    reg.dispatch(["eval", "run", "clean_run", "--mission=m-99"])
    reg.dispatch(["eval", "--mode=gate"])
    reg.dispatch(["eval", "gate", "--baseline", "custom.json"])
    reg.dispatch(["eval", "list"])
    reg.dispatch(["eval"])

    assert calls == [
        {"mode": "run", "case": "clean_run", "mission_id": None, "session_id": "sess-42"},
        {"mode": "run", "case": "clean_run", "mission_id": "m-99", "session_id": None},
        {"mode": "gate", "baseline": None},
        {"mode": "gate", "baseline": "custom.json"},
        {"mode": "list"},
        {"mode": "list"},
    ]


def test_cmd_eval_wires_session_id_to_run_case(monkeypatch):
    from aja.cli.commands import eval_cmd
    from aja.evals import runner
    from aja.evals.scoring import EvalResult

    captured = {}

    def fake_run_case(case, mission_id=None, session_id=None):
        captured["case"] = case
        captured["mission_id"] = mission_id
        captured["session_id"] = session_id
        return EvalResult(name="clean_run", passed=True, score=1.0, failures=[])

    monkeypatch.setattr(runner, "run_case", fake_run_case)
    eval_cmd.cmd_eval(mode="run", case="clean_run", session_id="replay-123")
    assert captured == {
        "case": "clean_run",
        "mission_id": None,
        "session_id": "replay-123",
    }

    with pytest.raises(SystemExit) as exc:
        eval_cmd.cmd_eval(mode="bogus")
    assert exc.value.code == 2


def test_cli_eval_rejects_missing_or_empty_flag_values():
    from aja.cli.registry import CommandRegistry

    reg = CommandRegistry()
    for argv in (
        ["eval", "--mission", "--session", "s1"],
        ["eval", "--baseline="],
        ["eval", "--mode"],
    ):
        with pytest.raises(SystemExit) as exc:
            reg.dispatch(argv)
        assert exc.value.code == 2


# ---------------------------------------------------------------------------
# 5. ACP server polish & api/acp.py removal
# ---------------------------------------------------------------------------


def test_api_acp_module_removed():
    assert not (REPO_ROOT / "libs/aja-core/aja/api/acp.py").exists()


def test_acp_version_workspace_content_blocks_and_streaming(monkeypatch):
    from aja.acp.server import ACPServer, _extract_prompt_text, _resolve_workspace_root

    assert _extract_prompt_text("hi") == "hi"
    assert _extract_prompt_text(
        [
            {"type": "text", "text": "line 1"},
            {"type": "image", "data": "..."},
            {"type": "resource", "resource": {"text": "embedded"}},
            {"type": "text", "text": "line 2"},
        ]
    ) == "line 1\nembedded\nline 2"
    assert _resolve_workspace_root([{"uri": "file:///C:/repo/proj"}]) == "C:/repo/proj"
    assert _resolve_workspace_root([{"uri": "file:///workspace/app"}]) == "/workspace/app"

    expected_version = importlib.metadata.version("aja")
    out_buf = io.StringIO()
    server = ACPServer(
        out_stream=out_buf,
        gateway=object(),
        tools_registry=object(),
        executor=object(),
        dry_run=True,
    )

    init_resp = asyncio.run(
        server.handle_message(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
    )
    assert init_resp["result"]["agentInfo"]["version"] == expected_version

    seen_kwargs = {}

    async def fake_direct_loop(prompt, **kwargs):
        seen_kwargs["prompt"] = prompt
        seen_kwargs.update(kwargs)
        hooks = kwargs["hooks"]
        hooks.on_step_start(1, "Inspecting files")
        hooks.on_thinking("Need to read README", "Reasoning")
        hooks.on_tool_result({"name": "read_file", "success": False})
        hooks.on_delta("")
        hooks.on_delta("Done!")
        kwargs["session_history"].append({"role": "assistant", "content": "Done!"})
        return {"status": "completed", "verified": True, "turns": 1}

    monkeypatch.setattr("aja.orchestration.direct_loop.run_direct_loop", fake_direct_loop)

    async def _run():
        s_resp = await server.handle_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"workspaceFolders": [{"uri": "file:///workspace/demo"}]},
                }
            )
        )
        sid = s_resp["result"]["sessionId"]
        p_resp = await server.handle_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": sid,
                        "prompt": [{"type": "text", "text": "Explain repo"}],
                    },
                }
            )
        )
        return sid, p_resp

    sid, p_resp = asyncio.run(_run())
    assert seen_kwargs["prompt"] == "Explain repo"
    assert seen_kwargs["workspace_root"] == "/workspace/demo"
    assert p_resp["result"]["response"] == "Done!"

    updates = [
        json.loads(line)["params"]
        for line in out_buf.getvalue().splitlines()
        if line.strip()
    ]
    assert all({"sessionId", "state", "message"}.issubset(u.keys()) for u in updates)
    update_types = {u.get("type") for u in updates if u.get("type")}
    assert {"step_start", "thinking", "tool_result", "delta"}.issubset(update_types)
    assert all(u["sessionId"] == sid for u in updates)
    tool_updates = [u for u in updates if u.get("type") == "tool_result"]
    assert tool_updates and "failed" in tool_updates[0]["message"]
    delta_updates = [u for u in updates if u.get("type") == "delta"]
    assert [u["delta"] for u in delta_updates] == ["Done!"]


# ---------------------------------------------------------------------------
# 6. TUI slash commands (/mcp, /local, /briefing, /reminders; /vault absent)
# ---------------------------------------------------------------------------


def test_tui_new_slash_commands_dispatch(monkeypatch):
    from aja.interface.tui_app import AJATuiApp
    from aja.interface.tui_widgets.helpers import SLASH_COMMANDS

    for cmd in ("/mcp", "/local", "/briefing", "/reminders"):
        assert cmd in SLASH_COMMANDS
    assert "/vault" not in SLASH_COMMANDS

    fake_mcp = SimpleNamespace(
        tools={"t1": object()},
        get_status=lambda: [{"server_id": "gh", "connected": True, "tool_count": 1}],
    )
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mcp)
    monkeypatch.setattr(
        "aja.models.local_manager.LocalModelManager.probe_engines",
        lambda: {"ollama": SimpleNamespace(running=False)},
    )
    monkeypatch.setattr(
        "aja.models.local_manager.LocalModelManager.get_active_model",
        lambda: {"mode": "hybrid", "active_model": "copilot:gpt-4.1"},
    )
    monkeypatch.setattr("aja.assistant.briefing.compose_briefing", lambda include_news=True: "All clear.")

    class FakeScheduler:
        def list_jobs(self):
            return [{"job_id": "r1", "goal": "Standup", "status": "scheduled", "schedule_expr": "0 9 * * *"}]

    monkeypatch.setattr("aja.scheduler.cron_scheduler.CronScheduler", FakeScheduler)

    async def _run():
        app = AJATuiApp()
        async with app.run_test(size=(120, 32)):
            messages = []
            orig = app.conversation_viewport.add_system_message

            def capture(msg):
                messages.append(msg)
                return orig(msg)

            app.conversation_viewport.add_system_message = capture
            for cmd in ("/mcp", "/local", "/briefing", "/reminders"):
                assert await app.execute_slash_command(cmd) is True
            return messages

    msgs = asyncio.run(_run())
    joined = "\n".join(msgs)
    assert "gh" in joined
    assert "ollama" in joined
    assert "All clear." in joined
    assert "Standup" in joined


# ---------------------------------------------------------------------------
# 7. critic.py mock removal & strategy_store.py cleanup
# ---------------------------------------------------------------------------


def test_critic_no_fake_mock_fallback_on_import_error(monkeypatch):
    import builtins
    from aja.decision.critic import llm_critique
    from aja.planning.models import PlanGraph, PlanNode

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "aja.llm":
            raise ImportError("no llm")
        return real_import(name, *args, **kwargs)

    plan = PlanGraph(goal="test", nodes=[PlanNode(id="n1", task="do x")])
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match="no llm"):
        llm_critique(plan, state={})


def test_strategy_store_defaults_and_clean_imports():
    import inspect
    from aja.learning import strategy_store as mod

    source = inspect.getsource(mod)
    assert "from aja.config import DATA_DIR" not in source
    assert "from aja.llm import get_gateway_for_model" not in source
    assert "dummy latency" not in source
    sig = inspect.signature(mod.StrategyStore.update_strategy)
    assert sig.parameters["latency"].default == 0.0
