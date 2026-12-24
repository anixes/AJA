"""Unified-border modal screens: CommandPalette, FileMention, Agent, Model, Sessions, Help."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any, List, Optional

from rich.markup import escape
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.fuzzy import Matcher
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from aja.interface.tokens import (
    COLOR_ERROR,
    COLOR_INFO,
    COLOR_SUCCESS,
    COLOR_TEXT_DIM,
    COLOR_WARNING,
    GLYPH_BULLET,
    GLYPH_COLLAPSED,
    GLYPH_SEPARATOR,
)
from aja.interface.tui_widgets.autocomplete import list_workspace_files
from aja.interface.tui_widgets.helpers import (
    COMMAND_REGISTRY,
    format_context_window,
)
from aja.interface.tui_widgets.model_catalog import (
    ModelEntry,
    discover_local_model_entries,
    list_model_entries,
    persist_active_model,
)


class CommandPaletteModal(ModalScreen[None]):
    """Fuzzy-filtered command palette driven by the shared COMMAND_REGISTRY."""

    DEFAULT_CSS = """
    CommandPaletteModal {
        align: center middle;
    }
    CommandPaletteModal > Vertical {
        width: 78;
        max-width: 96%;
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
        "SESSION": ("#f59e0b", "#1e293b"),
        "VIEW": ("#10b981", "#1e293b"),
        "SYSTEM": ("#06b6d4", "#1e293b"),
    }

    COMMANDS = [
        (spec.category, spec.title, f"[{spec.shortcut}]" if spec.shortcut else f"[{spec.slash}]", spec.action)
        for spec in COMMAND_REGISTRY
    ]

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    @classmethod
    def _format_option(cls, cat: str, name: str, key: str, action: str) -> Option:
        fg, bg = cls.CAT_STYLES.get(cat, ("#94a3b8", "#1e293b"))
        pill = f"[bold {fg} on {bg}] {cat:^10} [/]"
        glyph = f"[dim #64748b]{GLYPH_COLLAPSED}[/]"
        badge = f"[dim #94a3b8]{escape(key)}[/]"
        return Option(f"{glyph} {pill}  {name:<30} {badge}", id=f"{cat}:{action}")

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Command Palette", id="palette-title")
            yield Input(placeholder="Search commands...", id="palette-search")
            yield OptionList(
                *[self._format_option(cat, name, key, action) for cat, name, key, action in self.COMMANDS],
                id="palette-options",
            )

    def on_mount(self) -> None:
        self.query_one("#palette-search", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        query = event.value.strip()
        ol = self.query_one("#palette-options", OptionList)
        ol.clear_options()
        if not query:
            for cat, name, key, action in self.COMMANDS:
                ol.add_option(self._format_option(cat, name, key, action))
            if ol.option_count > 0:
                ol.highlighted = 0
            return

        matcher = Matcher(query)
        scored = []
        for cat, name, key, action in self.COMMANDS:
            score = max(
                matcher.match(name),
                matcher.match(action) * 0.9,
                matcher.match(cat) * 0.6,
                matcher.match(key) * 0.5,
            )
            if score > 0:
                scored.append((score, cat, name, key, action))
        scored.sort(key=lambda item: -item[0])
        for _, cat, name, key, action in scored:
            ol.add_option(self._format_option(cat, name, key, action))
        if ol.option_count > 0:
            ol.highlighted = 0

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) and event.key in ("down", "up"):
            ol = self.query_one("#palette-options", OptionList)
            if ol.option_count > 0:
                cur = ol.highlighted if ol.highlighted is not None else -1
                step = 1 if event.key == "down" else -1
                ol.highlighted = (cur + step) % ol.option_count
                event.stop()
                event.prevent_default()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "palette-search":
            ol = self.query_one("#palette-options", OptionList)
            if ol.option_count > 0:
                idx = ol.highlighted if ol.highlighted is not None else 0
                opt = ol.get_option_at_index(idx)
                option_id = opt.id or ""
                _, _, action = option_id.partition(":")
                self.dismiss()
                if hasattr(self.app, "execute_palette_action"):
                    self.app.run_worker(self.app.execute_palette_action(action), exclusive=False)
                else:
                    self._execute_fallback(action)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        option_id = event.option.id or ""
        _, _, action = option_id.partition(":")
        self.dismiss()
        if hasattr(self.app, "execute_slash_command"):
            self.app.run_worker(self.app.execute_palette_action(action), exclusive=False)
        else:
            self._execute_fallback(action)

    def _execute_fallback(self, action: str) -> None:
        app = self.app
        mapping = {
            "new_session": "action_new_session",
            "sessions": "action_session_list",
            "models": "action_model_selector",
            "agent": "action_agent_selector",
            "build": lambda: setattr(app, "mode", "BUILD"),
            "plan": lambda: setattr(app, "mode", "PLAN"),
            "compact": "action_compact_session",
            "details": "action_toggle_all_details",
            "export": "action_export_session",
            "clear": "action_clear_viewport",
            "help": "action_show_help",
            "exit": "exit",
        }
        target = mapping.get(action)
        if callable(target):
            target()
        elif isinstance(target, str) and hasattr(app, target):
            getattr(app, target)()


