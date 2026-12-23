"""
AJA TUI Application - OpenCode Desktop Parity
=============================================
Flagship full-screen interactive Terminal User Interface for AJA (Assistant of Joint Agents).

Key Features:
- GitHub/OpenCode dark aesthetics running in terminal alternate screen buffer (altscreen)
- Modal agent operation: Tab switches between [BUILD] (autonomous mutations) and [PLAN] (read-only planning)
- Collapsible ToolExecutionCard widgets with animated progress spinners and duration metrics
- Buffered Stream Processor (BSP) for smooth, 60 FPS token streaming into message bubbles
- Asynchronous ConversationCore event bridge powered by Textual workers
"""

from __future__ import annotations

import asyncio
import inspect
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

from rich.markup import escape
from rich.text import Text

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.worker import Worker, WorkerState

from aja.core.events import (
    ApprovalRequested,
    CoreEvent,
    Delta,
    Error,
    Final,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
)
from aja.messaging.envelope import InboundMessage
from aja.interface.tokens import (
    COLOR_ACCENT,
    COLOR_BG,
    COLOR_BORDER,
    COLOR_BORDER_FOCUS,
    COLOR_BORDER_MUTED,
    COLOR_ERROR,
    COLOR_ERROR_BG,
    COLOR_INFO,
    COLOR_PURPLE,
    COLOR_SUCCESS,
    COLOR_SUCCESS_BG,
    COLOR_SURFACE,
    COLOR_TEXT,
    COLOR_TEXT_DIM,
    COLOR_TEXT_MUTED,
    COLOR_WARNING,
    GLYPH_BULLET,
    GLYPH_COLLAPSED,
    GLYPH_ERROR,
    GLYPH_EXPANDED,
    GLYPH_LOGO,
    GLYPH_SEPARATOR,
    GLYPH_SPINNER_DEFAULT,
    GLYPH_SUCCESS,
    GLYPH_WARN,
)
import contextlib

# Project imports
try:
    from aja.config import PROJECT_ROOT
except ImportError:
    PROJECT_ROOT = Path.cwd()

try:
    from aja.llm import resolve_active_model_string
except ImportError:
    def resolve_active_model_string() -> str:
        return "qwen3-8-flash-free"


def get_git_branch(cwd: Optional[Path] = None) -> str:
    """Safely resolve current git branch using subprocess."""
    target_cwd = cwd or Path.cwd()
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True,
            text=True,
            cwd=target_cwd,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return "main"


def format_compact_path(path: Path | str) -> str:
    """Format path replacing home directory with ~ and using forward slashes for clean rendering."""
    p = Path(path).resolve()
    try:
        home = Path.home().resolve()
        if p == home:
            return "~"
        elif p.is_relative_to(home):
            return f"~/{p.relative_to(home).as_posix()}"
    except Exception:
        pass
    return p.as_posix()


# ---------------------------------------------------------------------------
# Custom Widgets
# ---------------------------------------------------------------------------


