"""
Config-driven file watching service.

Watches directories for file changes matching glob patterns, then triggers
goals via ConversationCore. Debounced to avoid thrashing on rapid changes.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
import contextlib

logger = logging.getLogger(__name__)

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileSystemEvent

    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False

    class FileSystemEventHandler:  # stub for type hints when unavailable
        pass

    class FileSystemEvent:  # stub
        src_path: str
        is_directory: bool


@dataclass
class FileWatcherRule:
    """Configuration for a single file watcher."""
    path: str
    patterns: List[str] = field(default_factory=lambda: ["*"])
    goal: str = ""
    recursive: bool = True
    debounce_seconds: float = 2.0
    enabled: bool = True


class _DebouncedHandler(FileSystemEventHandler):
    """Collects events per rule and fires once after the debounce window."""

    def __init__(self, rule: FileWatcherRule, service: "FileWatcherService"):
        super().__init__()
        self._rule = rule
        self._service = service
        self._pending: Dict[str, float] = {}  # path -> last event timestamp
        self._lock = threading.Lock()
        self._timer: Optional[asyncio.TimerHandle] = None

    def _matches_pattern(self, filename: str) -> bool:
        from fnmatch import fnmatch

        return any(fnmatch(filename, p) or fnmatch(filename, f"*{p}") for p in self._rule.patterns)

    def _flush(self) -> None:
        self._timer = None
        with self._lock:
            if not self._pending:
                return
            snapshot = dict(self._pending)
            self._pending.clear()
        self._service._fire_if_stable(self._rule, snapshot)

    def cancel(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()
        with self._lock:
            self._pending.clear()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        if not self._matches_pattern(Path(str(event.src_path)).name):
            return
        now = time.monotonic()
        with self._lock:
            self._pending[str(event.src_path)] = now

        loop = self._service._loop
        if loop is None or loop.is_closed():
            logger.debug("[FileWatcher] No active event loop; skipping debounce schedule.")
            return

        def _schedule() -> None:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = loop.call_later(
                self._rule.debounce_seconds,
                self._flush,
            )

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_schedule)


class FileWatcherService:
    """
    Config-driven file watching service that triggers goals on file changes.
    """

    def __init__(
        self,
        rules: Optional[List[FileWatcherRule]] = None,
        core: Any = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ):
        self.rules = rules or []
        self._core = core
        self._loop: Optional[asyncio.AbstractEventLoop] = loop
        self._observers: List[Any] = []
        self._handlers: List[_DebouncedHandler] = []
        self._tasks: Set[asyncio.Task] = set()
        self.is_running = False

    def start(self) -> None:
        if self.is_running:
            return
        if not WATCHDOG_AVAILABLE:
            logger.warning("[FileWatcher] watchdog not installed; file watching disabled.")
            return
        if not self.rules:
            return

        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None

        observer = Observer()
        for rule in self.rules:
            if not rule.enabled:
                continue
            handler = _DebouncedHandler(rule, self)
            self._handlers.append(handler)
            observer.schedule(handler, rule.path, recursive=rule.recursive)
            logger.info(
                "[FileWatcher] Watching %s (patterns=%s, recursive=%s)",
                rule.path, rule.patterns, rule.recursive,
            )
        observer.start()
        self._observers.append(observer)
        self.is_running = True

    def stop(self) -> None:
        for obs in self._observers:
            obs.stop()
        for obs in self._observers:
            obs.join(timeout=5)
        self._observers.clear()

        loop = self._loop
        for handler in self._handlers:
            if loop is not None and loop.is_running() and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(handler.cancel)
                except RuntimeError:
                    handler.cancel()
            else:
                handler.cancel()
        self._handlers.clear()
        self.is_running = False

    def _fire_if_stable(self, rule: FileWatcherRule, pending: Dict[str, float]) -> None:
        """Called after debounce window. Fires goal with changed files."""
        if not pending:
            return
        changed_files = "\n".join(sorted(pending.keys()))
        goal_text = rule.goal.replace("{changed_files}", changed_files)
        logger.info("[FileWatcher] Triggering goal: %s (%d files)", rule.goal[:80], len(pending))

        try:
            running_here: Optional[asyncio.AbstractEventLoop] = None
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None

            if running_here is not None:
                task = running_here.create_task(self._process_goal(goal_text))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            elif self._loop is not None and self._loop.is_running() and not self._loop.is_closed():
                loop = self._loop

                def _spawn() -> None:
                    task = loop.create_task(self._process_goal(goal_text))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)

                loop.call_soon_threadsafe(_spawn)
            elif self._loop is not None and not self._loop.is_closed():
                self._loop.run_until_complete(self._process_goal(goal_text))
            else:
                asyncio.run(self._process_goal(goal_text))
        except Exception as e:
            logger.error("[FileWatcher] Failed to process goal: %s", e)

    async def _process_goal(self, goal_text: str) -> None:
        if self._core is None:
            logger.warning("[FileWatcher] No ConversationCore configured.")
            return
        from aja.messaging.envelope import InboundMessage

        msg = InboundMessage(
            surface="file_watcher",
            chat_id="file_watcher",
            user_id="file_watcher",
            text=goal_text,
        )
        try:
            async for _ in self._core.handle(msg):
                pass  # events consumed by adapters/renderers
        except Exception as exc:
            logger.exception("[FileWatcher] Error handling goal '%s': %s", goal_text[:80], exc)