class FileMentionModal(ModalScreen[Optional[str]]):
    """Git-aware workspace file picker (Ctrl+O)."""

    DEFAULT_CSS = """
    FileMentionModal {
        align: center middle;
    }
    FileMentionModal > Vertical {
        width: 74;
        max-width: 96%;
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
        background: #0a1526;
        color: #10b981;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._all_files: List[str] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("@ File Mention", id="file-title")
            yield Input(placeholder="Filter workspace files...", id="file-search")
            yield OptionList(id="file-options")

    def on_mount(self) -> None:
        self.query_one("#file-search", Input).focus()
        self.run_worker(self._load_workspace_files(), exclusive=True)

    async def _load_workspace_files(self) -> None:
        self._all_files = await asyncio.to_thread(list_workspace_files, Path.cwd())
        self._render_matches(self.query_one("#file-search", Input).value)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._render_matches(event.value)

    def _render_matches(self, query: str) -> None:
        q = query.strip()
        ol = self.query_one("#file-options", OptionList)
        ol.clear_options()
        if not q:
            matches = self._all_files[:80]
        else:
            matcher = Matcher(q)
            scored = [(matcher.match(p), p) for p in self._all_files]
            scored = [(s, p) for s, p in scored if s > 0]
            scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
            matches = [p for _, p in scored[:80]]
        for rel in matches:
            ol.add_option(Option(escape(rel), id=rel))
        if ol.option_count > 0:
            ol.highlighted = 0

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) and event.key in ("down", "up"):
            ol = self.query_one("#file-options", OptionList)
            if ol.option_count > 0:
                cur = ol.highlighted if ol.highlighted is not None else -1
                step = 1 if event.key == "down" else -1
                ol.highlighted = (cur + step) % ol.option_count
                event.stop()
                event.prevent_default()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "file-search":
            ol = self.query_one("#file-options", OptionList)
            if ol.option_count > 0:
                idx = ol.highlighted if ol.highlighted is not None else 0
                opt = ol.get_option_at_index(idx)
                self.dismiss(f"@{opt.id} ")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(f"@{event.option.id} ")

    def on_dismiss(self, result: Optional[str]) -> None:
        if result:
            try:
                ta = self.app.query_one("#input-box", TextArea)
                ta.insert(result)
                ta.focus()
            except Exception:
                pass


class AgentSelectorModal(ModalScreen[None]):
    """Agent specialist selector (Ctrl+X a or /agent)."""

    DEFAULT_CSS = """
    AgentSelectorModal {
        align: center middle;
    }
    AgentSelectorModal > Vertical {
        width: 72;
        max-width: 96%;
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
        background: #0a1526;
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
                        f"[bold cyan]{display}[/] — {desc}"
                        f"{f'  [bold {COLOR_SUCCESS}]{GLYPH_BULLET} Active[/]' if (role in current or current in role) else ''}",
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
    """Searchable model selector backed by shared CURATED_MODELS + readiness detection."""

    DEFAULT_CSS = """
    ModelSelectorModal {
        align: center middle;
    }
    ModelSelectorModal > Vertical {
        width: 80;
        max-width: 96%;
        height: auto;
        max-height: 28;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    ModelSelectorModal Label#model-title {
        text-style: bold;
        color: #f59e0b;
        margin-bottom: 1;
    }
    ModelSelectorModal Input {
        background: #030712;
        border: round #1e293b;
        color: #f1f5f9;
        margin-bottom: 1;
        padding: 0 1;
    }
    ModelSelectorModal Input:focus {
        border: round #38bdf8;
    }
    ModelSelectorModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 16;
    }
    ModelSelectorModal OptionList > .option-list--option {
        color: #f1f5f9;
        padding: 0 1;
    }
    ModelSelectorModal OptionList > .option-list--option-highlighted {
        background: #0a1526;
        color: #38bdf8;
    }
    ModelSelectorModal .model-actions {
        height: auto;
        margin-top: 1;
        align-horizontal: right;
    }
    ModelSelectorModal .model-status {
        width: 1fr;
        color: #64748b;
        padding-top: 1;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._entries: List[ModelEntry] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Select Active Model", id="model-title")
            yield Input(placeholder="Search models or provider (e.g. copilot, gpt-4o-mini, claude)...", id="model-search")
            yield OptionList(id="model-options")
            with Horizontal(classes="model-actions"):
                yield Static(
                    f"[bold {COLOR_SUCCESS}]●[/] ready  [dim {COLOR_TEXT_DIM}]○ no key[/]",
                    id="model-status",
                    classes="model-status",
                )
                yield Button("Scan local models", id="btn-scan-local", variant="default")

    def on_mount(self) -> None:
        current = getattr(self.app, "_model_name", "") or ""
        self._entries = list_model_entries(active_model=current)
        self._render_entries("")
        self.query_one("#model-search", Input).focus()

    def _format_entry(self, entry: ModelEntry) -> Option:
        ready = f"[bold {COLOR_SUCCESS}]●[/]" if entry.configured else f"[dim {COLOR_TEXT_DIM}]○[/]"
        ctx = format_context_window(entry.context_window)
        ctx_badge = f" [dim]{ctx}[/]" if ctx else ""
        active = f"  [bold {COLOR_SUCCESS}]{GLYPH_BULLET} active[/]" if entry.active else ""
        label = f"{ready} [bold]{escape(entry.id):<26}[/]{ctx_badge:<5} [dim #94a3b8]{escape(entry.label)}[/]{active}"
        return Option(label, id=entry.id)

    def _render_entries(self, query: str) -> None:
        ol = self.query_one("#model-options", OptionList)
        ol.clear_options()
        q = query.strip()
        if not q:
            filtered = self._entries
        else:
            matcher = Matcher(q)
            scored = []
            for entry in self._entries:
                score = max(
                    matcher.match(entry.id),
                    matcher.match(entry.provider) * 0.8,
                    matcher.match(entry.label) * 0.6,
                )
                if score > 0:
                    scored.append((score, entry))
            scored.sort(key=lambda item: -item[0])
            filtered = [e for _, e in scored]
        for entry in filtered:
            ol.add_option(self._format_entry(entry))
        if ol.option_count > 0:
            ol.highlighted = 0

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) and event.key in ("down", "up"):
            ol = self.query_one("#model-options", OptionList)
            if ol.option_count > 0:
                cur = ol.highlighted if ol.highlighted is not None else -1
                step = 1 if event.key == "down" else -1
                ol.highlighted = (cur + step) % ol.option_count
                event.stop()
                event.prevent_default()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "model-search":
            ol = self.query_one("#model-options", OptionList)
            if ol.option_count > 0:
                idx = ol.highlighted if ol.highlighted is not None else 0
                opt = ol.get_option_at_index(idx)
                model_id = str(opt.id or "").strip()
                if model_id:
                    with contextlib.suppress(Exception):
                        persist_active_model(model_id)
                    if hasattr(self.app, "set_model"):
                        self.app.set_model(model_id)
                    self.dismiss()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "model-search":
            self._render_entries(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-scan-local":
            self.query_one("#model-status", Static).update("[dim cyan]Scanning Ollama / LM Studio...[/]")
            self.run_worker(self._scan_local(), exclusive=False)

    async def _scan_local(self) -> None:
        current = getattr(self.app, "_model_name", "") or ""
        locals_found = await asyncio.to_thread(discover_local_model_entries, current)
        existing_ids = {e.id for e in self._entries}
        added = 0
        for item in locals_found:
            if item.id not in existing_ids:
                self._entries.append(item)
                added += 1
        status = self.query_one("#model-status", Static)
        if added:
            status.update(f"[bold {COLOR_SUCCESS}]Found {added} local model(s)[/]")
        else:
            status.update("[dim]No new local models detected[/]")
        self._render_entries(self.query_one("#model-search", Input).value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        model_id = str(event.option.id or "").strip()
        if not model_id:
            return
        with contextlib.suppress(Exception):
            persist_active_model(model_id)
        if hasattr(self.app, "set_model"):
            self.app.set_model(model_id)
        self.dismiss()


class SessionListModal(ModalScreen[None]):
    """Session manager backed by FileSessionStore: search, switch, new, rename, delete, export."""

    DEFAULT_CSS = """
    SessionListModal {
        align: center middle;
    }
    SessionListModal > Vertical {
        width: 78;
        max-width: 96%;
        height: auto;
        max-height: 28;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    SessionListModal Label#session-title {
        text-style: bold;
        color: #94a3b8;
        margin-bottom: 1;
    }
    SessionListModal Input {
        background: #030712;
        border: round #1e293b;
        color: #f1f5f9;
        margin-bottom: 1;
        padding: 0 1;
    }
    SessionListModal Input:focus {
        border: round #38bdf8;
    }
    SessionListModal OptionList {
        background: #030712;
        border: round #1e293b;
        height: auto;
        max-height: 14;
    }
    SessionListModal OptionList > .option-list--option {
        color: #f1f5f9;
        padding: 0 1;
    }
    SessionListModal OptionList > .option-list--option-highlighted {
        background: #0a1526;
        color: #38bdf8;
    }
    SessionListModal #rename-input {
        display: none;
    }
    SessionListModal .session-hints {
        color: #64748b;
        margin-top: 1;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
        Binding("d", "delete_selected", "Delete"),
        Binding("r", "start_rename", "Rename"),
        Binding("x", "export_selected", "Export"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._sessions: List[dict[str, Any]] = []
        self._renaming_id: Optional[str] = None

    def _store(self) -> Any:
        return getattr(self.app, "session_store", None)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Sessions", id="session-title")
            yield Input(placeholder="Filter sessions...", id="session-search")
            yield Input(placeholder="New title (press Enter to save)...", id="rename-input")
            yield OptionList(id="session-options")
            yield Static(
                f"[bold #38bdf8]Enter[/] open {GLYPH_BULLET} "
                f"[bold #38bdf8]r[/] rename {GLYPH_BULLET} "
                f"[bold #38bdf8]x[/] export {GLYPH_BULLET} "
                f"[bold #ef4444]d[/] delete {GLYPH_BULLET} "
                f"[bold #38bdf8]Esc[/] close",
                classes="session-hints",
            )

    def on_mount(self) -> None:
        self._reload_sessions("")
        self.query_one("#session-options", OptionList).focus()

    def _reload_sessions(self, query: str) -> None:
        store = self._store()
        self._sessions = store.list_sessions() if store is not None else []
        current_id = getattr(self.app, "_chat_id", "")
        ol = self.query_one("#session-options", OptionList)
        ol.clear_options()
        ol.add_option(Option(f"[bold {COLOR_SUCCESS}]+ New Session[/]", id="__new__"))

        q = query.strip().lower()
        found_current = False
        for sess in self._sessions:
            sid = str(sess.get("id") or "")
            title = str(sess.get("title") or sid)
            model = str(sess.get("model") or "")
            updated = str(sess.get("updated_at") or "")[:16].replace("T", " ")
            if q and q not in title.lower() and q not in sid.lower() and q not in model.lower():
                continue
            is_cur = sid == current_id
            if is_cur:
                found_current = True
            tag = f"  [bold {COLOR_INFO}](current)[/]" if is_cur else ""
            meta = f"[dim #64748b]{updated}[/]" if updated else ""
            ol.add_option(Option(f"{escape(title[:36]):<36} {meta}{tag}", id=sid))
        if not found_current and current_id and not q:
            ol.add_option(Option(f"{escape(current_id)}  [bold {COLOR_INFO}](current)[/]", id=current_id))
        if ol.option_count > 0:
            # Default highlight to first saved session when unfiltered, else first match.
            ol.highlighted = 1 if (not q and ol.option_count > 1) else 0

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) and self.focused.id == "session-search" and event.key in ("down", "up"):
            ol = self.query_one("#session-options", OptionList)
            if ol.option_count > 0:
                cur = ol.highlighted if ol.highlighted is not None else -1
                step = 1 if event.key == "down" else -1
                ol.highlighted = (cur + step) % ol.option_count
                event.stop()
                event.prevent_default()

    def _highlighted_session_id(self) -> Optional[str]:
        ol = self.query_one("#session-options", OptionList)
        if ol.highlighted is None:
            return None
        try:
            opt = ol.get_option_at_index(ol.highlighted)
        except Exception:
            return None
        sid = str(opt.id or "")
        return None if sid in ("", "__new__") else sid

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "session-search":
            self._reload_sessions(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "session-search":
            ol = self.query_one("#session-options", OptionList)
            if ol.option_count > 0:
                idx = ol.highlighted if ol.highlighted is not None else 0
                opt = ol.get_option_at_index(idx)
                sid = str(opt.id or "")
                self.dismiss()
                if sid == "__new__":
                    if hasattr(self.app, "action_new_session"):
                        self.app.action_new_session()
                elif sid and hasattr(self.app, "switch_session"):
                    self.app.run_worker(self.app.switch_session(sid), exclusive=False)
            return
        if event.input.id == "rename-input" and self._renaming_id:
            store = self._store()
            if store is not None:
                store.rename_session(self._renaming_id, event.value)
            if self._renaming_id == getattr(self.app, "_chat_id", "") and hasattr(self.app, "update_session_title"):
                self.app.update_session_title(event.value.strip())
            self._renaming_id = None
            event.input.display = False
            event.input.value = ""
            self._reload_sessions(self.query_one("#session-search", Input).value)
            self.query_one("#session-options", OptionList).focus()

    def action_delete_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        sid = self._highlighted_session_id()
        store = self._store()
        if sid and store is not None:
            store.delete_session(sid)
            self._reload_sessions(self.query_one("#session-search", Input).value)
            if hasattr(self.app, "_refresh_sidebar_sessions"):
                self.app._refresh_sidebar_sessions()

    def action_start_rename(self) -> None:
        if isinstance(self.focused, Input):
            return
        sid = self._highlighted_session_id()
        if not sid:
            return
        self._renaming_id = sid
        inp = self.query_one("#rename-input", Input)
        inp.display = True
        inp.focus()

    def action_export_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        sid = self._highlighted_session_id() or getattr(self.app, "_chat_id", "")
        store = self._store()
        if sid and store is not None:
            dest = store.export_markdown(sid)
            if hasattr(self.app, "notify"):
                self.app.notify(f"Exported to {dest}", severity="information")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        sid = str(event.option.id or "")
        self.dismiss()
        if sid == "__new__":
            if hasattr(self.app, "action_new_session"):
                self.app.action_new_session()
        elif sid and hasattr(self.app, "switch_session"):
            self.app.run_worker(self.app.switch_session(sid), exclusive=False)


class HelpModal(ModalScreen[None]):
    """Categorized keyboard shortcut cheat-sheet modal (Ctrl+X h / /help)."""

    DEFAULT_CSS = """
    HelpModal {
        align: center middle;
    }
    HelpModal > Vertical {
        width: 78;
        max-width: 96%;
        height: auto;
        max-height: 28;
        background: #060d1b;
        border: round #1e293b;
        padding: 1 2;
    }
    HelpModal #help-title {
        text-style: bold;
        color: #38bdf8;
        margin-bottom: 1;
    }
    HelpModal #help-body {
        background: #030712;
        border: round #1e293b;
        padding: 1 2;
        color: #f1f5f9;
        height: auto;
    }
    HelpModal #help-footer {
        color: #64748b;
        margin-top: 1;
        text-align: center;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
        Binding("q", "dismiss", "Close"),
    ]

    def compose(self) -> ComposeResult:
        sep = f"[dim #334155]{GLYPH_SEPARATOR}[/]"
        body = (
            f"[bold {COLOR_INFO}]COMPOSER[/]\n"
            f"  [bold #38bdf8]Enter[/]           Submit prompt / accept completion\n"
            f"  [bold #38bdf8]Ctrl+J[/]          Insert newline (also Alt+Enter / Shift+Enter)\n"
            f"  [bold #38bdf8]Tab[/]             Accept popup completion {sep} toggle BUILD / PLAN\n"
            f"  [bold #38bdf8]Up / Down[/]       Navigate popup {sep} prompt history\n"
            f"  [bold #38bdf8]/[/]  [bold #38bdf8]@[/]  [bold #38bdf8]![/]         Slash commands {sep} file mentions {sep} shell\n"
            f"\n"
            f"[bold {COLOR_WARNING}]LEADER CHORDS  (press Ctrl+X, then key)[/]\n"
            f"  [bold #38bdf8]n[/]  New session       [bold #38bdf8]b[/]  Toggle sidebar\n"
            f"  [bold #38bdf8]l[/]  Sessions list     [bold #38bdf8]d[/]  Toggle all details\n"
            f"  [bold #38bdf8]m[/]  Model selector    [bold #38bdf8]c[/]  Compact context\n"
            f"  [bold #38bdf8]a[/]  Agent selector    [bold #38bdf8]e[/]  Open $EDITOR\n"
            f"  [bold #38bdf8]h[/]  This help         [bold #38bdf8]x[/]  Export Markdown     [bold #38bdf8]q[/]  Quit\n"
            f"\n"
            f"[bold {COLOR_SUCCESS}]DIRECT SHORTCUTS[/]\n"
            f"  [bold #38bdf8]Ctrl+P[/] Palette {sep} [bold #38bdf8]Ctrl+O[/] Files {sep} [bold #38bdf8]Ctrl+B[/] Sidebar {sep} "
            f"[bold #38bdf8]Ctrl+L[/] Clear {sep} [bold #38bdf8]Ctrl+Q/D[/] Quit\n"
            f"  [bold #38bdf8]Esc[/] / [bold #38bdf8]Ctrl+C[/] Interrupt turn {sep} [bold #38bdf8]y/n/a[/] Approval gate"
        )
        with Vertical():
            yield Label("AJA OS — Keyboard Shortcuts", id="help-title")
            yield Static(body, id="help-body")
            yield Static("Press Esc to close", id="help-footer")


__all__ = [
    "CommandPaletteModal",
    "FileMentionModal",
    "AgentSelectorModal",
    "ModelSelectorModal",
    "SessionListModal",
    "HelpModal",
]
