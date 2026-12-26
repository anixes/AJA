import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aja.api.mcp_client import MCPClientManager
from aja.config_schema import AJAConfig, MCPServerConfig


class FakeSession:
    def __init__(self, tools=None, call_result=None):
        self._tools = tools if tools is not None else [
            SimpleNamespace(
                name="echo",
                description="Echo input",
                inputSchema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            )
        ]
        self._call_result = call_result

    async def list_tools(self):
        return SimpleNamespace(tools=self._tools)

    async def call_tool(self, tool_name, arguments):
        if self._call_result is not None:
            return self._call_result
        return SimpleNamespace(content={"tool": tool_name, "arguments": arguments}, isError=False)


def test_mcp_manager_discovers_registry_schemas():
    async def run():
        manager = MCPClientManager()
        manager.sessions["fake"] = FakeSession()
        manager.server_configs["fake"] = SimpleNamespace(permission_scope="mcp.fake")
        tools = await manager.discover_tools("fake")
        return manager, tools

    manager, tools = asyncio.run(run())

    assert tools[0].registry_name == "mcp.fake.echo"
    schemas = manager.get_registry_schemas()
    assert schemas[0]["function"]["name"] == "mcp.fake.echo"
    assert schemas[0]["function"]["activity_type"] == "mcp"
    assert schemas[0]["function"]["required_scope"] == "mcp.fake.echo"


def test_mcp_manager_call_tool_returns_normalized_content():
    async def run():
        manager = MCPClientManager()
        manager.sessions["fake"] = FakeSession()
        return await manager.call_tool("fake", "echo", {"text": "hello"})

    result = asyncio.run(run())

    assert result["ok"] is True
    assert result["is_error"] is False
    assert result["content"] == {"tool": "echo", "arguments": {"text": "hello"}}
    assert json.loads(result["text"]) == {"tool": "echo", "arguments": {"text": "hello"}}


def test_mcp_manager_prunes_stale_tools_on_rediscovery():
    async def run():
        manager = MCPClientManager()
        manager.server_configs["fake"] = SimpleNamespace(permission_scope="mcp.fake")
        manager.sessions["fake"] = FakeSession(
            tools=[
                SimpleNamespace(name="keep", description="keep", inputSchema={}),
                SimpleNamespace(name="drop", description="drop", inputSchema={}),
            ]
        )
        await manager.discover_tools("fake")
        assert "mcp.fake.drop" in manager.tools

        manager.sessions["fake"] = FakeSession(
            tools=[SimpleNamespace(name="keep", description="keep", inputSchema={})]
        )
        await manager.discover_tools("fake")
        return manager

    manager = asyncio.run(run())
    assert "mcp.fake.keep" in manager.tools
    assert "mcp.fake.drop" not in manager.tools


def test_mcp_boot_from_config_isolates_errors_and_timeouts(monkeypatch):
    async def run():
        manager = MCPClientManager()
        cfg = AJAConfig(
            mcp_servers=[
                MCPServerConfig(server_id="broken", transport="sse", url="http://invalid.local/sse", timeout_s=1.0),
                MCPServerConfig(server_id="slow", transport="sse", url="http://slow.local/sse", timeout_s=0.05),
                MCPServerConfig(server_id="good", transport="sse", url="http://good.local/sse", timeout_s=1.0),
                MCPServerConfig(server_id="off", transport="stdio", enabled=False),
            ]
        )

        async def fake_connect_config(server):
            if server.server_id == "broken":
                raise RuntimeError("boom sk-1234567890abcdefghijklmnop")
            if server.server_id == "slow":
                await asyncio.sleep(5.0)
            manager.sessions["good"] = FakeSession()
            await manager.discover_tools("good")

        monkeypatch.setattr(manager, "connect_config", fake_connect_config)
        monkeypatch.delenv("AJA_OFFLINE", raising=False)
        await manager.boot_from_config(config=cfg, connect_timeout_s=0.2)
        return manager

    manager = asyncio.run(run())
    status = {s["server_id"]: s for s in manager.get_status()}
    assert status["good"]["connected"] is True
    assert status["broken"]["connected"] is False
    assert "sk-1234567890" not in (status["broken"]["last_error"] or "")
    assert status["slow"]["connected"] is False
    assert "timed out" in (status["slow"]["last_error"] or "").lower()
    assert status["off"]["enabled"] is False
    assert status["off"]["connected"] is False


def test_mcp_boot_skips_sse_when_offline(monkeypatch):
    async def run():
        manager = MCPClientManager()
        cfg = AJAConfig(
            mcp_servers=[
                MCPServerConfig(server_id="remote", transport="sse", url="http://example.com/sse"),
            ]
        )
        monkeypatch.setenv("AJA_OFFLINE", "1")
        spy = AsyncMock()
        monkeypatch.setattr(manager, "connect_config", spy)
        await manager.boot_from_config(config=cfg)
        return manager, spy

    manager, spy = asyncio.run(run())
    spy.assert_not_awaited()
    st = manager.get_status()[0]
    assert st["connected"] is False
    assert "AJA_OFFLINE" in (st["last_error"] or "")


