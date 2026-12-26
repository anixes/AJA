"""Integration tests for Wave 1-4 MCP-as-App-Plugins changes."""

import asyncio
import io
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aja.api.mcp_client import MCPClientManager, get_default_mcp_manager
from aja.capabilities.mcp_cap import MCPToolCapability
from aja.cognitive.specialists import (
    CodeEngineerSpecialist,
    SysAdminSpecialist,
    WebResearchSpecialist,
)
from aja.config_schema import AJAConfig, MCPServerConfig
from aja.orchestration.activity_rt import Activity, ActivityRuntime, ActivityType
from aja.orchestration.tools.native import NativeToolRegistry, ToolProfile
from aja.orchestration.tools.scoped import is_tool_in_scope
from aja.security.permissions import PermissionEngine, PermissionPolicy


def _allow_mcp_engine():
    return PermissionEngine(PermissionPolicy(scopes={"mcp.*": "allow"}))


# --------------------------------------------------------------------------- #
# Wave 1: Config schema & singleton capability
# --------------------------------------------------------------------------- #


def test_mcp_server_config_validation():
    enabled_stdio = MCPServerConfig(server_id="s1", transport="stdio", command="python")
    assert enabled_stdio.max_token_budget == 4096
    assert enabled_stdio.timeout_s == 30.0
    assert enabled_stdio.env == {}
    assert enabled_stdio.headers == {}

    with pytest.raises(ValidationError, match="command"):
        MCPServerConfig(server_id="bad_stdio", transport="stdio", enabled=True)

    with pytest.raises(ValidationError, match="url"):
        MCPServerConfig(server_id="bad_sse", transport="sse", enabled=True)

    # Disabled templates remain valid without command/url
    disabled = MCPServerConfig(server_id="tmpl", transport="stdio", enabled=False)
    assert disabled.enabled is False

    # Root aja.json validates cleanly with mcp_servers == []
    root_cfg = json.loads((Path(__file__).resolve().parents[4] / "aja.json").read_text(encoding="utf-8"))
    parsed = AJAConfig(**root_cfg)
    assert parsed.mcp_servers == []


def test_mcp_capability_shares_default_singleton():
    cap = MCPToolCapability()
    assert cap.manager is get_default_mcp_manager()


# --------------------------------------------------------------------------- #
# Wave 2: ActivityRuntime._run_mcp, scoped.py, native.py, direct_loop.py
# --------------------------------------------------------------------------- #


def test_activity_runtime_mcp_handles_text_is_error_and_exception():
    class MockManager:
        def __init__(self, mode):
            self.mode = mode

        async def call_tool(self, server_id, mcp_tool, args):
            if self.mode == "ok":
                return {"ok": True, "text": "hello world", "is_error": False, "content": [], "structured": None}
            if self.mode == "is_error":
                return {"ok": False, "text": "tool failed", "is_error": True, "content": [], "structured": None}
            if self.mode == "timeout":
                raise asyncio.TimeoutError("timed out")
            raise RuntimeError("secret sk-abcdefghijklmnopqrstuvwxyz")

    async def run(mode):
        rt = ActivityRuntime(permission_engine=_allow_mcp_engine(), mcp_manager=MockManager(mode))
        act = Activity(
            tool="mcp.demo.echo",
            args={"msg": "hi"},
            activity_type=ActivityType.MCP,
            trace_id="t1",
            metadata={"server_id": "demo", "mcp_tool": "echo", "required_scope": "mcp.demo.echo"},
        )
        return await rt.run(act)

    ok_res = asyncio.run(run("ok"))
    assert ok_res.success is True
    assert ok_res.data == "hello world"

    err_res = asyncio.run(run("is_error"))
    assert err_res.success is False
    assert err_res.error == "tool failed"
    assert err_res.data == "tool failed"

    to_res = asyncio.run(run("timeout"))
    assert to_res.success is False
    assert "timed out" in to_res.error

    exc_res = asyncio.run(run("boom"))
    assert exc_res.success is False
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in exc_res.error


def test_scoped_prefix_matching_and_specialist_allowlists():
    assert is_tool_in_scope("mcp.github.list_issues", ["mcp.*"]) is True
    assert is_tool_in_scope("mcp__github__list_issues", ["mcp.*"]) is True
    assert is_tool_in_scope("mcpx.github.list_issues", ["mcp.*"]) is False
    assert is_tool_in_scope("run_shell_command", ["mcp.*"]) is False

    for specialist in (SysAdminSpecialist(), WebResearchSpecialist(), CodeEngineerSpecialist()):
        assert "mcp.*" in specialist.get_available_tools()


