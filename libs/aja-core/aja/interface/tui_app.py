"""
AJA TUI Application - OpenCode Desktop Parity
=============================================
Flagship full-screen interactive Terminal User Interface for AJA (Assistant of Joint Agents).

Widgets, helpers, modals, autocomplete, sessions, and model catalog live in
``aja.interface.tui_widgets``; this module hosts ``AJATuiApp`` and re-exports
public symbols for backward compatibility.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.reactive import reactive
from textual.worker import Worker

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
from aja.interface.sharks import BrailleThinkingSpinner
from aja.interface.tokens import (
    COLOR_ACCENT,
    COLOR_INFO,
    COLOR_SUCCESS,
    COLOR_WARNING,
    GLYPH_BULLET,
    GLYPH_ERROR,
    GLYPH_SUCCESS,
)
from aja.interface.tui_widgets import (
    COMMAND_REGISTRY,
    CURATED_MODELS,
    LEADER_MAP,
    PROJECT_ROOT,
    SLASH_COMMANDS,
    AgentBadge,
    AgentSelectorModal,
    ApprovalGateCard,
    AssistantMessage,
    CommandPaletteModal,
    ConversationViewport,
    DiffCard,
    DiffLine,
    FileMentionModal,
    FileSessionStore,
    HeaderBar,
    HelpModal,
    InlineAutocompletePopup,
    InputDock,
    InputTextArea,
    LeaderBadge,
    ModeBadge,
    ModelBadge,
    ModelSelectorModal,
    SessionListModal,
    ShortcutsHint,
    SidebarPanel,
    SlashHintBar,
    StatusBar,
    SwarmMissionCard,
    SwarmTelemetryMessage,
    ThinkingBlock,
    TokenBadge,
    ToolExecutionCard,
    UserMessage,
    WelcomeBanner,
    ZeroStateHero,
    format_compact_path,
    format_context_window,
    format_token_count,
    get_app_version,
    get_context_window,
    get_git_branch,
    resolve_active_model_string,
)
from aja.messaging.envelope import InboundMessage

logger = logging.getLogger(__name__)
ThinkingSpinner = BrailleThinkingSpinner

_SWARM_TELEMETRY_EVENTS = (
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
)


class AJATuiApp(App):
    """Main AJA TUI Application with OpenCode-grade polish and keybindings."""

    TITLE = "AJA OS - Assistant of Joint Agents"

    # Ctrl+M (collides with Enter/CR), Ctrl+S (POSIX XOFF), and Ctrl+A (editor
    # line-start/select-all) are intentionally NOT bound. Use Ctrl+X leader chords.
    BINDINGS = [
        Binding("ctrl+c", "ctrl_c", "Interrupt / Quit", priority=True),
        Binding("escape", "escape_action", "Dismiss / Interrupt"),
        Binding("ctrl+q", "quit", "Quit"),
        Binding("ctrl+d", "quit", "Quit"),
        Binding("tab", "toggle_mode", "Toggle Mode", priority=True),
        Binding("ctrl+x", "enter_leader", "Leader", priority=True),
        Binding("ctrl+l", "clear_viewport", "Clear Viewport"),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar"),
        Binding("ctrl+p", "command_palette", "Command Palette"),
        Binding("ctrl+o", "file_mention", "File Mention"),
    ]

    CSS = """
    Screen {
        background: #030712;
        color: #f1f5f9;
        overflow: hidden;
    }

    .user-message {
        background: #060d1b;
        color: #f1f5f9;
        padding: 0 1;
        margin: 1 0 0 0;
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
    _leader_active = reactive(False)

    def __init__(
        self,
        chat_id: Optional[str] = None,
        session_store: Optional[FileSessionStore] = None,
    ) -> None:
        super().__init__()
        self._chat_id = chat_id or f"tui-{uuid.uuid4().hex[:8]}"
        self._session_title = "New session"
        self._workspace_path = format_compact_path(Path.cwd())
        self._git_branch = get_git_branch(Path.cwd())
        self._model_name = resolve_active_model_string()
        self._active_agent = "generalist"
        self.session_store: Optional[FileSessionStore] = session_store
        if self.session_store is None:
            with contextlib.suppress(Exception):
                self.session_store = FileSessionStore()
        self._core: Any = None
        self._active_assistant_msg: Optional[AssistantMessage] = None
        self._active_tool_cards: dict[str, ToolExecutionCard] = {}
        self._sidebar: Optional[SidebarPanel] = None
        self._header_bar: Optional[HeaderBar] = None
        self._thinking_spinner: Optional[BrailleThinkingSpinner] = None
        self._active_thinking_block: Optional[ThinkingBlock] = None
        self._turn_epoch: int = 0
        self._turn_count: int = 0
        self._current_turn_worker: Optional[Worker] = None
        self._active_swarm_cards: dict[str, SwarmMissionCard] = {}
        self._pending_shell_commands: dict[str, str] = {}
        self._session_auto_approvals: set[str] = set()
        self._details_expanded: bool = False
        self._leader_timer: Any = None
        self._last_ctrl_c_time: float = 0.0
        self.ocean_indicator: Optional[Any] = None
        self._bus_subscriptions: list[tuple[str, Any]] = []
        self._active_turn_token: Any = None
        self._core_lock = threading.Lock()
        self._core_prewarm_started: bool = False

    @property
    def core(self) -> Any:
        """Lazily initialize and return ConversationCore wired to FileSessionStore."""
        if self._core is None:
            with self._core_lock:
                if self._core is None:
                    from aja.interface.repl import TerminalREPL

                    built = TerminalREPL._build_default_core()
                    if self.session_store is not None and hasattr(built, "_sessions"):
                        built._sessions = self.session_store
                    self._core = built
        return self._core

    def _prewarm_core_background(self) -> None:
        """Non-blocking background pre-warm of ConversationCore on TUI mount."""
        if self._core is not None or self._core_prewarm_started:
            return
        self._core_prewarm_started = True

        def _warm() -> None:
            try:
                built = self.core
                model_name = getattr(built, "active_model", None) or self._model_name
                if model_name:
                    with contextlib.suppress(Exception):
                        from aja.llm import get_gateway_for_model

                        gw, _ = get_gateway_for_model(model_name)
                        if hasattr(gw, "_get_adapter"):
                            gw._get_adapter()
                    # Pre-import openai.resources on the background thread so
                    # the first client.chat access doesn't block the event loop.
                    with contextlib.suppress(Exception):
                        import openai.resources  # noqa: F401
            except Exception as exc:
                logger.debug("Background core pre-warm skipped: %s", exc)

        t = threading.Thread(target=_warm, name="aja-core-prewarm", daemon=True)
        t.start()

    def _agent_display(self) -> str:
        return self._active_agent.replace("_specialist", "").capitalize()

    def _recent_sessions(self) -> List[Dict[str, Any]]:
        if self.session_store is None:
            return []
        try:
            return self.session_store.list_sessions()
        except Exception:
            return []

    def compose(self) -> ComposeResult:
        self._header_bar = HeaderBar(
            workspace_path=self._workspace_path,
            git_branch=self._git_branch,
            session_title=self._session_title,
            agent_name=self._agent_display(),
        )
        yield self._header_bar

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
            agent_name=self._agent_display(),
        )
        yield self.status_bar

    def _mount_hero(self) -> None:
        hero = ZeroStateHero(
            model_name=self._model_name,
            workspace_path=self._workspace_path,
            git_branch=self._git_branch,
            agent_name=self._agent_display(),
            recent_sessions=self._recent_sessions(),
        )
        self.conversation_viewport.mount(hero)
        self.conversation_viewport.scroll_end(animate=False)

    def _refresh_sidebar_sessions(self) -> None:
        if self._sidebar is not None:
            with contextlib.suppress(Exception):
                self._sidebar.set_recent_sessions(self._recent_sessions())

    def on_mount(self) -> None:
        if self._turn_count == 0:
            self._mount_hero()
        if self._sidebar is not None:
            with contextlib.suppress(Exception):
                self._sidebar.update_session_meta(
                    title=self._session_title,
                    mode=self.mode,
                    agent=self._agent_display(),
                    model=self._model_name,
                )
                self._sidebar.update_context(0, get_context_window(self._model_name))
                self._sidebar.set_recent_sessions(self._recent_sessions())
        self.input_dock.focus_input()

        from aja.runtime.event_bus import bus

        for ev_name in _SWARM_TELEMETRY_EVENTS:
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

        self._prewarm_core_background()
        self._mcp_boot_worker = None
        with contextlib.suppress(Exception):
            self._mcp_boot_worker = self.run_worker(self._boot_mcp_background(), exclusive=False)

    async def _boot_mcp_background(self) -> None:
        """Lazily boot enabled MCP servers on Textual's main asyncio event loop."""
        try:
            from aja.api.mcp_client import ensure_mcp_booted

            await ensure_mcp_booted()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Background MCP boot skipped: %s", exc)

    async def on_unmount(self) -> None:
        self._cancel_leader()
        mcp_worker = getattr(self, "_mcp_boot_worker", None)
        if mcp_worker is not None:
            with contextlib.suppress(Exception):
                mcp_worker.cancel()
        from aja.runtime.event_bus import bus

        while self._bus_subscriptions:
            ev_name, handler = self._bus_subscriptions.pop()
            with contextlib.suppress(Exception):
                bus.unsubscribe(ev_name, handler)
        try:
            from aja.api.mcp_client import get_default_mcp_manager

            mgr = get_default_mcp_manager()
            if (
                mgr.sessions
                or mgr.stacks
                or getattr(mgr, "_owners", None)
                or getattr(mgr, "tools", None)
            ):
                await asyncio.wait_for(mgr.disconnect_all(), timeout=3.0)
        except Exception as exc:
            logger.debug("MCP cleanup on unmount skipped: %s", exc)

    # ------------------------------------------------------------------
    # Leader Key (Ctrl+X) & Key Dispatch
    # ------------------------------------------------------------------

    def watch__leader_active(self, old_val: bool, new_val: bool) -> None:
        if hasattr(self, "status_bar") and self.status_bar and hasattr(self.status_bar, "set_leader_active"):
            with contextlib.suppress(Exception):
                self.status_bar.set_leader_active(new_val)

    def _cancel_leader(self) -> None:
        if self._leader_timer is not None:
            with contextlib.suppress(Exception):
                self._leader_timer.stop()
            self._leader_timer = None
        if self._leader_active:
            self._leader_active = False

    def action_enter_leader(self) -> None:
        """Activate Ctrl+X leader chord mode with a 1.5s timeout (disabled inside modals)."""
        if len(self.screen_stack) > 1:
            return
        self._cancel_leader()
        self._leader_active = True
        with contextlib.suppress(Exception):
            self._leader_timer = self.set_timer(1.5, self._cancel_leader)

    async def _dispatch_leader_event(self, event: events.Key) -> bool:
        """Consume a follow-up key while Ctrl+X leader chord mode is active."""
        if not self._leader_active:
            return False
        key = event.key.lower()
        self._cancel_leader()
        event.stop()
        event.prevent_default()
        if key in ("escape", "ctrl+x"):
            return True
        action_name = LEADER_MAP.get(key)
        if not action_name:
            return True
        method = getattr(self, f"action_{action_name}", None)
        if callable(method):
            res = method()
            if inspect.isawaitable(res):
                await res
        return True

    async def on_key(self, event: events.Key) -> None:
        """Intercept the follow-up key while Ctrl+X leader chord mode is active."""
        await self._dispatch_leader_event(event)

    def action_escape_action(self) -> None:
        """Escape: cancel leader -> close autocomplete -> else interrupt active turn."""
        if self._leader_active:
            self._cancel_leader()
            return
        if hasattr(self, "input_dock") and self.input_dock is not None:
            popup = getattr(self.input_dock, "popup", None)
            if popup is not None and popup.is_open:
                popup.close_popup()
                return
        self.action_interrupt()

    def action_ctrl_c(self) -> None:
        """Interrupt active turn, or require double Ctrl+C within 1s to quit when idle."""
        if self._leader_active:
            self._cancel_leader()
            return
        has_active_turn = (
            self._current_turn_worker is not None and not self._current_turn_worker.is_finished
        ) or self._active_turn_token is not None
        if has_active_turn:
            self.action_interrupt()
            with contextlib.suppress(Exception):
                self.notify("Turn interrupted", severity="warning")
            return
        now = time.monotonic()
        if (now - self._last_ctrl_c_time) <= 1.0:
            self.exit()
        else:
            self._last_ctrl_c_time = now
            with contextlib.suppress(Exception):
                self.notify("Press Ctrl+C again (or Ctrl+Q / Ctrl+D) to quit", severity="information")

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

    # ------------------------------------------------------------------
    # Standard Actions
    # ------------------------------------------------------------------

    def action_toggle_mode(self) -> None:
        """Tab accepts autocomplete if open; otherwise toggles BUILD/PLAN mode."""
        if hasattr(self, "input_dock") and self.input_dock is not None:
            popup = getattr(self.input_dock, "popup", None)
            if popup is not None and getattr(popup, "is_open", False):
                ta = self.input_dock.query_one("#input-box", InputTextArea)
                ta.accept_autocomplete()
                return
        self.mode = "PLAN" if self.mode == "BUILD" else "BUILD"

    def action_clear_viewport(self) -> None:
        """Clear conversation viewport and restore ZeroStateHero."""
        self.conversation_viewport.remove_children()
        self._turn_count = 0
        self._mount_hero()

    def action_new_session(self) -> None:
        """Start a brand-new persisted session with a clean viewport."""
        self._turn_epoch += 1
        self._chat_id = f"tui-{uuid.uuid4().hex[:8]}"
        self._session_title = "New session"
        self._session_auto_approvals.clear()
        if self._header_bar is not None:
            self._header_bar.set_session_title(self._session_title)
        if self._sidebar is not None:
            self._sidebar.reset_for_new_session(self._session_title)
            self._refresh_sidebar_sessions()
        if hasattr(self, "status_bar") and self.status_bar and hasattr(self.status_bar, "token_badge"):
            self.status_bar.token_badge.update_tokens(0, total=get_context_window(self._model_name))
        self.action_clear_viewport()
        with contextlib.suppress(Exception):
            self.notify(f"Started session {self._chat_id}", severity="information")

    def action_toggle_sidebar(self) -> None:
        if self._sidebar:
            self._sidebar.toggle_visibility()

    def action_toggle_all_details(self) -> None:
        """Expand or collapse all ToolExecutionCard, DiffCard, and ThinkingBlock widgets."""
        self._details_expanded = not self._details_expanded
        for cls in (ToolExecutionCard, DiffCard, ThinkingBlock):
            for widget in self.conversation_viewport.query(cls):
                with contextlib.suppress(Exception):
                    widget.set_expanded(self._details_expanded)
        state = "expanded" if self._details_expanded else "collapsed"
        with contextlib.suppress(Exception):
            self.notify(f"All card details {state}", severity="information")

    def action_compact_session(self) -> None:
        self.run_worker(self._compact_session_async(), exclusive=False)

    async def _compact_session_async(self) -> None:
        compactor = getattr(self.core, "compact_session", None)
        if not callable(compactor):
            self.conversation_viewport.add_system_message("Context compaction is unavailable for this core.")
            return
        try:
            removed = await compactor(self._chat_id)
            if removed > 0:
                self.conversation_viewport.add_system_message(
                    f"[bold {COLOR_INFO}]{GLYPH_BULLET} Compacted session:[/] summarized {removed} earlier messages."
                )
            else:
                self.conversation_viewport.add_system_message(
                    f"[dim]{GLYPH_BULLET} Session history is already compact.[/]"
                )
        except Exception as exc:
            self.conversation_viewport.add_error_card("COMPACT_FAILED", str(exc))

    def action_export_session(self) -> None:
        if self.session_store is None:
            self.conversation_viewport.add_system_message("Session export requires FileSessionStore.")
            return
        try:
            dest = self.session_store.export_markdown(self._chat_id)
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_SUCCESS}]{GLYPH_SUCCESS} Exported session to:[/] {escape(str(dest))}"
            )
            with contextlib.suppress(Exception):
                self.notify(f"Exported to {dest.name}", severity="information")
        except Exception as exc:
            self.conversation_viewport.add_error_card("EXPORT_FAILED", str(exc))

    def action_external_editor(self) -> None:
        """Open the current composer draft in $VISUAL / $EDITOR (suspends TUI)."""
        current = ""
        if hasattr(self, "input_dock") and self.input_dock is not None:
            with contextlib.suppress(Exception):
                current = self.input_dock.get_text()
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "vi")
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8") as tf:
                tf.write(current)
                tmp_path = Path(tf.name)
            cmd = shlex.split(editor, posix=(os.name != "nt")) + [str(tmp_path)]
            with self.suspend():
                subprocess.run(cmd, check=False)
            updated = tmp_path.read_text(encoding="utf-8").rstrip("\n")
            if hasattr(self, "input_dock") and self.input_dock is not None:
                self.input_dock.set_text(updated)
        except Exception as exc:
            with contextlib.suppress(Exception):
                self.notify(f"Editor failed: {exc}", severity="error")
        finally:
            if tmp_path is not None:
                with contextlib.suppress(Exception):
                    tmp_path.unlink(missing_ok=True)

    def action_command_palette(self) -> None:
        self.push_screen(CommandPaletteModal())

    def action_file_mention(self) -> None:
        self.push_screen(FileMentionModal())

    def action_agent_selector(self) -> None:
        self.push_screen(AgentSelectorModal())

    def action_model_selector(self) -> None:
        self.push_screen(ModelSelectorModal())

    def action_session_list(self) -> None:
        self.push_screen(SessionListModal())

    def action_show_help(self) -> None:
        self.push_screen(HelpModal())

    # ------------------------------------------------------------------
    # Session Switching & Hero Events
    # ------------------------------------------------------------------

    def on_zero_state_hero_open_session(self, event: ZeroStateHero.OpenSession) -> None:
        self.run_worker(self.switch_session(event.session_id), exclusive=False)

    def on_sidebar_panel_session_selected(self, event: SidebarPanel.SessionSelected) -> None:
        self.run_worker(self.switch_session(event.session_id), exclusive=False)

    def update_session_title(self, title: str) -> None:
        self._session_title = title or "New session"
        if self._header_bar is not None:
            self._header_bar.set_session_title(self._session_title)
        if self._sidebar is not None:
            self._sidebar.update_session_meta(title=self._session_title)

    async def switch_session(self, session_id: str) -> None:
        """Load a persisted session and replay its history into the viewport."""
        if self.session_store is None:
            return
        record = self.session_store.get_session(session_id)
        if record is None:
            with contextlib.suppress(Exception):
                self.notify(f"Session '{session_id}' not found", severity="warning")
            return
        self._turn_epoch += 1
        self._chat_id = session_id
        self._session_title = str(record.get("title") or session_id)
        self._session_auto_approvals.clear()
        if self._header_bar is not None:
            self._header_bar.set_session_title(self._session_title)
        if self._sidebar is not None:
            self._sidebar.reset_for_new_session(self._session_title)
            self._refresh_sidebar_sessions()

        self.conversation_viewport.remove_children()
        history = record.get("history") or []
        self._turn_count = 0
        if not history:
            self._mount_hero()
            return
        for msg in history:
            role = str(msg.get("role") or "")
            content = str(msg.get("content") or "")
            if not content.strip():
                continue
            if role == "user":
                self.conversation_viewport.add_user_message(content, mode=self.mode)
                self._turn_count += 1
            elif role == "assistant":
                asst = AssistantMessage(model_name=str(record.get("model") or ""))
                await self.conversation_viewport.mount(asst)
                asst.finalize(content)
            elif role == "system":
                self.conversation_viewport.add_system_message(escape(content))
        self.conversation_viewport.scroll_end(animate=False)

    # ------------------------------------------------------------------
    # Reactive Agent / Model / Mode Updates
    # ------------------------------------------------------------------

    def set_agent(self, agent_name: str) -> None:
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
        if self._header_bar is not None:
            self._header_bar.set_agent(agent_display)
        if self._sidebar is not None:
            self._sidebar.update_session_meta(agent=agent_display)
        if self._core is not None and hasattr(self._core, "set_active_agent"):
            with contextlib.suppress(Exception):
                self._core.set_active_agent(agent_name)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport:
            if self._turn_count == 0:
                for hero in self.conversation_viewport.query(ZeroStateHero):
                    hero.set_agent(agent_display)
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_INFO}]{GLYPH_BULLET} Agent role switched to:[/] "
                f"[cyan]{escape(str(agent_display))}[/] [dim](history preserved)[/dim]"
            )
        with contextlib.suppress(Exception):
            self.notify(f"Active agent switched to {escape(str(agent_display))}", severity="information")

    def set_model(self, model_name: str) -> None:
        self._model_name = model_name
        if hasattr(self, "status_bar") and self.status_bar:
            if hasattr(self.status_bar, "set_model"):
                self.status_bar.set_model(model_name)
            elif hasattr(self.status_bar, "model_badge"):
                self.status_bar.model_badge.set_model(model_name)
        if self._sidebar is not None:
            self._sidebar.update_session_meta(model=model_name)
            self._sidebar.update_context(
                self.status_bar.token_badge.used if hasattr(self, "status_bar") else 0,
                get_context_window(model_name),
            )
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
        if hasattr(self, "status_bar") and self.status_bar.is_attached:
            self.status_bar.set_mode(new_mode)
        if hasattr(self, "input_dock") and self.input_dock and hasattr(self.input_dock, "set_mode"):
            with contextlib.suppress(Exception):
                self.input_dock.set_mode(new_mode)
        if self._sidebar is not None:
            with contextlib.suppress(Exception):
                self._sidebar.update_mode(new_mode)
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_mode_switch_info(new_mode)

    # ------------------------------------------------------------------
    # Swarm Telemetry
    # ------------------------------------------------------------------

    def on_swarm_telemetry_message(self, message: SwarmTelemetryMessage) -> None:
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

    # ------------------------------------------------------------------
    # Turn Execution & Slash Commands
    # ------------------------------------------------------------------

    def on_input_dock_submit_message(self, message: InputDock.SubmitMessage) -> None:
        prompt = message.content

        if self._turn_count == 0:
            for hw in list(self.conversation_viewport.query(ZeroStateHero)):
                hw.remove()
            if not prompt.startswith("/") and not prompt.startswith("!"):
                title = prompt.replace("\n", " ").strip()[:50]
                if len(prompt.strip()) > 50:
                    title += "..."
                self.update_session_title(title)
        self._turn_count += 1

        self.conversation_viewport.add_user_message(prompt, mode=self.mode)
        self.input_dock.clear_input()
        self.conversation_viewport.scroll_end(animate=False)

        self._turn_epoch += 1
        epoch = self._turn_epoch
        self._current_turn_worker = self.run_worker(self._run_agent_turn(prompt, epoch), exclusive=True)

    async def execute_palette_action(self, action: str) -> None:
        """Dispatch a command palette action using the same registry as slash commands."""
        mapping = {
            "new_session": self.action_new_session,
            "sessions": self.action_session_list,
            "models": self.action_model_selector,
            "agent": self.action_agent_selector,
            "build": lambda: setattr(self, "mode", "BUILD"),
            "plan": lambda: setattr(self, "mode", "PLAN"),
            "compact": self.action_compact_session,
            "details": self.action_toggle_all_details,
            "export": self.action_export_session,
            "clear": self.action_clear_viewport,
            "help": self.action_show_help,
            "exit": self.exit,
        }
        fn = mapping.get(action)
        if fn is not None:
            fn()
            return
        if action in ("doctor", "status", "mcp", "local", "briefing", "reminders"):
            await self.execute_slash_command(f"/{action}")

    async def execute_slash_command(self, prompt: str) -> bool:
        """Handle local slash commands. Returns True if handled locally."""
        parts = prompt.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/exit", "/quit", "/q"):
            self.exit()
            return True
        if cmd in ("/clear", "/cls"):
            self.action_clear_viewport()
            return True
        if cmd == "/new":
            self.action_new_session()
            return True
        if cmd in ("/sessions", "/session"):
            self.action_session_list()
            return True
        if cmd == "/mode":
            self.action_toggle_mode()
            return True
        if cmd == "/build":
            self.mode = "BUILD"
            return True
        if cmd == "/plan":
            self.mode = "PLAN"
            return True
        if cmd in ("/agent", "/agents"):
            if arg:
                self.set_agent(arg)
            else:
                self.action_agent_selector()
            return True
        if cmd in ("/models", "/model"):
            if arg:
                self.set_model(arg)
            else:
                self.action_model_selector()
            return True
        if cmd == "/compact":
            await self._compact_session_async()
            return True
        if cmd == "/details":
            self.action_toggle_all_details()
            return True
        if cmd == "/export":
            self.action_export_session()
            return True
        if cmd == "/help":
            self.action_show_help()
            return True
        if cmd == "/status":
            ctx = format_context_window(get_context_window(self._model_name)) or "unknown"
            branch_str = self._git_branch or "(no git repo)"
            used = self.status_bar.token_badge.used if hasattr(self, "status_bar") else 0
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_INFO}]Runtime Status[/]\n"
                f"  Session:   {escape(self._chat_id)} ({escape(self._session_title)})\n"
                f"  Mode:      {self.mode}\n"
                f"  Agent:     {escape(self._agent_display())}\n"
                f"  Model:     {escape(self._model_name)} (context: {ctx})\n"
                f"  Tokens:    {used:,}\n"
                f"  Workspace: {escape(self._workspace_path)}\n"
                f"  Branch:    {escape(branch_str)}\n"
                f"  Version:   v{escape(get_app_version())}"
            )
            return True
        if cmd == "/doctor":
            await self._run_quick_doctor()
            return True
        if cmd == "/mcp":
            await self._show_mcp_status()
            return True
        if cmd == "/local":
            await self._show_local_status()
            return True
        if cmd == "/briefing":
            await self._show_briefing(arg)
            return True
        if cmd == "/reminders":
            await self._show_reminders()
            return True
        return False

    async def _show_mcp_status(self) -> None:
        from aja.api.mcp_client import get_default_mcp_manager

        manager = get_default_mcp_manager()
        servers = manager.get_status()
        lines = [f"[bold {COLOR_INFO}]MCP Servers[/] ({len(servers)} configured, {len(manager.tools)} tools)"]
        if not servers:
            lines.append("  [dim]No MCP servers configured.[/]")
        else:
            for srv in servers:
                sid = escape(str(srv.get("id") or srv.get("server_id") or "?"))
                state = escape(str(srv.get("status") or ("connected" if srv.get("connected") else "disconnected")))
                tool_count = srv.get("tool_count", 0)
                lines.append(f"  • {sid}: {state} ({tool_count} tools)")
        self.conversation_viewport.add_system_message("\n".join(lines))

    async def _show_local_status(self) -> None:
        import asyncio
        from aja.models.local_manager import LocalModelManager

        engines = await asyncio.to_thread(LocalModelManager.probe_engines)
        active = await asyncio.to_thread(LocalModelManager.get_active_model)
        lines = [
            f"[bold {COLOR_INFO}]Local LLM Backends[/]",
            f"  Mode:   {escape(str(active.get('mode', 'hybrid')))}",
            f"  Active: {escape(str(active.get('active_model', 'unknown')))}",
        ]
        for name, info in engines.items():
            running = getattr(info, "running", False)
            badge = f"[bold {COLOR_SUCCESS}]running[/]" if running else "[dim]offline[/]"
            lines.append(f"  • {escape(name)}: {badge}")
        self.conversation_viewport.add_system_message("\n".join(lines))

    async def _show_briefing(self, arg: str = "") -> None:
        import asyncio
        from aja.assistant.briefing import compose_briefing

        include_news = "no-news" not in arg.lower()
        try:
            text = await asyncio.to_thread(compose_briefing, include_news=include_news)
        except Exception as exc:
            text = f"Briefing unavailable: {exc}"
        self.conversation_viewport.add_system_message(
            f"[bold {COLOR_INFO}]Daily Briefing[/]\n{escape(str(text))}"
        )

    async def _show_reminders(self) -> None:
        import asyncio
        from aja.scheduler.cron_scheduler import CronScheduler

        try:
            jobs = await asyncio.to_thread(lambda: CronScheduler().list_jobs())
        except Exception as exc:
            self.conversation_viewport.add_system_message(
                f"[bold {COLOR_INFO}]Reminders[/]\n  [dim]Unavailable: {escape(str(exc))}[/]"
            )
            return
        lines = [f"[bold {COLOR_INFO}]Scheduled Reminders & Jobs[/] ({len(jobs)})"]
        if not jobs:
            lines.append("  [dim]No scheduled reminders or jobs.[/]")
        else:
            for job in jobs[:15]:
                jid = escape(str(job.get("job_id") or job.get("id") or "?"))
                goal = escape(str(job.get("goal") or job.get("name") or ""))
                status = escape(str(job.get("status") or "scheduled"))
                sched = escape(str(job.get("schedule_expr") or job.get("next_run_at") or job.get("cron_expr") or "-"))
                lines.append(f"  • [{status}] {jid}: {goal} (schedule: {sched})")
        self.conversation_viewport.add_system_message("\n".join(lines))

    async def _run_quick_doctor(self) -> None:
        from aja.interface.tui_widgets.model_catalog import detect_provider_ready

        providers = ("copilot", "openai", "google", "anthropic", "openrouter")
        lines = [f"[bold {COLOR_INFO}]Quick Diagnostics[/]  (v{escape(get_app_version())})"]
        lines.append(f"  Workspace: {escape(str(Path.cwd()))}")
        lines.append(f"  Git:       {escape(self._git_branch or 'not a git repository')}")
        lines.append(f"  Model:     {escape(self._model_name)}")
        lines.append("  Providers: " + "  ".join(
            f"[bold {COLOR_SUCCESS}]{p}:ok[/]" if detect_provider_ready(p) else f"[dim]{p}:no-key[/]"
            for p in providers
        ))
        self.conversation_viewport.add_system_message("\n".join(lines))

    @staticmethod
    def _approval_prefix_for_shell(cmd: str) -> str:
        parts = cmd.strip().split()
        return parts[0].lower() if parts else cmd.strip().lower()

    async def _run_agent_turn(self, prompt: str, epoch: int) -> None:
        # 1. Shell command passthrough (!<cmd>)
        if prompt.startswith("!"):
            cmd = prompt[1:].strip()
            if not cmd:
                return
            prefix = f"shell:{self._approval_prefix_for_shell(cmd)}"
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
            if decision == "ask" and prefix not in self._session_auto_approvals:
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
        if prompt.startswith("/") and await self.execute_slash_command(prompt):
            return

        # 3. LLM Agent Turn with Dynamic Chronological Mounting
        self._active_assistant_msg = None
        self._active_thinking_block = None
        self._active_tool_cards.clear()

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

        if getattr(self, "_active_turn_token", None) is not None:
            self._finalize_turn_widgets(aborted=True)

        turn_token = object()
        self._active_turn_token = turn_token
        initial_label = "Loading core..." if self._core is None else "Thinking..."
        spinner = BrailleThinkingSpinner(label=initial_label)
        self._thinking_spinner = spinner
        aborted = True

        try:
            await self.conversation_viewport.mount(spinner)
            self.conversation_viewport.scroll_end(animate=False)

            core = self._core
            if core is None:
                core = await asyncio.to_thread(lambda: self.core)
                if self._turn_epoch != epoch:
                    return
                spinner.set_label("Thinking...")

            handle_fn = core.handle
            try:
                sig = inspect.signature(handle_fn)
                supports_status = "status_callback" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                supports_status = False

            def _on_status(phase: str) -> None:
                if self._turn_epoch == epoch and self._thinking_spinner is spinner:
                    spinner.set_label(phase)

            event_stream = (
                handle_fn(inbound, status_callback=_on_status)
                if supports_status
                else handle_fn(inbound)
            )
            async for ev in event_stream:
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
                    "TURN_ERROR", f"{type(e).__name__}: {e}"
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
            if self.session_store is not None and not aborted:
                with contextlib.suppress(Exception):
                    self.session_store.ensure_session_metadata(
                        self._chat_id,
                        model=self._model_name,
                        active_agent=self._active_agent,
                        workspace=str(Path.cwd()),
                    )
                    self._refresh_sidebar_sessions()

    def _dismiss_thinking_spinner(self) -> None:
        if self._thinking_spinner:
            with contextlib.suppress(Exception):
                self._thinking_spinner.stop_spinning()
            if self._thinking_spinner.is_attached:
                with contextlib.suppress(Exception):
                    self._thinking_spinner.remove()
            self._thinking_spinner = None

        if hasattr(self, "conversation_viewport") and self.conversation_viewport is not None:
            try:
                if hasattr(self.conversation_viewport, "query") and not hasattr(
                    self.conversation_viewport, "_mock_return_value"
                ):
                    for s in self.conversation_viewport.query(BrailleThinkingSpinner):
                        with contextlib.suppress(Exception):
                            s.stop_spinning()
                            s.remove()
            except Exception:
                pass

    def _finalize_turn_widgets(self, aborted: bool = False) -> None:
        self._dismiss_thinking_spinner()

        if self._active_thinking_block:
            self._active_thinking_block.finalize(auto_collapse=not self._details_expanded)
            self._active_thinking_block = None

        if self._active_assistant_msg:
            self._active_assistant_msg.flush()
            if aborted:
                text = getattr(self._active_assistant_msg, "_rendered_text", "")
                self._active_assistant_msg.update(
                    f"{escape(text)} [dim italic](cancelled)[/]"
                )
            self._active_assistant_msg = None

        for card in list(self._active_tool_cards.values()):
            if card.is_attached and getattr(card, "_is_running", True):
                card.finish(success=False, duration_ms=0, details="[Interrupted by user]")
        self._active_tool_cards.clear()

    def _dispatch_core_event(self, ev: CoreEvent) -> None:
        if isinstance(ev, ThinkingDelta):
            self._dismiss_thinking_spinner()
            if self._active_thinking_block is None:
                block = ThinkingBlock()
                self._active_thinking_block = block
                self.conversation_viewport.mount(block)
                self.conversation_viewport.scroll_end(animate=False)
            self._active_thinking_block.append_thinking(ev.text, title=ev.title)

        elif isinstance(ev, Delta):
            self._dismiss_thinking_spinner()
            if self._active_thinking_block:
                self._active_thinking_block.finalize(auto_collapse=not self._details_expanded)
                self._active_thinking_block = None
            if self._active_assistant_msg is None:
                assistant_msg = AssistantMessage(model_name=self._model_name)
                self._active_assistant_msg = assistant_msg
                self.conversation_viewport.mount(assistant_msg)
                self.conversation_viewport.scroll_end(animate=False)
            self._active_assistant_msg.append_delta(ev.text)

        elif isinstance(ev, ToolStarted):
            self._dismiss_thinking_spinner()
            if self._active_thinking_block:
                self._active_thinking_block.finalize(auto_collapse=not self._details_expanded)
                self._active_thinking_block = None
            if self._active_assistant_msg:
                self._active_assistant_msg.flush()
                self._active_assistant_msg = None

            tool_call_id = (
                getattr(ev, "call_id", None)
                or getattr(ev, "tool_id", None)
                or f"{ev.name}_{uuid.uuid4().hex[:6]}"
            )
            card = ToolExecutionCard(tool_name=ev.name, args_summary=ev.args_summary)
            if self._details_expanded:
                card.set_expanded(True)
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

            out_path = getattr(ev, "output_path", None)
            details = getattr(ev, "output", None) or ""
            if getattr(ev, "diff_output", None):
                diff_card = DiffCard(
                    tool_name=ev.name,
                    file_path=out_path or "modified_file",
                    diff_text=ev.diff_output,
                    duration_ms=ev.duration_ms,
                    success=ev.success,
                )
                if card and card.is_attached:
                    card.remove()
                self.conversation_viewport.mount(diff_card)
                self.conversation_viewport.scroll_end(animate=False)
            elif card:
                card.finish(success=ev.success, duration_ms=ev.duration_ms, details=details)
                if self._details_expanded and details:
                    card.set_expanded(True)
                self.conversation_viewport.scroll_end(animate=False)

            if self._sidebar and self._sidebar.is_attached:
                self._sidebar.add_tool_entry(ev.name, ev.success, ev.duration_ms)
                if out_path:
                    self._sidebar.add_modified_file(str(out_path))

        elif isinstance(ev, Final):
            self._dismiss_thinking_spinner()
            if self._active_thinking_block:
                self._active_thinking_block.finalize(auto_collapse=not self._details_expanded)
                self._active_thinking_block = None
            if self._active_assistant_msg is None and (ev.text or "").strip():
                assistant_msg = AssistantMessage(model_name=self._model_name)
                self._active_assistant_msg = assistant_msg
                self.conversation_viewport.mount(assistant_msg)
                self.conversation_viewport.scroll_end(animate=False)
            if self._active_assistant_msg:
                self._active_assistant_msg.finalize(ev.text, model_name=self._model_name)
                self.conversation_viewport.scroll_end(animate=False)

            usage = getattr(ev, "usage", None)
            if usage is not None:
                used = getattr(usage, "total_tokens", None) or 0
                prompt_tok = getattr(usage, "prompt_tokens", None)
                completion_tok = getattr(usage, "completion_tokens", None)
                if used and hasattr(self, "status_bar") and self.status_bar.is_attached:
                    ctx_win = get_context_window(self._model_name)
                    self.status_bar.token_badge.update_tokens(
                        used, total=ctx_win, prompt=prompt_tok, completion=completion_tok
                    )
                    if hasattr(self.status_bar, "apply_responsive_width"):
                        self.status_bar.apply_responsive_width(self.status_bar.size.width or 120)
                    if self._sidebar and self._sidebar.is_attached:
                        self._sidebar.update_context(used, ctx_win)

        elif isinstance(ev, Error):
            self._dismiss_thinking_spinner()
            self.conversation_viewport.add_error_card(str(ev.code), str(ev.message))

        elif isinstance(ev, ApprovalRequested):
            card = ApprovalGateCard(reason=ev.reason, approval_id=ev.approval_id)
            self.conversation_viewport.mount(card)
            self.conversation_viewport.scroll_end(animate=False)

    async def _execute_shell_command(self, cmd: str) -> None:
        """Run an approved shell command in Path.cwd() (matching displayed workspace)."""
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
                cwd=Path.cwd(),
                timeout=30,
            )
            dur = (time.monotonic() - t0) * 1000
            out = (proc.stdout or "") + (proc.stderr or "")
            card.finish(
                success=(proc.returncode == 0),
                duration_ms=dur,
                details=out.strip() or "[Command completed with no output]",
            )
            if self._sidebar and self._sidebar.is_attached:
                self._sidebar.add_tool_entry("shell", proc.returncode == 0, dur)
        except Exception as ex:
            dur = (time.monotonic() - t0) * 1000
            card.finish(success=False, duration_ms=dur, details=f"Error executing command: {ex}")
            if self._sidebar and self._sidebar.is_attached:
                self._sidebar.add_tool_entry("shell", False, dur)
        self.conversation_viewport.scroll_end(animate=False)

    def on_approval_gate_card_decision(self, message: ApprovalGateCard.Decision) -> None:
        """Textual handler for ApprovalGateCard.Decision messages."""
        self.on_approval_decision(message)

    def on_approval_decision(self, message: ApprovalGateCard.Decision) -> None:
        granted = message.granted
        session_allow = getattr(message, "session_allow", False)
        if message.approval_id in self._pending_shell_commands:
            cmd = self._pending_shell_commands.pop(message.approval_id)
            if granted and session_allow:
                self._session_auto_approvals.add(f"shell:{self._approval_prefix_for_shell(cmd)}")
            if granted:
                if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
                    suffix = " (allowed for session)" if session_allow else ""
                    self.conversation_viewport.add_system_message(
                        f"[green]{GLYPH_SUCCESS} Shell command approved{suffix}[/]"
                    )
                self.run_worker(self._execute_shell_command(cmd), exclusive=False)
            else:
                if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
                    self.conversation_viewport.add_system_message(f"[red]{GLYPH_ERROR} Shell command denied[/]")
            return

        resolve_fn = getattr(self.core, "resolve_approval", None)
        if callable(resolve_fn):
            self.run_worker(resolve_fn(message.approval_id, approved=granted), exclusive=False)
        label = f"[green]{GLYPH_SUCCESS} Approved[/]" if granted else f"[red]{GLYPH_ERROR} Denied[/]"
        if hasattr(self, "conversation_viewport") and self.conversation_viewport.is_attached:
            self.conversation_viewport.add_system_message(label)


def run_tui_app() -> None:
    """Launch the AJA TUI application."""
    app = AJATuiApp()
    app.run()


__all__ = [
    "AJATuiApp",
    "run_tui_app",
    "PROJECT_ROOT",
    "resolve_active_model_string",
    "get_app_version",
    "get_git_branch",
    "format_compact_path",
    "get_context_window",
    "format_context_window",
    "format_token_count",
    "COMMAND_REGISTRY",
    "SLASH_COMMANDS",
    "LEADER_MAP",
    "CURATED_MODELS",
    "FileSessionStore",
    "InlineAutocompletePopup",
    "SlashHintBar",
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
    "UserMessage",
    "AssistantMessage",
    "ToolExecutionCard",
    "SwarmTelemetryMessage",
    "SwarmMissionCard",
    "ApprovalGateCard",
    "ThinkingBlock",
    "ThinkingSpinner",
    "DiffLine",
    "DiffCard",
    "ConversationViewport",
    "InputTextArea",
    "InputDock",
    "CommandPaletteModal",
    "FileMentionModal",
    "AgentSelectorModal",
    "ModelSelectorModal",
    "SessionListModal",
    "HelpModal",
]

if __name__ == "__main__":
    run_tui_app()