def test_mcp_reload_rereads_config_and_get_status_omits_secrets(monkeypatch):
    async def run():
        manager = MCPClientManager()
        srv_v1 = MCPServerConfig(
            server_id="svc",
            transport="sse",
            url="http://v1.local/sse",
            env={"API_KEY": "${MY_SECRET_KEY}"},
            headers={"Authorization": "Bearer ${MY_SECRET_KEY}"},
        )
        srv_v2 = MCPServerConfig(
            server_id="svc",
            transport="sse",
            url="http://v2.local/sse",
            env={"API_KEY": "${MY_SECRET_KEY}"},
            headers={"Authorization": "Bearer ${MY_SECRET_KEY}"},
        )
        seen_urls = []

        async def fake_connect_config(server):
            seen_urls.append(server.url)
            manager.server_configs[server.server_id] = server
            manager.sessions[server.server_id] = FakeSession()
            await manager.discover_tools(server.server_id)

        monkeypatch.setattr(manager, "connect_config", fake_connect_config)
        monkeypatch.setattr(
            "aja.config.load_and_validate_config",
            lambda **_kw: AJAConfig(mcp_servers=[srv_v2]),
        )
        manager.server_configs["svc"] = srv_v1
        manager.sessions["svc"] = FakeSession()

        tools = await manager.reload("svc")
        status = manager.get_status()

        # Now disable in config and reload again
        srv_disabled = srv_v2.model_copy(update={"enabled": False})
        monkeypatch.setattr(
            "aja.config.load_and_validate_config",
            lambda **_kw: AJAConfig(mcp_servers=[srv_disabled]),
        )
        tools_after_disable = await manager.reload("svc")
        return seen_urls, tools, status, tools_after_disable, manager

    seen_urls, tools, status, tools_after_disable, manager = asyncio.run(run())
    assert seen_urls == ["http://v2.local/sse"]
    assert len(tools) == 1
    assert tools_after_disable == []
    assert "svc" not in manager.sessions
    dumped = json.dumps(status)
    assert "MY_SECRET_KEY" not in dumped
    assert status[0]["env_keys"] == ["API_KEY"]
    assert status[0]["header_keys"] == ["Authorization"]


def test_mcp_reload_unknown_server_raises(monkeypatch):
    monkeypatch.setattr("aja.config.load_and_validate_config", lambda **_kw: AJAConfig(mcp_servers=[]))
    manager = MCPClientManager()
    with pytest.raises(ValueError, match="No MCP config known"):
        asyncio.run(manager.reload("does-not-exist"))


def test_resolve_stdio_errlog_falls_back_when_stderr_has_invalid_fd(monkeypatch):
    import sys
    from contextlib import AsyncExitStack

    class FakePrintCapture:
        def fileno(self):
            return -1

    monkeypatch.setattr(sys, "stderr", FakePrintCapture())

    async def run():
        async with AsyncExitStack() as stack:
            errlog = MCPClientManager._resolve_stdio_errlog(stack)
            assert errlog.fileno() >= 0
            assert not errlog.closed
        assert errlog.closed

    asyncio.run(run())


def test_open_managed_connection_exits_in_same_task_when_disconnected_from_another_task():
    from contextlib import asynccontextmanager

    events = []

    class DummySession:
        async def initialize(self):
            events.append("init")

    @asynccontextmanager
    async def task_bound_cm():
        entered_task = asyncio.current_task()
        events.append(("enter", id(entered_task)))
        try:
            yield DummySession()
        finally:
            exited_task = asyncio.current_task()
            events.append(("exit", id(exited_task)))
            if exited_task is not entered_task:
                raise RuntimeError("Attempted to exit cancel scope in a different task")

    async def run():
        manager = MCPClientManager()

        async def _open(stack):
            return await stack.enter_async_context(task_bound_cm())

        # Boot in background task A
        boot_task = asyncio.create_task(manager._open_managed_connection("srv", _open))
        await boot_task
        assert "srv" in manager.sessions

        # Disconnect from caller task B
        await manager.disconnect("srv")
        assert "srv" not in manager.sessions
        assert "srv" not in manager.stacks

    asyncio.run(run())
    enter_tid = next(e[1] for e in events if isinstance(e, tuple) and e[0] == "enter")
    exit_tid = next(e[1] for e in events if isinstance(e, tuple) and e[0] == "exit")
    assert enter_tid == exit_tid


