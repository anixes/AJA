"""
Unit tests for the new OpenCode-parity AJATuiApp.
"""

import pytest
from unittest.mock import MagicMock, patch

from aja.core.events import Delta, Final, ThinkingDelta, ToolFinished, ToolStarted
from aja.interface.tui_app import (
    AJATuiApp,
    AssistantMessage,
    DiffCard,
    DiffLine,
    ModeBadge,
    ThinkingBlock,
    ToolExecutionCard,
    WelcomeBanner,
)


def test_tui_app_initial_state():
    """Verify AJATuiApp initial attributes and default mode."""
    app = AJATuiApp()
    assert app.mode == "BUILD"
    assert "AJA OS" in app.TITLE
    assert hasattr(app, "action_toggle_mode")
    assert hasattr(app, "action_clear_viewport")


def test_tui_app_mode_toggle():
    """Verify Tab action toggles between BUILD and PLAN reactively."""
    app = AJATuiApp()
    assert app.mode == "BUILD"

    app.action_toggle_mode()
    assert app.mode == "PLAN"

    app.action_toggle_mode()
    assert app.mode == "BUILD"


def test_mode_badge_classes():
    """Verify ModeBadge updates text and CSS classes."""
    badge = ModeBadge("BUILD")
    assert badge._mode == "BUILD"
    assert "build-mode" in badge.classes

    badge.set_mode("PLAN")
    assert badge._mode == "PLAN"
    assert "plan-mode" in badge.classes


def test_tool_execution_card_lifecycle():
    """Verify ToolExecutionCard creation, running state, and finish transition."""
    card = ToolExecutionCard(tool_name="search_vault", args_summary="query='profile'")
    assert card.tool_name == "search_vault"
    assert card._is_running is True
    assert card._expanded is False

    # Toggle expansion
    card.toggle_expanded()
    assert card._expanded is True
    assert "expanded" in card.classes

    card.toggle_expanded()
    assert card._expanded is False
    assert "expanded" not in card.classes

    # Finish tool
    card.finish(success=True, duration_ms=42.5, details="Found 3 notes")
    assert card._is_running is False
    assert card._success is True
    assert card._duration_ms == 42.5
    assert card._details == "Found 3 notes"


def test_assistant_message_buffering():
    """Verify Buffered Stream Processor aggregates chunks and flushes cleanly."""
    msg = AssistantMessage()
    assert msg._buffer == []
    assert msg._rendered_text == ""

    # Append small deltas (should accumulate without instant update until flush)
    msg.append_delta("Hello, ")
    msg.append_delta("I am ")
    msg.append_delta("AJA.")
    assert len(msg._buffer) == 3

    # Explicit flush
    msg.flush()
    assert msg._buffer == []
    assert "Hello, I am AJA." in msg._rendered_text

    # Finalize with full markdown
    msg.finalize("# Welcome to AJA\nEverything looks good.")
    assert msg._rendered_text == "# Welcome to AJA\nEverything looks good."


def test_thinking_block_lifecycle():
    """Verify ThinkingBlock reasoning stream accumulation, mode toggle, and finalization."""
    tb = ThinkingBlock()
    assert tb.mode == "show"
    assert tb.is_finalized is False

    tb.append_thinking("Analyzing the problem...", title="Deep Reasoning")
    tb.append_thinking(" Next step is verified.")
    assert tb._title == "Deep Reasoning"
    assert "Analyzing the problem... Next step is verified." in tb._raw_text

    # Mode toggle
    tb.toggle_mode()
    assert tb.mode == "hide"
    tb.toggle_mode()
    assert tb.mode == "show"

    # Finalize
    tb.finalize()
    assert tb.is_finalized is True


def test_diff_card_parsing_and_rendering():
    """Verify DiffCard parses unified diff lines and colors hunks, additions, deletions."""
    raw_diff = (
        "@@ -1,3 +1,4 @@\n"
        " def greet():\n"
        "-    return 'hello'\n"
        "+    # greeting\n"
        "+    return 'hello world'\n"
    )
    card = DiffCard(
        tool_name="replace_file_content",
        file_path="foo.py",
        diff_text=raw_diff,
        duration_ms=85.0,
        success=True,
    )

    assert len(card._parsed_lines) == 5
    assert card._parsed_lines[0].kind == "@@"
    assert card._parsed_lines[1].kind == " "
    assert card._parsed_lines[2].kind == "-"
    assert card._parsed_lines[3].kind == "+"
    assert card._parsed_lines[4].kind == "+"

    # Verify line numbers
    assert card._parsed_lines[1].old_no == 1
    assert card._parsed_lines[2].old_no == 2
    assert card._parsed_lines[3].new_no == 2
    assert card._parsed_lines[4].new_no == 3

    # Verify Rich markup generation
    rendered = card._render_diff_lines()
    from aja.interface.tokens import COLOR_ERROR, COLOR_INFO, COLOR_SUCCESS, COLOR_SUCCESS_BG
    assert f"[on {COLOR_SUCCESS_BG}][{COLOR_SUCCESS}]" in rendered  # green add
    assert f"[on #330b0b][{COLOR_ERROR}]" in rendered               # red del
    assert f"[dim {COLOR_INFO}]" in rendered                        # hunk header

    # Verify toggle collapse
    assert card._is_collapsed is False
    card.toggle_collapse()
    assert card._is_collapsed is True
    assert "diff-collapsed" in card.classes
    card.toggle_collapse()
    assert card._is_collapsed is False
    assert "diff-collapsed" not in card.classes


