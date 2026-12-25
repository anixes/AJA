"""
AJA ASCII Sharks Engine & Widgets
=================================
Ported and adapted from https://github.com/stackedlol/ascii-sharks

Provides:
- Top-down and side-profile ASCII shark art and animations
- `SharkBanner`: Stylized ASCII shark header widget for Welcome screens
- `BrailleThinkingSpinner`: Clean Braille dots spinner for reasoning progress (aliased as `SharkThinkingSpinner`)
"""

from __future__ import annotations

import time
from typing import Optional

from textual.widgets import Static


# ---------------------------------------------------------------------------
# ASCII Art Assets
# ---------------------------------------------------------------------------

# Top-down shark art adapted from stackedlol/ascii-sharks README
ASCII_SHARK_TOPDOWN = r"""
                            ;'
                             %%'
                              .t;.               .oooo
                               S;:S%              %8S8.
                                ;:tt%t '..        XX%%S
t'                            ''XSSS8SSX%XX8#.    %XSX%
 :;'               ;.''X8%8XX%%S%%S%SStt%tSX8S#X8't%ttt.
  ::%'       ''8XXXSSt%Stttttt%8@%%@%8@8%Sttt%%%%SSSSS%tt.
  'SXXtt%t%%%S%:;StS%ttSS%tSXSt88@@%8%@8%tStS%%X%SS%%S%;;t
 .@##88#@...'@@@@#@8@88X88#XXXSX8SX88SX8%SS%S%%S88St%t%%%.
  %;%t             :.    '.'##@###@X#888XX##8@@@#.X%XS%.
 .%t                            ;%%%#@@##@@@.     SXS%%
 t.                            .%;%%%.            %%XXS
                              '%t:t              .SXSS'
                             '::.                ooooo
                            .S'
"""

# Compact stylized shark logo for terminal banners (immune to East-Asian width wrapping)
ASCII_SHARK_COMPACT = [
    r"           __                                 ",
    r"          / _)      .----.                    ",
    r"   .-^^^-/ /       /      \                   ",
    r"__/       /       /   /\   \                  ",
    r"<__.|_|-|_|      <___/  \___>  A J A   O S    ",
]

# Animated swimming shark fin wave frames for thinking indicator
SHARK_WAVE_FRAMES = [
    r"~~~~/|~~~~~~~~~~~~~~~~~~~~~~",
    r"~~~~~~/|~~~~~~~~~~~~~~~~~~~~",
    r"~~~~~~~~/|~~~~~~~~~~~~~~~~~~",
    r"~~~~~~~~~~/|~~~~~~~~~~~~~~~~",
    r"~~~~~~~~~~~~/|~~~~~~~~~~~~~~",
    r"~~~~~~~~~~~~~~/|~~~~~~~~~~~~",
    r"~~~~~~~~~~~~~~~~/|~~~~~~~~~~",
    r"~~~~~~~~~~~~~~~~~~/|~~~~~~~~",
    r"~~~~~~~~~~~~~~~~~~~~/|~~~~~~",
    r"~~~~~~~~~~~~~~~~~~~~~~/|~~~~",
    r"~~~~~~~~~~~~~~~~~~~~~~~~/|~~",
    r"~~/|~~~~~~~~~~~~~~~~~~~~~~~~",
]

# Swimming mini-shark frames
MINI_SHARK_FRAMES = [
    r"|\\   _      ",
    r"| \\_//\__   ",
    r"|  /\\/   \  ",
    r"|//  \___/   ",
]


class SharkBanner(Static):
    """Stylish ASCII Shark banner widget for AJA TUI."""

    DEFAULT_CSS = """
    SharkBanner {
        width: 100%;
        height: auto;
        color: #58a6ff;
        background: transparent;
        padding: 0 1;
        margin-bottom: 1;
    }
    """

    def __init__(self, **kwargs) -> None:
        self.raw_text = "\n".join([
            "[bold cyan]                __[/bold cyan]",
            "[bold cyan]               / _)      [dim #388bfd].----.[/dim #388bfd][/bold cyan]",
            "[bold #58a6ff]        .-^^^-/ /       [dim #388bfd]/      \\[/dim #388bfd][/bold #58a6ff]",
            "[bold #58a6ff]   ___/       /       [dim #388bfd]/   /\\   \\[/dim #388bfd]      [bold white]A J A   O S[/bold white] [dim]— Autonomous Agent[/dim]",
            "[bold #388bfd]   <__.|_|-|_|      <___/  \\___>    [dim #7ee787]ascii-sharks engine online[/dim #7ee787][/bold #388bfd]",
        ])
        super().__init__(self.raw_text, **kwargs)


# Clean 10-frame clockwise Braille spinner frames
BRAILLE_SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
BRAILLE_FRAMES = BRAILLE_SPINNER_FRAMES


class BrailleThinkingSpinner(Static):
    """
    Clean, professional Braille dots animation spinner for active agent turn reasoning.
    Uses a standard smooth 10-frame Braille cycle with elapsed time tracking.
    """

    DEFAULT_CSS = """
    BrailleThinkingSpinner, SharkThinkingSpinner {
        width: 100%;
        height: 1;
        color: #38bdf8;
        padding: 0 2;
        background: transparent;
    }
    """

    FRAMES = BRAILLE_SPINNER_FRAMES

    def __init__(self, label: str = "Thinking...", **kwargs) -> None:
        super().__init__("", **kwargs)
        self._label = label
        self._frame = 0
        self._t0 = time.monotonic()
        self._stopped = False
        self._timer = None

    def set_label(self, label: str) -> None:
        """Update the displayed status phase text without resetting elapsed time."""
        self._label = label
        if not self._stopped and self.is_attached:
            elapsed = time.monotonic() - self._t0
            frame = self.FRAMES[self._frame]
            self.update(
                f"[bold #38bdf8]{frame}[/] [dim #94a3b8]{self._label}[/] [dim #64748b]({elapsed:.1f}s)[/]"
            )

    def on_mount(self) -> None:
        self._t0 = time.monotonic()
        self._stopped = False
        self._timer = self.set_interval(0.08, self._tick)

    def _tick(self) -> None:
        if self._stopped:
            return
        frame = self.FRAMES[self._frame]
        self._frame = (self._frame + 1) % len(self.FRAMES)
        elapsed = time.monotonic() - self._t0
        self.update(
            f"[bold #38bdf8]{frame}[/] [dim #94a3b8]{self._label}[/] [dim #64748b]({elapsed:.1f}s)[/]"
        )

    def stop_spinning(self) -> None:
        """Idempotent stop."""
        if self._stopped:
            return
        self._stopped = True
        if hasattr(self, "_timer") and self._timer:
            self._timer.stop()
        self.display = False

    def on_unmount(self) -> None:
        self.stop_spinning()


# Backwards compatibility alias
SharkThinkingSpinner = BrailleThinkingSpinner

__all__ = [
    "ASCII_SHARK_TOPDOWN",
    "ASCII_SHARK_COMPACT",
    "SHARK_WAVE_FRAMES",
    "MINI_SHARK_FRAMES",
    "BRAILLE_SPINNER_FRAMES",
    "BRAILLE_FRAMES",
    "SharkBanner",
    "BrailleThinkingSpinner",
    "SharkThinkingSpinner",
]