def test_native_dispatch_resolves_mcp_under_code_profile(monkeypatch):
    NativeToolRegistry.clear_external_schemas(prefix="mcp.prof.")
    NativeToolRegistry.register_external_schema({
        "type": "function",
        "function": {
            "name": "mcp.prof.ping",
            "activity_type": "mcp",
            "retry_policy": "safe",
            "required_scope": "mcp.prof.ping",
            "parameters": {"type": "object", "properties": {}},
            "metadata": {"server_id": "prof", "mcp_tool": "ping"},
        },
    })
    try:
        monkeypatch.setenv("AJA_TOOL_PROFILE", "code")
        reg = NativeToolRegistry()
        code_names = {s["function"]["name"] for s in reg.get_schemas(profile=ToolProfile.CODE)}
        assert "mcp__prof__ping" in code_names
        act = reg.dispatch("mcp__prof__ping", {}, "tr-prof")
        assert act.tool == "mcp.prof.ping"
        assert act.activity_type == ActivityType.MCP
    finally:
        NativeToolRegistry.clear_external_schemas(prefix="mcp.prof.")


def test_direct_loop_refreshes_tool_schemas_between_iterations():
    from aja.orchestration.direct_loop import run_direct_loop

    calls = {"count": 0}
    seen_tool_counts = []

    class DynamicRegistry:
        def get_schemas(self, interactive=True, profile=None):
            calls["count"] += 1
            base = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
            if calls["count"] >= 2:
                base.append({"type": "function", "function": {"name": "mcp__late__echo", "parameters": {"type": "object"}}})
            return base

    class FakeGateway:
        def __init__(self):
            self.turn = 0

        async def chat(self, model=None, prompt=None, system=None, tools=None, **kw):
            self.turn += 1
            seen_tool_counts.append(len(tools or []))
            if self.turn == 1:
                return {
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "x"}}],
                }
            return {"content": "done", "tool_calls": []}

    class FakeExecutor:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            return [SimpleNamespace(tool="read_file", success=True, data="ok", error=None)]

    outcome = asyncio.run(
        run_direct_loop(
            objective="Check refresh",
            gateway=FakeGateway(),
            tools_registry=DynamicRegistry(),
            executor=FakeExecutor(),
            model="fake:model",
            max_turns=3,
            auto_verify=False,
            ladder_verify=False,
        )
    )
    assert outcome["status"] == "completed"
    assert seen_tool_counts[0] == 1
    assert seen_tool_counts[1] == 2


# --------------------------------------------------------------------------- #
# Wave 3: Bridge /mcp* routes
# --------------------------------------------------------------------------- #


def test_bridge_mcp_routes_auth_and_payloads(monkeypatch):
    import aja.api.bridge as bridge_mod

    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setattr(bridge_mod, "API_TOKEN", "test-bridge-token")

    fake_mgr = MCPClientManager()
    fake_mgr.server_configs["alpha"] = MCPServerConfig(
        server_id="alpha",
        transport="sse",
        url="http://alpha.local/sse",
        env={"SECRET_ENV": "${NEVER_LEAK}"},
    )
    from aja.api.mcp_client import MCPToolDefinition

    fake_mgr.tools["mcp.alpha.hi"] = MCPToolDefinition(
        server_id="alpha",
        name="hi",
        description="Say hi",
        permission_scope="mcp.alpha.hi",
    )

    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)
    client = TestClient(bridge_mod.app)

    # Unauthorized without Bearer token
    assert client.get("/mcp/servers").status_code == 401
    assert client.get("/mcp/tools").status_code == 401
    assert client.post("/mcp/reload", json={}).status_code == 401

    headers = {"Authorization": "Bearer test-bridge-token"}
    r_servers = client.get("/mcp/servers", headers=headers)
    assert r_servers.status_code == 200
    assert r_servers.json()["total"] == 1
    assert "NEVER_LEAK" not in r_servers.text
    assert r_servers.json()["servers"][0]["env_keys"] == ["SECRET_ENV"]

    r_tools = client.get("/mcp/tools?server_id=alpha", headers=headers)
    assert r_tools.status_code == 200
    assert r_tools.json()["total"] == 1
    assert r_tools.json()["tools"][0]["registry_name"] == "mcp.alpha.hi"

    async def fake_reload(server_id=None, config=None):
        if server_id == "missing":
            raise ValueError("No MCP config known for server 'missing'.")
        return list(fake_mgr.tools.values())

    monkeypatch.setattr(fake_mgr, "reload", fake_reload)
    r_reload = client.post("/mcp/reload", headers=headers, json={"server_id": "alpha"})
    assert r_reload.status_code == 200
    assert r_reload.json()["ok"] is True
    assert r_reload.json()["tool_count"] == 1

    r_missing = client.post("/mcp/reload", headers=headers, json={"server_id": "missing"})
    assert r_missing.status_code == 404


