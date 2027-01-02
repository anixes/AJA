"""Hermetic tests for the AJA serve entrypoint (runtime/serve.py + serve_cmd.py).

All three long-running component coroutines are patched with in-process fakes;
nothing touches LanceDB, the network, or real signal delivery.
"""

import asyncio
import sys
import time
from types import SimpleNamespace

import pytest

import aja.runtime.serve as serve_mod


@pytest.fixture()
def fake_components(monkeypatch):
    started = {"gateway": False, "autonomy": False, "scheduler": False}

    async def fake_run_gateway():
        started["gateway"] = True
        await asyncio.sleep(3600)

    async def fake_main_loop(stop_event=None):
        started["autonomy"] = True
        assert stop_event is not None
        while not (stop_event is not None and stop_event.is_set()):
            await asyncio.sleep(0.01)
        return "stopped"

    class FakeScheduler:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            started["scheduler"] = True

        async def stop_async(self):
            return None

    monkeypatch.setattr(serve_mod, "run_gateway", fake_run_gateway)
    monkeypatch.setattr(serve_mod, "main_loop", fake_main_loop)
    monkeypatch.setattr(serve_mod, "CronScheduler", FakeScheduler)

    import uvicorn

    class FakeUvicornServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(uvicorn, "Server", FakeUvicornServer)

    import aja.assistant as assistant_pkg

    monkeypatch.setattr(
        assistant_pkg,
        "register_briefing_jobs",
        lambda scheduler, **kw: [{"job": "briefing"}],
        raising=False,
    )
    return SimpleNamespace(started=started)


def test_registry_import_smoke():
    from aja.cli.commands.serve_cmd import cmd_serve  # noqa: F401

    from aja.cli.registry import registry

    assert callable(registry._handlers.get("serve"))


@pytest.mark.anyio
async def test_serve_starts_all_three_components(fake_components):
    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(serve_mod.serve(stop_event), timeout=5.0)
    finally:
        stopper.cancel()

    assert fake_components.started == {
        "gateway": True,
        "autonomy": True,
        "scheduler": True,
    }


@pytest.mark.anyio
async def test_serve_propagates_stop_and_exits_cleanly(fake_components):
    stop_event = asyncio.Event()
    start = time.monotonic()

    async def set_stop():
        await asyncio.sleep(0.02)
        stop_event.set()

    setter = asyncio.create_task(set_stop())
    serve_task = asyncio.create_task(serve_mod.serve(stop_event))
    done, _pending = await asyncio.wait({setter}, timeout=2.0)
    assert done, "stop setter did not finish"
    # Cancellation propagation: exits well within timeout after stop event set.
    await asyncio.wait_for(serve_task, timeout=5.0)
    elapsed = time.monotonic() - start
    assert elapsed < 5.0
    assert serve_task.cancelled() is False


@pytest.mark.anyio
async def test_serve_tears_down_when_child_crashes(fake_components, monkeypatch):
    """An unexpected child failure must not hang serve() forever."""
    async def crashing_gateway():
        raise RuntimeError("gateway exploded")

    monkeypatch.setattr(serve_mod, "run_gateway", crashing_gateway)
    stop_event = asyncio.Event()
    serve_task = asyncio.create_task(serve_mod.serve(stop_event))
    await asyncio.wait_for(serve_task, timeout=5.0)


def test_main_loop_stop_event_exits_immediately(monkeypatch, capsys):
    """main_loop(stop_event=preset) returns without touching heavy deps."""
    import aja.runtime.autonomous_loop as al

    class FakeStore:
        def publish_heartbeat(self, *a, **kw):
            return None

    monkeypatch.setattr(al, "LanceRuntimeStore", FakeStore)

    fake_intent = SimpleNamespace(start=lambda: None, stop=lambda: None)
    fake_goal = SimpleNamespace(get_active_goals=lambda: [], run_step=None)

    monkeypatch.setitem(sys.modules, "aja.autonomy.intent_engine", SimpleNamespace(intent_engine=fake_intent))
    monkeypatch.setitem(sys.modules, "aja.goals.goal_engine", SimpleNamespace(goal_engine=fake_goal))

    async def noop_step():
        return None

    fake_goal.run_step = noop_step

    stop_event = asyncio.Event()
    stop_event.set()
    result = asyncio.run(al.main_loop(stop_event))
    assert result is None


