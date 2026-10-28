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
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, List, Optional, NamedTuple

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
        background: #161b22;
        border: round #30363d;
        margin: 1 0;
        padding: 0 1;
    }

    ToolExecutionCard:hover {
        border: round #58a6ff;
    }

    ToolExecutionCard .tool-header {
        width: 100%;
        height: 1;
        color: #c9d1d9;
    }

    ToolExecutionCard .tool-body {
        display: none;
        width: 100%;
        height: auto;
        max-height: 12;
        margin-top: 1;
        padding: 0 1;
        background: #0d1117;
        border: solid #21262d;
        color: #8b949e;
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
        summary = f" [dim]({self.args_summary})[/dim]" if self.args_summary else ""
        yield Static(
            f"[bold #58a6ff]⚙ Tool:[/] [white]{self.tool_name}[/]{summary}  [bold cyan]● Running...[/]",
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

        status_mark = "✔" if success else "✘"
        status_color = "#2ea043" if success else "#f85149"
        summary = f" [dim]({self.args_summary})[/dim]" if self.args_summary else ""

        try:
            header_widget = self.query_one(f"#header-{id(self)}", Static)
            header_widget.update(
                f"[bold {status_color}]▶ {status_mark} {self.tool_name}[/]{summary} [dim]({duration_ms:.0f}ms)[/] [dim italic]— click to toggle details[/dim italic]"
            )

            if details:
                body_widget = self.query_one(f"#body-{id(self)}", Vertical)
                body_widget.remove_children()
                body_widget.mount(Static(details))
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
        color: #d1d5db;
        padding: 0 1;
        margin: 1 0;
        border-left: thick #3fb950;
    }
    """

    def __init__(self, **kwargs):
        super().__init__("[bold #2ea043]🤖 AJA:[/] [dim]...[/dim]", **kwargs)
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
        self._rendered_text += chunk
        self.update(f"[bold #2ea043]🤖 AJA:[/] {self._rendered_text}")

    def finalize(self, complete_text: str) -> None:
        """Finalize turn with complete markdown representation."""
        self._buffer.clear()
        self._rendered_text = complete_text
        self.update(f"[bold #2ea043]🤖 AJA:[/] {complete_text}")


class WelcomeBanner(Container):
    """Stylish welcome banner shown on startup in the viewport."""

    DEFAULT_CSS = """
    WelcomeBanner {
        width: 100%;
        height: auto;
        padding: 1 2;
        background: #161b22;
        border: round #30363d;
        color: #c9d1d9;
        margin-bottom: 1;
    }
    """

    def __init__(self, model_name: str, workspace_path: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.model_name = model_name
        self.workspace_path = workspace_path
        self.welcome_text = (
            f"[bold #58a6ff]🛸 A J A   O S[/bold #58a6ff]  [dim]— Assistant of Joint Agents (OpenCode Desktop Parity)[/dim]\n"
            f"[dim]Model:[/] [bold #3fb950]{self.model_name}[/]   [dim]Workspace:[/] [bold #d29922]{self.workspace_path}[/]\n\n"
            f"[bold #f0f6fc]Quick Navigation:[/]\n"
            f"  • Type a prompt and press [bold white]Enter[/] to dispatch turn\n"
            f"  • Press [bold #d29922]Tab[/] to toggle between [bold #3fb950]\\[BUILD][/] and [bold #a371f7]\\[PLAN][/] mode\n"
            f"  • Use [bold #58a6ff]/[/] for command palette, [bold #58a6ff]@[/] for files, [bold #58a6ff]![/] for shell\n"
            f"  • Type [bold #58a6ff]/sharks[/] to toggle ASCII shark aquarium  •  Press [bold #f85149]Ctrl+Q[/] to quit"
        )

    def compose(self) -> ComposeResult:
        yield Static(self.welcome_text, id="welcome-text")


class ConversationViewport(VerticalScroll):
    """Central scrollable area for chat entries."""

    DEFAULT_CSS = """
    ConversationViewport {
        width: 100%;
        height: 1fr;
        background: #0d1117;
        border: none;
        padding: 0 1;
        scrollbar-size: 1 1;
        scrollbar-background: transparent;
        scrollbar-color: #30363d;
    }
    """

    def add_user_message(self, content: str) -> None:
        """Add a user message bubble to the viewport."""
        msg_widget = Static(
            f"[bold #58a6ff]👤 You:[/] {content}",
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
            info_text = "[bold #d29922]⚡ Switched to PLAN mode:[/] Read-only architectural planning & checklists"
        else:
            info_text = "[bold #2ea043]⚡ Switched to BUILD mode:[/] Autonomous tool execution & file editing enabled"
        msg_widget = Static(
            info_text,
            classes="mode-info",
        )
        self.mount(msg_widget)
        self.scroll_end(animate=False)

    def add_error_card(self, code: str, message: str) -> None:
        """Add an error card to the viewport."""
        err_widget = Static(
            f"[bold red]❌ Error [{code}]:[/bold red] {message}",
            classes="error-card",
        )
        self.mount(err_widget)
        self.scroll_end(animate=False)


class SlashHintBar(Static):
    """Single-line hint bar above InputDock shown while typing a slash command."""

    COMMANDS = ["/build", "/plan", "/clear", "/models", "/sharks", "/help", "/vault", "/exit", "/quit"]

    DEFAULT_CSS = """
    SlashHintBar {
        width: 100%;
        height: 1;
        color: #8b949e;
        background: #0d1117;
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
        background: #161b22;
        border: round #30363d;
        padding: 0 1;
        margin-top: 1;
    }

    InputDock:focus-within {
        border: round #58a6ff;
    }

    InputDock > TextArea,
    InputDock > TextArea:focus {
        width: 100%;
        height: auto;
        min-height: 2;
        max-height: 6;
        background: transparent;
        color: #c9d1d9;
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
        background: #2ea043;
        color: #ffffff;
    }

    ModeBadge.plan-mode {
        background: #d29922;
        color: #000000;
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


class ModelBadge(Static):
    """Static widget showing active model."""

    DEFAULT_CSS = """
    ModelBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        color: #58a6ff;
    }
    """

    def __init__(self, model_name: str, **kwargs) -> None:
        super().__init__(f"Model: {model_name}", **kwargs)


class TokenBadge(Static):
    """Live token meter: Tokens: 1,234 / 128k  (↑342 ↓892)."""

    DEFAULT_CSS = """
    TokenBadge {
        width: auto;
        padding: 0 1;
        margin-right: 1;
        color: #c9d1d9;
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
        color: #8b949e;
        text-style: italic;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(
            "Tab: Mode | /: Menu | @: File | !: Shell | Ctrl+Q: Exit",
            **kwargs,
        )


class StatusBar(Horizontal):
    """Status bar containing mode badge, model badge, token badge, and shortcuts."""

    DEFAULT_CSS = """
    StatusBar {
        dock: bottom;
        width: 100%;
        height: 1;
        background: #161b22;
        border: none;
        padding: 0 1;
    }
    """

    def __init__(self, mode: str = "BUILD", model_name: str = "qwen3-8-flash-free", **kwargs) -> None:
        super().__init__(**kwargs)
        self.mode_badge = ModeBadge(mode)
        self.model_badge = ModelBadge(model_name)
        self.token_badge = TokenBadge()
        self.shortcuts_hint = ShortcutsHint()

    def compose(self) -> ComposeResult:
        yield self.mode_badge
        yield self.model_badge
        yield self.token_badge
        yield self.shortcuts_hint

    def set_mode(self, mode: str) -> None:
        """Update the mode badge."""
        self.mode_badge.set_mode(mode)


class HeaderBar(Static):
    """Top bar showing AJA OS, workspace path, and git branch."""

    DEFAULT_CSS = """
    HeaderBar {
        dock: top;
        width: 100%;
        height: 1;
        background: #161b22;
        border: none;
        padding: 0 1;
        color: #c9d1d9;
        text-style: bold;
    }
    """

    def __init__(self, workspace_path: str, git_branch: str, **kwargs) -> None:
        self.workspace_path = workspace_path
        self.git_branch = git_branch
        self.header_text = f"🛸 AJA OS  │  Workspace: {workspace_path}  │  Git: {git_branch}"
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
        Binding("ctrl+q", "quit", "Quit"),
        Binding("tab", "toggle_mode", "Toggle Mode", priority=True),
        Binding("ctrl+l", "clear_viewport", "Clear Viewport"),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar"),
        Binding("ctrl+p", "command_palette", "Command Palette"),
        Binding("ctrl+o", "file_mention", "File Mention"),
        Binding("ctrl+m", "model_selector", "Model Selector"),
        Binding("ctrl+s", "session_list", "Sessions"),
    ]

    CSS = """
    Screen {
        background: #0d1117;
        color: #c9d1d9;
        overflow: hidden;
    }

    HeaderBar {
        dock: top;
        height: 1;
        border: none;
    }

    StatusBar {
        dock: bottom;
        height: 1;
        border: none;
    }

    .user-message {
        background: #161b22;
        color: #e5e7eb;
        padding: 0 1;
        margin: 1 0;
        border-left: thick #58a6ff;
    }

    .system-message {
        background: transparent;
        color: #8b949e;
        padding: 0 1;
        margin: 1 0;
        text-style: italic;
        border-left: thick #d29922;
    }

    .mode-info {
        background: transparent;
        color: #8b949e;
        padding: 0 1;
        margin: 0;
    }

    .error-card {
        background: #490202;
        color: #ff7b72;
        border: solid #da3633;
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
        self._core: Any = None
        self._active_assistant_msg: Optional[AssistantMessage] = None
        self._active_tool_cards: dict[str, ToolExecutionCard] = {}
        self._sidebar: Optional[SidebarPanel] = None
        self._thinking_spinner: Optional[ThinkingSpinner] = None
        self._active_thinking_block: Optional[ThinkingBlock] = None
        self._turn_epoch: int = 0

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
        )
        yield self.status_bar

    def on_mount(self) -> None:
        """Called when the app is mounted."""
        welcome_banner = WelcomeBanner(
            model_name=self._model_name,
            workspace_path=self._workspace_path,
        )
        self.conversation_viewport.mount(welcome_banner)
        self.conversation_viewport.scroll_end(animate=False)
        self.input_dock.focus_input()

    def action_toggle_mode(self) -> None:
        """Toggle between BUILD and PLAN modes."""
        if self.mode == "BUILD":
            self.mode = "PLAN"
        else:
            self.mode = "BUILD"

    def action_clear_viewport(self) -> None:
        """Clear conversation viewport."""
        self.conversation_viewport.remove_children()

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

    def action_model_selector(self) -> None:
        """Open the model selector modal."""
        self.push_screen(ModelSelectorModal())

    def action_session_list(self) -> None:
        """Open the session list modal."""
        self.push_screen(SessionListModal())

    def set_model(self, model_name: str) -> None:
        """Update active model, refresh status bar, and notify ConversationCore."""
        self._model_name = model_name
        if hasattr(self, "status_bar") and self.status_bar:
            if hasattr(self.status_bar, "model_badge"):
                if hasattr(self.status_bar.model_badge, "set_model"):
                    self.status_bar.model_badge.set_model(model_name)
                else:
                    self.status_bar.model_badge.update(f"Model: {model_name}")
        if self._core is not None and hasattr(self._core, "set_active_model"):
            self._core.set_active_model(model_name)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport:
            self.conversation_viewport.add_system_message(
                f"[bold #58a6ff]⚡ Model switched to:[/] [cyan]{model_name}[/]"
            )
        try:
            self.notify(f"Active model switched to {model_name}", severity="information")
        except Exception:
            pass

    def watch_mode(self, old_mode: str, new_mode: str) -> None:
        """React to mode changes — guard against pre-mount reactive firings."""
        if hasattr(self, "status_bar") and self.status_bar.is_attached:
            self.status_bar.set_mode(new_mode)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_mode_switch_info(new_mode)

    def on_input_dock_submit_message(self, message: InputDock.SubmitMessage) -> None:
        """Handle submitted messages from input dock."""
        prompt = message.content
        self.conversation_viewport.add_user_message(prompt)
        self.input_dock.clear_input()
        self.conversation_viewport.scroll_end(animate=False)

        # Monotonic generation counter ensures worker cancellation never leaks state
        self._turn_epoch += 1
        epoch = self._turn_epoch
        self.run_worker(self._run_agent_turn(prompt, epoch), exclusive=True)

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
            elif cmd == "/sharks":
                from aja.interface.sharks import SharkTankWidget
                existing = list(self.conversation_viewport.query(SharkTankWidget))
                if existing:
                    for w in existing:
                        w.remove()
                    self.conversation_viewport.add_system_message(
                        "[dim]🌊 ASCII Shark Aquarium closed.[/dim]"
                    )
                else:
                    tank = SharkTankWidget()
                    self.conversation_viewport.mount(tank)
                    self.conversation_viewport.scroll_end(animate=False)
                    self.conversation_viewport.add_system_message(
                        "[bold cyan]🌊 ASCII Shark Aquarium active![/] [dim]Type /sharks again to close.[/dim]"
                    )
                return
            elif cmd == "/help":
                self.conversation_viewport.add_system_message(
                    "[bold cyan]Available Commands & Shortcuts:[/bold cyan]\n"
                    "  • [yellow]Tab[/] — Instant toggle between [bold green][BUILD][/bold green] and [bold yellow][PLAN][/bold yellow] modes\n"
                    "  • [yellow]!<cmd>[/] — Run shell command inline (e.g. !git status, !pytest)\n"
                    "  • [yellow]/build[/] — Switch to BUILD mode (autonomous editing enabled)\n"
                    "  • [yellow]/plan[/] — Switch to PLAN mode (read-only architectural planning)\n"
                    "  • [yellow]/models[/] — Inspect active and council models\n"
                    "  • [yellow]/sharks[/] — Toggle live ASCII shark aquarium\n"
                    "  • [yellow]/clear[/] — Clear conversation viewport\n"
                    "  • [yellow]/exit[/] (or [yellow]Ctrl+Q[/]) — Exit AJA OS"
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

        from aja.interface.sharks import SharkThinkingSpinner
        spinner = SharkThinkingSpinner()
        self._thinking_spinner = spinner
        await self.conversation_viewport.mount(spinner)
        self.conversation_viewport.scroll_end(animate=False)

        try:
            async for ev in self.core.handle(inbound):
                if self._turn_epoch != epoch:
                    # Drop stale events from cancelled turn
                    return
                self._dispatch_core_event(ev)
        except asyncio.CancelledError:
            self._finalize_turn_widgets(aborted=True)
            raise
        except Exception as e:
            self.conversation_viewport.add_error_card("TURN_ERROR", f"{type(e).__name__}: {e}")
        finally:
            if self._turn_epoch == epoch:
                self._finalize_turn_widgets(aborted=False)

    def _finalize_turn_widgets(self, aborted: bool = False) -> None:
        """Safely reset and finalize active widgets on completion or worker cancellation."""
        if self._thinking_spinner:
            self._thinking_spinner.stop_spinning()
            if self._thinking_spinner.is_attached:
                self._thinking_spinner.remove()
            self._thinking_spinner = None

        if self._active_thinking_block:
            self._active_thinking_block.finalize()
            self._active_thinking_block = None

        if self._active_assistant_msg:
            self._active_assistant_msg.flush()
            if aborted and hasattr(self._active_assistant_msg, "renderable"):
                current_text = str(self._active_assistant_msg.renderable)
                self._active_assistant_msg.update(f"{current_text} [dim italic](cancelled)[/]")
            self._active_assistant_msg = None

        for card in list(self._active_tool_cards.values()):
            if card.is_attached:
                card.finish(success=False, duration_ms=0, details="[Interrupted by user]")
        self._active_tool_cards.clear()

    def _dispatch_core_event(self, ev: CoreEvent) -> None:
        """Route ConversationCore event to the appropriate TUI widget."""
        if isinstance(ev, ThinkingDelta):
            # Dismiss initial thinking spinner on first thinking delta
            if self._thinking_spinner:
                self._thinking_spinner.stop_spinning()
                if self._thinking_spinner.is_attached:
                    self._thinking_spinner.remove()
                self._thinking_spinner = None

            # OpenCode parity: stream reasoning tokens into collapsible block
            if self._active_thinking_block is None:
                block = ThinkingBlock()
                self._active_thinking_block = block
                self.conversation_viewport.mount(block)
                self.conversation_viewport.scroll_end(animate=False)
            self._active_thinking_block.append_thinking(ev.text, title=ev.title)

        elif isinstance(ev, Delta):
            # Dismiss initial thinking spinner
            if self._thinking_spinner:
                self._thinking_spinner.stop_spinning()
                if self._thinking_spinner.is_attached:
                    self._thinking_spinner.remove()
                self._thinking_spinner = None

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
            if self._thinking_spinner:
                self._thinking_spinner.stop_spinning()
                if self._thinking_spinner.is_attached:
                    self._thinking_spinner.remove()
                self._thinking_spinner = None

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
            if self._thinking_spinner:
                self._thinking_spinner.stop_spinning()
                if self._thinking_spinner.is_attached:
                    self._thinking_spinner.remove()
                self._thinking_spinner = None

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
            self.conversation_viewport.add_error_card(ev.code, ev.message)

        elif isinstance(ev, ApprovalRequested):
            # Triad CRITICAL-1: mount interactive card; decision round-trips via message
            card = ApprovalGateCard(
                reason=ev.reason,
                approval_id=ev.approval_id,
            )
            self.conversation_viewport.mount(card)
            self.conversation_viewport.scroll_end(animate=False)

    def on_approval_decision(self, message: "ApprovalGateCard.Decision") -> None:
        """Receive approve/deny decision bubbled from ApprovalGateCard."""
        granted = message.granted
        # Attempt to round-trip to core if supported
        resolve_fn = getattr(self.core, "resolve_approval", None)
        if callable(resolve_fn):
            self.run_worker(resolve_fn(message.approval_id, granted=granted), exclusive=False)
        label = "[green]✔ Approved[/]" if granted else "[red]✘ Denied[/]"
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_system_message(label)


# ---------------------------------------------------------------------------
# Phase-3 Widgets: Spinner · Sidebar · ApprovalGateCard
# ---------------------------------------------------------------------------


class ThinkingSpinner(Static):
    """
    Animated Braille-frame spinner shown while AJA processes a turn.

    Triad-corrected lifecycle:
    - _timer stores the Interval so stop_spinning() can cancel it.
    - _stopped is idempotent; safe to call multiple times.
    - Removed exactly once with 'await spinner.remove()' in finally.
    """

    FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    DEFAULT_CSS = """
    ThinkingSpinner {
        width: 100%;
        height: 1;
        color: #58a6ff;
        padding: 0 2;
    }
    """

    def on_mount(self) -> None:
        self._frame = 0
        self._t0 = time.monotonic()
        self._stopped = False
        self._timer = self.set_interval(0.08, self._tick)

    def _tick(self) -> None:
        if self._stopped:
            return
        self._frame = (self._frame + 1) % len(self.FRAMES)
        elapsed = time.monotonic() - self._t0
        self.update(f"[cyan]{self.FRAMES[self._frame]} AJA is thinking... ({elapsed:.1f}s)[/]")

    def stop_spinning(self) -> None:
        """Idempotent stop — safe to call from loop body and finally."""
        if self._stopped:
            return
        self._stopped = True
        self._timer.stop()
        self.display = False

    def on_unmount(self) -> None:
        if not self._stopped:
            self._stopped = True
            self._timer.stop()


class SidebarPanel(Container):
    """
    Collapsible left sidebar (OpenCode parity, Ctrl+B).
    Toggle via toggle_visibility() which adds/removes class 'visible'.
    """

    DEFAULT_CSS = """
    SidebarPanel {
        width: 28;
        height: 100%;
        background: #161b22;
        border-right: solid #30363d;
        padding: 1 1;
        display: none;
    }

    SidebarPanel.visible {
        display: block;
    }

    #sidebar-title {
        text-style: bold;
        color: #58a6ff;
        margin-bottom: 1;
    }

    #sidebar-mode {
        color: #8b949e;
        margin-bottom: 1;
    }

    #sidebar-divider {
        color: #30363d;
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
        yield Label("🛸 AJA OS", id="sidebar-title")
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
        icon = "✔" if success else "✘"
        color = "green" if success else "red"
        entry = f"[{color}]{icon}[/] {name} [dim]({duration_ms:.0f}ms)[/]"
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
        background: #1c2128;
        border: solid #d29922;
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
        yield Static(f"[bold #d29922]⚠ Approval Gate[/]  {self.reason}", id="gate-header")
        with Horizontal(classes="approval-buttons"):
            yield Button("✔ APPROVE", variant="success", id="btn-approve")
            yield Button("✘ DENY", variant="error", id="btn-deny")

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
        border: round #8b949e;
        background: #161b22;
        padding: 0 1;
    }

    ThinkingBlock.hide-mode {
        border: none;
        background: transparent;
        padding: 0;
    }

    ThinkingBlock .thinking-title {
        color: #c9d1d9;
        text-style: bold;
    }

    ThinkingBlock .thinking-toggle {
        color: #58a6ff;
    }

    ThinkingBlock .thinking-body {
        width: 100%;
        height: auto;
        max-height: 15;
        overflow-y: scroll;
        color: #8b949e;
        padding-top: 1;
    }

    ThinkingBlock .thinking-collapsed-line {
        color: #8b949e;
        height: 1;
    }

    ThinkingBlock.finalized .thinking-title {
        color: #8b949e;
        text-style: none;
    }
    
    ThinkingBlock.finalized {
        border: round #30363d;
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
        self._body_widget = Static("", classes="thinking-body", id=f"th-body-{id(self)}")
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
                title_text = f"💭 {self._title}..." if self._title else "💭 Thinking..."
                if self.is_finalized:
                    dur_str = f" ({self._duration:.1f}s)" if self._duration > 0 else ""
                    title_text = f"💭 {self._title or 'Thought Process'}{dur_str}"
                self._header_label.update(f"[bold #a371f7]{title_text}[/]  [dim #58a6ff][hide][/dim #58a6ff]")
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
                title_str = self._title or "Thinking"
                self._collapsed_widget.update(
                    f"[bold #a371f7]▾ {title_str}[/] [dim]({dur_str}{char_count} chars — click to view)[/] [dim italic]{preview}[/]"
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
        background: #0d1117;
        border: round #30363d;
        padding: 0;
        margin: 1 0;
        height: auto;
    }

    DiffCard:hover {
        border: round #58a6ff;
    }

    DiffCard .diff-header {
        width: 100%;
        height: 1;
        padding: 0 1;
        background: #161b22;
        color: #c9d1d9;
        border-bottom: solid #30363d;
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
        status_icon = "✔" if self.success else "✘"
        status_color = "#3fb950" if self.success else "#f85149"
        
        yield Static(
            f"[bold #58a6ff]📄 {self.tool_name}[/] [white]{self.file_path}[/] [{status_color}]{status_icon}[/] [dim]({int(self.duration_ms)}ms)[/]  [dim italic]— click to toggle diff[/dim italic]",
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
                markup_parts.append(f"[dim #58a6ff]{safe_content}[/]\n")
            elif dl.kind == "+":
                num_str = f"{dl.new_no:>4}" if dl.new_no is not None else "    "
                markup_parts.append(
                    f"[on #0d2117][#3fb950]{num_str} + {safe_content}[/][/]\n"
                )
            elif dl.kind == "-":
                num_str = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(
                    f"[on #2d1116][#f85149]{num_str} - {safe_content}[/][/]\n"
                )
            elif dl.kind == " ":
                old_num = f"{dl.old_no:>4}" if dl.old_no is not None else "    "
                markup_parts.append(
                    f"[dim #555555]{old_num}[/]   [#8b949e]{safe_content}[/]\n"
                )
            else:
                markup_parts.append(f"[dim #c9d1d9]{safe_content}[/]\n")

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
        width: 72;
        height: auto;
        max-height: 28;
        background: #161b22;
        border: round #58a6ff;
        padding: 1 2;
    }
    CommandPaletteModal Label#palette-title {
        text-style: bold;
        color: #58a6ff;
        margin-bottom: 1;
    }
    CommandPaletteModal Input {
        background: #0d1117;
        border: round #30363d;
        color: #c9d1d9;
        margin-bottom: 1;
    }
    CommandPaletteModal Input:focus {
        border: round #58a6ff;
    }
    CommandPaletteModal OptionList {
        background: #0d1117;
        border: round #21262d;
        height: auto;
        max-height: 18;
    }
    CommandPaletteModal OptionList > .option-list--option {
        color: #c9d1d9;
    }
    CommandPaletteModal OptionList > .option-list--option-highlighted {
        background: #21262d;
        color: #ffffff;
    }
    """

    COMMANDS = [
        ("Mode",     "Toggle BUILD / PLAN Mode",     "Tab"),
        ("Models",   "Select Active Model",           "Ctrl+M"),
        ("Files",    "Mention Workspace File",         "Ctrl+O"),
        ("Screen",   "Clear Viewport",                "Ctrl+L"),
        ("Sessions", "Switch Session",                "Ctrl+S"),
        ("Obsidian", "Query Knowledge Vault",         "/vault"),
        ("Help",     "Show Quick Navigation",         "/help"),
        ("Exit",     "Quit AJA",                      "Ctrl+Q"),
    ]

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("⌨  Command Palette", id="palette-title")
            yield Input(placeholder="Search commands...", id="palette-search")
            yield OptionList(
                *[
                    Option(f"[dim][{cat}][/dim]  {name}  [dim]{key}[/dim]", id=f"{cat}:{name}")
                    for cat, name, key in self.COMMANDS
                ],
                id="palette-options",
            )

    def on_mount(self) -> None:
        self.query_one("#palette-search", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Live-filter command options."""
        query = event.value.lower()
        ol = self.query_one("#palette-options", OptionList)
        ol.clear_options()
        for cat, name, key in self.COMMANDS:
            if not query or query in name.lower() or query in cat.lower():
                ol.add_option(Option(f"[dim][{cat}][/dim]  {name}  [dim]{key}[/dim]", id=f"{cat}:{name}"))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Execute selected command and close."""
        option_id = event.option.id or ""
        cat, _, name = option_id.partition(":")
        self._execute(cat, name)
        self.dismiss()

    def _execute(self, cat: str, name: str) -> None:
        app = self.app
        if cat == "Mode":
            app.action_toggle_mode()
        elif cat == "Models":
            # Replace this modal with model selector
            app.push_screen(ModelSelectorModal())
        elif cat == "Files":
            app.push_screen(FileMentionModal())
        elif cat == "Screen":
            app.action_clear_viewport()
        elif cat == "Sessions":
            app.push_screen(SessionListModal())
        elif cat == "Obsidian":
            app.conversation_viewport.add_system_message("[bold cyan]/vault[/] — vault query not yet connected")
        elif cat == "Help":
            app.conversation_viewport.add_system_message(
                "[bold cyan]Shortcuts:[/] Tab=Mode │ Ctrl+P=Palette │ Ctrl+O=Files │ Ctrl+M=Models │ Ctrl+S=Sessions │ Ctrl+Q=Quit"
            )
        elif cat == "Exit":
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
        background: #161b22;
        border: round #2ea043;
        padding: 1 2;
    }
    FileMentionModal Label#file-title {
        text-style: bold;
        color: #2ea043;
        margin-bottom: 1;
    }
    FileMentionModal Input {
        background: #0d1117;
        border: round #30363d;
        color: #c9d1d9;
        margin-bottom: 1;
    }
    FileMentionModal Input:focus {
        border: round #2ea043;
    }
    FileMentionModal OptionList {
        background: #0d1117;
        border: round #21262d;
        height: auto;
        max-height: 18;
    }
    FileMentionModal OptionList > .option-list--option {
        color: #c9d1d9;
    }
    FileMentionModal OptionList > .option-list--option-highlighted {
        background: #21262d;
        color: #2ea043;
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
            yield Label("@  File Mention", id="file-title")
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
        background: #161b22;
        border: round #d29922;
        padding: 1 2;
    }
    ModelSelectorModal Label#model-title {
        text-style: bold;
        color: #d29922;
        margin-bottom: 1;
    }
    ModelSelectorModal OptionList {
        background: #0d1117;
        border: round #21262d;
        height: auto;
        max-height: 14;
    }
    ModelSelectorModal OptionList > .option-list--option {
        color: #c9d1d9;
    }
    ModelSelectorModal OptionList > .option-list--option-highlighted {
        background: #21262d;
        color: #d29922;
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
            yield Label("🤖  Select Active Model", id="model-title")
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
        background: #161b22;
        border: round #8b949e;
        padding: 1 2;
    }
    SessionListModal Label#session-title {
        text-style: bold;
        color: #8b949e;
        margin-bottom: 1;
    }
    SessionListModal OptionList {
        background: #0d1117;
        border: round #21262d;
        height: auto;
        max-height: 10;
    }
    SessionListModal OptionList > .option-list--option {
        color: #c9d1d9;
    }
    SessionListModal OptionList > .option-list--option-highlighted {
        background: #21262d;
        color: #ffffff;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("🗂  Sessions", id="session-title")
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
