"""
Unit tests for the new OpenCode-parity AJATuiApp.
"""

import pytest
from unittest.mock import MagicMock, patch

from aja.interface.tui_app import (
    AJATuiApp,
    AssistantMessage,
    ModeBadge,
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
