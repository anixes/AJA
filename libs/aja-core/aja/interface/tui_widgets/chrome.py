"""Borderless 1-row chrome (HeaderBar, StatusBar), SidebarPanel, ZeroStateHero, WelcomeBanner."""

from __future__ import annotations

import contextlib
import re
from typing import Any, Dict, List, Optional

from rich.cells import cell_len
from rich.markup import escape
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Label, Static

from aja.interface.tokens import (
    COLOR_BORDER,
    COLOR_ERROR,
    COLOR_INFO,
    COLOR_SUCCESS,
    COLOR_TEXT_DIM,
    COLOR_TEXT_MUTED,
    COLOR_WARNING,
    GLYPH_BULLET,
    GLYPH_COLLAPSED,
    GLYPH_ERROR,
    GLYPH_LOGO,
    GLYPH_SEPARATOR,
    GLYPH_SUCCESS,
)
from aja.interface.tui_widgets.helpers import (
    format_context_window,
    format_token_count,
    get_app_version,
    get_context_window,
    resolve_active_model_string,
)


class ModeBadge(Static):
    """Reactive badge showing current mode [BUILD] or [PLAN]."""

    DEFAULT_CSS = """
    ModeBadge {
        width: auto;
        height: 1;
        padding: 0 1;
        text-style: bold;
    }

    ModeBadge.build-mode {
        background: #10b981;
        color: #030712;
    }

    ModeBadge.plan-mode {
        background: #f59e0b;
        color: #030712;
    }
    """

    def __init__(self, mode: str = "BUILD", **kwargs) -> None:
        super().__init__(f"\\[{mode}]", **kwargs)
        self._mode = mode
        self._update_classes()

    def _update_classes(self) -> None:
        self.remove_class("build-mode", "plan-mode")
        if self._mode == "BUILD":
            self.add_class("build-mode")
        else:
            self.add_class("plan-mode")

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.update(f"\\[{mode}]")
        self._update_classes()


class AgentBadge(Static):
    """Reactive badge showing active agent specialist."""

    DEFAULT_CSS = """
    AgentBadge {
        width: auto;
        height: 1;
        padding: 0 1;
        text-style: bold;
        color: #06b6d4;
    }
    """

    def __init__(self, agent_name: str = "Generalist", **kwargs) -> None:
        self._agent_name = agent_name
        super().__init__(escape(str(agent_name)), **kwargs)

    def set_agent(self, agent_name: str) -> None:
        self._agent_name = agent_name
        self.update(escape(str(agent_name)))


class ModelBadge(Static):
    """Static widget showing full active model name."""

    DEFAULT_CSS = """
    ModelBadge {
        width: auto;
        height: 1;
        padding: 0;
        color: #38bdf8;
    }
    """

    def __init__(self, model_name: str, **kwargs) -> None:
        self._model_name = model_name
        super().__init__(escape(str(model_name)), **kwargs)

    def set_model(self, model_name: str, max_len: Optional[int] = None) -> None:
        self._model_name = model_name
        display = model_name
        if max_len and len(display) > max_len and max_len > 4:
            display = display[: max_len - 2] + ".."
        self.update(escape(str(display)))


