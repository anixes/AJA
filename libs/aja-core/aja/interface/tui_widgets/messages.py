"""Conversation timeline widgets: User, Markdown Assistant, Tool, Diff, Thinking, Approval, Swarm."""

from __future__ import annotations

import contextlib
import re
import time
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional

from rich.markdown import Markdown
from rich.markup import escape
from textual import events
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Button, Static

from aja.interface.tokens import (
    BRAILLE_SPINNER_FRAMES,
    COLOR_ACCENT,
    COLOR_ERROR,
    COLOR_INFO,
    COLOR_PURPLE,
    COLOR_SUCCESS,
    COLOR_WARNING,
    GLYPH_BULLET,
    GLYPH_COLLAPSED,
    GLYPH_ERROR,
    GLYPH_EXPANDED,
    GLYPH_LOGO,
    GLYPH_SPINNER_DEFAULT,
    GLYPH_SUCCESS,
    GLYPH_WARN,
)


class UserMessage(Static):
    """Compact user prompt bubble with sky-blue left gutter, mode tag, and timestamp."""

    DEFAULT_CSS = """
    UserMessage {
        width: 100%;
        height: auto;
        background: #060d1b;
        color: #f1f5f9;
        padding: 0 1;
        margin: 1 0 0 0;
        border: none;
        border-left: thick #38bdf8;
    }
    """

    def __init__(self, content: str, mode: str = "BUILD", timestamp: Optional[str] = None, **kwargs) -> None:
        self.raw_content = content
        self.mode = mode
        ts = timestamp or datetime.now().strftime("%H:%M")
        mode_color = COLOR_SUCCESS if mode == "BUILD" else COLOR_WARNING
        header = (
            f"[bold {COLOR_INFO}]{GLYPH_COLLAPSED} You[/] "
            f"[{mode_color}]\\[{mode}][/] [dim #64748b]{ts}[/]\n"
            f"{escape(str(content))}"
        )
        super().__init__(header, **kwargs)


class AssistantMessage(Container):
    """Streamed assistant reply with throttled Rich Markdown rendering.

    Preserves ``_buffer`` and ``_rendered_text`` (raw markdown string) for
    compatibility with existing stream tests.
    """

    DEFAULT_CSS = """
    AssistantMessage {
        width: 100%;
        height: auto;
        background: transparent;
        color: #f1f5f9;
        padding: 0 1;
        margin: 1 0;
        border: none;
        border-left: thick #06b6d4;
    }

    AssistantMessage .assistant-header {
        width: 100%;
        height: 1;
        color: #06b6d4;
    }

    AssistantMessage .assistant-body {
        width: 100%;
        height: auto;
        color: #f1f5f9;
        background: transparent;
    }

    AssistantMessage .assistant-footer {
        width: 100%;
        height: 1;
        color: #64748b;
        display: none;
    }
    """

    def __init__(self, model_name: str = "", **kwargs) -> None:
        super().__init__(**kwargs)
        self._buffer: List[str] = []
        self._rendered_text: str = ""
        self._model_name = model_name
        self._t0: float = time.monotonic()
        self._last_flush_time: float = self._t0
        self._flush_interval: float = 0.08  # ~12 FPS
        self._max_buffer_size: int = 15
        self._finalized: bool = False
        self._header_widget = Static(
            f"[bold {COLOR_ACCENT}]{GLYPH_COLLAPSED} AJA[/]",
            classes="assistant-header",
            id=f"asst-hdr-{id(self)}",
        )
        self._body_widget = Static(
            "[dim]...[/dim]",
            classes="assistant-body",
            id=f"asst-bdy-{id(self)}",
        )
        self._footer_widget = Static(
            "",
            classes="assistant-footer",
            id=f"asst-ftr-{id(self)}",
        )

    def compose(self) -> ComposeResult:
        yield self._header_widget
        yield self._body_widget
        yield self._footer_widget

    def _render_markdown(self, text: str) -> Markdown:
        return Markdown(text, code_theme="monokai", hyperlinks=True)

    def update(self, renderable: Any) -> None:
        """Backward-compatible update helper delegating to body widget."""
        with contextlib.suppress(Exception):
            self._body_widget.update(renderable)

    def append_delta(self, token: str) -> None:
        self._buffer.append(token)
        now = time.monotonic()
        if len(self._buffer) >= self._max_buffer_size or (now - self._last_flush_time) >= self._flush_interval:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        chunk = "".join(self._buffer)
        self._buffer.clear()
        self._last_flush_time = time.monotonic()
        self._rendered_text += chunk
        if self.is_attached:
            try:
                self._body_widget.update(self._render_markdown(self._rendered_text))
            except Exception:
                self._body_widget.update(escape(self._rendered_text))

    def finalize(self, complete_text: str, model_name: Optional[str] = None) -> None:
        self._buffer.clear()
        self._rendered_text = complete_text
        self._finalized = True
        if model_name:
            self._model_name = model_name
        elapsed = max(0.0, time.monotonic() - self._t0)
        if self.is_attached:
            try:
                self._body_widget.update(self._render_markdown(complete_text))
            except Exception:
                self._body_widget.update(escape(complete_text))
            meta_parts = []
            if self._model_name:
                meta_parts.append(escape(self._model_name))
            if elapsed >= 0.05:
                meta_parts.append(f"{elapsed:.1f}s")
            if meta_parts:
                self._footer_widget.update(f"[dim #64748b]{f' {GLYPH_BULLET} '.join(meta_parts)}[/]")
                self._footer_widget.display = True


