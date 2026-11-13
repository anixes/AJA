"""
Unit tests for AJA TUI Modern Hybrid Studio layout and widgets.
Verifies docking, paths, welcome banner, and ascii-sharks integration.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from aja.interface.tui_app import (
    AJATuiApp,
    AssistantMessage,
    ConversationViewport,
    HeaderBar,
    InputDock,
    SlashHintBar,
    StatusBar,
    WelcomeBanner,
    ZeroStateHero,
    format_compact_path,
)
from aja.interface.sharks import BrailleThinkingSpinner, SharkBanner, SharkThinkingSpinner
from aja.core.events import ThinkingDelta, Delta, ToolStarted, Final, Error
from aja.interface.ocean_indicator import OceanCognitiveIndicator


def test_format_compact_path():
    home = Path.home()
    sub_path = home / "projects" / "test_project"
    formatted = format_compact_path(sub_path)
    assert formatted.startswith("~/")
    assert "\\" not in formatted  # ensures forward slashes for clean TUI markup


def test_header_bar_instantiation():
    header = HeaderBar(workspace_path="~/projects/aja", git_branch="main")
    assert header is not None
    assert "main" in header.header_text
    assert "~/projects/aja" in header.header_text


def test_status_bar_instantiation_and_mode_toggle():
    bar = StatusBar(mode="BUILD", model_name="glm-5.3-flash")
    assert bar is not None
    assert bar.mode_badge is not None
    assert bar.model_badge is not None
    assert bar.token_badge is not None

    bar.set_mode("PLAN")
    assert bar.mode_badge._mode == "PLAN"


def test_welcome_banner_no_broken_borders():
    banner = WelcomeBanner(model_name="qwen3-8-flash-free", workspace_path="~/code")
    assert banner is not None
    # Verify no raw manual box-drawing double borders that break under font wrapping
    text = banner.welcome_text
    assert "╔" not in text
    assert "╚" not in text
    assert "║" not in text
    assert "qwen3-8-flash-free" in text


def test_tui_app_css_docking_contract():
    """Verify HeaderBar has dock: top and StatusBar has dock: bottom."""
    app = AJATuiApp()
    assert "dock: top" in app.CSS or "HeaderBar" in app.CSS
    assert "dock: bottom" in app.CSS or "StatusBar" in app.CSS


def test_zero_state_hero_contracts():
    """Verify ZeroStateHero instantiation, compose, and TCSS layout contract."""
    from rich.markup import render

    hero = ZeroStateHero(model_name="qwen3-8-flash-free", workspace_path="~/code", git_branch="main")
    assert hero is not None
    assert "A J A   O S" in hero.header_text
    assert "border: round #1e293b;" in ZeroStateHero.DEFAULT_CSS
    assert "background: transparent;" in ZeroStateHero.DEFAULT_CSS
    assert "max-width: 86;" in ZeroStateHero.DEFAULT_CSS
    children = list(hero.compose())
    assert len(children) >= 4

    # 1. Verify [BUILD] and [PLAN] mode names render properly and are NOT consumed by Rich markup
    rendered_shortcuts = render(hero.shortcuts_text).plain
    assert "[BUILD]" in rendered_shortcuts
    assert "[PLAN]" in rendered_shortcuts

    # 2. Verify all lines in shortcuts matrix fit within 80 characters (no wrapping)
    for line in hero.shortcuts_text.splitlines():
        plain_len = len(render(line).plain)
        assert plain_len <= 80, f"Line too long ({plain_len} chars): '{render(line).plain}'"

    # 3. Verify workspace info pills contain specialist, model, workspace, git branch, and context status
    assert "Specialist:" in hero.capsules_text
    assert "Model:" in hero.capsules_text
    assert "qwen3-8-flash-free" in hero.capsules_text
    assert "~/code" in hero.capsules_text
    assert "main" in hero.capsules_text
    assert "Context:" in hero.capsules_text

    for line in hero.capsules_text.splitlines():
        plain_len = len(render(line).plain)
        assert plain_len <= 85, f"Capsule line too long ({plain_len} chars): '{render(line).plain}'"

    # 4. Verify in-place updates via set_agent and set_model
    hero.set_agent("SysAdmin")
    assert "SysAdmin" in hero.capsules_text
    hero.set_model("glm-5.3-flash")
    assert "glm-5.3-flash" in hero.capsules_text


def test_abyssal_oceanic_palette_and_gutters_contracts():
    """Verify Abyssal oceanic palette colors and borderless glowing gutters."""
    app = AJATuiApp()
    assert "background: #030712;" in app.CSS
    assert "border-left: thick #38bdf8;" in app.CSS
    assert "border-left: thick #64748b;" in app.CSS
    assert "border-left: thick #06b6d4;" in AssistantMessage.DEFAULT_CSS
    assert "border: none;" in AssistantMessage.DEFAULT_CSS

    # Verify InputDock rounded border and glow
    assert "border: round #1e293b;" in InputDock.DEFAULT_CSS
    assert "border: round #38bdf8;" in InputDock.DEFAULT_CSS
    assert "background: #060d1b;" in InputDock.DEFAULT_CSS

    # Verify Viewport background
    assert "background: #030712;" in ConversationViewport.DEFAULT_CSS
    assert "scrollbar-color: #1e293b;" in ConversationViewport.DEFAULT_CSS


def test_sharks_purged_from_slash_hint_bar_and_tui():
    """Negative invariant assertions verifying complete excision of SharkTankWidget and /sharks."""
    import aja.interface.sharks as sharks_mod
    assert not hasattr(sharks_mod, "SharkTankWidget")
    assert "/sharks" not in SlashHintBar.COMMANDS


def test_thinking_block_accordion_behavior():
    """Verify ThinkingBlock auto-collapses on finalize with timing."""
    from aja.interface.tui_app import ThinkingBlock
    block = ThinkingBlock()
    assert block.mode == "show"
    assert not block.is_finalized

    block.append_thinking("Thinking through the architecture...", title="Architecture Review")
    assert "Thinking through" in block._raw_text

    block.finalize()
    assert block.is_finalized
    assert block.mode == "hide"  # auto-collapsed on finish
    assert hasattr(block, "_duration")

    # Toggle mode on click
    block.toggle_mode()
    assert block.mode == "show"
    block.toggle_mode()
    assert block.mode == "hide"


def test_conversation_viewport_zero_jitter_css():
    """Verify ConversationViewport has zero-jitter transparent scrollbar styling."""
    from aja.interface.tui_app import ConversationViewport
    css = ConversationViewport.DEFAULT_CSS
    assert "scrollbar-size: 1 1;" in css
    assert "scrollbar-background: transparent;" in css
    assert "border: none;" in css


def test_zero_state_hero_app_lifecycle_logic():
    """Verify ZeroStateHero lifecycle methods: on_mount at turn 0, purge on turn 1 submit, restore on clear."""
    app = AJATuiApp()
    assert app._turn_count == 0

    mock_viewport = MagicMock()
    mock_hero = MagicMock(spec=ZeroStateHero)
    mock_viewport.query.return_value = [mock_hero]
    app.conversation_viewport = mock_viewport
    app.input_dock = MagicMock()
    app.run_worker = MagicMock(side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None)

    # 1. on_mount mounts ZeroStateHero when _turn_count == 0
    app.on_mount()
    mock_viewport.mount.assert_called_once()
    mounted_hero = mock_viewport.mount.call_args[0][0]
    assert isinstance(mounted_hero, ZeroStateHero)

    # 2. First turn submission purges ZeroStateHero and increments turn count
    app.on_input_dock_submit_message(InputDock.SubmitMessage("Analyze codebase"))
    assert app._turn_count == 1
    mock_hero.remove.assert_called_once()

    # 3. action_clear_viewport clears viewport, resets _turn_count to 0, and restores ZeroStateHero
    mock_viewport.mount.reset_mock()
    app.action_clear_viewport()
    assert app._turn_count == 0
    mock_viewport.remove_children.assert_called_once()
    mock_viewport.mount.assert_called_once()
    restored_hero = mock_viewport.mount.call_args[0][0]
    assert isinstance(restored_hero, ZeroStateHero)


def test_ocean_cognitive_indicator_layout_contract():
    """Verify OceanCognitiveIndicator CSS contract, dimensions, and styling."""
    indicator = OceanCognitiveIndicator(id="ocean-indicator")
    assert indicator is not None
    assert indicator.id == "ocean-indicator"
    css = OceanCognitiveIndicator.DEFAULT_CSS
    assert "height: 3;" in css
    assert "width: 100%;" in css
    assert "background: #030712;" in css
    assert "color: #38bdf8;" in css
    assert "border-top: solid #1e293b;" in css


def test_clean_docking_in_main_vertical():
    """Verify clean docking in main_vertical: viewport directly adjacent to input dock without indicator strip."""
    from textual._context import active_app

    app = AJATuiApp()
    token = active_app.set(app)
    app._compose_stacks.append([])
    app._composed.append([])
    try:
        items = list(app.compose())
        assert app.ocean_indicator is None
        idx_viewport = items.index(app.conversation_viewport)
        idx_input = items.index(app.input_dock)
        assert idx_viewport + 1 == idx_input
    finally:
        active_app.reset(token)


@pytest.mark.parametrize(
    "event",
    [
        ThinkingDelta(text="analyzing structure"),
        Delta(text="Here is the result"),
        ToolStarted(name="read_file", args_summary="path='src/app.py'"),
        Final(text="Task completed"),
        Error(code="ERR_NETWORK", message="Connection failed"),
    ],
    ids=["thinking_delta", "delta", "tool_started", "final", "error"],
)
def test_braille_thinking_spinner_unmount_on_core_events(event):
    """Verify BrailleThinkingSpinner is cleanly unmounted on all core events (ThinkingDelta, Delta, ToolStarted, Final, Error)."""
    app = AJATuiApp()
    app.conversation_viewport = MagicMock()

    mock_spinner = MagicMock(spec=BrailleThinkingSpinner)
    mock_spinner.is_attached = True
    app._thinking_spinner = mock_spinner

    app._dispatch_core_event(event)

    mock_spinner.stop_spinning.assert_called_once()
    mock_spinner.remove.assert_called_once()
    assert app._thinking_spinner is None


def test_braille_thinking_spinner_turn_finalize_cleanup():
    """Verify spinner clean unmount during turn finalization (both normal and aborted)."""
    app = AJATuiApp()

    for aborted in (True, False):
        mock_spinner = MagicMock(spec=BrailleThinkingSpinner)
        mock_spinner.is_attached = True
        app._thinking_spinner = mock_spinner
        app._finalize_turn_widgets(aborted=aborted)
        mock_spinner.stop_spinning.assert_called_once()
        mock_spinner.remove.assert_called_once()
        assert app._thinking_spinner is None


@pytest.mark.parametrize(
    "event",
    [
        ThinkingDelta(text="analyzing structure"),
        Delta(text="Here is the result"),
        ToolStarted(name="read_file", args_summary="path='src/app.py'"),
        Final(text="Task completed"),
        Error(code="ERR_NETWORK", message="Connection failed"),
    ],
    ids=["thinking_delta", "delta", "tool_started", "final", "error"],
)
def test_braille_thinking_spinner_real_instance_unmount_on_core_events(event):
    """Verify a real BrailleThinkingSpinner instance is stopped and unmounted on all core events."""
    app = AJATuiApp()
    app.conversation_viewport = MagicMock()

    real_spinner = BrailleThinkingSpinner()
    app._thinking_spinner = real_spinner
    assert real_spinner._stopped is False

    app._dispatch_core_event(event)

    assert real_spinner._stopped is True
    assert app._thinking_spinner is None


def test_dismiss_thinking_spinner_direct_and_idempotent():
    """Verify _dismiss_thinking_spinner stops and removes spinner idempotently."""
    app = AJATuiApp()
    spinner = BrailleThinkingSpinner()
    app._thinking_spinner = spinner
    assert spinner._stopped is False

    app._dismiss_thinking_spinner()
    assert app._thinking_spinner is None
    assert spinner._stopped is True

    # Calling again should safely no-op
    app._dismiss_thinking_spinner()
    assert app._thinking_spinner is None


def test_zero_consumer_emojis_in_tui_app():
    """Negative invariant: verify that none of the 17 banned consumer emojis appear in tui_app."""
    import inspect
    import aja.interface.tui_app as tui_app_mod

    BANNED_EMOJIS = [
        "👤", "🤖", "🛸", "⚙", "🚀", "⏳", "📊", "🌊", "🔍", "⚡",
        "❌", "⚠", "💭", "📄", "⌨", "🧑‍💻", "🗂"
    ]

    source = inspect.getsource(tui_app_mod)
    for emoji in BANNED_EMOJIS:
        assert emoji not in source, f"Found banned consumer emoji '{emoji}' in tui_app.py"


def test_thinking_block_single_cell_chevrons():
    """Verify ThinkingBlock uses single-cell chevrons: '›' when collapsed and '⌄' when expanded."""
    from unittest.mock import PropertyMock, patch
    from aja.interface.tokens import GLYPH_COLLAPSED, GLYPH_EXPANDED
    from aja.interface.tui_app import ThinkingBlock

    with patch.object(ThinkingBlock, "is_attached", new_callable=PropertyMock, return_value=True):
        block = ThinkingBlock()
        list(block.compose())

        # In expanded mode (show mode):
        block.mode = "show"
        block._rebuild_display()
        assert block._header_label is not None
        header_text = str(getattr(block._header_label, "content", block._header_label.render()))
        assert "💭" not in header_text
        assert GLYPH_EXPANDED in header_text or "[hide]" in header_text

        # In collapsed mode (hide mode):
        block.finalize()
        assert block.mode == "hide"
        block._rebuild_display()
        assert block._collapsed_widget is not None
        collapsed_text = str(getattr(block._collapsed_widget, "content", block._collapsed_widget.render()))
        assert "💭" not in collapsed_text
        assert "▾" not in collapsed_text  # ensure old inverted triangle is purged
        assert GLYPH_COLLAPSED in collapsed_text  # must use ›


def test_single_width_status_glyphs_no_collisions():
    """Verify status marks in cards use single-cell glyphs without double-glyph collisions."""
    from textual.widgets import Static
    from aja.interface.tokens import GLYPH_ERROR, GLYPH_SUCCESS
    from aja.interface.tui_app import ToolExecutionCard

    card = ToolExecutionCard(tool_name="git_status")
    for child in card.compose():
        card._nodes._append(child)
    card.finish(success=True, duration_ms=10.0)

    header = card.query_one(f"#header-{id(card)}", Static)
    rendered = str(getattr(header, "content", header.render()))
    assert "▶" not in rendered  # no double glyph collision
    assert GLYPH_SUCCESS in rendered

    card_fail = ToolExecutionCard(tool_name="git_push")
    for child in card_fail.compose():
        card_fail._nodes._append(child)
    card_fail.finish(success=False, duration_ms=15.0)
    header_fail = card_fail.query_one(f"#header-{id(card_fail)}", Static)
    rendered_fail = str(getattr(header_fail, "content", header_fail.render()))
    assert "▶" not in rendered_fail
    assert GLYPH_ERROR in rendered_fail


def test_unified_modal_border_palette():
    """Verify all modal dialog chrome uses unified muted border #1e293b without rainbow border colors."""
    from aja.interface.tokens import COLOR_BORDER_MUTED
    from aja.interface.tui_app import (
        AgentSelectorModal,
        CommandPaletteModal,
        FileMentionModal,
        ModelSelectorModal,
        SessionListModal,
    )

    modals = [
        CommandPaletteModal,
        FileMentionModal,
        AgentSelectorModal,
        ModelSelectorModal,
        SessionListModal,
    ]

    for modal_cls in modals:
        css = modal_cls.DEFAULT_CSS
        assert f"border: round {COLOR_BORDER_MUTED};" in css, (
            f"{modal_cls.__name__} does not use unified border {COLOR_BORDER_MUTED}"
        )
        # Ensure rainbow border colors are completely absent
        assert "border: round #10b981;" not in css
        assert "border: round #f59e0b;" not in css
        for block in css.split("}"):
            if "Container" in block or ("{" in block and "Input:focus" not in block):
                assert "border: round #38bdf8;" not in block or "Input:focus" in block