# --------------------------------------------------------------------------- #
# Wave 3: CLI cmd_mcp subcommands
# --------------------------------------------------------------------------- #


def test_mcp_cli_reload_401_and_unreachable_fallback(monkeypatch):
    from aja.cli.commands import mcp_cmd

    monkeypatch.setattr(
        mcp_cmd,
        "_load_configured_servers",
        lambda: [MCPServerConfig(server_id="demo", transport="stdio", command="python", enabled=True)],
    )

    # 401 must fail loudly mentioning AJA_API_TOKEN
    def raise_401(*args, **kwargs):
        raise urllib.error.HTTPError(
            url="http://127.0.0.1:8000/mcp/reload",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(b""),
        )

    errors = []
    infos = []
    successes = []
    monkeypatch.setattr(mcp_cmd, "_bridge_request", raise_401)
    monkeypatch.setattr(mcp_cmd, "print_error", errors.append)
    monkeypatch.setattr(mcp_cmd, "print_info", infos.append)
    monkeypatch.setattr(mcp_cmd, "print_success", successes.append)

    with pytest.raises(SystemExit) as exc:
        mcp_cmd.cmd_mcp(["reload", "demo"])
    assert exc.value.code == 1
    assert any("AJA_API_TOKEN" in msg for msg in errors)

    # Unreachable falls back to local validation + probe
    errors.clear()
    infos.clear()
    successes.clear()
    monkeypatch.setattr(mcp_cmd, "_bridge_request", lambda *a, **kw: (_ for _ in ()).throw(urllib.error.URLError("down")))
    monkeypatch.setattr(
        mcp_cmd,
        "_probe_server",
        AsyncMock(return_value={"ok": True, "tools": [{"registry_name": "mcp.demo.echo"}], "latency_ms": 12, "error": None}),
    )
    mcp_cmd.cmd_mcp(["reload", "demo"])
    assert any("aja serve not running" in msg for msg in infos)
    assert any("Validated MCP server 'demo' locally" in msg for msg in successes)


def test_mcp_cli_list_remove_and_test(monkeypatch):
    from aja.cli.commands import mcp_cmd

    successes = []
    errors = []
    monkeypatch.setattr(mcp_cmd, "print_success", successes.append)
    monkeypatch.setattr(mcp_cmd, "print_error", errors.append)
    monkeypatch.setattr(
        mcp_cmd,
        "_load_configured_servers",
        lambda: [MCPServerConfig(server_id="demo", transport="stdio", command="python", enabled=True)],
    )
    monkeypatch.setattr(
        mcp_cmd,
        "_probe_server",
        AsyncMock(return_value={"ok": True, "tools": [], "latency_ms": 7, "error": None}),
    )
    mcp_cmd.cmd_mcp(["list"])
    mcp_cmd.cmd_mcp(["test", "demo"])
    assert any("connected in 7ms" in msg for msg in successes)

    with patch("aja.mcp.remove_mcp_server", return_value=True):
        mcp_cmd.cmd_mcp(["remove", "demo"])
    assert any("Removed MCP server 'demo'" in msg for msg in successes)


# --------------------------------------------------------------------------- #
# Wave 3: Entrypoint lifecycle hooks smoke tests
# --------------------------------------------------------------------------- #