@pytest.mark.anyio
async def test_serve_starts_and_stops_file_watcher_when_rules_configured(fake_components, monkeypatch, tmp_path):
    import aja.config as config_mod
    import aja.llm as llm_mod
    import aja.automation.file_watcher as fw_mod
    from aja.config_schema import FileWatcherRule as SchemaRule, FileWatcherSettings

    events = {"started": False, "stopped": False, "rules": []}

    class FakeWatcher:
        def __init__(self, rules=None, core=None):
            events["rules"] = list(rules or [])

        def start(self):
            events["started"] = True

        def stop(self):
            events["stopped"] = True

    monkeypatch.setattr(fw_mod, "FileWatcherService", FakeWatcher)
    monkeypatch.setattr(
        config_mod.CONFIG,
        "file_watchers",
        FileWatcherSettings(rules=[SchemaRule(path=str(tmp_path), patterns=["*.py"], goal="Check {changed_files}")]),
    )
    monkeypatch.setattr(llm_mod, "resolve_active_model_string", lambda *a, **kw: "copilot:gpt-4o")
    monkeypatch.setattr(llm_mod, "get_gateway_for_model", lambda *a, **kw: (object(), "copilot:gpt-4o"))

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(serve_mod.serve(stop_event), timeout=5.0)
    finally:
        stopper.cancel()

    assert events["started"] is True
    assert events["stopped"] is True
    assert len(events["rules"]) == 1


@pytest.mark.anyio
async def test_serve_and_bridge_shutdown_flush_vector_indexing(fake_components, monkeypatch, tmp_path):
    """Both serve() and bridge lifespan shutdown invoke core.flush_vector_indexing()."""
    import aja.api.bridge as bridge_mod
    import aja.automation.file_watcher as fw_mod
    import aja.config as config_mod
    import aja.core.conversation as conv_mod
    import aja.llm as llm_mod
    from aja.config_schema import FileWatcherRule as SchemaRule, FileWatcherSettings

    flushed = {"serve": 0, "bridge": 0}

    class FakeCore:
        def __init__(self, key):
            self._key = key

        async def flush_vector_indexing(self):
            flushed[self._key] += 1

    # 1. Bridge lifespan shutdown
    bridge_mod.app.state.core = FakeCore("bridge")
    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    async with bridge_mod.lifespan(bridge_mod.app):
        pass
    assert flushed["bridge"] == 1
    delattr(bridge_mod.app.state, "core")

    # 2. serve() shutdown
    class NoopWatcher:
        def __init__(self, rules=None, core=None):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(fw_mod, "FileWatcherService", NoopWatcher)
    monkeypatch.setattr(conv_mod, "ConversationCore", lambda **kw: FakeCore("serve"))
    monkeypatch.setattr(
        config_mod.CONFIG,
        "file_watchers",
        FileWatcherSettings(rules=[SchemaRule(path=str(tmp_path), patterns=["*.py"], goal="Check")]),
    )
    monkeypatch.setattr(llm_mod, "resolve_active_model_string", lambda *a, **kw: "copilot:gpt-4o")
    monkeypatch.setattr(llm_mod, "get_gateway_for_model", lambda *a, **kw: (object(), "copilot:gpt-4o"))

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(serve_mod.serve(stop_event), timeout=5.0)
    finally:
        stopper.cancel()

    assert flushed["serve"] == 1


def test_cmd_serve_help_exits_without_starting_server(capsys, monkeypatch):
    from aja.cli.commands.serve_cmd import cmd_serve

    called = {"serve": False}

    async def fake_serve(**kw):
        called["serve"] = True

    monkeypatch.setattr(serve_mod, "serve", fake_serve)
    cmd_serve(["--help"])
    out = capsys.readouterr().out
    assert "usage: aja serve" in out
    assert "--host" in out
    assert "--port" in out
    assert called["serve"] is False


