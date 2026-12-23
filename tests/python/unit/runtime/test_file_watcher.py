"""Unit tests for FileWatcherService OS-thread scheduling and debouncing."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from aja.automation.file_watcher import FileWatcherRule, FileWatcherService, _DebouncedHandler
from aja.messaging.envelope import InboundMessage


class _FakeCore:
    def __init__(self) -> None:
        self.messages: list[InboundMessage] = []

    async def handle(self, msg: InboundMessage):
        self.messages.append(msg)
        yield SimpleNamespace(type="done")


def test_debounced_handler_pattern_matching_and_directory_ignore():
    rule = FileWatcherRule(path=".", patterns=["*.py", "README*"], goal="Check {changed_files}")
    service = FileWatcherService(rules=[rule], core=_FakeCore())
    handler = _DebouncedHandler(rule, service)

    assert handler._matches_pattern("app.py") is True
    assert handler._matches_pattern("README.md") is True
    assert handler._matches_pattern("notes.txt") is False

    # Directory events and non-matching extensions never enter _pending.
    handler.on_any_event(SimpleNamespace(is_directory=True, src_path="dir.py"))
    handler.on_any_event(SimpleNamespace(is_directory=False, src_path="notes.txt"))
    assert handler._pending == {}


def test_os_thread_burst_debounces_to_single_goal_and_expands_paths():
    async def scenario():
        loop = asyncio.get_running_loop()
        core = _FakeCore()
        rule = FileWatcherRule(
            path=".",
            patterns=["*.py"],
            goal="Review changed:\n{changed_files}",
            debounce_seconds=0.08,
        )
        service = FileWatcherService(rules=[rule], core=core, loop=loop)
        handler = _DebouncedHandler(rule, service)

        def emit_burst() -> None:
            for name in ("b.py", "a.py", "b.py", "c.py"):
                handler.on_any_event(SimpleNamespace(is_directory=False, src_path=name))

        worker = threading.Thread(target=emit_burst)
        worker.start()
        worker.join(timeout=2.0)

        # Wait past debounce window + async task execution.
        await asyncio.sleep(0.25)
        assert len(core.messages) == 1
        msg = core.messages[0]
        assert msg.surface == "file_watcher"
        assert msg.text == "Review changed:\na.py\nb.py\nc.py"

        # A subsequent burst after flush fires a second independent goal.
        worker2 = threading.Thread(
            target=lambda: handler.on_any_event(SimpleNamespace(is_directory=False, src_path="d.py"))
        )
        worker2.start()
        worker2.join(timeout=2.0)
        await asyncio.sleep(0.25)

        assert len(core.messages) == 2
        assert core.messages[1].text == "Review changed:\nd.py"

        service.stop()

    asyncio.run(scenario())


def test_handler_without_active_loop_degrades_gracefully():
    rule = FileWatcherRule(path=".", patterns=["*"], goal="Run {changed_files}", debounce_seconds=0.05)
    service = FileWatcherService(rules=[rule], core=_FakeCore(), loop=None)
    handler = _DebouncedHandler(rule, service)
    service._handlers.append(handler)

    # Must not raise RuntimeError when loop is None
    handler.on_any_event(SimpleNamespace(is_directory=False, src_path="foo.txt"))
    assert "foo.txt" in handler._pending
    service.stop()
    assert handler._pending == {}


def test_file_watcher_start_and_stop_with_observer(monkeypatch, tmp_path):
    import aja.automation.file_watcher as fw_mod

    # 1. Missing watchdog dependency degrades cleanly without crashing
    monkeypatch.setattr(fw_mod, "WATCHDOG_AVAILABLE", False)
    no_wd_service = FileWatcherService(
        rules=[FileWatcherRule(path=str(tmp_path), patterns=["*.txt"], goal="G {changed_files}")],
        core=_FakeCore(),
    )
    no_wd_service.start()
    assert no_wd_service.is_running is False

    # 2. Available observer starts, schedules enabled rules only, and stops cleanly
    scheduled = []
    lifecycle = {"started": False, "stopped": False, "joined": False}

    class FakeObserver:
        def schedule(self, handler, path, recursive=True):
            scheduled.append((handler, path, recursive))

        def start(self):
            lifecycle["started"] = True

        def stop(self):
            lifecycle["stopped"] = True

        def join(self, timeout=None):
            lifecycle["joined"] = True

    monkeypatch.setattr(fw_mod, "WATCHDOG_AVAILABLE", True)
    monkeypatch.setattr(fw_mod, "Observer", FakeObserver, raising=False)

    async def scenario():
        core = _FakeCore()
        rules = [
            FileWatcherRule(path=str(tmp_path), patterns=["*.txt"], goal="Handle {changed_files}", enabled=True),
            FileWatcherRule(path=str(tmp_path), patterns=["*.md"], goal="Ignore {changed_files}", enabled=False),
        ]
        service = FileWatcherService(rules=rules, core=core)
        service.start()
        assert service.is_running is True
        assert service._loop is asyncio.get_running_loop()
        assert lifecycle["started"] is True
        assert len(scheduled) == 1
        service.stop()
        assert service.is_running is False
        assert lifecycle["stopped"] is True
        assert lifecycle["joined"] is True
        assert service._handlers == []

    asyncio.run(scenario())
