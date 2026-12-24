"""OpenCode-style composer: mode-tinted auto-growing InputDock + inline autocomplete + history."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import List, Optional

from textual import events
from textual.app import ComposeResult
from textual.containers import Container
from textual.message import Message
from textual.widgets import Static, TextArea

from aja.interface.tokens import GLYPH_PROMPT
from aja.interface.tui_widgets.autocomplete import InlineAutocompletePopup
from aja.interface.tui_widgets.sessions import load_prompt_history, save_prompt_history


class InputTextArea(TextArea):
    """Custom TextArea:
    - Enter submits (or accepts highlighted autocomplete option)
    - Shift+Enter / Alt+Enter / Ctrl+J insert newline (Windows PowerShell safe)
    - Tab accepts autocomplete when popup is open; otherwise bubbles to toggle BUILD/PLAN
    - Up / Down navigate popup when open; otherwise navigate prompt history on first/last line
    - Escape dismisses popup when open; otherwise bubbles to interrupt
    """

    def _get_dock(self) -> Optional["InputDock"]:
        parent = self.parent
        return parent if isinstance(parent, InputDock) else None

    def _cursor_on_first_line(self) -> bool:
        try:
            row, _ = self.cursor_location
            return row == 0
        except Exception:
            return True

    def _cursor_on_last_line(self) -> bool:
        try:
            row, _ = self.cursor_location
            line_count = self.document.line_count
            return row >= max(0, line_count - 1)
        except Exception:
            return True

    def _text_before_cursor(self) -> str:
        try:
            row, col = self.cursor_location
            lines = self.text.split("\n")
            if row < len(lines):
                prefix = "\n".join(lines[:row])
                cur = lines[row][:col]
                return f"{prefix}\n{cur}" if prefix else cur
        except Exception:
            pass
        return self.text

    def accept_autocomplete(self) -> bool:
        dock = self._get_dock()
        if dock is None or not dock.popup.is_open:
            return False
        before = self._text_before_cursor()
        after = self.text[len(before):]
        replacement = dock.popup.get_highlighted_replacement(before)
        if replacement is None:
            return False
        dock.popup.close_popup()
        new_text = replacement + after
        self.load_text(new_text)
        # Place cursor at the end of the inserted token
        lines = replacement.split("\n")
        with contextlib.suppress(Exception):
            self.move_cursor((len(lines) - 1, len(lines[-1])))
        return True

    async def _on_key(self, event: events.Key) -> None:
        # Intercept Ctrl+X leader follow-up keys before TextArea inserts characters
        if self.app is not None and getattr(self.app, "_leader_active", False):
            handler = getattr(self.app, "_dispatch_leader_event", None)
            if callable(handler):
                await handler(event)
                return

        dock = self._get_dock()
        popup_open = dock is not None and dock.popup.is_open

        if event.key in ("shift+enter", "alt+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            start, end = self.selection
            self._replace_via_keyboard("\n", start, end)
            return

        if event.key == "escape" and popup_open:
            event.stop()
            event.prevent_default()
            dock.popup.close_popup()  # type: ignore[union-attr]
            return

        if event.key == "up":
            if popup_open:
                event.stop()
                event.prevent_default()
                dock.popup.move_selection(-1)  # type: ignore[union-attr]
                return
            if dock is not None and self._cursor_on_first_line():
                prev = dock.history_prev(self.text)
                if prev is not None:
                    event.stop()
                    event.prevent_default()
                    self.load_text(prev)
                    lines = prev.split("\n")
                    with contextlib.suppress(Exception):
                        self.move_cursor((len(lines) - 1, len(lines[-1])))
                    return

        if event.key == "down":
            if popup_open:
                event.stop()
                event.prevent_default()
                dock.popup.move_selection(1)  # type: ignore[union-attr]
                return
            if dock is not None and self._cursor_on_last_line():
                nxt = dock.history_next()
                if nxt is not None:
                    event.stop()
                    event.prevent_default()
                    self.load_text(nxt)
                    lines = nxt.split("\n")
                    with contextlib.suppress(Exception):
                        self.move_cursor((len(lines) - 1, len(lines[-1])))
                    return

        if event.key == "tab" and popup_open:
            event.stop()
            event.prevent_default()
            self.accept_autocomplete()
            return

        if event.key == "enter":
            event.stop()
            event.prevent_default()
            if popup_open:
                self.accept_autocomplete()
                return
            content = self.text.strip()
            if content and dock is not None:
                dock.record_history(content)
                dock.post_message(InputDock.SubmitMessage(content))
                self.clear()
                dock.popup.close_popup()
            return

        await super()._on_key(event)


class InputDock(Container):
    """Mode-tinted auto-growing composer dock with inline `/` and `@` autocomplete."""

    DEFAULT_CSS = """
    InputDock {
        width: 100%;
        height: auto;
        min-height: 3;
        max-height: 18;
        background: #060d1b;
        border: round #1e293b;
        padding: 0 1;
        margin: 0;
    }

    InputDock:focus-within {
        border: round #38bdf8;
    }

    InputDock.mode-build:focus-within {
        border: round #10b981;
    }

    InputDock.mode-plan:focus-within {
        border: round #f59e0b;
    }

    InputDock.mode-shell:focus-within {
        border: round #38bdf8;
    }

    InputDock .composer-tag {
        width: 100%;
        height: 1;
        color: #64748b;
        display: none;
    }

    InputDock.mode-shell .composer-tag,
    InputDock.mode-plan .composer-tag {
        display: block;
    }

    InputDock > TextArea,
    InputDock > TextArea:focus {
        width: 100%;
        height: auto;
        min-height: 1;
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

    def __init__(
        self,
        *,
        history_path: Optional[Path] = None,
        persist_history: bool = True,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._mode: str = "BUILD"
        self._shell_active: bool = False
        self._history_path = history_path
        self._persist_history = persist_history
        self._history: List[str] = load_prompt_history(history_path) if persist_history else []
        self._history_idx: int = len(self._history)
        self._draft_stash: str = ""
        self.popup = InlineAutocompletePopup(id="inline-autocomplete")
        self._tag = Static("", id="composer-tag", classes="composer-tag")

    def compose(self) -> ComposeResult:
        yield self.popup
        yield self._tag
        yield InputTextArea(
            "",
            placeholder=f"{GLYPH_PROMPT} Ask AJA · / commands · @ files · ! shell · Ctrl+J newline",
            id="input-box",
            soft_wrap=True,
            show_line_numbers=False,
            tab_behavior="focus",
        )

    def on_mount(self) -> None:
        self._update_mode_classes()

    def _update_mode_classes(self) -> None:
        self.remove_class("mode-build", "mode-plan", "mode-shell")
        if self._shell_active:
            self.add_class("mode-shell")
            self._tag.update("[bold #38bdf8]$ shell[/] [dim #64748b]runs in current directory[/]")
        elif self._mode == "PLAN":
            self.add_class("mode-plan")
            self._tag.update(f"[bold #f59e0b]{GLYPH_PROMPT} \\[PLAN][/] [dim #64748b]read-only planning[/]")
        else:
            self.add_class("mode-build")

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self._update_mode_classes()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = event.text_area.text
        is_shell = text.lstrip().startswith("!")
        if is_shell != self._shell_active:
            self._shell_active = is_shell
            self._update_mode_classes()

        ta = event.text_area
        if isinstance(ta, InputTextArea):
            before = ta._text_before_cursor()
        else:
            before = text
        self.popup.update_for_text(before, cwd=Path.cwd())

    def on_option_list_option_selected(self, event: InlineAutocompletePopup.OptionSelected) -> None:
        event.stop()
        ta = self.query_one("#input-box", InputTextArea)
        ta.accept_autocomplete()
        ta.focus()

    def on_key(self, event: events.Key) -> None:
        text_area = self.query_one("#input-box", TextArea)
        current_text = text_area.text
        if event.key in ("shift+enter", "alt+enter", "ctrl+j"):
            text_area.insert("\n")
            event.stop()
            event.prevent_default()
        elif event.key == "enter":
            if self.popup.is_open and isinstance(text_area, InputTextArea):
                text_area.accept_autocomplete()
                event.stop()
                event.prevent_default()
                return
            content = current_text.strip()
            if content:
                self.record_history(content)
                self.post_message(self.SubmitMessage(content))
                text_area.clear()
            event.stop()
            event.prevent_default()

    def record_history(self, entry: str) -> None:
        clean = entry.strip()
        if not clean:
            return
        if not self._history or self._history[-1] != clean:
            self._history.append(clean)
            if len(self._history) > 100:
                self._history = self._history[-100:]
            if self._persist_history:
                save_prompt_history(self._history, self._history_path)
        self._history_idx = len(self._history)
        self._draft_stash = ""

    def history_prev(self, current_text: str) -> Optional[str]:
        if not self._history:
            return None
        if self._history_idx == len(self._history):
            self._draft_stash = current_text
        if self._history_idx > 0:
            self._history_idx -= 1
            return self._history[self._history_idx]
        return None

    def history_next(self) -> Optional[str]:
        if self._history_idx >= len(self._history):
            return None
        self._history_idx += 1
        if self._history_idx == len(self._history):
            return self._draft_stash
        return self._history[self._history_idx]

    def clear_input(self) -> None:
        text_area = self.query_one("#input-box", TextArea)
        text_area.clear()
        self.popup.close_popup()
        self._shell_active = False
        self._update_mode_classes()

    def get_text(self) -> str:
        return self.query_one("#input-box", TextArea).text

    def set_text(self, text: str) -> None:
        ta = self.query_one("#input-box", TextArea)
        ta.load_text(text)
        lines = text.split("\n")
        with contextlib.suppress(Exception):
            ta.move_cursor((len(lines) - 1, len(lines[-1])))
        ta.focus()

    def focus_input(self) -> None:
        self.query_one("#input-box", TextArea).focus()


__all__ = [
    "InputTextArea",
    "InputDock",
]
