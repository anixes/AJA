import asyncio
import io
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from rich.console import Console

from aja.interface.tui_app import AJATuiApp, SwarmTelemetryMessage
from aja.interface.sharks import BrailleThinkingSpinner
from aja.interface.repl import TerminalREPL
from aja.runtime.event_bus import bus


class CancellingIterator:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise asyncio.CancelledError("Turn cancelled by worker")


class CancellingCore:
    def handle(self, msg):
        return CancellingIterator()


def test_run_agent_turn_cancelled_error_spinner_cleanup():
    """Finding 1: Ensure _finalize_turn_widgets and spinner clearing run on asyncio.CancelledError."""
    async def _run():
        app = AJATuiApp()
        app.conversation_viewport = MagicMock()
        app.conversation_viewport.mount = AsyncMock()
        app.conversation_viewport.scroll_end = MagicMock()
        app._core = CancellingCore()

        with patch.object(app, "_finalize_turn_widgets", wraps=app._finalize_turn_widgets) as spy_finalize:
            with pytest.raises(asyncio.CancelledError):
                await app._run_agent_turn("test prompt", epoch=app._turn_epoch)

            spy_finalize.assert_called_with(aborted=True)
            assert app._thinking_spinner is None

    asyncio.run(_run())


def test_event_bus_thread_affinity_and_unmount_leak():
    """Finding 2: Ensure EventBus telemetry uses call_from_thread and unregisters cleanly on unmount."""
    app = AJATuiApp()
    app._running = True
    app._thread_id = 999999  # simulate main event loop on another thread
    app.conversation_viewport = MagicMock()
    app.input_dock = MagicMock()

    app.call_from_thread = MagicMock()
    app.post_message = MagicMock()

    app.on_mount()

    # Verify subscriptions are tracked
    assert len(app._bus_subscriptions) >= 12
    ev_name, handler = app._bus_subscriptions[0]
    assert ev_name in bus.subscribers
    assert handler in bus.subscribers[ev_name]

    # Test event bus publishing triggers thread-safe call_from_thread dispatch
    bus.publish("SWARM_MISSION_STARTED", {"mission_id": "m1"})
    assert app.call_from_thread.called
    target_func, arg = app.call_from_thread.call_args[0]
    assert target_func == app.post_message
    assert isinstance(arg, SwarmTelemetryMessage)
    assert arg.event_type == "SWARM_MISSION_STARTED"

    # Unmount should completely clean up all listeners from bus
    asyncio.run(app.on_unmount())
    assert len(app._bus_subscriptions) == 0
    for ev_name in [
        "SWARM_MISSION_STARTED",
        "SWARM_ITERATION_STARTED",
        "SWARM_PLANNER_STARTED",
        "SWARM_PLAN_GENERATED",
        "SWARM_DAG_WAVE_DISPATCHED",
        "SWARM_WORKER_DISPATCHED",
        "SWARM_WORKER_PROGRESS",
        "SWARM_WORKER_COMPLETED",
        "SWARM_CRITIC_STARTED",
        "SWARM_CRITIC_VERDICT",
        "SWARM_CONVERGED",
        "SWARM_FAILED",
    ]:
        assert handler not in bus.subscribers.get(ev_name, [])


def test_no_dead_ocean_indicator_lifecycle_references():
    """Finding 3: Verify ocean indicator references are cleaned from turn lifecycle."""
    import aja.interface.tui_app as tui_module

    # Must not import OceanCognitiveIndicator or OceanState at module level
    assert not hasattr(tui_module, "OceanCognitiveIndicator")
    assert not hasattr(tui_module, "OceanState")
    assert not hasattr(tui_module, "OceanStateChanged")

    app = AJATuiApp()
    assert app.ocean_indicator is None


def test_repl_rich_markup_escaping_handles_malformed_brackets():
    """Finding 4: Verify interpolated descriptions and exceptions are escaped against MarkupError."""
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=200, legacy_windows=False)

    class MockSpecialist:
        name = "agent[v1.0]"
        description = "Runs [test] & invalid [tag"
        def get_available_tools(self):
            return ["read_file", "write_file"]

    class MockCore:
        active_agent = "generalist"
        def set_active_agent(self, role):
            if role == "fail":
                raise RuntimeError("Failed with bracket [error_code_99]")
            return MockSpecialist()

    repl = TerminalREPL(core=MockCore(), console=console, banner=False)

    # 1. Successful agent switch with brackets
    repl._handle_slash_command("/agent coder")
    out = buf.getvalue()
    assert "agent[v1.0]" in out
    assert "Runs [test] & invalid [tag" in out

    # 2. Exception with brackets
    buf.seek(0)
    buf.truncate(0)
    repl._handle_slash_command("/agent fail")
    out_err = buf.getvalue()
    assert "Error switching agent:" in out_err
    assert "[error_code_99]" in out_err


def test_repl_task_commands_escape_mismatched_tags():
    """Verify task commands and unknown commands handle mismatched rich tags without MarkupError."""
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=200, legacy_windows=False)
    repl = TerminalREPL(core=MagicMock(), console=console, banner=False)

    with patch("aja.tui.tasks.TaskManager") as MockTM:
        instance = MockTM.return_value
        instance.add_task.return_value = "task[42]"

        # Mismatched closing tag [/red] would raise rich.errors.MarkupError if unescaped
        repl._run_task_command("/todo", "Fix [/red] broken [tag] in code")
        out = buf.getvalue()
        assert "task[42]" in out
        assert "Fix [/red] broken [tag] in code" in out

        # Unknown command with brackets
        buf.seek(0)
        buf.truncate(0)
        repl._handle_slash_command("/invalid[/tag]")
        out = buf.getvalue()
        assert "Unknown command: /invalid[/tag]" in out


def test_multiple_tui_mount_unmount_cycles_leave_no_listeners():
    """Verify multiple consecutive TUI sessions leave bus subscriptions completely clean."""
    for cycle in range(3):
        app = AJATuiApp()
        app._running = True
        app.conversation_viewport = MagicMock()
        app.input_dock = MagicMock()
        app.call_from_thread = MagicMock()
        app.post_message = MagicMock()

        app.on_mount()
        assert len(app._bus_subscriptions) >= 12
        asyncio.run(app.on_unmount())
        assert len(app._bus_subscriptions) == 0

    # Ensure no lingering subscribers for swarm events
    from aja.runtime.event_bus import bus
    for ev in ["SWARM_MISSION_STARTED", "SWARM_CONVERGED", "SWARM_FAILED"]:
        assert len(bus.subscribers.get(ev, [])) == 0