class ToolExecutionCard(Container):
    """Collapsible card displaying tool status, braille spinner, duration, and output."""

    DEFAULT_CSS = """
    ToolExecutionCard {
        width: 100%;
        height: auto;
        background: #060d1b;
        border: round #1e293b;
        margin: 0 0 1 0;
        padding: 0 1;
    }

    ToolExecutionCard:hover {
        border: round #38bdf8;
    }

    ToolExecutionCard .tool-header {
        width: 100%;
        height: 1;
        color: #f1f5f9;
    }

    ToolExecutionCard .tool-body {
        display: none;
        width: 100%;
        height: auto;
        max-height: 14;
        margin-top: 1;
        padding: 0 1;
        background: #030712;
        border: solid #1e293b;
        color: #94a3b8;
        overflow-y: scroll;
    }

    ToolExecutionCard.expanded .tool-body {
        display: block;
    }
    """

    def __init__(self, tool_name: str, args_summary: str = "", **kwargs) -> None:
        super().__init__(**kwargs)
        self.tool_name = tool_name
        self.args_summary = args_summary
        self._is_running = True
        self._duration_ms: float = 0.0
        self._success: bool = True
        self._details: str = ""
        self._expanded: bool = False
        self._frame_idx: int = 0
        self._spinner_timer: Any = None

    def _running_header(self) -> str:
        frame = BRAILLE_SPINNER_FRAMES[self._frame_idx % len(BRAILLE_SPINNER_FRAMES)]
        summary = f" [dim]({escape(str(self.args_summary))})[/dim]" if self.args_summary else ""
        return f"[bold {COLOR_INFO}]{frame} {escape(self.tool_name)}[/]{summary}  [dim cyan]running...[/]"

    def compose(self) -> ComposeResult:
        yield Static(
            self._running_header(),
            classes="tool-header",
            id=f"header-{id(self)}",
        )
        yield Vertical(classes="tool-body", id=f"body-{id(self)}")

    def on_mount(self) -> None:
        if self._is_running:
            with contextlib.suppress(Exception):
                self._spinner_timer = self.set_interval(0.1, self._tick_spinner)

    def on_unmount(self) -> None:
        self._stop_spinner()

    def _stop_spinner(self) -> None:
        if self._spinner_timer is not None:
            with contextlib.suppress(Exception):
                self._spinner_timer.stop()
            self._spinner_timer = None

    def _tick_spinner(self) -> None:
        if not self._is_running or not self.is_attached:
            self._stop_spinner()
            return
        self._frame_idx += 1
        try:
            self.query_one(f"#header-{id(self)}", Static).update(self._running_header())
        except Exception:
            self._stop_spinner()

    def on_click(self) -> None:
        self.toggle_expanded()

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        if self._expanded:
            self.add_class("expanded")
        else:
            self.remove_class("expanded")

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)

    def finish(self, success: bool, duration_ms: float, details: str = "") -> None:
        self._is_running = False
        self._stop_spinner()
        self._success = success
        self._duration_ms = duration_ms
        self._details = details

        status_mark = GLYPH_SUCCESS if success else GLYPH_ERROR
        status_color = COLOR_SUCCESS if success else COLOR_ERROR
        summary = f" [dim]({escape(str(self.args_summary))})[/dim]" if self.args_summary else ""
        dur_str = f"{duration_ms:.0f}ms" if duration_ms < 1000 else f"{duration_ms / 1000:.1f}s"
        hint = " [dim italic]— click to toggle output[/dim italic]" if details else ""

        try:
            header_widget = self.query_one(f"#header-{id(self)}", Static)
            header_widget.update(
                f"[bold {status_color}]{status_mark} {escape(self.tool_name)}[/]{summary} [dim]({dur_str})[/]{hint}"
            )
            if details:
                body_widget = self.query_one(f"#body-{id(self)}", Vertical)
                body_widget.remove_children()
                body_widget.mount(Static(details, markup=False))
        except Exception:
            pass