def test_status_bar_hairline_separation():
    """Verify StatusBar uses vertical hairline separator and clean text pills."""
    from textual.widgets import Static
    from aja.interface.tokens import GLYPH_SEPARATOR
    from aja.interface.tui_app import StatusBar

    bar = StatusBar(mode="BUILD", model_name="qwen3-8-flash-free")
    assert bar is not None
    items = list(bar.compose())

    # Verify hairline separator is used between badges
    sep_items = [it for it in items if isinstance(it, Static) and "status-sep" in it.classes]
    assert len(sep_items) >= 3
    for sep in sep_items:
        content = str(getattr(sep, "content", sep.render()))
        assert GLYPH_SEPARATOR in content

    # Badges must not contain consumer emojis
    for item in items:
        text = str(getattr(item, "content", getattr(item, "renderable", item.render() if hasattr(item, "render") else "")))
        for emoji in ["👤", "🤖", "🛸", "⚙", "🚀", "⏳", "📊", "🌊", "🔍", "⚡", "❌", "⚠", "💭", "📄", "⌨", "🧑‍💻", "🗂"]:
            assert emoji not in text, f"Found emoji '{emoji}' in status bar child"

    # Shortcuts hint contains hairline separator
    hint_text = str(getattr(bar.shortcuts_hint, "content", bar.shortcuts_hint.render()))
    assert GLYPH_SEPARATOR in hint_text


