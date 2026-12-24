"""Inline OpenCode-style autocomplete popup for `/` commands and `@` file mentions."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from rich.markup import escape
from textual.fuzzy import Matcher
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from aja.interface.tui_widgets.helpers import COMMAND_REGISTRY, SLASH_COMMANDS

_IGNORE_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    ".agents",
    "dist",
    "build",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".eggs",
}

_MENTION_RE = re.compile(r"(?:^|\s)(@([^\s#]*)(#[0-9]+(?:-[0-9]+)?)?)$")


def list_workspace_files(root: Optional[Path] = None, limit: int = 1000) -> List[str]:
    """List workspace files via git ls-files (preferred) or filtered rglob fallback."""
    base = Path(root) if root is not None else Path.cwd()
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            cwd=base,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
            return files[:limit]
    except Exception:
        pass

    matches: List[str] = []
    try:
        for p in base.rglob("*"):
            if p.is_file() and not any(part in _IGNORE_DIRS for part in p.parts):
                matches.append(p.relative_to(base).as_posix())
                if len(matches) >= limit:
                    break
    except Exception:
        pass
    return sorted(matches)


def detect_completion_trigger(text: str) -> Tuple[Optional[str], str, str, int]:
    """Detect whether text ends with an active '/' command or '@' file mention.

    Returns ``(mode, query, suffix, token_start)`` where:
    - ``mode`` is ``"slash"``, ``"file"``, or ``None``.
    - ``query`` is the filter string after ``/`` or ``@``.
    - ``suffix`` is an optional ``#start-end`` line range for file mentions.
    - ``token_start`` is the character index where the active token starts.
    """
    if not text:
        return (None, "", "", 0)

    # Slash command mode: only at start of input with no whitespace yet
    if text.startswith("/") and not any(ch.isspace() for ch in text):
        return ("slash", text[1:], "", 0)

    # File mention mode: '@' at start of string or immediately after whitespace
    m = _MENTION_RE.search(text)
    if m:
        token = m.group(1)
        query = m.group(2) or ""
        suffix = m.group(3) or ""
        start = len(text) - len(token)
        return ("file", query, suffix, start)

    return (None, "", "", 0)


class InlineAutocompletePopup(OptionList):
    """Anchored inline popup above InputDock for `/` commands and `@` file mentions."""

    COMMANDS: List[str] = list(SLASH_COMMANDS)

    DEFAULT_CSS = """
    InlineAutocompletePopup {
        width: 100%;
        height: auto;
        max-height: 10;
        background: #060d1b;
        border: round #1e293b;
        padding: 0;
        margin: 0;
        display: none;
    }

    InlineAutocompletePopup > .option-list--option {
        color: #f1f5f9;
        padding: 0 1;
    }

    InlineAutocompletePopup > .option-list--option-highlighted {
        background: #0a1526;
        color: #38bdf8;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._mode: Optional[str] = None
        self._query: str = ""
        self._suffix: str = ""
        self._token_start: int = 0
        self._cached_files: Optional[List[str]] = None
        self._cache_root: Optional[Path] = None
        self._debounce_task: Optional[asyncio.Task] = None

    @property
    def is_open(self) -> bool:
        return bool(self.display) and self.option_count > 0

    def close_popup(self) -> None:
        self._mode = None
        self.display = False
        if self._debounce_task and not self._debounce_task.done():
            self._debounce_task.cancel()

    def invalidate_file_cache(self) -> None:
        self._cached_files = None
        self._cache_root = None

    def update_for_text(self, text: str, cwd: Optional[Path] = None) -> None:
        """Update popup entries based on text before cursor."""
        mode, query, suffix, token_start = detect_completion_trigger(text)
        if mode is None:
            self.close_popup()
            return

        self._mode = mode
        self._query = query
        self._suffix = suffix
        self._token_start = token_start

        if mode == "slash":
            self._populate_slash(query)
        else:
            self._schedule_file_search(query, cwd or Path.cwd())

    def _populate_slash(self, query: str) -> None:
        self.clear_options()
        q = query.strip().lower()
        scored = []
        matcher = Matcher(q) if q else None
        for spec in COMMAND_REGISTRY:
            if matcher is None:
                scored.append((1.0, spec))
            else:
                score = matcher.match(spec.slash[1:])
                if score <= 0:
                    score = matcher.match(spec.title) * 0.7
                if score > 0:
                    scored.append((score, spec))
        scored.sort(key=lambda item: -item[0])

        if not scored:
            self.display = False
            return

        for _, spec in scored[:10]:
            shortcut = f"  [dim #64748b]{escape(spec.shortcut)}[/]" if spec.shortcut else ""
            label = (
                f"[bold #38bdf8]{escape(spec.slash):<11}[/] "
                f"[dim #94a3b8]{escape(spec.description)}[/]{shortcut}"
            )
            self.add_option(Option(label, id=spec.slash))
        self.highlighted = 0
        self.display = True

    def _schedule_file_search(self, query: str, cwd: Path) -> None:
        if self._debounce_task and not self._debounce_task.done():
            self._debounce_task.cancel()
        try:
            loop = asyncio.get_running_loop()
            self._debounce_task = loop.create_task(self._debounced_file_load(query, cwd))
        except RuntimeError:
            # Synchronous context (e.g. unit test without running loop)
            self._populate_files(query, cwd)

    async def _debounced_file_load(self, query: str, cwd: Path) -> None:
        try:
            await asyncio.sleep(0.06)
            if self._cached_files is None or self._cache_root != cwd:
                files = await asyncio.to_thread(list_workspace_files, cwd)
                self._cached_files = files
                self._cache_root = cwd
            if self._mode == "file":
                self._apply_file_results(self._cached_files, query)
        except asyncio.CancelledError:
            pass

    def _populate_files(self, query: str, cwd: Path) -> None:
        self._mode = "file"
        if self._cached_files is None or self._cache_root != cwd:
            self._cached_files = list_workspace_files(cwd)
            self._cache_root = cwd
        self._apply_file_results(self._cached_files, query)

    def _apply_file_results(self, files: List[str], query: str) -> None:
        self.clear_options()
        q = query.strip()
        if not q:
            matches = files[:15]
        else:
            matcher = Matcher(q)
            scored = []
            for path_str in files:
                score = matcher.match(path_str)
                if score > 0:
                    scored.append((score, path_str))
            scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
            matches = [p for _, p in scored[:15]]

        if not matches:
            self.display = False
            return

        for rel in matches:
            self.add_option(Option(f"[#10b981]@[/]{escape(rel)}", id=rel))
        self.highlighted = 0
        self.display = True

    def get_highlighted_replacement(self, current_text: str) -> Optional[str]:
        """Compute updated input text when accepting the highlighted option."""
        if not self.is_open or self.highlighted is None:
            return None
        try:
            opt = self.get_option_at_index(self.highlighted)
        except Exception:
            return None
        value = str(opt.id or "")
        if not value:
            return None
        if self._mode == "slash":
            return f"{value} "
        if self._mode == "file":
            prefix = current_text[: self._token_start]
            return f"{prefix}@{value}{self._suffix} "
        return None

    def move_selection(self, delta: int) -> None:
        if not self.is_open or self.option_count == 0:
            return
        cur = self.highlighted if self.highlighted is not None else 0
        self.highlighted = (cur + delta) % self.option_count


class SlashHintBar(Static):
    """Backward-compatible single-line hint bar driven by COMMAND_REGISTRY."""

    COMMANDS: List[str] = list(SLASH_COMMANDS)

    DEFAULT_CSS = """
    SlashHintBar {
        width: 100%;
        height: 1;
        color: #94a3b8;
        background: transparent;
        border-bottom: solid #1e293b;
        padding: 0 1;
        display: none;
    }
    """

    def update_hint(self, text: str) -> None:
        stripped = text.strip()
        if not stripped.startswith("/"):
            self.display = False
            return
        self.display = True
        query = stripped.split()[0] if stripped else "/"
        matches = [c for c in self.COMMANDS if c.startswith(query)]
        if not matches:
            self.update("[dim]No matching commands[/]")
            return
        parts = []
        for cmd in matches[:8]:
            if cmd == query:
                parts.append(f"[bold cyan]{cmd}[/]")
            else:
                rest = cmd[len(query):]
                parts.append(f"[bold cyan]{query}[/][dim]{rest}[/]")
        self.update("  ".join(parts))


__all__ = [
    "list_workspace_files",
    "detect_completion_trigger",
    "InlineAutocompletePopup",
    "SlashHintBar",
]
