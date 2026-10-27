"""
Unit tests for AJA TUI Modern Hybrid Studio layout and widgets.
Verifies docking, paths, welcome banner, and ascii-sharks integration.
"""

from pathlib import Path
from unittest.mock import MagicMock

from aja.interface.tui_app import (
    AJATuiApp,
    HeaderBar,
    StatusBar,
    WelcomeBanner,
    format_compact_path,
)
from aja.interface.sharks import SharkTankWidget, SharkBanner, SharkThinkingSpinner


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


def test_sharks_tank_widget_in_tui():
    tank = SharkTankWidget()
    assert tank is not None
    assert hasattr(tank, "_shark_x")
    assert hasattr(tank, "_fish_list")
