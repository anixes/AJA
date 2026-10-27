"""
AJA ASCII Sharks Engine & Widgets
=================================
Ported and adapted from https://github.com/stackedlol/ascii-sharks

Provides:
- Top-down and side-profile ASCII shark art and animations
- `SharkBanner`: Stylized ASCII shark header widget for Welcome screens
- `SharkThinkingSpinner`: Animated swimming shark/fin progress indicator
- `SharkTankWidget`: Real-time ASCII ocean simulation with sharks and fish
"""

from __future__ import annotations

import math
import random
import time
from typing import List, Optional, Tuple

from textual.app import ComposeResult
from textual.containers import Container
from textual.message import Message
from textual.reactive import reactive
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


class SharkThinkingSpinner(Static):
    """
    Animated swimming shark fin spinner for long-running agent thinking/execution.
    Replaces standard Braille spinner with an oceanic ASCII shark fin moving through waves.
    """

    DEFAULT_CSS = """
    SharkThinkingSpinner {
        width: 100%;
        height: 1;
        color: #58a6ff;
        padding: 0 2;
        background: transparent;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._frame = 0
        self._t0 = time.monotonic()
        self._stopped = False
        self._timer = None

    def on_mount(self) -> None:
        self._t0 = time.monotonic()
        self._stopped = False
        self._timer = self.set_interval(0.12, self._tick)

    def _tick(self) -> None:
        if self._stopped or not self.is_attached:
            return
        self._frame = (self._frame + 1) % len(SHARK_WAVE_FRAMES)
        elapsed = time.monotonic() - self._t0
        waves = SHARK_WAVE_FRAMES[self._frame]
        self.update(
            f"[bold #58a6ff]🦈 [/][cyan]{waves}[/]  [dim italic]Thinking... ({elapsed:.1f}s)[/dim italic]"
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


class SharkTankWidget(Container):
    """
    Live terminal ASCII aquarium simulation inspired by stackedlol/ascii-sharks.
    Renders fish schools and a prowling shark across an ASCII grid in real-time.
    """

    DEFAULT_CSS = """
    SharkTankWidget {
        width: 100%;
        height: 12;
        background: #090d13;
        border: round #1f6feb;
        color: #58a6ff;
        padding: 0 1;
        margin: 1 0;
    }

    #tank-header {
        height: 1;
        color: #79c0ff;
        text-style: bold;
    }

    #tank-screen {
        width: 100%;
        height: 9;
        color: #58a6ff;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.width = 68
        self.height = 8
        self._shark_x = 10.0
        self._shark_y = 3.0
        self._shark_vx = 1.2
        self._shark_vy = 0.3
        self._fish_list: List[dict] = []
        self._spawn_fish()
        self._t0 = time.monotonic()
        self._timer = None

    def _spawn_fish(self) -> None:
        glyphs = ["<><", "><>", "<°)))><", "><((°>", "•", "·"]
        self._fish_list = []
        for _ in range(12):
            self._fish_list.append({
                "x": random.uniform(2, self.width - 8),
                "y": random.uniform(1, self.height - 1),
                "vx": random.choice([-0.8, -0.5, 0.5, 0.8]),
                "glyph": random.choice(glyphs),
                "color": random.choice(["#7ee787", "#79c0ff", "#d2a8ff", "#ffa657"]),
            })

    def compose(self) -> ComposeResult:
        yield Static(
            "[bold #79c0ff]🌊 AJA Aquarium[/] [dim]— ascii-sharks simulation (type /sharks to toggle)[/dim]",
            id="tank-header",
        )
        yield Static("", id="tank-screen")

    def on_mount(self) -> None:
        self._timer = self.set_interval(0.1, self._render_frame)

    def _render_frame(self) -> None:
        if not self.is_attached:
            return

        # 1. Update Shark position (steering / bouncing off bounds)
        self._shark_x += self._shark_vx
        self._shark_y += self._shark_vy
        if self._shark_x > self.width - 12:
            self._shark_vx = -abs(self._shark_vx)
        elif self._shark_x < 2:
            self._shark_vx = abs(self._shark_vx)

        if self._shark_y > self.height - 2:
            self._shark_vy = -abs(self._shark_vy)
        elif self._shark_y < 1:
            self._shark_vy = abs(self._shark_vy)

        # 2. Update Fish positions
        for f in self._fish_list:
            f["x"] += f["vx"]
            # Fish flee if shark gets too close
            dx = f["x"] - self._shark_x
            dy = f["y"] - self._shark_y
            dist = math.hypot(dx, dy)
            if dist < 8:
                f["vx"] = 1.5 if dx > 0 else -1.5

            if f["x"] > self.width - 6:
                f["x"] = 2
            elif f["x"] < 1:
                f["x"] = self.width - 7

        # 3. Rasterise into terminal grid buffer
        grid = [[" " for _ in range(self.width)] for _ in range(self.height)]

        # Ocean wake/particles
        for y in range(self.height):
            for x in range(self.width):
                if (x + y * 7 + int(time.monotonic() * 2)) % 29 == 0:
                    grid[y][x] = "·"

        # Draw Fish
        for f in self._fish_list:
            fx = int(f["x"])
            fy = int(f["y"])
            if 0 <= fy < self.height:
                g = f["glyph"]
                for i, ch in enumerate(g):
                    if 0 <= fx + i < self.width:
                        grid[fy][fx + i] = ch

        # Draw Shark
        sx = int(self._shark_x)
        sy = int(self._shark_y)
        shark_body = "<===\\===>" if self._shark_vx > 0 else "<===/===>"
        shark_fin = "   /|    " if self._shark_vx > 0 else "    |\\   "

        if 0 <= sy - 1 < self.height:
            for i, ch in enumerate(shark_fin):
                if 0 <= sx + i < self.width and ch != " ":
                    grid[sy - 1][sx + i] = ch

        if 0 <= sy < self.height:
            for i, ch in enumerate(shark_body):
                if 0 <= sx + i < self.width:
                    grid[sy][sx + i] = ch

        # Format output string
        lines = []
        for row in grid:
            line_str = "".join(row)
            # Highlight shark body in bold white/cyan
            line_str = line_str.replace("<===\\===>", "[bold white]<===\\===>[/bold white]")
            line_str = line_str.replace("<===/===>", "[bold white]<===/===>[/bold white]")
            line_str = line_str.replace("/|", "[bold cyan]/|[/bold cyan]")
            line_str = line_str.replace("|\\", "[bold cyan]|\\[/bold cyan]")
            lines.append(line_str)

        screen = self.query_one("#tank-screen", Static)
        screen.update("\n".join(lines))

    def on_unmount(self) -> None:
        if self._timer:
            self._timer.stop()