def test_open_managed_connection_cleans_up_on_timeout():
    from contextlib import asynccontextmanager

    exited = []

    @asynccontextmanager
    async def slow_cm():
        entered_task = asyncio.current_task()
        try:
            await asyncio.sleep(5.0)
            yield SimpleNamespace(initialize=AsyncMock())
        finally:
            exited.append(asyncio.current_task() is entered_task)

    async def run():
        manager = MCPClientManager()

        async def _open(stack):
            return await stack.enter_async_context(slow_cm())

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(manager._open_managed_connection("slow", _open), timeout=0.1)
        assert "slow" not in manager.sessions
        assert "slow" not in manager.stacks

    asyncio.run(run())
    assert exited == [True]


def test_get_status_redacts_url_userinfo_and_query_secrets():
    manager = MCPClientManager()
    manager.server_configs["sse_secret"] = MCPServerConfig(
        server_id="sse_secret",
        transport="sse",
        enabled=True,
        url="https://alice:hunter2@example.com/sse?api_key=topsecret&token=tok123&mode=fast",
        headers={"Authorization": "Bearer super-secret-hdr"},
    )
    status = manager.get_status()
    assert len(status) == 1
    url = status[0]["url"]
    assert "hunter2" not in url
    assert "alice" not in url
    assert "topsecret" not in url
    assert "tok123" not in url
    assert "mode=fast" in url
    assert "***REDACTED***" in url


def test_reload_respects_timeout_and_isolates_hung_server(monkeypatch):
    manager = MCPClientManager()
    hung_srv = MCPServerConfig(
        server_id="hung",
        transport="stdio",
        enabled=True,
        command="python",
        timeout_s=0.1,
    )
    good_srv = MCPServerConfig(
        server_id="good",
        transport="stdio",
        enabled=True,
        command="python",
        timeout_s=5.0,
    )

    async def fake_connect(srv):
        if srv.server_id == "hung":
            await asyncio.sleep(5.0)
        manager.sessions[srv.server_id] = object()
        manager.tools[f"mcp.{srv.server_id}.ping"] = SimpleNamespace(
            server_id=srv.server_id,
            name="ping",
            description="ping",
            input_schema={},
            permission_scope=f"mcp.{srv.server_id}.ping",
            registry_name=f"mcp.{srv.server_id}.ping",
        )

    monkeypatch.setattr(manager, "connect_config", fake_connect)

    tools = asyncio.run(manager.reload(config=[hung_srv, good_srv]))
    assert [t.server_id for t in tools] == ["good"]
    assert "hung" not in manager.sessions
    assert "timed out" in (manager.server_status["hung"]["last_error"] or "").lower()


def test_reload_single_server_timeout_raises_and_records_status(monkeypatch):
    manager = MCPClientManager()
    hung_srv = MCPServerConfig(
        server_id="hung",
        transport="stdio",
        enabled=True,
        command="python",
        timeout_s=0.1,
    )

    async def fake_connect(_srv):
        await asyncio.sleep(5.0)

    monkeypatch.setattr(manager, "connect_config", fake_connect)

    with pytest.raises(TimeoutError, match="timed out"):
        asyncio.run(manager.reload("hung", config=[hung_srv]))
    assert "hung" not in manager.sessions
    assert "timed out" in (manager.server_status["hung"]["last_error"] or "").lower()


def test_disconnect_cancels_pending_owner_before_ready():
    from contextlib import asynccontextmanager

    exited = []

    @asynccontextmanager
    async def pending_cm():
        entered_task = asyncio.current_task()
        try:
            await asyncio.sleep(10.0)
            yield SimpleNamespace(initialize=AsyncMock())
        finally:
            exited.append(asyncio.current_task() is entered_task)

    async def run():
        manager = MCPClientManager()

        async def _open(stack):
            return await stack.enter_async_context(pending_cm())

        boot_task = asyncio.create_task(manager._open_managed_connection("pending", _open))
        while "pending" not in manager._owners:
            await asyncio.sleep(0.01)

        await manager.disconnect("pending")
        assert "pending" not in manager._owners
        assert "pending" not in manager.sessions
        with pytest.raises(asyncio.CancelledError):
            await boot_task

    asyncio.run(run())
    assert exited == [True]


def test_disconnect_warns_when_owner_loop_not_running(caplog):
    import logging

    async def run():
        manager = MCPClientManager()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_loop = MagicMock()
        fake_loop.is_running.return_value = False
        fake_loop.is_closed.return_value = False
        manager._owners["stale"] = (fake_task, asyncio.Event(), fake_loop, asyncio.Event())

        with caplog.at_level(logging.WARNING, logger="aja.api.mcp_client"):
            await manager.disconnect("stale")

        assert "stale" not in manager._owners
        assert any("owning event loop is not running" in rec.message for rec in caplog.records)
        fake_loop.call_soon_threadsafe.assert_not_called()

    asyncio.run(run())