class SwarmTelemetryMessage(Message):
    """Textual message conveying an asynchronous Swarm EventBus event to the main UI loop."""

    def __init__(self, event_type: str, payload: Dict[str, Any]) -> None:
        super().__init__()
        self.event_type = event_type
        self.payload = payload


class SwarmMissionCard(Container):
    """OpenCode-styled compound widget for autonomous Swarm missions."""

    DEFAULT_CSS = """
    SwarmMissionCard {
        width: 100%;
        height: auto;
        background: #060d1b;
        border: round #1e293b;
        margin: 1 0;
        padding: 0 1;
    }

    SwarmMissionCard:hover {
        border: round #38bdf8;
    }

    SwarmMissionCard .swarm-header {
        width: 100%;
        color: #38bdf8;
        text-style: bold;
    }

    SwarmMissionCard .swarm-progress {
        width: 100%;
        color: #f1f5f9;
        margin: 1 0 0 0;
    }

    SwarmMissionCard .swarm-workers {
        width: 100%;
        height: auto;
        margin: 1 0;
    }

    SwarmMissionCard .swarm-ticker {
        width: 100%;
        height: auto;
        max-height: 6;
        background: #030712;
        color: #94a3b8;
        border: solid #1e293b;
        padding: 0 1;
        overflow-y: scroll;
    }

    SwarmMissionCard .swarm-critic {
        width: 100%;
        height: auto;
        margin-top: 1;
        padding: 0 1;
        background: #030712;
        border-left: thick #f59e0b;
    }
    """

    def __init__(self, mission_id: str, objective: str = "", **kwargs) -> None:
        super().__init__(**kwargs)
        self.mission_id = mission_id
        self.objective = objective
        self.iteration = 1
        self.max_iterations = 5
        self.tasks: List[Dict[str, Any]] = []
        self.worker_statuses: Dict[str, Dict[str, Any]] = {}
        self.ticker_lines: List[str] = []
        self.critic_verdict: Optional[Dict[str, Any]] = None

    def compose(self) -> ComposeResult:
        obj_prev = f": '{escape(str(self.objective[:50]))}...'" if self.objective else ""
        yield Static(
            f"[bold {COLOR_INFO}]{GLYPH_LOGO} Swarm Mission [{self.mission_id}][/] (Iter {self.iteration}/{self.max_iterations}){obj_prev}",
            classes="swarm-header",
            id=f"swarm-hdr-{id(self)}",
        )
        yield Static(f"{GLYPH_SPINNER_DEFAULT} Initializing task graph...", classes="swarm-progress", id=f"swarm-prg-{id(self)}")
        yield Vertical(classes="swarm-workers", id=f"swarm-wrk-{id(self)}")
        yield Static(f"{GLYPH_COLLAPSED} Live worker logs will appear here...", classes="swarm-ticker", id=f"swarm-tck-{id(self)}")
        yield Static("", classes="swarm-critic", id=f"swarm-crt-{id(self)}")

    def update_plan(self, tasks: List[Dict[str, Any]]) -> None:
        self.tasks = tasks
        total = len(tasks)
        with contextlib.suppress(Exception):
            self.query_one(f"#swarm-prg-{id(self)}", Static).update(
                f"{GLYPH_BULLET} DAG Plan: [bold cyan]{total}[/] subtasks scheduled."
            )

    def update_wave(self, wave_index: int, total_waves: int, task_ids: List[str]) -> None:
        with contextlib.suppress(Exception):
            self.query_one(f"#swarm-prg-{id(self)}", Static).update(
                f"{GLYPH_BULLET} Wave [bold cyan]{wave_index}/{total_waves}[/]: Executing tasks [{', '.join(task_ids)}]"
            )

    def update_worker(self, task_id: str, worker_id: str, status: str, details: str = "") -> None:
        self.worker_statuses[task_id] = {
            "worker_id": worker_id,
            "status": status,
            "details": details,
        }
        try:
            wrk_container = self.query_one(f"#swarm-wrk-{id(self)}", Vertical)
            chips = []
            for tid, info in self.worker_statuses.items():
                st = info["status"]
                wid = info["worker_id"]
                if st == "completed":
                    pill = f"[bold green]{GLYPH_SUCCESS} Completed[/]"
                elif st == "failed":
                    pill = f"[bold red]{GLYPH_ERROR} Failed[/]"
                elif st == "skipped":
                    pill = "[yellow]⊘ Skipped[/]"
                else:
                    pill = f"[bold cyan]{GLYPH_SPINNER_DEFAULT} Running[/]"
                chips.append(
                    f"  [{escape(str(wid))}] Task #{escape(str(tid))}: {pill} [dim]{escape(str(info.get('details', '')))}[/dim]"
                )
            wrk_container.remove_children()
            wrk_container.mount(Static("\n".join(chips)))
        except Exception:
            pass

    def append_ticker(self, line: str) -> None:
        self.ticker_lines.append(line)
        if len(self.ticker_lines) > 20:
            self.ticker_lines = self.ticker_lines[-20:]
        with contextlib.suppress(Exception):
            self.query_one(f"#swarm-tck-{id(self)}", Static).update("\n".join(self.ticker_lines[-5:]))

    def update_critic(self, verdict: Dict[str, Any]) -> None:
        self.critic_verdict = verdict
        st = verdict.get("status", "CONTINUE")
        conf = verdict.get("confidence", 0.0)
        summary = verdict.get("summary", "")
        unmet = verdict.get("unmet_criteria", [])

        style = "green" if st == "COMPLETE" else ("red" if st == "FAILED" else "yellow")
        unmet_str = "\n".join(f"  {GLYPH_WARN} {escape(str(c))}" for c in unmet) if unmet else f"  {GLYPH_SUCCESS} All criteria satisfied."

        critic_text = (
            f"[bold {style}]{GLYPH_BULLET} Critic Verdict: \\[{escape(str(st))}][/] (Confidence: {conf:.0%})\n"
            f"[italic]{escape(str(summary))}[/italic]\n"
            f"[dim]Unmet Criteria:[/dim]\n{unmet_str}"
        )
        with contextlib.suppress(Exception):
            self.query_one(f"#swarm-crt-{id(self)}", Static).update(critic_text)