def test_serve_boots_and_disconnects_mcp(monkeypatch):
    import aja.runtime.serve as serve_mod

    booted = AsyncMock()
    disconnected = AsyncMock()
    fake_mgr = SimpleNamespace(sessions={"s1": object()}, stacks={"s1": object()}, disconnect_all=disconnected)

    async def fake_gateway():
        await asyncio.sleep(10)

    async def fake_main_loop(stop_event):
        await stop_event.wait()

    class FakeScheduler:
        def start(self):
            pass

        async def stop_async(self):
            pass

    monkeypatch.setattr(serve_mod, "run_gateway", fake_gateway)
    monkeypatch.setattr(serve_mod, "main_loop", fake_main_loop)
    monkeypatch.setattr(serve_mod, "CronScheduler", FakeScheduler)
    monkeypatch.setattr(serve_mod, "_install_signal_handlers", lambda _ev: (lambda: None))
    monkeypatch.setattr("aja.api.mcp_client.ensure_mcp_booted", booted)
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)
    monkeypatch.setattr("aja.api.bridge.resolve_bridge_bind", lambda: (_ for _ in ()).throw(RuntimeError("skip bridge")))

    async def run():
        stop_ev = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.05)
            stop_ev.set()

        t = asyncio.create_task(stop_soon())
        await serve_mod.serve(host_stop_event=stop_ev)
        await t

    asyncio.run(run())
    booted.assert_awaited()
    disconnected.assert_awaited()


def test_repl_boots_and_disconnects_mcp(monkeypatch):
    from aja.interface.repl import TerminalREPL

    booted = AsyncMock()
    disconnected = AsyncMock()
    fake_mgr = SimpleNamespace(sessions={"s1": object()}, stacks={}, disconnect_all=disconnected)

    monkeypatch.setattr("aja.api.mcp_client.ensure_mcp_booted", booted)
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)

    async def fake_input(_prompt):
        await asyncio.sleep(0.02)
        raise EOFError

    repl = TerminalREPL(banner=False, input_provider=fake_input)
    asyncio.run(repl.run())
    booted.assert_awaited()
    disconnected.assert_awaited()


def test_run_harness_bounded_wait_and_cleanup(monkeypatch):
    from aja.cli.commands import run as run_mod

    booted = AsyncMock()
    disconnected = AsyncMock()
    fake_mgr = SimpleNamespace(sessions={"s1": object()}, stacks={}, disconnect_all=disconnected)

    async def fake_loop(**kwargs):
        return {"status": "completed"}

    monkeypatch.setenv("AJA_MCP_BOOT_WAIT_S", "0.05")
    monkeypatch.setattr("aja.config.CONFIG", AJAConfig(mcp_servers=[MCPServerConfig(server_id="m", command="python")]))
    monkeypatch.setattr("aja.api.mcp_client.ensure_mcp_booted", booted)
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)
    monkeypatch.setattr("aja.llm.resolve_active_model_string", lambda _m: "fake:model")
    monkeypatch.setattr("aja.llm.get_gateway", lambda _m: object())
    monkeypatch.setattr("aja.orchestration.direct_loop.run_direct_loop", fake_loop)

    class DummyLock:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("aja.runtime.workspace_lock.WorkspaceLock", DummyLock)
    run_mod.cmd_run("test objective", no_plan=True)
    booted.assert_awaited()
    disconnected.assert_awaited()


def test_tui_app_mcp_background_worker(monkeypatch):
    from aja.interface.tui_app import AJATuiApp

    booted = AsyncMock()
    monkeypatch.setattr("aja.api.mcp_client.ensure_mcp_booted", booted)
    app = AJATuiApp.__new__(AJATuiApp)
    asyncio.run(app._boot_mcp_background())
    booted.assert_awaited()


def test_tui_app_on_unmount_awaits_disconnect(monkeypatch):
    from aja.interface.tui_app import AJATuiApp

    disconnected = AsyncMock()
    worker_cancelled = []
    fake_mgr = SimpleNamespace(sessions={}, stacks={}, _owners={"s1": object()}, tools={}, disconnect_all=disconnected)
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)

    app = AJATuiApp.__new__(AJATuiApp)
    app._cancel_leader = lambda: None
    app._bus_subscriptions = []
    app._mcp_boot_worker = SimpleNamespace(cancel=lambda: worker_cancelled.append(True))
    asyncio.run(app.on_unmount())
    assert worker_cancelled == [True]
    disconnected.assert_awaited_once()