@pytest.mark.anyio
async def test_tui_app_turn_epoch_cancellation_safety():
    """Verify turn epoch increments and _finalize_turn_widgets safely resets all active pointers."""
    app = AJATuiApp()
    async with app.run_test() as pilot:
        initial_epoch = app._turn_epoch
        dock = pilot.app.query_one("#input-dock")
        dock.post_message(dock.SubmitMessage("test turn 1"))
        await pilot.pause()
        assert app._turn_epoch == initial_epoch + 1

        # Simulate aborted turn cleanup
        app._finalize_turn_widgets(aborted=True)
        assert app._active_assistant_msg is None
        assert app._active_thinking_block is None
        assert app._thinking_spinner is None
        assert len(app._active_tool_cards) == 0


@pytest.mark.anyio
async def test_tool_execution_card_unique_id_mapping():
    """Verify multiple concurrent tool calls with the same name do not collide."""
    app = AJATuiApp()
    async with app.run_test() as pilot:
        # Dispatch two tool calls with the same tool_name
        ev1 = ToolStarted(name="read_file", args_summary="file1.txt")
        ev2 = ToolStarted(name="read_file", args_summary="file2.txt")
        app._dispatch_core_event(ev1)
        app._dispatch_core_event(ev2)

        # Must have 2 distinct active cards (no key collision)
        assert len(app._active_tool_cards) == 2

        # Finish one tool call
        ev_fin = ToolFinished(name="read_file", duration_ms=25.0, success=True)
        app._dispatch_core_event(ev_fin)

        # 1 active card remains
        assert len(app._active_tool_cards) == 1


@pytest.mark.anyio
async def test_chronological_streaming_and_mounting_order():
    """Verify that widgets mount in strict chronological order: Thinking -> Tools -> Assistant Answer."""
    app = AJATuiApp()
    async with app.run_test() as pilot:
        vp = pilot.app.conversation_viewport
        initial_child_count = len(vp.children)

        # 1. Thinking arrives first
        app._dispatch_core_event(ThinkingDelta("Searching memory for user identity...", title="Reasoning"))
        await pilot.pause()

        # 2. Tool starts
        app._dispatch_core_event(ToolStarted(name="search_vault", args_summary="query='operator'", call_id="c1"))
        await pilot.pause()

        # 3. Tool finishes
        app._dispatch_core_event(ToolFinished(name="search_vault", success=True, duration_ms=85.0, call_id="c1"))
        await pilot.pause()

        # 4. Assistant response stream arrives
        app._dispatch_core_event(Delta("Hello "))
        app._dispatch_core_event(Delta("Operator, "))
        app._dispatch_core_event(Delta("I am AJA."))
        await pilot.pause()

        # 5. Turn finalizes
        app._dispatch_core_event(Final("Hello Operator, I am AJA."))
        await pilot.pause()

        # Verify widgets mounted after initial banner
        new_widgets = list(vp.children)[initial_child_count:]
        types = [type(w) for w in new_widgets]

        # Must mount strictly: ThinkingBlock -> ToolExecutionCard -> AssistantMessage
        assert ThinkingBlock in types
        assert ToolExecutionCard in types
        assert AssistantMessage in types

        idx_think = types.index(ThinkingBlock)
        idx_tool = types.index(ToolExecutionCard)
        idx_asst = types.index(AssistantMessage)

        # Strict chronological order check (NO DOM INVERSION)
        assert idx_think < idx_tool < idx_asst

        # Verify tool arguments are rendered (NOT blank {})
        tool_widget = new_widgets[idx_tool]
        assert tool_widget.args_summary == "query='operator'"

        # Verify assistant message has finalized text
        asst_widget = new_widgets[idx_asst]
        assert "Hello Operator, I am AJA." in asst_widget._rendered_text