class ToolExecutionCard(Container):
    """
    OpenCode-style collapsible card displaying tool execution status,
    animated spinner, duration metrics, and expandable output details.
    """

    DEFAULT_CSS = """
    ToolExecutionCard {
        width: 100%;
        height: auto;
        background: #060d1b;
        border: round #1e293b;
        margin: 1 0;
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
        max-height: 12;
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

    def __init__(self, tool_name: str, args_summary: str = "", **kwargs):
        super().__init__(**kwargs)
        self.tool_name = tool_name
        self.args_summary = args_summary
        self._is_running = True
        self._duration_ms: float = 0.0
        self._success: bool = True
        self._details: str = ""
        self._expanded: bool = False

    def compose(self) -> ComposeResult:
        summary = f" [dim]({escape(str(self.args_summary))})[/dim]" if self.args_summary else ""
        yield Static(
            f"[bold {COLOR_INFO}]{GLYPH_BULLET} Tool:[/] [white]{self.tool_name}[/]{summary}  [bold cyan]● Running...[/]",
            classes="tool-header",
            id=f"header-{id(self)}",
        )
        yield Vertical(classes="tool-body", id=f"body-{id(self)}")

    def on_click(self) -> None:
        """Toggle collapsed/expanded details on mouse click."""
        self.toggle_expanded()

    def toggle_expanded(self) -> None:
        """Toggle expanded view."""
        self._expanded = not self._expanded
        if self._expanded:
            self.add_class("expanded")
        else:
            self.remove_class("expanded")

    def finish(self, success: bool, duration_ms: float, details: str = "") -> None:
        """Update header and body with final execution metrics."""
        self._is_running = False
        self._success = success
        self._duration_ms = duration_ms
        self._details = details

        status_mark = GLYPH_SUCCESS if success else GLYPH_ERROR
        status_color = COLOR_SUCCESS if success else COLOR_ERROR
        summary = f" [dim]({escape(str(self.args_summary))})[/dim]" if self.args_summary else ""

        try:
            header_widget = self.query_one(f"#header-{id(self)}", Static)
            header_widget.update(
                f"[bold {status_color}]{status_mark} {self.tool_name}[/]{summary} [dim]({duration_ms:.0f}ms)[/] [dim italic]— click to toggle details[/dim italic]"
            )

            if details:
                body_widget = self.query_one(f"#body-{id(self)}", Vertical)
                body_widget.remove_children()
                body_widget.mount(Static(details))
        except Exception:
            pass


class SwarmTelemetryMessage(Message):
    """Textual message conveying an asynchronous Swarm EventBus event to the main UI loop."""

    def __init__(self, event_type: str, payload: Dict[str, Any]) -> None:
        super().__init__()
        self.event_type = event_type
        self.payload = payload


class SwarmMissionCard(Container):
    """
    OpenCode-styled compound widget for autonomous Swarm missions.
    Displays:
    - Mission header with ID, iteration count, and objective
    - Live DAG progress bar and wave metrics
    - Parallel worker status chips with worktree indicators
    - Real-time rate-limited streaming stdout ticker
    - Collapsible Critic verdict card with confidence and unmet criteria
    """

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

    def __init__(self, mission_id: str, objective: str = "", **kwargs):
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
        try:
            prg = self.query_one(f"#swarm-prg-{id(self)}", Static)
            prg.update(f"{GLYPH_BULLET} DAG Plan: [bold cyan]{total}[/] subtasks scheduled.")
        except Exception:
            pass

    def update_wave(self, wave_index: int, total_waves: int, task_ids: List[str]) -> None:
        try:
            prg = self.query_one(f"#swarm-prg-{id(self)}", Static)
            prg.update(f"{GLYPH_BULLET} Wave [bold cyan]{wave_index}/{total_waves}[/]: Executing tasks [{', '.join(task_ids)}]")
        except Exception:
            pass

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
                from rich.markup import escape as _markup_escape

                chips.append(
                    f"  [{_markup_escape(str(wid))}] Task #{_markup_escape(str(tid))}: {pill} [dim]{_markup_escape(str(info.get('details', '')))}[/dim]"
                )

            wrk_container.remove_children()
            wrk_container.mount(Static("\n".join(chips)))
        except Exception:
            pass

    def append_ticker(self, line: str) -> None:
        self.ticker_lines.append(line)
        if len(self.ticker_lines) > 20:
            self.ticker_lines = self.ticker_lines[-20:]
        try:
            tck = self.query_one(f"#swarm-tck-{id(self)}", Static)
            tck.update("\n".join(self.ticker_lines[-5:]))
        except Exception:
            pass

    def update_critic(self, verdict: Dict[str, Any]) -> None:
        self.critic_verdict = verdict
        st = verdict.get("status", "CONTINUE")
        conf = verdict.get("confidence", 0.0)
        summary = verdict.get("summary", "")
        unmet = verdict.get("unmet_criteria", [])

        from rich.markup import escape as _markup_escape

        style = "green" if st == "COMPLETE" else ("red" if st == "FAILED" else "yellow")
        unmet_str = "\n".join(f"  {GLYPH_WARN} {_markup_escape(str(c))}" for c in unmet) if unmet else f"  {GLYPH_SUCCESS} All criteria satisfied."

        critic_text = (
            f"[bold {style}]{GLYPH_BULLET} Critic Verdict: \\[{_markup_escape(str(st))}][/] (Confidence: {conf:.0%})\n"
            f"[italic]{_markup_escape(str(summary))}[/italic]\n"
            f"[dim]Unmet Criteria:[/dim]\n{unmet_str}"
        )
        try:
            crt = self.query_one(f"#swarm-crt-{id(self)}", Static)
            crt.update(critic_text)
        except Exception:
            pass


class AssistantMessage(Static):
    """
    Streamed assistant response bubble with Buffered Stream Processor (BSP).
    Chunks incoming tokens and renders smoothly without DOM layout thrashing.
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
    """

    def __init__(self, **kwargs):
        super().__init__(f"[bold {COLOR_ACCENT}]{GLYPH_BULLET} AJA:[/] [dim]...[/dim]", **kwargs)
        self._buffer: List[str] = []
        self._rendered_text: str = ""
        self._last_flush_time: float = time.monotonic()
        self._flush_interval: float = 0.08  # 80ms
        self._max_buffer_size: int = 15

    def append_delta(self, token: str) -> None:
        """Append token chunk and flush on time or count threshold."""
        self._buffer.append(token)
        now = time.monotonic()
        if len(self._buffer) >= self._max_buffer_size or (now - self._last_flush_time) >= self._flush_interval:
            self.flush()

    def flush(self) -> None:
        """Flush accumulated tokens into the static widget."""
        if not self._buffer:
            return
        chunk = "".join(self._buffer)
        self._buffer.clear()
        self._last_flush_time = time.monotonic()
        from rich.markup import escape as _markup_escape

        self._rendered_text += chunk
        self.update(f"[bold {COLOR_ACCENT}]{GLYPH_BULLET} AJA:[/] {_markup_escape(self._rendered_text)}")

    def finalize(self, complete_text: str) -> None:
        """Finalize turn with complete markdown representation."""
        from rich.markup import escape as _markup_escape

        self._buffer.clear()
        self._rendered_text = complete_text
        self.update(f"[bold {COLOR_ACCENT}]{GLYPH_BULLET} AJA:[/] {_markup_escape(complete_text)}")


class ZeroStateHero(Container):
    """
    Ambient full-screen welcome expanse shown when conversation turn count is 0.
    Gracefully yields to conversation messages on the first turn.
    """

    DEFAULT_CSS = """
    ZeroStateHero {
        width: 100%;
        height: 1fr;
        min-height: 20;
        background: transparent;
        align: center middle;
        padding: 1 2;
    }

    ZeroStateHero .hero-header {
        width: 86;
        max-width: 86;
        text-align: center;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-capsules {
        width: 86;
        max-width: 86;
        text-align: center;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-grid {
        width: 86;
        max-width: 86;
        height: auto;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
        margin-bottom: 1;
    }

    ZeroStateHero .hero-grid:hover {
        border: round #38bdf8;
    }

    ZeroStateHero .hero-callout {
        width: 86;
        max-width: 86;
        text-align: center;
        color: #64748b;
    }
    """

    def __init__(
        self,
        model_name: str,
        workspace_path: str,
        git_branch: str = "main",
        agent_name: str = "Generalist",
        context_status: str = "Ready · 128k",
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.model_name = model_name
        self.workspace_path = workspace_path
        self.git_branch = git_branch
        self.agent_name = agent_name
        self.context_status = context_status

        self.header_text = (
            "[bold #38bdf8]▲  A J A   O S[/bold #38bdf8]  "
            "[dim #334155]│[/dim #334155]  "
            "[bold #06b6d4]AUTONOMOUS MULTI-AGENT WORKSPACE[/bold #06b6d4]  "
            "[dim #334155]│[/dim #334155]  "
            "[bold #64748b]v0.4.0[/bold #64748b]\n"
            "[dim #94a3b8]Full-duplex cognitive loop[/dim #94a3b8] [dim #334155]│[/dim #334155] "
            "[dim #94a3b8]Reactive specialist swarm[/dim #94a3b8] [dim #334155]│[/dim #334155] "
            "[dim #94a3b8]Tool supervisor[/dim #94a3b8]"
        )
        self.renderable = self.header_text
        self.capsules_text = self._format_capsules()
        self.shortcuts_text = (
            " [bold #f1f5f9]KEYBOARD WORKSPACE MATRIX[/]  [dim #334155]│[/]  [dim #64748b]Full-duplex command bindings[/]\n"
            "\n"
            " [bold #94a3b8]NAVIGATION & MODES[/]                    [dim #334155]│[/] [bold #94a3b8]TOOLS & EXECUTION[/]\n"
            "[dim #334155]───────────────────────────────────────┼──────────────────────────────────────[/]\n"
            " [bold #38bdf8]\\[Tab][/]     Toggle \\[[bold #10b981]BUILD[/]] / \\[[bold #f59e0b]PLAN[/]]     [dim #334155]│[/] [bold #38bdf8]\\[@][/]       Mention workspace file\n"
            " [bold #38bdf8]\\[Ctrl+A][/]  Switch agent specialist     [dim #334155]│[/] [bold #38bdf8]\\[!<cmd>][/]  Execute inline shell\n"
            " [bold #38bdf8]\\[Ctrl+P][/]  Fuzzy command palette       [dim #334155]│[/] [bold #38bdf8]\\[/<cmd>][/]  Slash commands menu\n"
            " [bold #38bdf8]\\[Ctrl+B][/]  Toggle workspace tree       [dim #334155]│[/] [bold #38bdf8]\\[Ctrl+M][/]  Select model engine\n"
            " [bold #38bdf8]\\[Ctrl+S][/]  Manage active sessions      [dim #334155]│[/] [bold #38bdf8]\\[Ctrl+O][/]  Search project files\n"
            " [bold #38bdf8]\\[Ctrl+L][/]  Clear conversation log      [dim #334155]│[/] [bold #38bdf8]\\[Ctrl+Q][/]  Exit AJA OS workspace"
        )
        self.callout_text = (
            "[dim #64748b]❯ Type your prompt or command below and press[/dim #64748b] "
            "[bold #38bdf8]\\[Enter][/bold #38bdf8] "
            "[dim #64748b]to dispatch turn...[/dim #64748b]"
        )

    def _format_capsules(self) -> str:
        ws = self.workspace_path if len(self.workspace_path) <= 26 else self.workspace_path[:23] + "..."
        br = self.git_branch if len(self.git_branch) <= 14 else self.git_branch[:11] + "..."
        ag = self.agent_name if len(self.agent_name) <= 12 else self.agent_name[:10] + ".."
        mod = self.model_name if len(self.model_name) <= 18 else self.model_name[:16] + ".."

        line1 = (
            f"[bold #030712 on #38bdf8] Specialist: [/][bold #f1f5f9 on #1e293b] {ag} [/] "
            f"[dim #334155]│[/dim #334155] "
            f"[bold #030712 on #06b6d4] Model: [/][bold #f1f5f9 on #1e293b] {mod} [/] "
            f"[dim #334155]│[/dim #334155] "
            f"[bold #030712 on #10b981] Context: [/][bold #f1f5f9 on #1e293b] {self.context_status} [/]"
        )
        line2 = (
            f"[bold #030712 on #94a3b8] Workspace: [/][bold #cbd5e1 on #1e293b] {ws} [/] "
            f"[dim #334155]│[/dim #334155] "
            f"[bold #030712 on #818cf8] Branch: [/][bold #38bdf8 on #1e293b] {br} [/]"
        )
        return f"{line1}\n{line2}"

    def set_agent(self, agent_name: str) -> None:
        """Update the active agent display in the hero capsules."""
        self.agent_name = agent_name
        self.capsules_text = self._format_capsules()
        try:
            caps = self.query_one(".hero-capsules", Static)
            caps.update(self.capsules_text)
        except Exception:
            pass

    def set_model(self, model_name: str) -> None:
        """Update the model display in the hero capsules."""
        self.model_name = model_name
        self.capsules_text = self._format_capsules()
        try:
            caps = self.query_one(".hero-capsules", Static)
            caps.update(self.capsules_text)
        except Exception:
            pass

    def compose(self) -> ComposeResult:
        yield Static(self.header_text, classes="hero-header")
        yield Static(self.capsules_text, classes="hero-capsules")
        yield Static(self.shortcuts_text, classes="hero-grid")
        yield Static(self.callout_text, classes="hero-callout")


class WelcomeBanner(Container):
    """Stylish welcome banner shown on startup in the viewport."""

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
            f"[bold #38bdf8]▲  A J A   O S[/bold #38bdf8]  [dim #94a3b8]— Assistant of Joint Agents (OpenCode Desktop Parity)[/dim #94a3b8]\n"
            f"[dim #64748b]Model:[/] [bold #06b6d4]{self.model_name}[/]   [dim #64748b]Workspace:[/] [bold #94a3b8]{self.workspace_path}[/]\n\n"
            f"[bold #f1f5f9]Quick Navigation:[/]\n"
            f"  [bold #38bdf8]\\[Enter\\][/]   Type prompt and dispatch turn\n"
            f"  [bold #38bdf8]\\[Tab\\][/]     Toggle between [bold #10b981]\\[BUILD\\][/] and [bold #f59e0b]\\[PLAN\\][/] mode\n"
            f"  [bold #38bdf8]\\[/\\][/]       Command palette  [dim #334155]│[/]  [bold #38bdf8]\\[@\\][/] Files  [dim #334155]│[/]  [bold #38bdf8]\\[!\\][/] Shell\n"
            f"  [bold #ef4444]\\[Ctrl+Q\\][/] Exit AJA OS workspace"
        )

    def compose(self) -> ComposeResult:
        yield Static(self.welcome_text, id="welcome-text")


class ConversationViewport(VerticalScroll):
    """Central scrollable area for chat entries."""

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

    def add_user_message(self, content: str) -> None:
        """Add a user message bubble to the viewport."""
        from rich.markup import escape as _markup_escape

        msg_widget = Static(
            f"[bold {COLOR_INFO}]{GLYPH_COLLAPSED} You:[/] {_markup_escape(str(content))}",
            classes="user-message",
        )
        self.mount(msg_widget)
        self.scroll_end(animate=False)

    def add_system_message(self, content: str) -> None:
        """Add a system/info message to the viewport."""
        msg_widget = Static(
            f"[dim]{content}[/dim]",
            classes="system-message",
        )
        self.mount(msg_widget)
        self.scroll_end(animate=False)

    def add_mode_switch_info(self, mode: str) -> None:
        """Add a dim info entry for mode switch."""
        if mode == "PLAN":
            info_text = f"[bold {COLOR_WARNING}]{GLYPH_BULLET} Switched to PLAN mode:[/] Read-only architectural planning & checklists"
        else:
            info_text = f"[bold {COLOR_SUCCESS}]{GLYPH_BULLET} Switched to BUILD mode:[/] Autonomous tool execution & file editing enabled"
        msg_widget = Static(
            info_text,
            classes="mode-info",
        )
        self.mount(msg_widget)
        self.scroll_end(animate=False)

    def add_error_card(self, code: str, message: str) -> None:
        """Add an error card to the viewport."""
        err_widget = Static(
            f"[bold {COLOR_ERROR}]{GLYPH_ERROR} Error [{code}]:[/bold {COLOR_ERROR}] {message}",
            classes="error-card",
        )
        self.mount(err_widget)
        self.scroll_end(animate=False)


class SlashHintBar(Static):
    """Single-line hint bar above InputDock shown while typing a slash command."""

    COMMANDS = ["/agent", "/build", "/plan", "/clear", "/models", "/help", "/vault", "/exit", "/quit"]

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
        """Show/hide and update matches based on current input text."""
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
        for cmd in matches:
            if cmd == query:
                parts.append(f"[bold cyan]{cmd}[/]")
            else:
                rest = cmd[len(query):]
                parts.append(f"[bold cyan]{query}[/][dim]{rest}[/]")
        self.update("  ".join(parts))


class InputTextArea(TextArea):
    """Custom TextArea for InputDock: Enter submits, Shift/Alt+Enter inserts newline, Tab toggles mode."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key in ("shift+enter", "alt+enter"):
            event.stop()
            event.prevent_default()
            start, end = self.selection
            self._replace_via_keyboard("\n", start, end)
            return

        if event.key == "enter":
            event.stop()
            event.prevent_default()
            content = self.text.strip()
            if content:
                parent = self.parent
                if isinstance(parent, InputDock):
                    parent.post_message(InputDock.SubmitMessage(content))
                    self.clear()
            return

        await super()._on_key(event)


class InputDock(Container):
    """Input container with SlashHintBar + InputTextArea for user messages."""

    DEFAULT_CSS = """
    InputDock {
        width: 100%;
        height: auto;
        min-height: 3;
        max-height: 9;
        background: #060d1b;
        border: round #1e293b;
        padding: 0 1;
        margin: 0;
    }

    InputDock:focus-within {
        border: round #38bdf8;
    }

    InputDock > TextArea,
    InputDock > TextArea:focus {
        width: 100%;
        height: auto;
        min-height: 2;
        max-height: 6;
        background: transparent;
        color: #f1f5f9;
        border: none;
        padding: 0;
    }
    """

    class SubmitMessage(Message):
        """Emitted when user presses Enter to submit."""

        def __init__(self, content: str) -> None:
            self.content = content
            super().__init__()

    def compose(self) -> ComposeResult:
        yield SlashHintBar(id="slash-hint")
        yield InputTextArea(
            "",
            placeholder="❯ Ask AJA, type / for commands, @ for files, ! for shell...",
            id="input-box",
            soft_wrap=True,
            show_line_numbers=False,
            tab_behavior="focus",
        )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        """React to TextArea content changes — drive SlashHintBar (Triad: TextArea.Changed, not on_key)."""
        hint = self.query_one("#slash-hint", SlashHintBar)
        hint.update_hint(event.text_area.text)

    def on_key(self, event: events.Key) -> None:
        """Handle key events for submission (fallback)."""
        text_area = self.query_one("#input-box", TextArea)
        current_text = text_area.text

        if event.key in ("shift+enter", "alt+enter"):
            text_area.insert("\n")
            event.stop()
            event.prevent_default()
        elif event.key == "enter":
            content = current_text.strip()
            if content:
                self.post_message(self.SubmitMessage(content))
                text_area.clear()
            event.stop()
            event.prevent_default()

    def clear_input(self) -> None:
        """Clear the input box."""
        text_area = self.query_one("#input-box", TextArea)
        text_area.clear()
        hint = self.query_one("#slash-hint", SlashHintBar)
        hint.display = False

    def focus_input(self) -> None:
        text_area = self.query_one("#input-box", TextArea)
        text_area.focus()


class ModeBadge(Static):
    """Reactive badge showing current mode [BUILD] or [PLAN]."""

    DEFAULT_CSS = """
    ModeBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        text-style: bold;
    }

    ModeBadge.build-mode {
        background: #10b981;
        color: #ffffff;
    }

    ModeBadge.plan-mode {
        background: #f59e0b;
        color: #030712;
    }
    """

    def __init__(self, mode: str = "BUILD", **kwargs) -> None:
        super().__init__(f"[{mode}]", **kwargs)
        self._mode = mode
        self._update_classes()

    def _update_classes(self) -> None:
        """Update CSS classes based on mode."""
        self.remove_class("build-mode", "plan-mode")
        if self._mode == "BUILD":
            self.add_class("build-mode")
        else:
            self.add_class("plan-mode")

    def set_mode(self, mode: str) -> None:
        """Set the mode and update display."""
        self._mode = mode
        self.update(f"[{mode}]")
        self._update_classes()


class AgentBadge(Static):
    """Reactive badge showing active agent specialist."""

    DEFAULT_CSS = """
    AgentBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        text-style: bold;
        background: #06b6d4;
        color: #030712;
    }
    """

    def __init__(self, agent_name: str = "Generalist", **kwargs) -> None:
        super().__init__(f"Agent: {escape(str(agent_name))}", **kwargs)

    def set_agent(self, agent_name: str) -> None:
        self.update(f"Agent: {escape(str(agent_name))}")


class ModelBadge(Static):
    """Static widget showing active model."""

    DEFAULT_CSS = """
    ModelBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        color: #38bdf8;
    }
    """

    def __init__(self, model_name: str, **kwargs) -> None:
        super().__init__(f"Model: {escape(str(model_name))}", **kwargs)


class TokenBadge(Static):
    """Live token meter: Tokens: 1,234 / 128k  (↑342 ↓892)."""

    DEFAULT_CSS = """
    TokenBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        color: #94a3b8;
    }
    """

    def __init__(self, used: int = 0, total: int = 128000, **kwargs) -> None:
        self.used = used
        self.total = total
        super().__init__(f"Tokens: {used} / {total // 1000}k", **kwargs)

    def update_tokens(
        self,
        used: int,
        total: Optional[int] = None,
        prompt: Optional[int] = None,
        completion: Optional[int] = None,
    ) -> None:
        """Update token display with optional prompt/completion breakdown."""
        self.used = used
        if total is not None:
            self.total = total
        if prompt is not None and completion is not None:
            self.update(
                f"Tokens: {self.used:,} / {self.total // 1000}k  "
                f"([dim]↑{prompt:,} ↓{completion:,}[/])"
            )
        else:
            self.update(f"Tokens: {self.used:,} / {self.total // 1000}k")


class ShortcutsHint(Static):
    """Display keyboard shortcuts hint."""

    DEFAULT_CSS = """
    ShortcutsHint {
        width: auto;
        padding: 0 1;
        color: #64748b;
        text-style: italic;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(
            f"Tab: Mode  {GLYPH_SEPARATOR}  Ctrl+A: Agent  {GLYPH_SEPARATOR}  /: Menu  {GLYPH_SEPARATOR}  @: File  {GLYPH_SEPARATOR}  !: Shell  {GLYPH_SEPARATOR}  Ctrl+Q: Exit",
            **kwargs,
        )


class StatusBar(Horizontal):
    """Status bar containing mode badge, agent badge, model badge, token badge, and shortcuts."""

    DEFAULT_CSS = """
    StatusBar {
        dock: bottom;
        width: 100%;
        height: 1;
        background: #060d1b;
        border: none;
        border-top: solid #1e293b;
        color: #94a3b8;
        padding: 0 1;
    }

    StatusBar .status-sep {
        width: auto;
        color: #334155;
        margin: 0 1;
    }
    """

    def __init__(
        self,
        mode: str = "BUILD",
        model_name: str = "qwen3-8-flash-free",
        agent_name: str = "Generalist",
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.mode_badge = ModeBadge(mode)
        self.agent_badge = AgentBadge(agent_name)
        self.model_badge = ModelBadge(model_name)
        self.token_badge = TokenBadge()
        self.shortcuts_hint = ShortcutsHint()

    def compose(self) -> ComposeResult:
        yield self.mode_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep")
        yield self.agent_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep")
        yield self.model_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep")
        yield self.token_badge
        yield Static(f"[dim {COLOR_TEXT_DIM}]{GLYPH_SEPARATOR}[/]", classes="status-sep")
        yield self.shortcuts_hint

    def set_mode(self, mode: str) -> None:
        """Update the mode badge."""
        self.mode_badge.set_mode(mode)

    def set_agent(self, agent_name: str) -> None:
        """Update the agent badge."""
        self.agent_badge.set_agent(agent_name)


class HeaderBar(Static):
    """Top bar showing AJA OS, workspace path, and git branch."""

    DEFAULT_CSS = """
    HeaderBar {
        dock: top;
        width: 100%;
        height: 1;
        background: #060d1b;
        border: none;
        border-bottom: solid #1e293b;
        padding: 0 1;
        color: #94a3b8;
        text-style: bold;
    }
    """

    def __init__(self, workspace_path: str, git_branch: str, **kwargs) -> None:
        self.workspace_path = workspace_path
        self.git_branch = git_branch
        self.header_text = f"{GLYPH_LOGO} AJA OS  {GLYPH_SEPARATOR}  Workspace: {workspace_path}  {GLYPH_SEPARATOR}  Git: {git_branch}"
        super().__init__(
            self.header_text,
            **kwargs,
        )


class AJATuiApp(App):
    """
    Main AJA TUI Application - OpenCode Desktop Parity.

    Features:
    - Modern dark theme inspired by GitHub/OpenCode
    - Full-screen alternate screen buffer
    - Reactive mode switching between BUILD and PLAN via Tab key
    - Live ConversationCore event streaming via Textual workers
    - Buffered Stream Processor (BSP) for smooth token streaming
    - Collapsible ToolExecutionCards with progress indicators and latency metrics
    - Multi-line InputDock supporting Enter to submit, Shift+Enter for newline
    """

    TITLE = "AJA OS - Assistant of Joint Agents"

    BINDINGS = [
        Binding("ctrl+c", "interrupt", "Interrupt", priority=True),
        Binding("escape", "interrupt", "Interrupt"),
        Binding("ctrl+q", "quit", "Quit"),
        Binding("tab", "toggle_mode", "Toggle Mode", priority=True),
        Binding("ctrl+a", "agent_selector", "Agent Selector"),
        Binding("ctrl+l", "clear_viewport", "Clear Viewport"),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar"),
        Binding("ctrl+p", "command_palette", "Command Palette"),
        Binding("ctrl+o", "file_mention", "File Mention"),
        Binding("ctrl+m", "model_selector", "Model Selector"),
        Binding("ctrl+s", "session_list", "Sessions"),
    ]

    CSS = """
    Screen {
        background: #030712;
        color: #f1f5f9;
        overflow: hidden;
    }

    HeaderBar {
        dock: top;
        height: 1;
        background: #060d1b;
        border-bottom: solid #1e293b;
        color: #94a3b8;
    }

    StatusBar {
        dock: bottom;
        height: 1;
        background: #060d1b;
        border-top: solid #1e293b;
        color: #94a3b8;
    }

    .user-message {
        background: transparent;
        color: #f1f5f9;
        padding: 0 1;
        margin: 1 0;
        border: none;
        border-left: thick #38bdf8;
    }

    .system-message {
        background: transparent;
        color: #94a3b8;
        padding: 0 1;
        margin: 1 0;
        text-style: italic;
        border: none;
        border-left: thick #64748b;
    }

    .mode-info {
        background: transparent;
        color: #64748b;
        padding: 0 1;
        margin: 0;
    }

    .error-card {
        background: #450a0a;
        color: #fca5a5;
        border: solid #ef4444;
        padding: 1 2;
        margin: 1 0;
    }

    /* Sidebar layout */
    #main-horizontal {
        width: 100%;
        height: 1fr;
    }

    #main-vertical {
        width: 1fr;
        height: 100%;
    }
    """

    mode = reactive("BUILD")

    def __init__(self, chat_id: str = "tui-local") -> None:
        super().__init__()
        self._chat_id = chat_id
        self._workspace_path = format_compact_path(Path.cwd())
        self._git_branch = get_git_branch(Path.cwd())
        self._model_name = resolve_active_model_string()
        self._active_agent = "generalist"
        self._core: Any = None
        self._active_assistant_msg: Optional[AssistantMessage] = None
        self._active_tool_cards: dict[str, ToolExecutionCard] = {}
        self._sidebar: Optional[SidebarPanel] = None
        self._thinking_spinner: Optional[ThinkingSpinner] = None
        self._active_thinking_block: Optional[ThinkingBlock] = None
        self._turn_epoch: int = 0
        self._turn_count: int = 0
        self._current_turn_worker: Optional[Worker] = None
        self._active_swarm_cards: dict[str, SwarmMissionCard] = {}
        self._pending_shell_commands: dict[str, str] = {}
        self.ocean_indicator: Optional[Any] = None
        self._bus_subscriptions: list[tuple[str, Any]] = []
        self._active_turn_token: Any = None

    @property
    def core(self) -> Any:
        """Lazily initialize and return ConversationCore."""
        if self._core is None:
            from aja.interface.repl import TerminalREPL
            self._core = TerminalREPL._build_default_core()
        return self._core

    def compose(self) -> ComposeResult:
        """Compose the full-screen layout with optional sidebar."""
        yield HeaderBar(
            workspace_path=self._workspace_path,
            git_branch=self._git_branch,
        )

        self._sidebar = SidebarPanel(id="sidebar-panel")

        with Horizontal(id="main-horizontal"):
            yield self._sidebar

            with Vertical(id="main-vertical"):
                self.conversation_viewport = ConversationViewport(id="conversation-viewport")
                yield self.conversation_viewport

                self.input_dock = InputDock(id="input-dock")
                yield self.input_dock

        self.status_bar = StatusBar(
            mode=self.mode,
            model_name=self._model_name,
            agent_name=self._active_agent.replace("_specialist", "").capitalize(),
        )
        yield self.status_bar

    def on_mount(self) -> None:
        """Called when the app is mounted."""
        if self._turn_count == 0:
            hero = ZeroStateHero(
                model_name=self._model_name,
                workspace_path=self._workspace_path,
                git_branch=self._git_branch,
                agent_name=self._active_agent.replace("_specialist", "").capitalize(),
            )
            self.conversation_viewport.mount(hero)
            self.conversation_viewport.scroll_end(animate=False)
        self.input_dock.focus_input()

        # Subscribe to Swarm EventBus telemetry with thread affinity
        import threading
        from aja.runtime.event_bus import bus
        SWARM_TELEMETRY_EVENTS = [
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
        ]
        for ev_name in SWARM_TELEMETRY_EVENTS:
            def _make_handler(et: str):
                def _handler(p: Any) -> None:
                    if hasattr(self, "is_running") and not self.is_running:
                        return
                    msg = SwarmTelemetryMessage(et, p)
                    if getattr(self, "_thread_id", None) == threading.get_ident():
                        with contextlib.suppress(Exception):
                            self.post_message(msg)
                    else:
                        with contextlib.suppress(Exception):
                            self.call_from_thread(self.post_message, msg)
                return _handler

            handler = _make_handler(ev_name)
            bus.subscribe(ev_name, handler)
            self._bus_subscriptions.append((ev_name, handler))

    def on_unmount(self) -> None:
        """Clean up background subscriptions when TUI exits."""
        from aja.runtime.event_bus import bus
        while self._bus_subscriptions:
            ev_name, handler = self._bus_subscriptions.pop()
            with contextlib.suppress(Exception):
                bus.unsubscribe(ev_name, handler)

    def on_swarm_telemetry_message(self, message: SwarmTelemetryMessage) -> None:
        """Handle incoming Swarm EventBus telemetry messages on the main UI thread."""
        et = message.event_type
        payload = message.payload
        mid = str(payload.get("mission_id", "default"))

        card = self._active_swarm_cards.get(mid)
        if card is None and et in (
            "SWARM_MISSION_STARTED",
            "SWARM_PLAN_GENERATED",
            "SWARM_DAG_WAVE_DISPATCHED",
            "SWARM_WORKER_DISPATCHED",
        ):
            card = SwarmMissionCard(mission_id=mid, objective=str(payload.get("objective", "")))
            self._active_swarm_cards[mid] = card
            if hasattr(self, "conversation_viewport") and self.conversation_viewport:
                self.conversation_viewport.mount(card)
                self.conversation_viewport.scroll_end(animate=False)

        if card is not None:
            if et == "SWARM_PLAN_GENERATED":
                card.update_plan(payload.get("tasks", []))
            elif et == "SWARM_DAG_WAVE_DISPATCHED":
                card.update_wave(
                    payload.get("wave_index", 1),
                    payload.get("total_waves", 1),
                    payload.get("task_ids", []),
                )
            elif et == "SWARM_WORKER_DISPATCHED":
                card.update_worker(
                    str(payload.get("task_id", "")),
                    str(payload.get("worker_id", "")),
                    "running",
                    str(payload.get("worktree_path", "")),
                )
            elif et == "SWARM_WORKER_PROGRESS":
                line = str(payload.get("log_line", ""))
                if line:
                    card.append_ticker(line)
            elif et == "SWARM_WORKER_COMPLETED":
                card.update_worker(
                    str(payload.get("task_id", "")),
                    str(payload.get("worker_id", "")),
                    str(payload.get("status", "completed")),
                    f"({payload.get('duration_ms', 0):.0f}ms)",
                )
            elif et == "SWARM_CRITIC_VERDICT":
                card.update_critic(payload.get("verdict", {}))
            elif et in ("SWARM_CONVERGED", "SWARM_FAILED"):
                status_str = (
                    f"[bold green]{GLYPH_SUCCESS} Mission Converged[/]"
                    if et == "SWARM_CONVERGED"
                    else f"[bold red]{GLYPH_ERROR} Mission Failed[/]"
                )
                card.append_ticker(f"--- {status_str} ---")

    def action_interrupt(self) -> None:
        """Interrupt active turn, cancel worker, and terminate running child processes."""
        self._turn_epoch += 1
        if self._current_turn_worker and not self._current_turn_worker.is_finished:
            with contextlib.suppress(Exception):
                self._current_turn_worker.cancel()
        try:
            import psutil
            from aja.runtime.execution.supervisor import terminate_tree

            current_proc = psutil.Process()
            for child in current_proc.children(recursive=True):
                with contextlib.suppress(Exception):
                    terminate_tree(child.pid, force=True)
        except Exception:
            pass
        self._finalize_turn_widgets(aborted=True)

    def action_toggle_mode(self) -> None:
        """Toggle between BUILD and PLAN modes."""
        if self.mode == "BUILD":
            self.mode = "PLAN"
        else:
            self.mode = "BUILD"

    def action_clear_viewport(self) -> None:
        """Clear conversation viewport and restore ZeroStateHero."""
        self.conversation_viewport.remove_children()
        self._turn_count = 0
        hero = ZeroStateHero(
            model_name=self._model_name,
            workspace_path=self._workspace_path,
            git_branch=self._git_branch,
            agent_name=self._active_agent.replace("_specialist", "").capitalize(),
        )
        self.conversation_viewport.mount(hero)

    def action_toggle_sidebar(self) -> None:
        """Toggle the sidebar panel (Ctrl+B)."""
        if self._sidebar:
            self._sidebar.toggle_visibility()

    def action_command_palette(self) -> None:
        """Open the command palette modal."""
        self.push_screen(CommandPaletteModal())

    def action_file_mention(self) -> None:
        """Open the file mention modal."""
        self.push_screen(FileMentionModal())

    def action_agent_selector(self) -> None:
        """Open the agent selector modal."""
        self.push_screen(AgentSelectorModal())

    def action_model_selector(self) -> None:
        """Open the model selector modal."""
        self.push_screen(ModelSelectorModal())

    def action_session_list(self) -> None:
        """Open the session list modal."""
        self.push_screen(SessionListModal())

    def set_agent(self, agent_name: str) -> None:
        """Update active agent specialist, refresh status bar, and notify ConversationCore."""
        try:
            from aja.cognitive.specialists import get_specialist
            spec = get_specialist(agent_name)
            self._active_agent = spec.name
            agent_display = spec.name.replace("_specialist", "").capitalize()
        except Exception:
            self._active_agent = agent_name
            agent_display = agent_name.capitalize()

        if hasattr(self, "status_bar") and self.status_bar:
            if hasattr(self.status_bar, "set_agent"):
                self.status_bar.set_agent(agent_display)
            elif hasattr(self.status_bar, "agent_badge"):
                self.status_bar.agent_badge.set_agent(agent_display)
        if self._core is not None and hasattr(self._core, "set_active_agent"):
            with contextlib.suppress(Exception):
                self._core.set_active_agent(agent_name)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport:
            if self._turn_count == 0:
                for hero in self.conversation_viewport.query(ZeroStateHero):
                    hero.set_agent(agent_display)
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_INFO}]{GLYPH_BULLET} Agent role switched to:[/] [cyan]{escape(str(agent_display))}[/] [dim](history preserved)[/dim]"
            )
        with contextlib.suppress(Exception):
            self.notify(f"Active agent switched to {escape(str(agent_display))}", severity="information")

    def set_model(self, model_name: str) -> None:
        """Update active model, refresh status bar, and notify ConversationCore."""
        self._model_name = model_name
        if hasattr(self, "status_bar") and self.status_bar and hasattr(self.status_bar, "model_badge"):
            if hasattr(self.status_bar.model_badge, "set_model"):
                self.status_bar.model_badge.set_model(model_name)
            else:
                self.status_bar.model_badge.update(f"Model: {model_name}")
        if self._core is not None and hasattr(self._core, "set_active_model"):
            self._core.set_active_model(model_name)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport:
            if self._turn_count == 0:
                for hero in self.conversation_viewport.query(ZeroStateHero):
                    hero.set_model(model_name)
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_INFO}]{GLYPH_BULLET} Model switched to:[/] [cyan]{escape(str(model_name))}[/]"
            )
        with contextlib.suppress(Exception):
            self.notify(f"Active model switched to {escape(str(model_name))}", severity="information")

    def watch_mode(self, old_mode: str, new_mode: str) -> None:
        """React to mode changes — guard against pre-mount reactive firings."""
        if hasattr(self, "status_bar") and self.status_bar.is_attached:
            self.status_bar.set_mode(new_mode)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_mode_switch_info(new_mode)

    def on_input_dock_submit_message(self, message: InputDock.SubmitMessage) -> None:
        """Handle submitted messages from input dock."""
        prompt = message.content

        # Gracefully yield ZeroStateHero on the first turn
        if self._turn_count == 0:
            hero_widgets = list(self.conversation_viewport.query(ZeroStateHero))
            for hw in hero_widgets:
                hw.remove()
        self._turn_count += 1

        self.conversation_viewport.add_user_message(prompt)
        self.input_dock.clear_input()
        self.conversation_viewport.scroll_end(animate=False)

        # Monotonic generation counter ensures worker cancellation never leaks state
        self._turn_epoch += 1
        epoch = self._turn_epoch
        self._current_turn_worker = self.run_worker(self._run_agent_turn(prompt, epoch), exclusive=True)

    async def _run_agent_turn(self, prompt: str, epoch: int) -> None:
        """Dispatch turn to ConversationCore, handling shell escapes and slash commands.

        Triad-corrected lifecycle:
        - Epoch tracking drops stale events if turn was cancelled mid-stream.
        - Robust try/except CancelledError/finally cleans up active widgets.
        - ThinkingSpinner stopped and removed idempotently.
        """
        # 1. Shell command passthrough (!<cmd>)
        if prompt.startswith("!"):
            cmd = prompt[1:].strip()
            if not cmd:
                return
            from aja.security.command_guard import classify_command

            verdict = classify_command(cmd)
            decision = str(verdict.get("decision", "ask")).lower()
            reasons = "; ".join(str(r) for r in verdict.get("reasons", []))
            if decision == "deny":
                card = ToolExecutionCard(tool_name="shell", args_summary=cmd)
                self.conversation_viewport.mount(card)
                card.finish(
                    success=False,
                    duration_ms=0.0,
                    details=f"Blocked by command guard: {reasons or 'command denied'}",
                )
                self.conversation_viewport.scroll_end(animate=False)
                return
            if decision == "ask":
                approval_id = f"shell-{uuid.uuid4().hex[:8]}"
                self._pending_shell_commands[approval_id] = cmd
                detail = f" ({reasons})" if reasons else ""
                gate = ApprovalGateCard(
                    reason=f"Shell command requires approval: {cmd}{detail}",
                    approval_id=approval_id,
                )
                self.conversation_viewport.mount(gate)
                self.conversation_viewport.scroll_end(animate=False)
                return
            await self._execute_shell_command(cmd)
            return

        # 2. Local slash commands (/<cmd>)
        if prompt.startswith("/"):
            parts = prompt.split(maxsplit=1)
            cmd = parts[0].lower()
            if cmd in ("/exit", "/quit", "/q"):
                self.exit()
                return
            elif cmd in ("/clear", "/cls"):
                self.action_clear_viewport()
                return
            elif cmd == "/mode":
                self.action_toggle_mode()
                return
            elif cmd == "/build":
                self.mode = "BUILD"
                return
            elif cmd == "/plan":
                self.mode = "PLAN"
                return
            elif cmd in ("/agent", "/agents"):
                if len(parts) > 1 and parts[1].strip():
                    self.set_agent(parts[1].strip())
                else:
                    self.action_agent_selector()
                return
            elif cmd == "/help":
                self.conversation_viewport.add_system_message(
                    "[bold cyan]Available Commands & Shortcuts:[/bold cyan]\n"
                    "  [bold #38bdf8]\\[Tab\\][/]     Toggle between [bold green]\\[BUILD\\][/bold green] and [bold yellow]\\[PLAN\\][/bold yellow] modes\n"
                    "  [bold #38bdf8]\\[Ctrl+A\\][/]  Switch agent role (Coder, Researcher, SysAdmin, Generalist)\n"
                    "  [bold #38bdf8]\\[!<cmd>\\][/]  Run shell command inline (e.g. !git status, !pytest)\n"
                    "  [bold #38bdf8]\\[/build\\][/]  Switch to BUILD mode (autonomous editing enabled)\n"
                    "  [bold #38bdf8]\\[/plan\\][/]   Switch to PLAN mode (read-only architectural planning)\n"
                    "  [bold #38bdf8]\\[/models\\][/] Inspect active and council models\n"
                    "  [bold #38bdf8]\\[/clear\\][/]  Clear conversation viewport\n"
                    "  [bold #38bdf8]\\[Ctrl+Q\\][/]  Exit AJA OS workspace"
                )
                return
            elif cmd == "/models":
                self.conversation_viewport.add_system_message(
                    f"[bold]Active Agent Model:[/] [green]{self._model_name}[/green]\n"
                    f"[bold]Triad Architecture Council:[/] [cyan]GLM-5.3-Flash (320B MoE)[/] & [cyan]Qwen3.8-Flash (~180B MoE)[/]"
                )
                return

        # 3. LLM Agent Turn with Dynamic Chronological Mounting
        self._active_assistant_msg = None
        self._active_thinking_block = None
        self._active_tool_cards.clear()

        # In PLAN mode, prepend strict planning policy
        effective_prompt = prompt
        if self.mode == "PLAN":
            effective_prompt = (
                "[MODE: PLAN - Strictly Read-Only Architecture Planning]\n"
                "Do not execute mutating file edits or destructive commands. "
                "Produce a structured plan, checklist, and risk assessment.\n\n"
                f"{prompt}"
            )

        inbound = InboundMessage(
            surface="cli",
            chat_id=self._chat_id,
            user_id="operator",
            text=effective_prompt,
        )

        from aja.interface.sharks import BrailleThinkingSpinner, SharkThinkingSpinner

        if getattr(self, "_active_turn_token", None) is not None:
            self._finalize_turn_widgets(aborted=True)

        turn_token = object()
        self._active_turn_token = turn_token
        spinner = BrailleThinkingSpinner()
        self._thinking_spinner = spinner
        aborted = True

        try:
            await self.conversation_viewport.mount(spinner)
            self.conversation_viewport.scroll_end(animate=False)

            async for ev in self.core.handle(inbound):
                if self._turn_epoch != epoch:
                    break
                self._dispatch_core_event(ev)
            if self._turn_epoch == epoch:
                aborted = False
        except asyncio.CancelledError:
            aborted = True
            raise
        except Exception as e:
            aborted = True
            if getattr(self, "_active_turn_token", None) is turn_token:
                self.conversation_viewport.add_error_card(
                    "TURN_ERROR", f"{escape(type(e).__name__)}: {escape(str(e))}"
                )
        finally:
            spinner.stop_spinning()
            if spinner.is_attached:
                try:
                    res = spinner.remove()
                    if inspect.isawaitable(res):
                        await res
                except BaseException:
                    pass
            if self._thinking_spinner is spinner:
                self._thinking_spinner = None
            if getattr(self, "_active_turn_token", None) is turn_token:
                self._active_turn_token = None
                self._finalize_turn_widgets(aborted=aborted)

    def _dismiss_thinking_spinner(self) -> None:
        """Stop and cleanly unmount the active thinking spinner."""
        if self._thinking_spinner:
            with contextlib.suppress(Exception):
                self._thinking_spinner.stop_spinning()
            if self._thinking_spinner.is_attached:
                with contextlib.suppress(Exception):
                    self._thinking_spinner.remove()
            self._thinking_spinner = None

        if hasattr(self, "conversation_viewport") and self.conversation_viewport is not None:
            try:
                from aja.interface.sharks import BrailleThinkingSpinner
                if hasattr(self.conversation_viewport, "query") and not hasattr(self.conversation_viewport, "_mock_return_value"):
                    for s in self.conversation_viewport.query(BrailleThinkingSpinner):
                        try:
                            s.stop_spinning()
                            s.remove()
                        except Exception:
                            pass
            except Exception:
                pass

    def _finalize_turn_widgets(self, aborted: bool = False) -> None:
        """Safely reset and finalize active widgets on completion or worker cancellation."""
        self._dismiss_thinking_spinner()

        if self._active_thinking_block:
            self._active_thinking_block.finalize()
            self._active_thinking_block = None

        if self._active_assistant_msg:
            self._active_assistant_msg.flush()
            if aborted:
                text = getattr(self._active_assistant_msg, "_rendered_text", "")
                self._active_assistant_msg.update(f"[bold {COLOR_ACCENT}]{GLYPH_BULLET} AJA:[/] {text} [dim italic](cancelled)[/]")
            self._active_assistant_msg = None

        for card in list(self._active_tool_cards.values()):
            if card.is_attached and getattr(card, "_is_running", True):
                card.finish(success=False, duration_ms=0, details="[Interrupted by user]")
        self._active_tool_cards.clear()

    def _dispatch_core_event(self, ev: CoreEvent) -> None:
        """Route ConversationCore event to the appropriate TUI widget."""
        if isinstance(ev, ThinkingDelta):
            # Dismiss initial thinking spinner on first thinking delta
            self._dismiss_thinking_spinner()

            # OpenCode parity: stream reasoning tokens into collapsible block
            if self._active_thinking_block is None:
                block = ThinkingBlock()
                self._active_thinking_block = block
                self.conversation_viewport.mount(block)
                self.conversation_viewport.scroll_end(animate=False)
            self._active_thinking_block.append_thinking(ev.text, title=ev.title)

        elif isinstance(ev, Delta):
            # Dismiss initial thinking spinner
            self._dismiss_thinking_spinner()

            # Finalize thinking block on first real response delta
            if self._active_thinking_block:
                self._active_thinking_block.finalize()
                self._active_thinking_block = None

            # Lazy-mount AssistantMessage strictly at the bottom (after tools/thinking!)
            if self._active_assistant_msg is None:
                assistant_msg = AssistantMessage()
                self._active_assistant_msg = assistant_msg
                self.conversation_viewport.mount(assistant_msg)
                self.conversation_viewport.scroll_end(animate=False)

            self._active_assistant_msg.append_delta(ev.text)

        elif isinstance(ev, ToolStarted):
            # Dismiss initial thinking spinner
            self._dismiss_thinking_spinner()

            if self._active_thinking_block:
                self._active_thinking_block.finalize()
                self._active_thinking_block = None
            if self._active_assistant_msg:
                self._active_assistant_msg.flush()

            tool_call_id = getattr(ev, "call_id", None) or getattr(ev, "tool_id", None) or f"{ev.name}_{uuid.uuid4().hex[:6]}"
            card = ToolExecutionCard(tool_name=ev.name, args_summary=ev.args_summary)
            self._active_tool_cards[tool_call_id] = card
            self.conversation_viewport.mount(card)
            self.conversation_viewport.scroll_end(animate=False)

        elif isinstance(ev, ToolFinished):
            tool_call_id = getattr(ev, "call_id", None) or getattr(ev, "tool_id", None)
            card = None
            if tool_call_id and tool_call_id in self._active_tool_cards:
                card = self._active_tool_cards.pop(tool_call_id)
            else:
                for k, v in list(self._active_tool_cards.items()):
                    if v.tool_name == ev.name:
                        card = self._active_tool_cards.pop(k)
                        break

            # OpenCode parity: if diff output is present, render syntax-highlighted DiffCard
            if getattr(ev, "diff_output", None):
                diff_card = DiffCard(
                    tool_name=ev.name,
                    file_path=getattr(ev, "output_path", None) or "modified_file",
                    diff_text=ev.diff_output,
                    duration_ms=ev.duration_ms,
                    success=ev.success,
                )
                if card and card.is_attached:
                    card.remove()
                self.conversation_viewport.mount(diff_card)
                self.conversation_viewport.scroll_end(animate=False)
            elif card:
                card.finish(success=ev.success, duration_ms=ev.duration_ms)
                self.conversation_viewport.scroll_end(animate=False)
            # Feed sidebar tool history
            if self._sidebar and self._sidebar.is_attached:
                self._sidebar.add_tool_entry(ev.name, ev.success, ev.duration_ms)

        elif isinstance(ev, Final):
            self._dismiss_thinking_spinner()

            if self._active_thinking_block:
                self._active_thinking_block.finalize()
                self._active_thinking_block = None

            # If no delta was emitted but Final has text, mount AssistantMessage now
            if self._active_assistant_msg is None and (ev.text or "").strip():
                assistant_msg = AssistantMessage()
                self._active_assistant_msg = assistant_msg
                self.conversation_viewport.mount(assistant_msg)
                self.conversation_viewport.scroll_end(animate=False)

            if self._active_assistant_msg:
                self._active_assistant_msg.finalize(ev.text)
                self.conversation_viewport.scroll_end(animate=False)

            # Live token update (Triad Feature 4)
            usage = getattr(ev, "usage", None)
            if usage is not None:
                used = getattr(usage, "total_tokens", None) or 0
                prompt_tok = getattr(usage, "prompt_tokens", None)
                completion_tok = getattr(usage, "completion_tokens", None)
                if used and hasattr(self, "status_bar") and self.status_bar.is_attached:
                    self.status_bar.token_badge.update_tokens(
                        used, prompt=prompt_tok, completion=completion_tok
                    )

        elif isinstance(ev, Error):
            self._dismiss_thinking_spinner()
            self.conversation_viewport.add_error_card(escape(str(ev.code)), escape(str(ev.message)))

        elif isinstance(ev, ApprovalRequested):
            # Triad CRITICAL-1: mount interactive card; decision round-trips via message
            card = ApprovalGateCard(
                reason=ev.reason,
                approval_id=ev.approval_id,
            )
            self.conversation_viewport.mount(card)
            self.conversation_viewport.scroll_end(animate=False)

    async def _execute_shell_command(self, cmd: str) -> None:
        """Run an approved shell command and display its result card."""
        card = ToolExecutionCard(tool_name="shell", args_summary=cmd)
        self.conversation_viewport.mount(card)
        self.conversation_viewport.scroll_end(animate=False)
        t0 = time.monotonic()
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                cwd=PROJECT_ROOT,
                timeout=30,
            )
            dur = (time.monotonic() - t0) * 1000
            out = (proc.stdout or "") + (proc.stderr or "")
            card.finish(
                success=(proc.returncode == 0),
                duration_ms=dur,
                details=out.strip() or "[Command completed with no output]",
            )
        except Exception as ex:
            dur = (time.monotonic() - t0) * 1000
            card.finish(success=False, duration_ms=dur, details=f"Error executing command: {ex}")
        self.conversation_viewport.scroll_end(animate=False)

    def on_approval_decision(self, message: "ApprovalGateCard.Decision") -> None:
        """Receive approve/deny decision bubbled from ApprovalGateCard."""
        granted = message.granted
        if message.approval_id in self._pending_shell_commands:
            cmd = self._pending_shell_commands.pop(message.approval_id)
            if granted:
                if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
                    self.conversation_viewport.add_system_message(f"[green]{GLYPH_SUCCESS} Shell command approved[/]")
                self.run_worker(self._execute_shell_command(cmd), exclusive=False)
            else:
                if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
                    self.conversation_viewport.add_system_message(f"[red]{GLYPH_ERROR} Shell command denied[/]")
            return
        # Attempt to round-trip to core if supported
        resolve_fn = getattr(self.core, "resolve_approval", None)
        if callable(resolve_fn):
            self.run_worker(resolve_fn(message.approval_id, approved=granted), exclusive=False)
        label = f"[green]{GLYPH_SUCCESS} Approved[/]" if granted else f"[red]{GLYPH_ERROR} Denied[/]"
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_system_message(label)


# ---------------------------------------------------------------------------
# Phase-3 Widgets: Spinner · Sidebar · ApprovalGateCard
# ---------------------------------------------------------------------------


from aja.interface.sharks import BrailleThinkingSpinner
ThinkingSpinner = BrailleThinkingSpinner


class SidebarPanel(Container):
    """
    Collapsible left sidebar (OpenCode parity, Ctrl+B).
    Toggle via toggle_visibility() which adds/removes class 'visible'.
    """

    DEFAULT_CSS = """
    SidebarPanel {
        width: 28;
        height: 100%;
        background: #060d1b;
        border-right: solid #1e293b;
        padding: 1 1;
        display: none;
    }

    SidebarPanel.visible {
        display: block;
    }

    #sidebar-title {
        text-style: bold;
        color: #38bdf8;
        margin-bottom: 1;
    }

    #sidebar-mode {
        color: #94a3b8;
        margin-bottom: 1;
    }

    #sidebar-divider {
        color: #1e293b;
        margin-bottom: 1;
    }

    #sidebar-tool-log {
        height: 1fr;
        overflow-y: auto;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._tool_entries: List[str] = []

    def compose(self) -> ComposeResult:
        yield Label(f"{GLYPH_LOGO} AJA OS", id="sidebar-title")
        yield Static("Mode: BUILD", id="sidebar-mode")
        yield Label("─── Tool History ───", id="sidebar-divider")
        yield VerticalScroll(id="sidebar-tool-log")

    def toggle_visibility(self) -> None:
        if self.has_class("visible"):
            self.remove_class("visible")
        else:
            self.add_class("visible")

    def update_mode(self, mode: str) -> None:
        if self.is_attached:
            self.query_one("#sidebar-mode", Static).update(f"Mode: {mode}")

    def add_tool_entry(self, name: str, success: bool, duration_ms: float) -> None:
        """Append tool entry; FIFO-trim to last 10 (Triad spec)."""
        icon = GLYPH_SUCCESS if success else GLYPH_ERROR
        color = "green" if success else "red"
        safe_name = escape(str(name))
        entry = f"[{color}]{icon}[/] {safe_name} [dim]({duration_ms:.0f}ms)[/]"
        self._tool_entries.append(entry)
        if len(self._tool_entries) > 10:
            self._tool_entries.pop(0)
        if not self.is_attached:
            return
        log = self.query_one("#sidebar-tool-log", VerticalScroll)
        log.remove_children()
        for e in self._tool_entries:
            log.mount(Static(e))
        log.scroll_end(animate=False)