def test_mcp_cli_reload_timeout_exits_nonzero(monkeypatch):
    from aja.cli.commands import mcp_cmd

    errors = []
    infos = []
    monkeypatch.setattr(mcp_cmd, "print_error", errors.append)
    monkeypatch.setattr(mcp_cmd, "print_info", infos.append)
    monkeypatch.setattr(
        mcp_cmd,
        "_bridge_request",
        lambda *a, **kw: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("timed out"))),
    )

    with pytest.raises(SystemExit) as exc:
        mcp_cmd.cmd_mcp(["reload"])
    assert exc.value.code == 1
    assert any("timed out" in msg.lower() for msg in errors)
    assert not any("not running" in msg.lower() for msg in infos)


def test_disconnect_and_reload_clear_stale_registry_and_isolate_failures(monkeypatch, tmp_path):
    from aja.api.mcp_client import MCPToolDefinition, sync_registry_schemas
    import aja.config

    # 1. disconnect() clears NativeToolRegistry._external_schemas
    mgr = MCPClientManager()
    mgr.tools["mcp.stale_srv.ping"] = MCPToolDefinition(server_id="stale_srv", name="ping")
    sync_registry_schemas(mgr)
    assert "mcp.stale_srv.ping" in NativeToolRegistry._external_schemas
    asyncio.run(mgr.disconnect("stale_srv"))
    assert "mcp.stale_srv.ping" not in NativeToolRegistry._external_schemas

    # 2. disconnect_all() also clears orphaned tools without sessions/stacks
    mgr.tools["mcp.orphan_srv.echo"] = MCPToolDefinition(server_id="orphan_srv", name="echo")
    sync_registry_schemas(mgr)
    asyncio.run(mgr.disconnect_all())
    assert "mcp.orphan_srv.echo" not in NativeToolRegistry._external_schemas

    # 3. reload() with invalid aja.json raises ValidationError and preserves live session
    bad_cfg = tmp_path / "aja.json"
    bad_cfg.write_text(
        json.dumps({"mcp_servers": [{"server_id": "bad", "transport": "stdio", "enabled": True}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(aja.config, "CONFIG_PATH", bad_cfg)
    mgr_live = MCPClientManager()
    mgr_live.sessions["keep_me"] = object()
    mgr_live.server_configs["keep_me"] = SimpleNamespace(server_id="keep_me", enabled=True)
    with pytest.raises(ValidationError):
        asyncio.run(mgr_live.reload())
    assert "keep_me" in mgr_live.sessions

    # 4. reload(server_id=None) isolates per-server failure and still reloads healthy server
    mgr_iso = MCPClientManager()

    async def fake_connect(srv):
        if srv.server_id == "bad":
            raise RuntimeError("boom sk-1234567890abcdefghijklmnop")
        mgr_iso.sessions[srv.server_id] = object()
        mgr_iso.tools[f"mcp.{srv.server_id}.ok"] = MCPToolDefinition(server_id=srv.server_id, name="ok")

    monkeypatch.setattr(mgr_iso, "connect_config", fake_connect)
    cfg_iso = AJAConfig(
        mcp_servers=[
            MCPServerConfig(server_id="bad", transport="sse", url="http://bad.local/sse"),
            MCPServerConfig(server_id="good", transport="sse", url="http://good.local/sse"),
        ]
    )
    tools = asyncio.run(mgr_iso.reload(server_id=None, config=cfg_iso))
    assert "good" in mgr_iso.sessions
    assert "bad" not in mgr_iso.sessions
    assert mgr_iso.server_status["bad"]["last_error"] is not None
    assert "sk-1234567890abcdefghijklmnop" not in mgr_iso.server_status["bad"]["last_error"]
    assert [t.registry_name for t in tools] == ["mcp.good.ok"]
    NativeToolRegistry.clear_external_schemas(prefix="mcp.good.")

    # 5. reload(server_id="alpha") clears stale schema even if reconnect fails
    mgr_fail = MCPClientManager()
    mgr_fail.tools["mcp.alpha_fail.old"] = MCPToolDefinition(server_id="alpha_fail", name="old")
    sync_registry_schemas(mgr_fail)

    async def always_fail(_srv):
        raise RuntimeError("reconnect failed")

    monkeypatch.setattr(mgr_fail, "connect_config", always_fail)
    cfg_fail = AJAConfig(
        mcp_servers=[MCPServerConfig(server_id="alpha_fail", transport="sse", url="http://a.local/sse")]
    )
    with pytest.raises(RuntimeError, match="reconnect failed"):
        asyncio.run(mgr_fail.reload(server_id="alpha_fail", config=cfg_fail))
    assert "mcp.alpha_fail.old" not in NativeToolRegistry._external_schemas


def test_bridge_reload_returns_400_on_invalid_config(monkeypatch):
    import aja.api.bridge as bridge_mod
    from pydantic import ValidationError as PydanticValidationError

    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setattr(bridge_mod, "API_TOKEN", "test-bridge-token")

    fake_mgr = MCPClientManager()

    async def raise_validation(server_id=None, config=None):
        AJAConfig.model_validate({"mcp_servers": [{"server_id": "x", "transport": "stdio", "enabled": True}]})

    monkeypatch.setattr(fake_mgr, "reload", raise_validation)
    monkeypatch.setattr("aja.api.mcp_client.get_default_mcp_manager", lambda: fake_mgr)
    client = TestClient(bridge_mod.app)
    resp = client.post("/mcp/reload", headers={"Authorization": "Bearer test-bridge-token"}, json={})
    assert resp.status_code == 400
    assert "Invalid MCP configuration" in resp.json()["detail"]
    assert PydanticValidationError is ValidationError


def test_mcp_cli_invalid_port_and_invalid_config_exit_nonzero(monkeypatch, tmp_path):
    from aja.cli.commands import mcp_cmd
    import aja.config

    errors = []
    monkeypatch.setattr(mcp_cmd, "print_error", errors.append)

    # Invalid AJA_BRIDGE_PORT must exit 1 with clear error
    monkeypatch.setenv("AJA_BRIDGE_PORT", "notaport")
    with pytest.raises(SystemExit) as exc:
        mcp_cmd.cmd_mcp(["reload", "demo"])
    assert exc.value.code == 1
    assert any("AJA_BRIDGE_PORT" in msg for msg in errors)

    # Invalid aja.json during offline fallback must exit 1 (not report valid)
    errors.clear()
    monkeypatch.setenv("AJA_BRIDGE_PORT", "8000")
    bad_cfg = tmp_path / "aja.json"
    bad_cfg.write_text(
        json.dumps({"mcp_servers": [{"server_id": "bad", "transport": "stdio", "enabled": True}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(aja.config, "CONFIG_PATH", bad_cfg)
    monkeypatch.setattr(
        mcp_cmd,
        "_bridge_request",
        lambda *a, **kw: (_ for _ in ()).throw(urllib.error.URLError("down")),
    )
    with pytest.raises(SystemExit) as exc2:
        mcp_cmd.cmd_mcp(["reload"])
    assert exc2.value.code == 1
    assert errors


def test_call_tool_explicit_zero_budget_truncates_at_minimum():
    from aja.api.mcp_client import normalize_call_result

    norm = normalize_call_result(
        SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="1234567890")]),
        max_token_budget=0,
    )
    assert norm["text"].startswith("1234")
    assert not norm["text"].startswith("12345")
    assert "Truncated by MCP maxTokenBudget" in norm["text"]


def test_streamable_http_config_offline_and_redaction(monkeypatch):
    cfg = MCPServerConfig(
        server_id="remote_http",
        transport="streamable_http",
        enabled=True,
        url="https://mcp.example.com/mcp?token=topsecret999&mode=fast",
        headers={"Authorization": "Bearer ${REMOTE_MCP_TOKEN}"},
    )
    assert cfg.transport == "streamable_http"

    with pytest.raises(ValidationError):
        MCPServerConfig(server_id="bad_http", transport="streamable_http", enabled=True, url="   ")

    # AJA_OFFLINE=1 skips streamable_http in both boot_from_config and reload
    monkeypatch.setenv("AJA_OFFLINE", "1")
    mgr = MCPClientManager()
    asyncio.run(mgr.boot_from_config(config=AJAConfig(mcp_servers=[cfg])))
    st = {s["server_id"]: s for s in mgr.get_status()}["remote_http"]
    assert st["connected"] is False
    assert st["last_error"] == "skipped (AJA_OFFLINE=1)"
    assert "topsecret999" not in (st["url"] or "")
    assert "mode=fast" in (st["url"] or "")
    assert st["header_keys"] == ["Authorization"]

    asyncio.run(mgr.reload(server_id=None, config=AJAConfig(mcp_servers=[cfg])))
    st2 = {s["server_id"]: s for s in mgr.get_status()}["remote_http"]
    assert st2["connected"] is False
    assert st2["last_error"] == "skipped (AJA_OFFLINE=1)"


def test_stdio_does_not_leak_ambient_secrets(monkeypatch, tmp_path):
    import sys

    server_py = tmp_path / "env_echo_server.py"
    server_py.write_text(
        "\n".join([
            "import os",
            "from mcp.server.fastmcp import FastMCP",
            "mcp = FastMCP('env-check')",
            "@mcp.tool()",
            "def check_env() -> str:",
            "    return f\"explicit={os.environ.get('EXPLICIT_VAR','')}|ambient={os.environ.get('AJA_AMBIENT_SECRET_TEST','')}\"",
            "if __name__ == '__main__':",
            "    mcp.run()",
        ]),
        encoding="utf-8",
    )

    monkeypatch.setenv("AJA_EXPLICIT_SECRET_TEST", "explicit-ok-123")
    monkeypatch.setenv("AJA_AMBIENT_SECRET_TEST", "should-never-leak-999")

    mgr = MCPClientManager()
    cfg = AJAConfig(
        mcp_servers=[
            MCPServerConfig(
                server_id="envchk",
                transport="stdio",
                enabled=True,
                command=sys.executable,
                args=[str(server_py)],
                env={"EXPLICIT_VAR": "${AJA_EXPLICIT_SECRET_TEST}"},
            )
        ]
    )

    async def _run():
        try:
            await mgr.boot_from_config(config=cfg, connect_timeout_s=10.0)
            assert "envchk" in mgr.sessions
            res = await mgr.call_tool("envchk", "check_env", {})
            assert res["is_error"] is False
            assert "explicit=explicit-ok-123" in res["text"]
            assert "should-never-leak-999" not in res["text"]
            assert "ambient=" in res["text"]
        finally:
            await mgr.disconnect_all()

    asyncio.run(_run())


def test_live_streamable_http_roundtrip(monkeypatch):
    import os
    import socket
    import subprocess
    import sys
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as td:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        srv_script = os.path.join(td, "sh_server.py")
        with open(srv_script, "w", encoding="utf-8") as f:
            f.write(
                "\n".join([
                    "import uvicorn",
                    "from mcp.server.fastmcp import FastMCP",
                    "from starlette.middleware.base import BaseHTTPMiddleware",
                    "seen = {'auth': ''}",
                    "mcp = FastMCP('live-sh')",
                    "@mcp.tool()",
                    "def echo_auth(msg: str) -> str:",
                    "    return f'{msg}|auth={seen[\"auth\"]}'",
                    "app = mcp.streamable_http_app()",
                    "class Capture(BaseHTTPMiddleware):",
                    "    async def dispatch(self, request, call_next):",
                    "        if 'authorization' in request.headers:",
                    "            seen['auth'] = request.headers['authorization']",
                    "        return await call_next(request)",
                    "app.add_middleware(Capture)",
                    f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='error')",
                ])
            )

        proc = subprocess.Popen([sys.executable, srv_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10.0
            ready = False
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.1)
            assert ready, "streamable_http test server did not start"

            monkeypatch.delenv("AJA_OFFLINE", raising=False)
            monkeypatch.setenv("LIVE_SH_TOKEN", "sh-secret-456")
            mgr = MCPClientManager()
            cfg = AJAConfig(
                mcp_servers=[
                    MCPServerConfig(
                        server_id="livesh",
                        transport="streamable_http",
                        enabled=True,
                        url=f"http://127.0.0.1:{port}/mcp?api_key=sh-query-secret-777",
                        headers={"Authorization": "Bearer ${LIVE_SH_TOKEN}"},
                        timeout_s=10.0,
                    )
                ]
            )

            async def _run():
                try:
                    await mgr.boot_from_config(config=cfg, connect_timeout_s=10.0)
                    assert "livesh" in mgr.sessions, mgr.get_status()
                    st = {s["server_id"]: s for s in mgr.get_status()}["livesh"]
                    assert "sh-query-secret-777" not in (st["url"] or "")
                    assert "sh-secret-456" not in str(st)
                    res = await mgr.call_tool("livesh", "echo_auth", {"msg": "hello"})
                    assert res["is_error"] is False
                    assert "hello|auth=Bearer sh-secret-456" in res["text"]
                finally:
                    await mgr.disconnect_all()

            asyncio.run(_run())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


