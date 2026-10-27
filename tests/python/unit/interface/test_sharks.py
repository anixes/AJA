"""Unit tests for AJA ASCII Sharks module."""

from aja.interface.sharks import (
    ASCII_SHARK_TOPDOWN,
    SHARK_WAVE_FRAMES,
    SharkBanner,
    SharkThinkingSpinner,
    SharkTankWidget,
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


def test_shark_tank_widget_instantiation():
    tank = SharkTankWidget()
    assert tank is not None
    assert len(tank._fish_list) > 0
    assert tank._shark_x > 0