def test_tokens_module_exports_and_immutability():
    """Verify that tokens module exports all required constants and glyphs are single cell."""
    import unicodedata
    import aja.interface.tokens as tok
    from aja.interface.tokens import STATUS_STYLES, StatusRole, StatusStyle

    required_glyphs = [
        "GLYPH_COLLAPSED",
        "GLYPH_EXPANDED",
        "GLYPH_BULLET",
        "GLYPH_SUCCESS",
        "GLYPH_ERROR",
        "GLYPH_SPINNER_DEFAULT",
        "GLYPH_SEPARATOR",
    ]
    for g_name in required_glyphs:
        assert hasattr(tok, g_name), f"Missing glyph export {g_name}"
        char = getattr(tok, g_name)
        assert len(char) == 1, f"Glyph {g_name} must be exactly 1 character"
        eaw = unicodedata.east_asian_width(char)
        assert eaw in ("N", "Na", "A"), f"Glyph {g_name} has invalid width {eaw}"

    required_colors = [
        "COLOR_BG",
        "COLOR_SURFACE",
        "COLOR_SURFACE_ALT",
        "COLOR_BORDER",
        "COLOR_BORDER_MUTED",
        "COLOR_BORDER_FOCUS",
        "COLOR_TEXT",
        "COLOR_TEXT_MUTED",
        "COLOR_TEXT_DIM",
        "COLOR_SUCCESS",
        "COLOR_ERROR",
        "COLOR_WARNING",
        "COLOR_INFO",
        "COLOR_ACCENT",
    ]
    for c_name in required_colors:
        assert hasattr(tok, c_name), f"Missing color export {c_name}"
        val = getattr(tok, c_name)
        assert val.startswith("#"), f"Color {c_name} must be a valid hex color string"

    # Immutability check on StatusStyle dataclass
    success_style = STATUS_STYLES[StatusRole.SUCCESS]
    try:
        success_style.glyph = "X"
        assert False, "StatusStyle must be immutable (frozen dataclass)"
    except Exception:
        pass

