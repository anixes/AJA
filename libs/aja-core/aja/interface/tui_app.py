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
import subprocess
import time
from pathlib import Path
from typing import Any, List, Optional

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


def get_git_branch() -> str:
    """Safely resolve current git branch using subprocess."""
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return "main"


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
        background: #111827;
        color: #d1d5db;
        padding: 1 2;
        margin: 1 0;
        border-left: thick #2ea043;
    }
    """

    def __init__(self, **kwargs):
        super().__init__("[dim cyan]AJA is thinking...[/dim cyan]", **kwargs)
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


class WelcomeBanner(Static):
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

    def compose(self) -> ComposeResult:
        model_display = self.model_name[:36]
        workspace_display = self.workspace_path[:36]
        yield Static(
            f"""[bold cyan]╔══════════════════════════════════════════════════════════╗[/bold cyan]
[bold cyan]║[/bold cyan]                                                          [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]   [bold white]🛸  A J A   O S   —   Assistant of Joint Agents[/bold white]       [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]                                                          [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]   Version: [dim]2.0.0 (OpenCode Desktop Parity)[/dim]                 [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]   Active Model: [green]{model_display:<38}[/green] [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]   Workspace: [yellow]{workspace_display:<41}[/yellow] [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]                                                          [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]   [bold]Interactive Quick Navigation:[/bold]                          [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]     • Type a prompt and press [bold]Enter[/bold] to dispatch turn        [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]     • Press [bold yellow]Tab[/bold yellow] to toggle [bold green][BUILD][/bold green] / [bold yellow][PLAN][/bold yellow] mode              [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]     • Use [bold]/[/bold] for command palette, [bold]@[/bold] for files, [bold]![/bold] for shell [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]     • Click any tool execution card to toggle details     [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]     • Press [bold red]Ctrl+Q[/bold red] to quit                             [bold cyan]║[/bold cyan]
[bold cyan]║[/bold cyan]                                                          [bold cyan]║[/bold cyan]
[bold cyan]╚══════════════════════════════════════════════════════════╝[/bold cyan]""",
            id="welcome-text",
        )


class ConversationViewport(VerticalScroll):
    """Central scrollable area for chat entries."""

    DEFAULT_CSS = """
    ConversationViewport {
        width: 100%;
        height: 1fr;
        background: #0d1117;
        border: solid #30363d;
        padding: 1 2;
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

    COMMANDS = ["/build", "/plan", "/clear", "/models", "/help", "/vault", "/exit", "/quit"]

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


class InputDock(Container):
    """Input container with SlashHintBar + TextArea for user messages."""

    DEFAULT_CSS = """
    InputDock {
        width: 100%;
        height: auto;
        min-height: 3;
        max-height: 9;
        background: #161b22;
        border: solid #30363d;
        padding: 0 1;
    }

    InputDock > TextArea {
        width: 100%;
        height: auto;
        min-height: 2;
        max-height: 6;
        background: #0d1117;
        color: #c9d1d9;
        border: none;
        padding: 0 1;
    }
    """

    class SubmitMessage(Message):
        """Emitted when user presses Enter to submit."""

        def __init__(self, content: str) -> None:
            self.content = content
            super().__init__()

    def compose(self) -> ComposeResult:
        yield SlashHintBar(id="slash-hint")
        yield TextArea(
            "",
            placeholder="❯ Ask AJA, type / for commands, @ for files, ! for shell...",
            id="input-box",
            soft_wrap=True,
            show_line_numbers=False,
            tab_size=2,
        )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        """React to TextArea content changes — drive SlashHintBar (Triad: TextArea.Changed, not on_key)."""
        hint = self.query_one("#slash-hint", SlashHintBar)
        hint.update_hint(event.text_area.text)

    def on_key(self, event: events.Key) -> None:
        """Handle key events for submission and modal triggers."""
        text_area = self.query_one("#input-box", TextArea)
        current_text = text_area.text

        if event.key == "enter":
            # Shift+Enter or Alt+Enter inserts newline
            if event.shift or event.alt:
                text_area.insert("\n")
                event.stop()
                event.prevent_default()
            else:
                # Regular Enter submits
                content = current_text.strip()
                if content:
                    self.post_message(self.SubmitMessage(content))
                    text_area.clear()
                event.stop()
                event.prevent_default()

        elif event.key == "slash" and not current_text.strip():
            # '/' on empty input → Command Palette
            event.stop()
            event.prevent_default()
            self.app.push_screen(CommandPaletteModal())

        elif event.key == "at" and not current_text.strip():
            # '@' on empty input → File Mention
            event.stop()
            event.prevent_default()
            self.app.push_screen(FileMentionModal())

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
        width: 100%;
        height: auto;
        min-height: 1;
        background: #161b22;
        border-top: solid #30363d;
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
        width: 100%;
        height: auto;
        min-height: 1;
        background: #161b22;
        border-bottom: solid #30363d;
        padding: 0 2;
        color: #c9d1d9;
        text-style: bold;
    }
    """

    def __init__(self, workspace_path: str, git_branch: str, **kwargs) -> None:
        super().__init__(
            f"🛸 AJA OS  │  Workspace: {workspace_path}  │  Git: {git_branch}",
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
    }

    .user-message {
        background: #1f2937;
        color: #e5e7eb;
        padding: 1 2;
        margin: 1 0;
        border-left: thick #58a6ff;
    }

    .system-message {
        background: transparent;
        color: #6b7280;
        padding: 0 2;
        margin: 0;
        text-style: italic;
    }

    .mode-info {
        background: transparent;
        color: #9ca3af;
        padding: 0 2;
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
        self._workspace_path = str(PROJECT_ROOT)
        self._git_branch = get_git_branch()
        self._model_name = resolve_active_model_string()
        self._core: Any = None
        self._active_assistant_msg: Optional[AssistantMessage] = None
        self._active_tool_cards: dict[str, ToolExecutionCard] = {}
        self._sidebar: Optional[SidebarPanel] = None
        self._thinking_spinner: Optional[ThinkingSpinner] = None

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
        """Update active model and refresh status bar."""
        self._model_name = model_name
        if hasattr(self, "status_bar"):
            self.status_bar.model_badge.update(f"Model: {model_name}")
        if hasattr(self, "conversation_viewport"):
            self.conversation_viewport.add_system_message(
                f"[bold #58a6ff]⚡ Model switched to:[/] [cyan]{model_name}[/]"
            )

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

        # Run turn asynchronously in a Textual worker
        self.run_worker(self._run_agent_turn(prompt), exclusive=True)

    async def _run_agent_turn(self, prompt: str) -> None:
        """Dispatch turn to ConversationCore, handling shell escapes and slash commands.

        Triad-corrected lifecycle:
        - ThinkingSpinner stored in self._thinking_spinner; single removal in finally.
        - Spinner._timer stored and cancelled via idempotent stop_spinning().
        - await spinner.remove() called exactly once.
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
            elif cmd == "/help":
                self.conversation_viewport.add_system_message(
                    "[bold cyan]Available Commands & Shortcuts:[/bold cyan]\n"
                    "  • [yellow]Tab[/] — Instant toggle between [bold green][BUILD][/bold green] and [bold yellow][PLAN][/bold yellow] modes\n"
                    "  • [yellow]!<cmd>[/] — Run shell command inline (e.g. !git status, !pytest)\n"
                    "  • [yellow]/build[/] — Switch to BUILD mode (autonomous editing enabled)\n"
                    "  • [yellow]/plan[/] — Switch to PLAN mode (read-only architectural planning)\n"
                    "  • [yellow]/models[/] — Inspect active and council models\n"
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

        # 3. LLM Agent Turn with Buffered Stream Processor
        assistant_msg = AssistantMessage()
        self._active_assistant_msg = assistant_msg
        self.conversation_viewport.mount(assistant_msg)
        self.conversation_viewport.scroll_end(animate=False)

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

        # Mount ThinkingSpinner — Triad: single removal in finally only
        spinner = ThinkingSpinner()
        self._thinking_spinner = spinner
        await self.conversation_viewport.mount(spinner)
        self.conversation_viewport.scroll_end(animate=False)

        try:
            async for ev in self.core.handle(inbound):
                self._dispatch_core_event(ev)
                # Stop spinner as soon as first delta or final arrives
                if self._active_assistant_msg and not spinner._stopped:
                    spinner.stop_spinning()
        except Exception as e:
            self.conversation_viewport.add_error_card("TURN_ERROR", f"{type(e).__name__}: {e}")
        finally:
            # Idempotent stop + single await remove (Triad CRITICAL-2)
            spinner.stop_spinning()
            if spinner.is_attached:
                await spinner.remove()
            self._thinking_spinner = None
            if self._active_assistant_msg:
                self._active_assistant_msg.flush()
                self._active_assistant_msg = None

    def _dispatch_core_event(self, ev: CoreEvent) -> None:
        """Route ConversationCore event to the appropriate TUI widget."""
        if isinstance(ev, Delta):
            if self._active_assistant_msg:
                self._active_assistant_msg.append_delta(ev.text)

        elif isinstance(ev, ToolStarted):
            if self._active_assistant_msg:
                self._active_assistant_msg.flush()
            card = ToolExecutionCard(tool_name=ev.name, args_summary=ev.args_summary)
            self._active_tool_cards[ev.name] = card
            self.conversation_viewport.mount(card)
            self.conversation_viewport.scroll_end(animate=False)

        elif isinstance(ev, ToolFinished):
            card = self._active_tool_cards.pop(ev.name, None)
            if card:
                card.finish(success=ev.success, duration_ms=ev.duration_ms)
                self.conversation_viewport.scroll_end(animate=False)
            # Feed sidebar tool history
            if self._sidebar and self._sidebar.is_attached:
                self._sidebar.add_tool_entry(ev.name, ev.success, ev.duration_ms)

        elif isinstance(ev, Final):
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