def test_cmd_serve_forwards_host_and_port_overrides(monkeypatch):
    from aja.cli.commands.serve_cmd import cmd_serve

    captured = {}

    async def fake_serve(host_stop_event=None, *, bridge_host=None, bridge_port=None):
        captured["bridge_host"] = bridge_host
        captured["bridge_port"] = bridge_port

    monkeypatch.setattr(serve_mod, "serve", fake_serve)
    cmd_serve(["--host", "127.0.0.1", "--port", "18765"])
    assert captured == {"bridge_host": "127.0.0.1", "bridge_port": 18765}


@pytest.mark.parametrize("bad_port", ["0", "65536", "-1", "abc"])
def test_cmd_serve_rejects_invalid_port(bad_port, monkeypatch):
    from aja.cli.commands.serve_cmd import cmd_serve

    async def fake_serve(**kw):
        raise AssertionError("serve() must not be called on invalid port")

    monkeypatch.setattr(serve_mod, "serve", fake_serve)
    with pytest.raises(SystemExit) as exc:
        cmd_serve(["--port", bad_port])
    assert exc.value.code == 2


def test_cmd_reindex_embeddings_help_and_unknown_flag(capsys, monkeypatch):
    from aja.cli.commands.reindex_embeddings import cmd_reindex_embeddings
    import aja.memory.manager as mgr_mod

    monkeypatch.setattr(
        mgr_mod,
        "get_memory_manager",
        lambda: (_ for _ in ()).throw(AssertionError("DB must not be opened for --help")),
    )
    cmd_reindex_embeddings(["--help"])
    out = capsys.readouterr().out
    assert "usage: aja reindex-embeddings" in out

    with pytest.raises(SystemExit) as exc:
        cmd_reindex_embeddings(["--unknown-flag"])
    assert exc.value.code == 2


def test_registry_forwards_args_to_serve_and_reindex(monkeypatch):
    from aja.cli.registry import registry
    import aja.cli.commands.serve_cmd as serve_cmd_mod
    import aja.cli.commands.reindex_embeddings as reindex_mod

    seen = {}
    monkeypatch.setattr(serve_cmd_mod, "cmd_serve", lambda args=None: seen.setdefault("serve", args))
    monkeypatch.setattr(
        reindex_mod,
        "cmd_reindex_embeddings",
        lambda args=None: seen.setdefault("reindex", args),
    )

    registry.dispatch(["serve", "--host", "127.0.0.1", "--port", "18765"])
    registry.dispatch(["reindex-embeddings", "--help"])
    assert seen["serve"] == ["--host", "127.0.0.1", "--port", "18765"]
    assert seen["reindex"] == ["--help"]


@pytest.mark.anyio
async def test_serve_applies_bridge_overrides_and_sets_push_bus_env(fake_components, monkeypatch):
    import uvicorn

    captured = {}

    class CapturingServer:
        def __init__(self, config):
            captured["host"] = config.host
            captured["port"] = config.port
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(uvicorn, "Server", CapturingServer)
    monkeypatch.delenv("AJA_BRIDGE_PUSH_BUS_ENABLED", raising=False)

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(
            serve_mod.serve(stop_event, bridge_host="127.0.0.1", bridge_port=18765),
            timeout=5.0,
        )
    finally:
        stopper.cancel()

    import os

    assert captured == {"host": "127.0.0.1", "port": 18765}
    assert os.environ.get("AJA_BRIDGE_BACKGROUND_DISABLED") == "1"
    assert os.environ.get("AJA_BRIDGE_PUSH_BUS_ENABLED") == "1"