class TokenBadge(Static):
    """Live token meter with context percentage and semantic threshold coloring."""

    DEFAULT_CSS = """
    TokenBadge {
        width: auto;
        height: 1;
        padding: 0;
        color: #94a3b8;
    }
    """

    def __init__(self, used: int = 0, total: Optional[int] = 128000, **kwargs) -> None:
        self.used = used
        self.total = total
        self._prompt: Optional[int] = None
        self._completion: Optional[int] = None
        super().__init__(self._format_text(), **kwargs)

    def _color_for_pct(self, pct: float) -> str:
        if pct >= 90:
            return COLOR_ERROR
        if pct >= 70:
            return COLOR_WARNING
        return COLOR_TEXT_MUTED

    def _format_plain(self) -> str:
        used_str = format_token_count(self.used)
        if self.total and self.total > 0:
            total_str = format_context_window(self.total)
            pct = (self.used / self.total) * 100.0
            pct_str = f"{pct:.0f}%" if pct >= 1 or self.used == 0 else "<1%"
            return f"{used_str}/{total_str} ({pct_str})"
        return f"{used_str} tok"

    def _format_text(self) -> str:
        used_str = format_token_count(self.used)
        if self.total and self.total > 0:
            total_str = format_context_window(self.total)
            pct = (self.used / self.total) * 100.0
            color = self._color_for_pct(pct)
            pct_str = f"{pct:.0f}%" if pct >= 1 or self.used == 0 else "<1%"
            return f"[{color}]{used_str}/{total_str} ({pct_str})[/]"
        return f"[{COLOR_TEXT_MUTED}]{used_str} tok[/]"

    def update_tokens(
        self,
        used: int,
        total: Optional[int] = None,
        prompt: Optional[int] = None,
        completion: Optional[int] = None,
    ) -> None:
        self.used = max(0, int(used))
        if total is not None:
            self.total = total
        self._prompt = prompt
        self._completion = completion
        self.update(self._format_text())

    def set_context_window(self, total: Optional[int]) -> None:
        self.total = total
        self.update(self._format_text())