class ApprovalGateCard(Container):
    """Interactive keyboard-accessible approval card (y approve, n deny, a session allow)."""

    can_focus = True

    class Decision(Message):
        def __init__(self, approval_id: str, granted: bool, session_allow: bool = False) -> None:
            self.approval_id = approval_id
            self.granted = granted
            self.session_allow = session_allow
            super().__init__()

    DEFAULT_CSS = """
    ApprovalGateCard {
        background: #060d1b;
        border: round #f59e0b;
        padding: 1 2;
        margin: 1 0;
        height: auto;
    }

    ApprovalGateCard:focus {
        border: round #38bdf8;
    }

    #gate-header {
        margin-bottom: 1;
    }

    .approval-buttons {
        align-horizontal: center;
    }

    .approval-buttons > Button {
        margin: 0 1;
    }
    """

    def __init__(self, reason: str, approval_id: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.reason = reason
        self.approval_id = approval_id
        self._decided = False

    def compose(self) -> ComposeResult:
        yield Static(
            f"[bold {COLOR_WARNING}]{GLYPH_WARN} Approval Gate[/]  {escape(str(self.reason))}\n"
            f"[dim #64748b]Keys: [bold #10b981]y[/] approve {GLYPH_BULLET} "
            f"[bold #ef4444]n[/] deny {GLYPH_BULLET} "
            f"[bold #38bdf8]a[/] allow for session[/]",
            id="gate-header",
        )
        with Horizontal(classes="approval-buttons"):
            yield Button(f"{GLYPH_SUCCESS} Approve (y)", variant="success", id="btn-approve")
            yield Button(f"{GLYPH_ERROR} Deny (n)", variant="error", id="btn-deny")
            yield Button("Allow Session (a)", variant="primary", id="btn-allow-session")

    def on_mount(self) -> None:
        with contextlib.suppress(Exception):
            self.focus()

    def _emit_decision(self, granted: bool, session_allow: bool = False) -> None:
        if self._decided:
            return
        self._decided = True
        for btn in self.query(Button):
            btn.disabled = True
        self.post_message(self.Decision(self.approval_id, granted=granted, session_allow=session_allow))
        with contextlib.suppress(Exception):
            self.remove()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-approve":
            self._emit_decision(granted=True, session_allow=False)
        elif event.button.id == "btn-deny":
            self._emit_decision(granted=False, session_allow=False)
        elif event.button.id == "btn-allow-session":
            self._emit_decision(granted=True, session_allow=True)

    async def on_key(self, event: events.Key) -> None:
        # Let active Ctrl+X leader chord consume follow-up key before y/n/a shortcuts.
        if self.app is not None and getattr(self.app, "_leader_active", False):
            handler = getattr(self.app, "_dispatch_leader_event", None)
            if callable(handler):
                await handler(event)
                return
        key = event.key.lower()
        if key == "y":
            event.stop()
            event.prevent_default()
            self._emit_decision(granted=True, session_allow=False)
        elif key == "n":
            event.stop()
            event.prevent_default()
            self._emit_decision(granted=False, session_allow=False)
        elif key == "a":
            event.stop()
            event.prevent_default()
            self._emit_decision(granted=True, session_allow=True)
        elif key in ("left", "right"):
            buttons = list(self.query(Button))
            if buttons:
                focused = self.app.focused if self.app else None
                idx = buttons.index(focused) if focused in buttons else 0
                step = 1 if key == "right" else -1
                buttons[(idx + step) % len(buttons)].focus()
                event.stop()
                event.prevent_default()


class ThinkingBlock(Container):
    """Collapsible reasoning/thinking display widget with single-cell chevrons."""

    DEFAULT_CSS = """
    ThinkingBlock {
        width: 100%;
        height: auto;
        margin: 0 0 1 0;
    }

    ThinkingBlock.show-mode {
        border: round #1e293b;
        background: #060d1b;
        padding: 0 1;
    }

    ThinkingBlock.hide-mode {
        border: none;
        background: transparent;
        padding: 0;
    }

    ThinkingBlock .thinking-title {
        color: #f1f5f9;
        text-style: bold;
    }

    ThinkingBlock .thinking-body {
        width: 100%;
        height: auto;
        max-height: 15;
        overflow-y: scroll;
        color: #94a3b8;
        padding-top: 1;
    }

    ThinkingBlock .thinking-collapsed-line {
        color: #64748b;
        height: 1;
    }

    ThinkingBlock.finalized .thinking-title {
        color: #64748b;
        text-style: none;
    }

    ThinkingBlock.finalized.show-mode {
        border: round #1e293b;
    }
    """

    mode: reactive[str] = reactive("show")
    is_finalized: reactive[bool] = reactive(False)

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._raw_text: str = ""
        self._title: Optional[str] = None
        self._t0: float = time.monotonic()
        self._duration: float = 0.0
        self._header_label: Optional[Static] = None
        self._body_widget: Optional[Static] = None
        self._collapsed_widget: Optional[Static] = None

    def compose(self) -> ComposeResult:
        self._header_label = Static("", classes="thinking-title", id=f"th-header-{id(self)}")
        self._body_widget = Static("", classes="thinking-body", id=f"th-body-{id(self)}", markup=False)
        self._collapsed_widget = Static("", classes="thinking-collapsed-line", id=f"th-collapsed-{id(self)}")
        yield self._header_label
        yield self._body_widget
        yield self._collapsed_widget

    def on_mount(self) -> None:
        self._update_classes()
        self._rebuild_display()

    def _update_classes(self) -> None:
        self.remove_class("show-mode", "hide-mode", "finalized")
        if self.is_finalized:
            self.add_class("finalized")
        if self.mode == "show":
            self.add_class("show-mode")
        else:
            self.add_class("hide-mode")

    def watch_mode(self, old_mode: str, new_mode: str) -> None:
        if self.is_attached:
            self._update_classes()
            self._rebuild_display()

    def watch_is_finalized(self, old_val: bool, new_val: bool) -> None:
        if self.is_attached:
            self._update_classes()
            self._rebuild_display()

    def _rebuild_display(self) -> None:
        if not self.is_attached:
            return
        if self.mode == "show":
            if self._header_label:
                safe_title = escape(str(self._title)) if self._title else ""
                title_text = f"{safe_title}..." if safe_title else "Thinking..."
                if self.is_finalized:
                    dur_str = f" ({self._duration:.1f}s)" if self._duration > 0 else ""
                    title_text = f"{safe_title or 'Thought Process'}{dur_str}"
                # Escape [hide] so Rich does not consume it as a markup tag
                self._header_label.update(
                    f"[bold {COLOR_PURPLE}]{GLYPH_EXPANDED} {title_text}[/]  [dim {COLOR_INFO}]\\[hide][/dim {COLOR_INFO}]"
                )
                self._header_label.display = True
            if self._body_widget:
                self._body_widget.update(self._raw_text or "...")
                self._body_widget.display = True
            if self._collapsed_widget:
                self._collapsed_widget.display = False
        else:
            if self._header_label:
                self._header_label.display = False
            if self._body_widget:
                self._body_widget.display = False
            if self._collapsed_widget:
                char_count = len(self._raw_text)
                preview = self._raw_text.replace("\n", " ").strip()[:45]
                if preview:
                    preview += "..."
                dur_str = f"{self._duration:.1f}s {GLYPH_BULLET} " if self._duration > 0 else ""
                title_str = escape(str(self._title or "Thinking"))
                safe_preview = escape(str(preview))
                self._collapsed_widget.update(
                    f"[bold {COLOR_PURPLE}]{GLYPH_COLLAPSED} {title_str}[/] [dim]({dur_str}{char_count} chars — click to view)[/] [dim italic]{safe_preview}[/]"
                )
                self._collapsed_widget.display = True

    def append_thinking(self, text: str, title: Optional[str] = None) -> None:
        if title and not self._title:
            self._title = title
        self._raw_text += text
        if self.mode == "show" and self._body_widget and self.is_attached:
            self._body_widget.update(self._raw_text)

    def finalize(self, auto_collapse: bool = True) -> None:
        self.is_finalized = True
        self._duration = time.monotonic() - getattr(self, "_t0", time.monotonic())
        if auto_collapse:
            self.mode = "hide"
        self._rebuild_display()

    def set_expanded(self, expanded: bool) -> None:
        self.mode = "show" if expanded else "hide"

    def toggle_mode(self) -> None:
        self.mode = "hide" if self.mode == "show" else "show"

    def on_click(self) -> None:
        self.toggle_mode()


class DiffLine(NamedTuple):
    kind: str  # '+', '-', ' ', '@@', 'header'
    old_no: Optional[int]
    new_no: Optional[int]
    text: str


class DiffCard(Container):
    """Unified diff card with (+N -M) change counters and syntax coloring."""

    DEFAULT_CSS = """
    DiffCard {
        background: #030712;
        border: round #1e293b;
        padding: 0;
        margin: 1 0;
        height: auto;
    }

    DiffCard:hover {
        border: round #38bdf8;
    }

    DiffCard .diff-header {
        width: 100%;
        height: 1;
        padding: 0 1;
        background: #060d1b;
        color: #f1f5f9;
        border-bottom: solid #1e293b;
    }

    DiffCard .diff-body {
        width: 100%;
        height: auto;
        max-height: 20;
        overflow-y: scroll;
        padding: 0 1;
    }

    DiffCard.diff-collapsed .diff-body {
        display: none;
    }
    """

    def __init__(
        self,
        tool_name: str,
        file_path: str,
        diff_text: str,
        duration_ms: float = 0.0,
        success: bool = True,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.tool_name = tool_name
        self.file_path = file_path
        self.duration_ms = duration_ms
        self.success = success
        self._raw_diff_text = diff_text
        self._parsed_lines: List[DiffLine] = []
        self._is_collapsed = False

        try:
            self._parsed_lines = self._parse_diff(diff_text)
        except Exception:
            self._parsed_lines = [DiffLine(" ", None, None, line) for line in diff_text.splitlines()]

        self.added_count = sum(1 for dl in self._parsed_lines if dl.kind == "+")
        self.removed_count = sum(1 for dl in self._parsed_lines if dl.kind == "-")

    def compose(self) -> ComposeResult:
        status_icon = GLYPH_SUCCESS if self.success else GLYPH_ERROR
        status_color = COLOR_SUCCESS if self.success else COLOR_ERROR
        counts = f"[bold {COLOR_SUCCESS}]+{self.added_count}[/] [bold {COLOR_ERROR}]-{self.removed_count}[/]"
        yield Static(
            f"[bold {COLOR_INFO}]{GLYPH_BULLET} {escape(str(self.tool_name))}[/] "
            f"[white]{escape(str(self.file_path))}[/] {counts} "
            f"[{status_color}]{status_icon}[/] [dim]({int(self.duration_ms)}ms)[/]  "
            f"[dim italic]— click to toggle diff[/dim italic]",
            classes="diff-header",
            id=f"diff-hdr-{id(self)}",
        )
        yield Static(
            self._render_diff_lines(),
            classes="diff-body",
            id=f"diff-bdy-{id(self)}",
        )

    def on_click(self) -> None:
        self.toggle_collapse()

    def set_expanded(self, expanded: bool) -> None:
        self._is_collapsed = not expanded
        if self._is_collapsed:
            self.add_class("diff-collapsed")
        else:
            self.remove_class("diff-collapsed")

    def toggle_collapse(self) -> None:
        self.set_expanded(self._is_collapsed)

    def _parse_diff(self, diff_text: str) -> List[DiffLine]:
        lines = diff_text.splitlines()
        result: List[DiffLine] = []
        current_old_line = 0
        current_new_line = 0
        hunk_re = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

        for line in lines:
            match = hunk_re.match(line)
            if match:
                current_old_line = int(match.group(1))
                current_new_line = int(match.group(2))
                result.append(DiffLine("@@", None, None, line))
                continue

            if not line:
                result.append(DiffLine(" ", current_old_line, current_new_line, ""))
                current_old_line += 1
                current_new_line += 1
                continue

            prefix = line[0]
            content = line[1:] if len(line) > 1 else ""

            if prefix == "+":
                result.append(DiffLine("+", None, current_new_line, content))
                current_new_line += 1
            elif prefix == "-":
                result.append(DiffLine("-", current_old_line, None, content))
                current_old_line += 1
            elif prefix == " ":
                result.append(DiffLine(" ", current_old_line, current_new_line, content))
                current_old_line += 1
                current_new_line += 1
            else:
                result.append(DiffLine("header", None, None, line))

        return result

    def _render_diff_lines(self) -> str:
        markup_parts: List[str] = []
        for dl in self._parsed_lines:
            safe_content = dl.text.replace("[", "\\[").replace("]", "\\]")
            if dl.kind == "@@":
                markup_parts.append(f"[dim {COLOR_INFO}]{safe_content}[/]\n")
            elif dl.kind == "+":
                num_str = f"{dl.new_no:>4}" if dl.new_no is not None else "    "
                markup_parts.append(f"[on #062b1b][{COLOR_SUCCESS}]{num_str} + {safe_content}[/][/]\n")
            elif dl.kind == "-":
                num_str = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(f"[on #330b0b][{COLOR_ERROR}]{num_str} - {safe_content}[/][/]\n")
            elif dl.kind == " ":
                old_num = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(f"[dim #64748b]{old_num}[/]   [#94a3b8]{safe_content}[/]\n")
            else:
                markup_parts.append(f"[dim #f1f5f9]{safe_content}[/]\n")

        return "".join(markup_parts)


class ConversationViewport(VerticalScroll):
    """Central scrollable area for chat entries with zero-jitter transparent scrollbar."""

    DEFAULT_CSS = """
    ConversationViewport {
        width: 100%;
        height: 1fr;
        background: #030712;
        border: none;
        padding: 0 1;
        scrollbar-size: 1 1;
        scrollbar-background: transparent;
        scrollbar-color: #1e293b;
    }
    """

    def add_user_message(self, content: str, mode: str = "BUILD") -> None:
        self.mount(UserMessage(content, mode=mode, classes="user-message"))
        self.scroll_end(animate=False)

    def add_system_message(self, content: str) -> None:
        self.mount(Static(f"[dim]{content}[/dim]", classes="system-message"))
        self.scroll_end(animate=False)

    def add_mode_switch_info(self, mode: str) -> None:
        if mode == "PLAN":
            info_text = (
                f"[bold {COLOR_WARNING}]{GLYPH_BULLET} Switched to PLAN mode:[/] "
                "Read-only architectural planning & checklists"
            )
        else:
            info_text = (
                f"[bold {COLOR_SUCCESS}]{GLYPH_BULLET} Switched to BUILD mode:[/] "
                "Autonomous tool execution & file editing enabled"
            )
        self.mount(Static(info_text, classes="mode-info"))
        self.scroll_end(animate=False)

    def add_error_card(self, code: str, message: str) -> None:
        safe_code = escape(str(code)) if code else ""
        safe_message = escape(str(message))
        label = rf"Error \[{safe_code}]:" if safe_code else "Error:"
        self.mount(
            Static(
                f"[bold {COLOR_ERROR}]{GLYPH_ERROR} {label}[/bold {COLOR_ERROR}] {safe_message}",
                classes="error-card",
            )
        )
        self.scroll_end(animate=False)


__all__ = [
    "UserMessage",
    "AssistantMessage",
    "ToolExecutionCard",
    "SwarmTelemetryMessage",
    "SwarmMissionCard",
    "ApprovalGateCard",
    "ThinkingBlock",
    "DiffLine",
    "DiffCard",
    "ConversationViewport",
]