@pytest.mark.anyio
async def test_serve_refuses_non_loopback_override_with_default_token(fake_components, monkeypatch):
    import aja.api.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "API_TOKEN", bridge_mod.DEFAULT_API_TOKEN)
    stop_event = asyncio.Event()
    with pytest.raises(SystemExit):
        await serve_mod.serve(stop_event, bridge_host="0.0.0.0", bridge_port=18765)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bg_val,push_val,expect_bus",
    [
        ("1", None, False),
        ("1", "0", False),
        ("1", "false", False),
        ("1", "1", True),
        ("1", "true", True),
        ("0", None, True),
        ("false", "0", True),
    ],
)
async def test_bridge_lifespan_push_bus_flag_semantics(monkeypatch, bg_val, push_val, expect_bus):
    import aja.api.bridge as bridge_mod

    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", bg_val)
    if push_val is None:
        monkeypatch.delenv("AJA_BRIDGE_PUSH_BUS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AJA_BRIDGE_PUSH_BUS_ENABLED", push_val)
    monkeypatch.setattr(bridge_mod, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(bridge_mod, "run_maintenance", lambda stop_event=None: None)

    recorded = {}

    class FakeDispatcher:
        async def start(self, subscribe_bus=None):
            recorded["subscribe_bus"] = subscribe_bus

        async def close(self):
            recorded["closed"] = True

    old_dispatcher = getattr(bridge_mod.app.state, "push_dispatcher", None)
    had_dispatcher = hasattr(bridge_mod.app.state, "push_dispatcher")
    bridge_mod.app.state.push_dispatcher = FakeDispatcher()
    try:
        async with bridge_mod.lifespan(bridge_mod.app):
            pass
    finally:
        if had_dispatcher:
            bridge_mod.app.state.push_dispatcher = old_dispatcher
        else:
            delattr(bridge_mod.app.state, "push_dispatcher")

    if expect_bus:
        assert recorded["subscribe_bus"] is bridge_mod.bus
    else:
        assert recorded["subscribe_bus"] is None
    assert recorded.get("closed") is True


@pytest.mark.anyio
async def test_serve_awaits_bridge_graceful_exit_before_cancelling(fake_components, monkeypatch):
    import uvicorn

    events = []
    bridge_cancelled = {"value": False}

    class GracefulServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        async def serve(self):
            try:
                while not self.should_exit:
                    await asyncio.sleep(0.01)
                events.append("should_exit_observed")
                await asyncio.sleep(0.05)
                events.append("lifespan_teardown_complete")
            except asyncio.CancelledError:
                bridge_cancelled["value"] = True
                raise

    monkeypatch.setattr(uvicorn, "Server", GracefulServer)

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.03)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(serve_mod.serve(stop_event), timeout=5.0)
    finally:
        stopper.cancel()

    assert bridge_cancelled["value"] is False
    assert events == ["should_exit_observed", "lifespan_teardown_complete"]


@pytest.mark.anyio
async def test_serve_invalid_bridge_port_raises_value_error(fake_components):
    stop_event = asyncio.Event()
    with pytest.raises(ValueError, match="Invalid bridge_port"):
        await serve_mod.serve(stop_event, bridge_port=0)
    with pytest.raises(ValueError, match="Invalid bridge_port"):
        await serve_mod.serve(stop_event, bridge_port=65536)


@pytest.mark.anyio
async def test_serve_loopback_host_override_beats_non_loopback_env(
    fake_components, monkeypatch
):
    import uvicorn
    import aja.api.bridge as bridge_mod

    monkeypatch.setenv("AJA_BRIDGE_HOST", "0.0.0.0")
    monkeypatch.setattr(bridge_mod, "API_TOKEN", bridge_mod.DEFAULT_API_TOKEN)

    captured = {}

    class CapturingServer:
        def __init__(self, config):
            captured["host"] = config.host
            captured["port"] = config.port
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(uvicorn, "Server", CapturingServer)

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.03)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(
            serve_mod.serve(stop_event, bridge_host="127.0.0.1", bridge_port=18766),
            timeout=5.0,
        )
    finally:
        stopper.cancel()

    assert captured == {"host": "127.0.0.1", "port": 18766}


@pytest.mark.anyio
async def test_serve_bridge_shutdown_timeout_falls_back_to_cancel(
    fake_components, monkeypatch
):
    import uvicorn

    bridge_cancelled = {"value": False}
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable, timeout=None):
        if timeout == 5.0:
            return await real_wait_for(awaitable, timeout=0.05)
        return await real_wait_for(awaitable, timeout=timeout)

    class HungServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        async def serve(self):
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                bridge_cancelled["value"] = True
                raise

    monkeypatch.setattr(uvicorn, "Server", HungServer)
    monkeypatch.setattr(serve_mod.asyncio, "wait_for", fast_wait_for)

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.02)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await real_wait_for(serve_mod.serve(stop_event), timeout=3.0)
    finally:
        stopper.cancel()

    assert bridge_cancelled["value"] is True
