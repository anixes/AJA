"""Unit tests for AJA ASCII Sharks module and BrailleThinkingSpinner."""

import time
from unittest.mock import MagicMock

from aja.interface.sharks import (
    ASCII_SHARK_TOPDOWN,
    BRAILLE_FRAMES,
    BRAILLE_SPINNER_FRAMES,
    SHARK_WAVE_FRAMES,
    BrailleThinkingSpinner,
    SharkBanner,
    SharkThinkingSpinner,
)


def test_shark_assets_exist():
    assert len(ASCII_SHARK_TOPDOWN) > 50
    assert len(SHARK_WAVE_FRAMES) >= 4
    for frame in SHARK_WAVE_FRAMES:
        assert "/|" in frame


def test_shark_banner_instantiation():
    banner = SharkBanner()
    assert banner is not None
    assert banner.raw_text is not None
    assert "A J A" in banner.raw_text


def test_shark_thinking_spinner_instantiation():
    spinner = SharkThinkingSpinner()
    assert spinner is not None
    assert spinner._stopped is False
    spinner.stop_spinning()
    assert spinner._stopped is True


def test_shark_tank_widget_purged():
    import aja.interface.sharks as sharks_mod

    assert not hasattr(sharks_mod, "SharkTankWidget")


def test_braille_assets_exist():
    assert len(BRAILLE_SPINNER_FRAMES) == 10
    assert BRAILLE_SPINNER_FRAMES == [
        "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"
    ]
    assert BRAILLE_FRAMES == BRAILLE_SPINNER_FRAMES


def test_braille_thinking_spinner_instantiation_and_alias():
    spinner = BrailleThinkingSpinner()
    assert spinner is not None
    assert spinner._stopped is False
    spinner.stop_spinning()
    assert spinner._stopped is True

    # Backwards compatibility alias
    assert SharkThinkingSpinner is BrailleThinkingSpinner
    compat_spinner = SharkThinkingSpinner()
    assert isinstance(compat_spinner, BrailleThinkingSpinner)


def test_braille_thinking_spinner_render_format():
    spinner = BrailleThinkingSpinner()
    spinner._t0 = time.monotonic() - 1.5
    spinner.update = MagicMock()
    spinner._tick()

    spinner.update.assert_called_once()
    rendered = spinner.update.call_args[0][0]

    # Rich markup format: [bold #38bdf8]{frame}[/] [dim #94a3b8]Thinking...[/] [dim #64748b]({elapsed:.1f}s)[/]
    assert "[bold #38bdf8]⠋[/]" in rendered
    assert "[dim #94a3b8]Thinking...[/]" in rendered
    assert "[dim #64748b](1.5s)[/]" in rendered


def test_braille_thinking_spinner_cycling():
    spinner = BrailleThinkingSpinner()
    spinner.update = MagicMock()

    # Advance through full 10-frame clockwise cycle
    for expected_frame in BRAILLE_SPINNER_FRAMES:
        spinner._tick()
        rendered = spinner.update.call_args[0][0]
        assert f"[bold #38bdf8]{expected_frame}[/]" in rendered

    # 11th tick wraps around to index 0
    spinner._tick()
    rendered = spinner.update.call_args[0][0]
    assert f"[bold #38bdf8]{BRAILLE_SPINNER_FRAMES[0]}[/]" in rendered


def test_braille_thinking_spinner_negative_invariants():
    spinner = BrailleThinkingSpinner()
    spinner.update = MagicMock()
    spinner._tick()
    rendered = spinner.update.call_args[0][0]

    assert "🦈" not in rendered
    assert "/|" not in rendered
    assert "~~~~" not in rendered


def test_braille_thinking_spinner_idempotent_stop():
    spinner = BrailleThinkingSpinner()
    assert spinner._stopped is False
    spinner.stop_spinning()
    assert spinner._stopped is True

    # Second call should be a no-op
    spinner.stop_spinning()
    assert spinner._stopped is True

    # After stop, _tick does not update
    spinner.update = MagicMock()
    spinner._tick()
    spinner.update.assert_not_called()