class LeaderBadge(Static):
    """Transient pill shown while Ctrl+X leader chord mode is active."""

    DEFAULT_CSS = """
    LeaderBadge {
        width: auto;
        height: 1;
        padding: 0 1;
        margin-left: 1;
        background: #38bdf8;
        color: #030712;
        text-style: bold;
        display: none;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__("LEADER", **kwargs)

    def set_active(self, active: bool) -> None:
        self.display = active


class ShortcutsHint(Static):
    """Responsive right-aligned keyboard hints."""

    DEFAULT_CSS = """
    ShortcutsHint {
        width: 1fr;
        height: 1;
        text-align: right;
        color: #64748b;
    }
    """

    FULL_HINT = f"Ctrl+P Palette {GLYPH_SEPARATOR} Ctrl+X Leader {GLYPH_SEPARATOR} Ctrl+X h Help"
    COMPACT_HINT = f"Ctrl+P {GLYPH_SEPARATOR} Ctrl+X"

    def __init__(self, **kwargs) -> None:
        super().__init__(self.FULL_HINT, **kwargs)

    def set_width_tier(self, available_width: int) -> None:
        if available_width >= len(self.FULL_HINT) + 2:
            self.display = True
            self.update(self.FULL_HINT)
        elif available_width >= len(self.COMPACT_HINT) + 2:
            self.display = True
            self.update(self.COMPACT_HINT)
        else:
            self.display = False


class StatusBar(Horizontal):
    """Borderless 1-row responsive status bar pinned to the bottom of the screen."""

    DEFAULT_CSS = """
    StatusBar {
        dock: bottom;
        width: 100%;
        height: 1;
        background: #060d1b;
        border: none;
        color: #94a3b8;
        padding: 0 1;
        overflow: hidden;
    }

    StatusBar .status-sep {
        width: auto;
        height: 1;
        color: #334155;
        margin: 0 1;
    }
    """

    def __init__(
        self,
        mode: str = "BUILD",
        model_name: Optional[str] = None,
        agent_name: str = "Generalist",
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        resolved_model = model_name or resolve_active_model_string()
        self._model_name = resolved_model
        self._agent_name = agent_name
        self.mode_badge = ModeBadge(mode)
        self.agent_badge = AgentBadge(agent_name)
        self.model_badge = ModelBadge(resolved_model)
        self.token_badge = TokenBadge(used=0, total=get_context_window(resolved_model))
        self.leader_badge = LeaderBadge()
        self.shortcuts_hint = ShortcutsHint()

    def compose(self) -> ComposeResult:
        yield self.mode_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep", id="sep-agent")
        yield self.agent_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep", id="sep-model")
        yield self.model_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep", id="sep-token")
        yield self.token_badge
        yield self.leader_badge
        yield self.shortcuts_hint

    def on_mount(self) -> None:
        self.apply_responsive_width(self.size.width or 120)

    def on_resize(self, event: Any) -> None:
        width = getattr(getattr(event, "size", None), "width", 0) or self.size.width or 120
        self.apply_responsive_width(width)

    def apply_responsive_width(self, width: int) -> None:
        """Collapse secondary elements on narrow terminals so nothing clips or overflows."""
        show_agent = width >= 66
        self.agent_badge.display = show_agent
        with contextlib.suppress(Exception):
            self.query_one("#sep-agent", Static).display = show_agent
        if width < 80:
            model_display_len = min(len(self._model_name), 16)
            self.model_badge.set_model(self._model_name, max_len=16)
        elif width < 100:
            model_display_len = min(len(self._model_name), 24)
            self.model_badge.set_model(self._model_name, max_len=24)
        else:
            # Never prematurely truncate model names on >= 100 cols
            model_display_len = len(self._model_name)
            self.model_badge.set_model(self._model_name, max_len=None)

        # Compute exact remaining width for right-aligned ShortcutsHint so it never clips.
        mode_w = len(self.mode_badge._mode) + 4  # [MODE] + 2 padding
        agent_w = (3 + len(self._agent_name) + 2) if show_agent else 0
        model_w = 3 + model_display_len
        token_w = 3 + len(self.token_badge._format_plain())
        leader_w = 9 if self.leader_badge.display else 0  # margin-left(1) + pad(2) + "LEADER"(6)
        used_w = 2 + mode_w + agent_w + model_w + token_w + leader_w  # 2 = StatusBar horizontal padding
        self.shortcuts_hint.set_width_tier(width - used_w)

    def set_mode(self, mode: str) -> None:
        self.mode_badge.set_mode(mode)
        self.apply_responsive_width(self.size.width or 120)

    def set_agent(self, agent_name: str) -> None:
        self._agent_name = agent_name
        self.agent_badge.set_agent(agent_name)
        self.apply_responsive_width(self.size.width or 120)

    def set_model(self, model_name: str) -> None:
        self._model_name = model_name
        self.token_badge.set_context_window(get_context_window(model_name))
        self.apply_responsive_width(self.size.width or 120)

    def set_leader_active(self, active: bool) -> None:
        self.leader_badge.set_active(active)
        self.apply_responsive_width(self.size.width or 120)


class HeaderBar(Static):
    """Borderless 1-row top bar showing AJA OS, session title, workspace, optional branch, agent."""

    DEFAULT_CSS = """
    HeaderBar {
        dock: top;
        width: 100%;
        height: 1;
        background: #060d1b;
        border: none;
        padding: 0 1;
        color: #94a3b8;
        overflow: hidden;
    }
    """

    def __init__(
        self,
        workspace_path: str,
        git_branch: str = "",
        session_title: str = "New session",
        agent_name: str = "Generalist",
        **kwargs,
    ) -> None:
        self.workspace_path = workspace_path
        self.git_branch = git_branch
        self.session_title = session_title
        self.agent_name = agent_name
        self.header_text = self._build_text(width=120)
        super().__init__(self.header_text, **kwargs)

    def _build_text(self, width: int = 120) -> str:
        sep = f" [dim {COLOR_BORDER}]{GLYPH_SEPARATOR}[/] "
        parts = [f"[bold {COLOR_INFO}]{GLYPH_LOGO} AJA OS[/]"]

        if width >= 92 and self.session_title:
            title = self.session_title
            if len(title) > 28:
                title = title[:25] + "..."
            parts.append(f"[#f1f5f9]{escape(title)}[/]")

        ws = self.workspace_path
        max_ws = 32 if width >= 100 else 18
        if len(ws) > max_ws:
            ws = "..." + ws[-(max_ws - 3):]
        parts.append(f"[#94a3b8]{escape(ws)}[/]")

        # Only show branch when actually inside a git repository — never fake "main"
        if self.git_branch:
            br = self.git_branch if len(self.git_branch) <= 22 else self.git_branch[:19] + "..."
            parts.append(f"[#38bdf8]{escape(br)}[/]")

        if width >= 88 and self.agent_name:
            parts.append(f"[dim #06b6d4]{escape(self.agent_name)}[/]")

        return sep.join(parts)

    def _refresh_header(self, width: Optional[int] = None) -> None:
        w = width if width is not None else (self.size.width or 120)
        self.header_text = self._build_text(width=w)
        with contextlib.suppress(Exception):
            self.update(self.header_text)

    def on_resize(self, event: Any) -> None:
        width = getattr(getattr(event, "size", None), "width", 0) or self.size.width or 120
        self._refresh_header(width=width)

    def set_session_title(self, title: str) -> None:
        self.session_title = title or "New session"
        self._refresh_header()

    def set_agent(self, agent_name: str) -> None:
        self.agent_name = agent_name
        self._refresh_header()

    def set_branch(self, git_branch: str) -> None:
        self.git_branch = git_branch
        self._refresh_header()


class SidebarPanel(Container):
    """Collapsible inspector sidebar (Ctrl+B / Ctrl+X b, width 30)."""

    DEFAULT_CSS = """
    SidebarPanel {
        width: 30;
        height: 100%;
        background: #060d1b;
        border-right: solid #1e293b;
        padding: 1 1;
        display: none;
    }

    SidebarPanel.visible {
        display: block;
    }

    .sidebar-section {
        text-style: bold;
        color: #38bdf8;
        margin-top: 1;
    }

    .sidebar-section-first {
        text-style: bold;
        color: #38bdf8;
    }

    .sidebar-text {
        color: #94a3b8;
        height: auto;
    }

    #sidebar-tool-log, #sidebar-files-log, #sidebar-sessions-log {
        height: auto;
        max-height: 8;
        overflow-y: auto;
    }

    SidebarPanel Button.sidebar-session-btn {
        width: 100%;
        height: 1;
        min-height: 1;
        border: none;
        background: transparent;
        color: #94a3b8;
        text-align: left;
        padding: 0;
    }

    SidebarPanel Button.sidebar-session-btn:hover,
    SidebarPanel Button.sidebar-session-btn:focus {
        background: #0a1526;
        color: #38bdf8;
    }
    """

    class SessionSelected(Message):
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            super().__init__()

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._tool_entries: List[str] = []
        self._modified_files: List[str] = []
        self._recent_sessions: List[Dict[str, Any]] = []
        self._session_title: str = "New session"
        self._mode: str = "BUILD"
        self._agent: str = "Generalist"
        self._model: str = ""
        self._tokens_used: int = 0
        self._tokens_total: Optional[int] = None

    def compose(self) -> ComposeResult:
        yield Label(f"{GLYPH_LOGO} SESSION", classes="sidebar-section-first")
        yield Static("", id="sidebar-session-info", classes="sidebar-text")
        yield Label("CONTEXT", classes="sidebar-section")
        yield Static("", id="sidebar-context-info", classes="sidebar-text")
        yield Label("MODIFIED FILES", classes="sidebar-section")
        yield VerticalScroll(id="sidebar-files-log")
        yield Label("TOOL HISTORY", classes="sidebar-section")
        yield VerticalScroll(id="sidebar-tool-log")
        yield Label("RECENT SESSIONS", classes="sidebar-section")
        yield VerticalScroll(id="sidebar-sessions-log")

    def on_mount(self) -> None:
        self._render_session_info()
        self._render_context_info()
        self._render_files()
        self._render_sessions()

    def toggle_visibility(self) -> None:
        if self.has_class("visible"):
            self.remove_class("visible")
        else:
            self.add_class("visible")

    def update_session_meta(
        self,
        *,
        title: Optional[str] = None,
        mode: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        if title is not None:
            self._session_title = title
        if mode is not None:
            self._mode = mode
        if agent is not None:
            self._agent = agent
        if model is not None:
            self._model = model
        self._render_session_info()

    def update_mode(self, mode: str) -> None:
        self.update_session_meta(mode=mode)

    def _render_session_info(self) -> None:
        if not self.is_attached:
            return
        mode_color = COLOR_SUCCESS if self._mode == "BUILD" else COLOR_WARNING
        title = self._session_title[:24] + "..." if len(self._session_title) > 27 else self._session_title
        model_line = self._model[:24] + ".." if len(self._model) > 26 else self._model
        text = (
            f"[#f1f5f9]{escape(title)}[/]\n"
            f"[{mode_color}]\\[{self._mode}][/]  [#06b6d4]{escape(self._agent)}[/]\n"
            f"[dim]{escape(model_line)}[/]"
        )
        with contextlib.suppress(Exception):
            self.query_one("#sidebar-session-info", Static).update(text)

    def update_context(self, used: int, total: Optional[int]) -> None:
        self._tokens_used = max(0, used)
        self._tokens_total = total
        self._render_context_info()

    def _render_context_info(self) -> None:
        if not self.is_attached:
            return
        used_str = format_token_count(self._tokens_used)
        if self._tokens_total and self._tokens_total > 0:
            pct = min(100.0, (self._tokens_used / self._tokens_total) * 100.0)
            filled = int(round((pct / 100.0) * 12))
            bar = "▓" * filled + "░" * (12 - filled)
            color = COLOR_ERROR if pct >= 90 else (COLOR_WARNING if pct >= 70 else COLOR_INFO)
            total_str = format_context_window(self._tokens_total)
            text = f"[{color}]{bar}[/] {pct:.0f}%\n[dim]{used_str} / {total_str} tokens[/]"
        else:
            text = f"[dim]{used_str} tokens[/]"
        with contextlib.suppress(Exception):
            self.query_one("#sidebar-context-info", Static).update(text)

    def add_modified_file(self, path: str) -> None:
        clean = (path or "").strip()
        if not clean or clean in self._modified_files:
            return
        self._modified_files.append(clean)
        if len(self._modified_files) > 20:
            self._modified_files = self._modified_files[-20:]
        self._render_files()

    def _render_files(self) -> None:
        if not self.is_attached:
            return
        try:
            box = self.query_one("#sidebar-files-log", VerticalScroll)
            box.remove_children()
            if not self._modified_files:
                box.mount(Static("[dim #64748b]None yet[/]"))
                return
            for p in self._modified_files:
                short = p if len(p) <= 25 else "..." + p[-22:]
                box.mount(Static(f"[#10b981]{GLYPH_BULLET}[/] {escape(short)}"))
        except Exception:
            pass

    def add_tool_entry(self, name: str, success: bool, duration_ms: float) -> None:
        icon = GLYPH_SUCCESS if success else GLYPH_ERROR
        color = "green" if success else "red"
        safe_name = escape(str(name))
        dur = f"{duration_ms:.0f}ms" if duration_ms < 1000 else f"{duration_ms / 1000:.1f}s"
        entry = f"[{color}]{icon}[/] {safe_name} [dim]({dur})[/]"
        self._tool_entries.append(entry)
        if len(self._tool_entries) > 15:
            self._tool_entries.pop(0)
        if not self.is_attached:
            return
        try:
            log = self.query_one("#sidebar-tool-log", VerticalScroll)
            log.remove_children()
            for e in self._tool_entries:
                log.mount(Static(e))
            log.scroll_end(animate=False)
        except Exception:
            pass

    def set_recent_sessions(self, sessions: List[Dict[str, Any]]) -> None:
        self._recent_sessions = list(sessions)[:5]
        self._render_sessions()

    def _render_sessions(self) -> None:
        if not self.is_attached:
            return
        try:
            box = self.query_one("#sidebar-sessions-log", VerticalScroll)
            box.remove_children()
            if not self._recent_sessions:
                box.mount(Static("[dim #64748b]No saved sessions[/]"))
                return
            for s in self._recent_sessions:
                title = str(s.get("title") or s.get("id") or "Session")
                if len(title) > 22:
                    title = title[:19] + "..."
                sid = str(s.get("id") or "")
                box.mount(
                    Button(
                        Text(f"{GLYPH_COLLAPSED} {title}"),
                        name=sid,
                        classes="sidebar-session-btn",
                    )
                )
        except Exception:
            pass

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("sidebar-session-btn") and event.button.name:
            event.stop()
            self.post_message(self.SessionSelected(event.button.name))

    def reset_for_new_session(self, title: str = "New session") -> None:
        self._tool_entries.clear()
        self._modified_files.clear()
        self._tokens_used = 0
        self._session_title = title
        self._render_session_info()
        self._render_context_info()
        self._render_files()
        if self.is_attached:
            try:
                log = self.query_one("#sidebar-tool-log", VerticalScroll)
                log.remove_children()
            except Exception:
                pass


class ZeroStateHero(Container):
    """Compact OpenCode-style home screen shown at turn 0.

    Fits comfortably inside 80x24 with zero scrollbar:
    - Clean AJA OS wordmark + real package version
    - 1-line honest status strip (hides Branch outside git repo, real model & context)
    - Clickable recent sessions (up to 4)
    - Concise key hints
    """

    class OpenSession(Message):
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            super().__init__()

    DEFAULT_CSS = """
    ZeroStateHero {
        width: 100%;
        height: 1fr;
        background: transparent;
        align: center middle;
        padding: 1 2;
    }

    ZeroStateHero .hero-wordmark {
        width: 100%;
        text-align: center;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-status {
        width: 100%;
        text-align: center;
        color: #94a3b8;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-recent-wrap {
        width: 100%;
        height: auto;
        align: center top;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-recent {
        width: 60;
        max-width: 100%;
        height: auto;
        align: center top;
    }

    ZeroStateHero .hero-recent-title {
        width: 100%;
        text-align: center;
        color: #64748b;
        margin-bottom: 0;
    }

    ZeroStateHero Button.recent-session-btn {
        width: 100%;
        height: 1;
        min-height: 1;
        border: none;
        background: transparent;
        color: #cbd5e1;
        text-align: left;
        padding: 0 2;
    }

    ZeroStateHero Button.recent-session-btn:hover,
    ZeroStateHero Button.recent-session-btn:focus {
        background: #0a1526;
        color: #38bdf8;
    }

    ZeroStateHero .hero-hints {
        width: 100%;
        text-align: center;
        color: #64748b;
    }
    """

    def __init__(
        self,
        model_name: str,
        workspace_path: str,
        git_branch: str = "",
        agent_name: str = "Generalist",
        context_status: Optional[str] = None,
        recent_sessions: Optional[List[Dict[str, Any]]] = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.model_name = model_name
        self.workspace_path = workspace_path
        self.git_branch = git_branch
        self.agent_name = agent_name
        self.version = get_app_version()
        if context_status is not None:
            self.context_status = context_status
        else:
            ctx = format_context_window(get_context_window(model_name))
            self.context_status = ctx
        self.recent_sessions = list(recent_sessions or [])[:4]

        self.header_text = (
            f"[bold #38bdf8]{GLYPH_LOGO}  A J A   O S[/]  "
            f"[dim #64748b]v{escape(self.version)}[/]"
        )
        self.capsules_text = self._format_status()
        self.hints_text = (
            f"[bold #38bdf8]Tab[/] mode {GLYPH_BULLET} "
            f"[bold #38bdf8]/[/] commands {GLYPH_BULLET} "
            f"[bold #38bdf8]@[/] files {GLYPH_BULLET} "
            f"[bold #38bdf8]![/] shell {GLYPH_BULLET} "
            f"[bold #38bdf8]Ctrl+P[/] palette {GLYPH_BULLET} "
            f"[bold #38bdf8]Ctrl+X[/] leader"
        )

    @staticmethod
    def _clean_token(text: str) -> str:
        """Replace embedded control whitespace with spaces and trim outer whitespace."""
        return re.sub(r"[\r\n\t]+", " ", text or "").strip()

    @staticmethod
    def _compact_workspace(path: str) -> str:
        """Return directory basename for compact status rendering on narrow viewports."""
        raw = ZeroStateHero._clean_token(path)
        cleaned = raw.rstrip("/\\")
        if not cleaned or cleaned in ("~", "/"):
            return raw
        parts = [p for p in re.split(r"[/\\]", cleaned) if p]
        if not parts:
            return raw
        if len(parts) == 1 and parts[0].endswith(":"):
            return raw
        return parts[-1]

    @staticmethod
    def _truncate_token(text: str, max_width: int) -> str:
        """Truncate a single status token to fit within max_width terminal cells."""
        if max_width <= 0 or cell_len(text) <= max_width:
            return text
        if max_width <= 3:
            out: List[str] = []
            used = 0
            for ch in text:
                w = cell_len(ch)
                if used + w > max_width:
                    break
                out.append(ch)
                used += w
            return "".join(out)
        limit = max_width - 3
        out = []
        used = 0
        for ch in text:
            w = cell_len(ch)
            if used + w > limit:
                break
            out.append(ch)
            used += w
        return "".join(out) + "..."

    def _resolve_available_width(self, width: Optional[int] = None) -> Optional[int]:
        if width is not None and width > 0:
            return width
        if self.content_region.width > 0:
            return self.content_region.width
        if self.size.width > 0:
            return self.size.width
        parent = self.parent
        pad = self.styles.padding
        pad_x = pad.left + pad.right
        if parent is not None:
            parent_content_w = getattr(getattr(parent, "content_region", None), "width", 0)
            if parent_content_w > 0:
                avail = parent_content_w - pad_x
                if avail > 0:
                    return avail
        if self.is_attached and self.app.size.width > 0:
            parent_pad_x = 0
            if parent is not None and hasattr(parent, "styles"):
                parent_pad = parent.styles.padding
                parent_pad_x = parent_pad.left + parent_pad.right
            avail = self.app.size.width - parent_pad_x - pad_x
            with contextlib.suppress(Exception):
                sb = self.app.query_one("#sidebar-panel")
                if sb.has_class("visible"):
                    sb_w = sb.outer_size.width or 30
                    avail -= sb_w
            if avail > 0:
                return avail
        return None

    def _format_status(self, max_width: Optional[int] = None) -> str:
        sep = f" [dim #334155]{GLYPH_SEPARATOR}[/] "
        sep_plain = f" {GLYPH_SEPARATOR} "

        agent = self._clean_token(self.agent_name)
        model = self._clean_token(self.model_name)
        ctx = self._clean_token(self.context_status)
        full_ws = self._clean_token(self.workspace_path)
        branch = self._clean_token(self.git_branch)

        primary: List[tuple[str, str]] = []
        if agent:
            primary.append((agent, f"[#06b6d4]{escape(agent)}[/]"))
        if model:
            primary.append((model, f"[#f1f5f9]{escape(model)}[/]"))
        if ctx:
            primary.append((ctx, f"[dim]{escape(ctx)}[/]"))

        def _location_tokens(ws: str) -> List[tuple[str, str]]:
            items: List[tuple[str, str]] = []
            if ws:
                items.append((ws, f"[#94a3b8]{escape(ws)}[/]"))
            if branch:
                items.append((branch, f"[#38bdf8]{escape(branch)}[/]"))
            return items

        def _join_markup(items: List[tuple[str, str]]) -> str:
            return sep.join(markup for _, markup in items)

        def _join_width(items: List[tuple[str, str]]) -> int:
            return cell_len(sep_plain.join(plain for plain, _ in items))

        compact_ws = self._compact_workspace(full_ws)
        full_loc = _location_tokens(full_ws)
        all_full = primary + full_loc

        if max_width is None or max_width <= 0:
            return _join_markup(all_full)

        # 1. Full single line when it fits comfortably.
        if _join_width(all_full) <= max_width:
            return _join_markup(all_full)

        # 2. Single line with compact workspace basename.
        compact_loc = _location_tokens(compact_ws)
        all_compact = primary + compact_loc
        if compact_ws != full_ws and _join_width(all_compact) <= max_width:
            return _join_markup(all_compact)

        # 3. Clean 2-line grouping: agent/model/context on line 1, workspace/branch on line 2.
        lines: List[str] = []

        def _append_group(items: List[tuple[str, str]]) -> None:
            if not items:
                return
            if _join_width(items) <= max_width:
                lines.append(_join_markup(items))
                return
            # Split individual tokens onto separate lines so separators never dangle.
            for plain, markup in items:
                if cell_len(plain) <= max_width:
                    lines.append(markup)
                else:
                    truncated = self._truncate_token(plain, max_width)
                    if not truncated:
                        continue
                    escaped = escape(truncated)
                    if markup.startswith("[") and markup.endswith("[/]"):
                        open_end = markup.index("]") + 1
                        lines.append(f"{markup[:open_end]}{escaped}[/]")
                    else:
                        lines.append(escaped)

        _append_group(primary)
        if _join_width(full_loc) <= max_width:
            _append_group(full_loc)
        else:
            _append_group(compact_loc)
        return "\n".join(lines)

    def _refresh_status(self, max_width: Optional[int] = None) -> None:
        avail = self._resolve_available_width(max_width)
        self.capsules_text = self._format_status(max_width=avail)
        with contextlib.suppress(Exception):
            self.query_one(".hero-status", Static).update(self.capsules_text)

    def on_mount(self) -> None:
        self._refresh_status()

    def on_resize(self, event: Any) -> None:
        container_sz = getattr(event, "container_size", None)
        avail = getattr(container_sz, "width", 0) or self.size.width
        if avail <= 0:
            outer = getattr(getattr(event, "size", None), "width", 0)
            pad = self.styles.padding
            avail = max(1, outer - pad.left - pad.right) if outer > 0 else 0
        self._refresh_status(max_width=avail or None)

    def set_agent(self, agent_name: str) -> None:
        self.agent_name = agent_name
        self._refresh_status()

    def set_model(self, model_name: str) -> None:
        self.model_name = model_name
        ctx = format_context_window(get_context_window(model_name))
        self.context_status = ctx
        self._refresh_status()

    def compose(self) -> ComposeResult:
        yield Static(self.header_text, classes="hero-wordmark")
        yield Static(self.capsules_text, classes="hero-status")
        if self.recent_sessions:
            with Container(classes="hero-recent-wrap"), Container(classes="hero-recent"):
                yield Static("Recent sessions", classes="hero-recent-title")
                for idx, sess in enumerate(self.recent_sessions):
                    sid = str(sess.get("id") or f"s{idx}")
                    title = str(sess.get("title") or sid)
                    if len(title) > 46:
                        title = title[:43] + "..."
                    yield Button(
                        Text(f"{GLYPH_COLLAPSED} {title}"),
                        id=f"recent-sess-{idx}",
                        name=sid,
                        classes="recent-session-btn",
                    )
        yield Static(self.hints_text, classes="hero-hints")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("recent-session-btn") and event.button.name:
            event.stop()
            self.post_message(self.OpenSession(event.button.name))


class WelcomeBanner(Container):
    """Legacy welcome banner retained for backward compatibility."""

    DEFAULT_CSS = """
    WelcomeBanner {
        width: 100%;
        height: auto;
        padding: 1 2;
        background: #060d1b;
        border: round #1e293b;
        color: #f1f5f9;
        margin-bottom: 1;
    }
    """

    def __init__(self, model_name: str, workspace_path: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.model_name = model_name
        self.workspace_path = workspace_path
        self.welcome_text = (
            f"[bold #38bdf8]{GLYPH_LOGO}  A J A   O S[/]  [dim #94a3b8]v{escape(get_app_version())}[/]\n"
            f"[dim #64748b]Model:[/] [bold #06b6d4]{escape(self.model_name)}[/]   "
            f"[dim #64748b]Workspace:[/] [bold #94a3b8]{escape(self.workspace_path)}[/]"
        )

    def compose(self) -> ComposeResult:
        yield Static(self.welcome_text, id="welcome-text")


__all__ = [
    "ModeBadge",
    "AgentBadge",
    "ModelBadge",
    "TokenBadge",
    "LeaderBadge",
    "ShortcutsHint",
    "StatusBar",
    "HeaderBar",
    "SidebarPanel",
    "ZeroStateHero",
    "WelcomeBanner",
]