class ApprovalGateCard(Container):
    """
    Interactive approval card in ConversationViewport.

    Triad CRITICAL-1: decision bubbles as Decision message — no direct
    reach-through. AJATuiApp.on_approval_decision() handles core round-trip.
    """

    class Decision(Message):
        def __init__(self, approval_id: str, granted: bool) -> None:
            self.approval_id = approval_id
            self.granted = granted
            super().__init__()

    DEFAULT_CSS = """
    ApprovalGateCard {
        background: #060d1b;
        border: solid #f59e0b;
        padding: 1 2;
        margin: 1 0;
        height: auto;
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

    def compose(self) -> ComposeResult:
        from rich.markup import escape as _markup_escape

        yield Static(f"[bold {COLOR_WARNING}]{GLYPH_WARN} Approval Gate[/]  {_markup_escape(str(self.reason))}", id="gate-header")
        with Horizontal(classes="approval-buttons"):
            yield Button(f"{GLYPH_SUCCESS} APPROVE", variant="success", id="btn-approve")
            yield Button(f"{GLYPH_ERROR} DENY", variant="error", id="btn-deny")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        for btn in self.query(Button):
            btn.disabled = True
        if event.button.id == "btn-approve":
            self.post_message(self.Decision(self.approval_id, granted=True))
        elif event.button.id == "btn-deny":
            self.post_message(self.Decision(self.approval_id, granted=False))
        self.remove()


class ThinkingBlock(Container):
    """
    Collapsible reasoning/thinking display widget (OpenCode ThinkingMode parity).

    - Receives streaming ThinkingDelta tokens via append_thinking(text, title=None)
    - Toggles between 'show' and 'hide' mode via mouse click or key
    - In show mode: renders full text in a bordered box
    - In hide mode: collapses to a single dim line showing preview and char count
    - Title is shown in header if reasoning summary has **Bold Title** prefix
    - Finalized by finalize() which freezes content and changes header color
    """

    DEFAULT_CSS = """
    ThinkingBlock {
        width: 100%;
        height: auto;
        margin: 1 0;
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

    ThinkingBlock .thinking-toggle {
        color: #38bdf8;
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
    
    ThinkingBlock.finalized {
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
                self._header_label.update(f"[bold {COLOR_PURPLE}]{GLYPH_EXPANDED} {title_text}[/]  [dim {COLOR_INFO}][hide][/dim {COLOR_INFO}]")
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
                dur_str = f"{self._duration:.1f}s · " if self._duration > 0 else ""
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

    def finalize(self) -> None:
        self.is_finalized = True
        self._duration = time.monotonic() - getattr(self, "_t0", time.monotonic())
        self.mode = "hide"
        self._rebuild_display()

    def toggle_mode(self) -> None:
        self.mode = "hide" if self.mode == "show" else "show"

    def on_click(self) -> None:
        self.toggle_mode()


class DiffLine(NamedTuple):
    kind: str          # '+', '-', ' ', '@@', 'header'
    old_no: Optional[int]
    new_no: Optional[int]
    text: str


class DiffCard(Container):
    """
    Renders a unified diff from ToolFinished.diff_output with syntax highlighting.
    OpenCode patch-diff parity.
    """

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

    def compose(self) -> ComposeResult:
        from rich.markup import escape as _markup_escape

        status_icon = GLYPH_SUCCESS if self.success else GLYPH_ERROR
        status_color = COLOR_SUCCESS if self.success else COLOR_ERROR
        
        yield Static(
            f"[bold {COLOR_INFO}]{GLYPH_BULLET} {_markup_escape(str(self.tool_name))}[/] [white]{_markup_escape(str(self.file_path))}[/] [{status_color}]{status_icon}[/] [dim]({int(self.duration_ms)}ms)[/]  [dim italic]— click to toggle diff[/dim italic]",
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

    def toggle_collapse(self) -> None:
        self._is_collapsed = not self._is_collapsed
        if self._is_collapsed:
            self.add_class("diff-collapsed")
        else:
            self.remove_class("diff-collapsed")

    def _parse_diff(self, diff_text: str) -> List[DiffLine]:
        lines = diff_text.splitlines()
        result: List[DiffLine] = []
        current_old_line = 0
        current_new_line = 0
        hunk_re = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

        for line in lines:
            match = hunk_re.match(line)
            if match:
                start_old = int(match.group(1))
                start_new = int(match.group(2))
                current_old_line = start_old
                current_new_line = start_new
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
                markup_parts.append(f"[dim #38bdf8]{safe_content}[/]\n")
            elif dl.kind == "+":
                num_str = f"{dl.new_no:>4}" if dl.new_no is not None else "    "
                markup_parts.append(
                    f"[on #062b1b][#10b981]{num_str} + {safe_content}[/][/]\n"
                )
            elif dl.kind == "-":
                num_str = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(
                    f"[on #330b0b][#ef4444]{num_str} - {safe_content}[/][/]\n"
                )
            elif dl.kind == " ":
                old_num = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(
                    f"[dim #64748b]{old_num}[/]   [#94a3b8]{safe_content}[/]\n"
                )
            else:
                markup_parts.append(f"[dim #f1f5f9]{safe_content}[/]\n")

        return "".join(markup_parts)


# ---------------------------------------------------------------------------
# Modal Overlay Screens — OpenCode Parity
# ---------------------------------------------------------------------------


class CommandPaletteModal(ModalScreen[None]):
    """
    OpenCode-parity command palette (Ctrl+P or '/' in empty input).
    Fuzzy-filtered list of all AJA commands.
    """

    DEFAULT_CSS = """
    CommandPaletteModal {
        align: center middle;
    }
    CommandPaletteModal > Vertical {
        width: 76;
        height: auto;
        max-height: 28;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    CommandPaletteModal Label#palette-title {
        text-style: bold;
        color: #38bdf8;
        margin-bottom: 1;
    }
    CommandPaletteModal Input {
        background: #030712;
        border: round #1e293b;
        color: #f1f5f9;
        margin-bottom: 1;
        padding: 0 1;
    }
    CommandPaletteModal Input:focus {
        border: round #38bdf8;
    }
    CommandPaletteModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 18;
    }
    CommandPaletteModal OptionList > .option-list--option {
        color: #f1f5f9;
        padding: 0 1;
    }
    CommandPaletteModal OptionList > .option-list--option-highlighted {
        background: #0a1526;
        color: #38bdf8;
    }
    """

    CAT_STYLES = {
        "CORE": ("#38bdf8", "#1e293b"),
        "SPECIALIST": ("#a855f7", "#1e293b"),
        "TOOLS": ("#10b981", "#1e293b"),
        "SESSION": ("#f59e0b", "#1e293b"),
    }

    COMMANDS = [
        ("SPECIALIST", "Select Active Specialist Role", "[Ctrl+A]", "agent"),
        ("CORE",       "Toggle BUILD / PLAN Mode",     "[Tab]",    "mode"),
        ("CORE",       "Select Active Model",          "[Ctrl+M]", "models"),
        ("TOOLS",      "Mention Workspace File",        "[Ctrl+O]", "files"),
        ("CORE",       "Clear Conversation Viewport",  "[Ctrl+L]", "screen"),
        ("SESSION",    "Switch Active Session",        "[Ctrl+S]", "sessions"),
        ("TOOLS",      "Query Knowledge Vault",        "[/vault]", "obsidian"),
        ("CORE",       "Show Quick Navigation",        "[/help]",  "help"),
        ("CORE",       "Exit AJA OS Workspace",        "[Ctrl+Q]", "exit"),
    ]

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    @classmethod
    def _format_option(cls, cat: str, name: str, key: str, action: str) -> Option:
        fg, bg = cls.CAT_STYLES.get(cat, ("#94a3b8", "#1e293b"))
        pill_text = f"{cat:^10}"
        pill = f"[bold {fg} on {bg}] {pill_text} [/]"
        glyph = f"[dim #64748b]{GLYPH_COLLAPSED}[/dim #64748b]"
        badge = f"[dim #94a3b8]{escape(key)}[/dim #94a3b8]"
        label = f"{glyph} {pill}  {name:<32} {badge}"
        return Option(label, id=f"{cat}:{action}")

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Command Palette", id="palette-title")
            yield Input(placeholder="Search commands...", id="palette-search")
            yield OptionList(
                *[
                    self._format_option(cat, name, key, action)
                    for cat, name, key, action in self.COMMANDS
                ],
                id="palette-options",
            )

    def on_mount(self) -> None:
        self.query_one("#palette-search", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Live-filter command options."""
        query = event.value.strip().lower()
        ol = self.query_one("#palette-options", OptionList)
        ol.clear_options()
        for cat, name, key, action in self.COMMANDS:
            if not query or query in name.lower() or query in cat.lower() or query in key.lower() or query in action.lower():
                ol.add_option(self._format_option(cat, name, key, action))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Execute selected command and close."""
        option_id = event.option.id or ""
        cat, _, action = option_id.partition(":")
        self._execute(cat, action)
        self.dismiss()

    def _execute(self, cat: str, action: str) -> None:
        app = self.app
        act = (action or cat).lower()
        if "agent" in act or "specialist" in act:
            app.push_screen(AgentSelectorModal())
        elif "mode" in act:
            app.action_toggle_mode()
        elif "model" in act:
            app.push_screen(ModelSelectorModal())
        elif "file" in act:
            app.push_screen(FileMentionModal())
        elif "screen" in act or "clear" in act:
            app.action_clear_viewport()
        elif "session" in act:
            app.push_screen(SessionListModal())
        elif "vault" in act or "obsidian" in act:
            app.conversation_viewport.add_system_message("[bold cyan]/vault[/] — vault query not yet connected")
        elif "help" in act or "nav" in act:
            app.conversation_viewport.add_system_message(
                "[bold cyan]Shortcuts:[/] Tab=Mode │ Ctrl+P=Palette │ Ctrl+O=Files │ Ctrl+M=Models │ Ctrl+S=Sessions │ Ctrl+Q=Quit"
            )
        elif "exit" in act or "quit" in act:
            app.exit()


class FileMentionModal(ModalScreen[Optional[str]]):
    """
    OpenCode-parity file selector (@-mention or Ctrl+O).
    Async workspace scanner with fuzzy filter.
    """

    DEFAULT_CSS = """
    FileMentionModal {
        align: center middle;
    }
    FileMentionModal > Vertical {
        width: 72;
        height: auto;
        max-height: 28;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    FileMentionModal Label#file-title {
        text-style: bold;
        color: #10b981;
        margin-bottom: 1;
    }
    FileMentionModal Input {
        background: #030712;
        border: round #1e293b;
        color: #f1f5f9;
        margin-bottom: 1;
    }
    FileMentionModal Input:focus {
        border: round #38bdf8;
    }
    FileMentionModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 18;
    }
    FileMentionModal OptionList > .option-list--option {
        color: #f1f5f9;
    }
    FileMentionModal OptionList > .option-list--option-highlighted {
        background: #1e293b;
        color: #10b981;
    }
    """

    _IGNORE = {".git", "__pycache__", ".pytest_cache", ".venv", "venv",
               "node_modules", ".agents", "dist", "build", ".mypy_cache",
               ".ruff_cache", ".tox", ".eggs"}

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("@ File Mention", id="file-title")
            yield Input(placeholder="Filter files...", id="file-search")
            yield OptionList(id="file-options")

    def on_mount(self) -> None:
        self.query_one("#file-search", Input).focus()
        self.app.call_later(self._load_files, "")

    def on_input_changed(self, event: Input.Changed) -> None:
        self.app.call_later(self._load_files, event.value.lower())

    def _load_files(self, query: str) -> None:
        root = PROJECT_ROOT
        matches: List[str] = []
        try:
            for p in root.rglob("*"):
                if p.is_file() and not any(part in self._IGNORE for part in p.parts):
                    rel = str(p.relative_to(root)).replace("\\", "/")
                    if not query or query in rel.lower():
                        matches.append(rel)
                        if len(matches) >= 200:
                            break
        except Exception:
            pass
        ol = self.query_one("#file-options", OptionList)
        ol.clear_options()
        for m in sorted(matches):
            ol.add_option(Option(m, id=m))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Insert @<file> into the input dock TextArea."""
        mention = f"@{event.option.id}"
        self.dismiss(mention)

    def on_dismiss(self, result: Optional[str]) -> None:
        if result:
            try:
                ta = self.app.query_one("#input-box", TextArea)
                ta.insert(result)
                ta.focus()
            except Exception:
                pass


class AgentSelectorModal(ModalScreen[None]):
    """
    OpenCode-parity agent specialist selector (Ctrl+A or /agent).
    Lists available agent roles with active indicator and descriptions.
    """

    DEFAULT_CSS = """
    AgentSelectorModal {
        align: center middle;
    }
    AgentSelectorModal > Vertical {
        width: 72;
        height: auto;
        max-height: 22;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    AgentSelectorModal Label#agent-title {
        text-style: bold;
        color: #38bdf8;
        margin-bottom: 1;
    }
    AgentSelectorModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 16;
    }
    AgentSelectorModal OptionList > .option-list--option {
        color: #f1f5f9;
    }
    AgentSelectorModal OptionList > .option-list--option-highlighted {
        background: #1e293b;
        color: #38bdf8;
    }
    """

    AGENTS = [
        ("generalist", "Generalist", "Multi-domain orchestration & assistance"),
        ("coder", "Code Engineer", "Software engineering, refactoring, and TDD loops"),
        ("researcher", "Web Research", "Deep search, doc retrieval, and technical synthesis"),
        ("sysadmin", "SysAdmin", "Host diagnostics, services, and infrastructure"),
    ]

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        current = (getattr(self.app, "_active_agent", "generalist") or "generalist").lower()
        with Vertical():
            yield Label("Select Active Agent Specialist", id="agent-title")
            yield OptionList(
                *[
                    Option(
                        f"[bold cyan]{display}[/] — {desc}{'  [bold #2ea043]● Active[/]' if (role in current or current in role) else ''}",
                        id=role,
                    )
                    for role, display, desc in self.AGENTS
                ],
                id="agent-options",
            )

    def on_mount(self) -> None:
        self.query_one("#agent-options", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        role = event.option.id or ""
        if role and hasattr(self.app, "set_agent"):
            self.app.set_agent(role)
        self.dismiss()


class ModelSelectorModal(ModalScreen[None]):
    """
    OpenCode-parity model selector (Ctrl+M).
    Lists available LLMs with active indicator.
    """

    DEFAULT_CSS = """
    ModelSelectorModal {
        align: center middle;
    }
    ModelSelectorModal > Vertical {
        width: 66;
        height: auto;
        max-height: 20;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    ModelSelectorModal Label#model-title {
        text-style: bold;
        color: #f59e0b;
        margin-bottom: 1;
    }
    ModelSelectorModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 14;
    }
    ModelSelectorModal OptionList > .option-list--option {
        color: #f1f5f9;
    }
    ModelSelectorModal OptionList > .option-list--option-highlighted {
        background: #1e293b;
        color: #f59e0b;
    }
    """

    MODELS = [
        ("qwen3-8-flash-free",  "Free tier · fast inference"),
        ("glm-5.3-flash",       "Triad primary architect · 320B MoE"),
        ("qwen3.8-flash",       "Triad partner · code specialist"),
        ("gemini-2.5-flash",    "Google multimodal"),
        ("claude-3-5-sonnet",   "Flagship reasoning"),
    ]

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        current = self.app._model_name if hasattr(self.app, "_model_name") else ""
        with Vertical():
            yield Label("Select Active Model", id="model-title")
            yield OptionList(
                *[
                    Option(
                        f"{mid}  [dim]{desc}[/dim]{'  [bold #2ea043]● Active[/]' if mid == current else ''}",
                        id=mid,
                    )
                    for mid, desc in self.MODELS
                ],
                id="model-options",
            )

    def on_mount(self) -> None:
        self.query_one("#model-options", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        model_id = event.option.id or ""
        if model_id and hasattr(self.app, "set_model"):
            self.app.set_model(model_id)
        self.dismiss()


class SessionListModal(ModalScreen[None]):
    """
    OpenCode-parity session browser (Ctrl+S).
    Placeholder — will wire to ConversationCore session registry.
    """

    DEFAULT_CSS = """
    SessionListModal {
        align: center middle;
    }
    SessionListModal > Vertical {
        width: 60;
        height: auto;
        max-height: 16;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    SessionListModal Label#session-title {
        text-style: bold;
        color: #94a3b8;
        margin-bottom: 1;
    }
    SessionListModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 10;
    }
    SessionListModal OptionList > .option-list--option {
        color: #f1f5f9;
    }
    SessionListModal OptionList > .option-list--option-highlighted {
        background: #1e293b;
        color: #ffffff;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Sessions", id="session-title")
            yield OptionList(
                Option("[bold #2ea043]+ New Session[/]", id="__new__"),
                Option("tui-local  [dim](current)[/dim]", id="tui-local"),
                id="session-options",
            )

    def on_mount(self) -> None:
        self.query_one("#session-options", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        sid = event.option.id or ""
        if sid == "__new__":
            self.app.conversation_viewport.add_system_message(
                "[bold #2ea043]+ New session[/] — session registry wiring coming soon."
            )
        self.dismiss()


def run_tui_app() -> None:
    """Launch the AJA TUI application."""
    app = AJATuiApp()
    app.run()


if __name__ == "__main__":
    run_tui_app()
