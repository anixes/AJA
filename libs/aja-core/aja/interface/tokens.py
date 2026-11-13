"""
AJA OS TUI Design System Tokens
===============================
Centralized design token architecture for AJA OS Terminal User Interface.

Provides:
- Monospace single-cell glyph constants (width = 1 cell, zero-jitter)
- Semantic color palette (Abyssal oceanic baseline + status accents)
- Typography and styling roles (StatusRole, AgentMode, StatusStyle)
- Reusable Rich markup formatting helpers
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# 1. Monospace Single-Cell Glyph Constants
# ---------------------------------------------------------------------------
# Every glyph below is verified to render within exactly 1 monospace terminal cell.
# East Asian Width (EAW) is Neutral ('N') or Ambiguous ('A' in monospace western).

GLYPH_COLLAPSED: str = "›"        # U+203A: Single right-pointing angle quotation mark
GLYPH_EXPANDED: str = "⌄"         # U+2304: Down arrowhead (single-cell disclosure)
GLYPH_BULLET: str = "·"           # U+00B7: Middle dot
GLYPH_SUCCESS: str = "✓"          # U+2713: Check mark
GLYPH_ERROR: str = "✗"            # U+2717: Ballot X
GLYPH_SPINNER_DEFAULT: str = "⠋"  # U+280B: Braille pattern dots-124
GLYPH_SEPARATOR: str = "│"        # U+2502: Box drawings light vertical hairline
GLYPH_PROMPT: str = "❯"           # U+276F: Heavy right-pointing angle quotation mark
GLYPH_RUNNING: str = "⠋"          # Active running indicator
GLYPH_SKIPPED: str = "⊘"          # U+2298: Circled division slash
GLYPH_WARN: str = "!"             # Single-cell warning indicator
GLYPH_INFO: str = "·"             # Single-cell info bullet
GLYPH_LOGO: str = "▲"             # U+25B2: Black up-pointing triangle (AJA brand mark)

# Standard smooth 10-frame clockwise Braille spinner animation cycle
BRAILLE_SPINNER_FRAMES: Tuple[str, ...] = (
    "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"
)


# ---------------------------------------------------------------------------
# 2. Semantic Color Palettes (Abyssal Oceanic Baseline)
# ---------------------------------------------------------------------------

# Abyssal Oceanic Baseline (Backgrounds, Surfaces, Gutters)
COLOR_BG: str = "#030712"             # Dark abyss base (Gray-950)
COLOR_SURFACE: str = "#060d1b"        # Ocean trench card/dock/panel background
COLOR_SURFACE_ALT: str = "#0a1526"    # Subtle elevated surface (selections, hovers)
COLOR_SURFACE_INPUT: str = "#030712"  # Input box dark inset background

# Hairlines and Borders (Unified Chrome)
COLOR_BORDER: str = "#1e293b"         # Slate-800 default muted border
COLOR_BORDER_MUTED: str = "#1e293b"   # Unified modal & card border (no color rainbow)
COLOR_BORDER_FOCUS: str = "#38bdf8"   # Sky-400 active focus border glow
COLOR_BORDER_SUBTLE: str = "#0f172a"  # Faint hairline divider

# Monochromatic Typography & Text Emphasis
COLOR_TEXT: str = "#f1f5f9"           # Slate-100 high-contrast primary text
COLOR_TEXT_MUTED: str = "#94a3b8"     # Slate-400 secondary text / sub-headers
COLOR_TEXT_DIM: str = "#64748b"       # Slate-500 tertiary text / timestamps / shortcuts
COLOR_TEXT_FAINT: str = "#334155"     # Slate-700 disabled / placeholder text

# Semantic Status Accents
COLOR_SUCCESS: str = "#10b981"        # Emerald-500 success / build mode / active
COLOR_SUCCESS_BG: str = "#062b1b"     # Green tinted background for diff additions
COLOR_ERROR: str = "#ef4444"          # Red-500 error / failed status
COLOR_ERROR_BG: str = "#450a0a"       # Red tinted background for diff deletions & error cards
COLOR_WARNING: str = "#f59e0b"        # Amber-500 plan mode / warnings / review gates
COLOR_INFO: str = "#38bdf8"           # Sky-400 info / tool headers / selection highlight
COLOR_ACCENT: str = "#06b6d4"         # Cyan-500 agent accent / AJA primary brand
COLOR_PURPLE: str = "#a855f7"         # Purple-500 reasoning / thinking accent


# ---------------------------------------------------------------------------
# 3. Typography & Styling Roles (Enums and Dataclasses)
# ---------------------------------------------------------------------------

class StatusRole(str, Enum):
    """Semantic status execution and outcome roles."""
    SUCCESS = "success"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    RUNNING = "running"
    SKIPPED = "skipped"


class AgentMode(str, Enum):
    """AJA OS Dual Operational Modes."""
    BUILD = "BUILD"
    PLAN = "PLAN"


@dataclass(frozen=True)
class StatusStyle:
    """Immutable styling bundle for a status role."""
    glyph: str
    color: str
    bg_color: Optional[str] = None
    label: str = ""


STATUS_STYLES: dict[StatusRole, StatusStyle] = {
    StatusRole.SUCCESS: StatusStyle(
        glyph=GLYPH_SUCCESS,
        color=COLOR_SUCCESS,
        bg_color=COLOR_SUCCESS_BG,
        label="SUCCESS",
    ),
    StatusRole.ERROR: StatusStyle(
        glyph=GLYPH_ERROR,
        color=COLOR_ERROR,
        bg_color=COLOR_ERROR_BG,
        label="FAILED",
    ),
    StatusRole.WARNING: StatusStyle(
        glyph=GLYPH_WARN,
        color=COLOR_WARNING,
        label="WARN",
    ),
    StatusRole.INFO: StatusStyle(
        glyph=GLYPH_INFO,
        color=COLOR_INFO,
        label="INFO",
    ),
    StatusRole.RUNNING: StatusStyle(
        glyph=GLYPH_RUNNING,
        color=COLOR_INFO,
        label="RUNNING",
    ),
    StatusRole.SKIPPED: StatusStyle(
        glyph=GLYPH_SKIPPED,
        color=COLOR_WARNING,
        label="SKIPPED",
    ),
}


# ---------------------------------------------------------------------------
# 4. Rich Markup Helpers
# ---------------------------------------------------------------------------

def format_status(role: StatusRole, text: str) -> str:
    """Format a single-cell glyph status indicator with semantic color."""
    style = STATUS_STYLES.get(role, STATUS_STYLES[StatusRole.INFO])
    return f"[bold {style.color}]{style.glyph} {text}[/]"


def format_header(role_name: str, color: str = COLOR_INFO) -> str:
    """Format unified role headers (e.g. You, AJA, Tool) without emojis."""
    return f"[bold {color}]{GLYPH_COLLAPSED} {role_name}:[/]"


def format_pill(text: str, color: str = COLOR_TEXT_MUTED, bg: Optional[str] = None) -> str:
    """Format an elegant minimalist text pill."""
    if bg:
        return f"[bold {color} on {bg}] {text} [/]"
    return f"[{color}]{text}[/]"


def format_separator() -> str:
    """Return hairline vertical separator with dim coloring."""
    return f"[dim {COLOR_BORDER}]{GLYPH_SEPARATOR}[/]"


def format_keycap(key: str, color: str = COLOR_INFO) -> str:
    """Format shortcut keys as distinct key badges/keycaps (e.g. [Tab], [Ctrl+A])."""
    escaped = key.replace("[", "\\[").replace("]", "\\]") if not key.startswith("\\[") else key
    return f"[bold {color}]{escaped}[/]"


def format_duration(ms: float) -> str:
    """Standardized duration formatter."""
    return f"({ms:.0f}ms)" if ms < 1000 else f"({ms / 1000:.1f}s)"


def is_single_cell_glyph(char: str) -> bool:
    """Verify that a character is exactly 1 cell wide in terminal monospace."""
    if len(char) != 1:
        return False
    eaw = unicodedata.east_asian_width(char)
    # Neutral ('N') and Narrow ('Na') are strictly 1 cell.
    # Ambiguous ('A') renders as 1 cell in western monospace terminals.
    return eaw in ("N", "Na", "A")


__all__ = [
    # Glyphs
    "GLYPH_COLLAPSED",
    "GLYPH_EXPANDED",
    "GLYPH_BULLET",
    "GLYPH_SUCCESS",
    "GLYPH_ERROR",
    "GLYPH_SPINNER_DEFAULT",
    "GLYPH_SEPARATOR",
    "GLYPH_PROMPT",
    "GLYPH_RUNNING",
    "GLYPH_SKIPPED",
    "GLYPH_WARN",
    "GLYPH_INFO",
    "GLYPH_LOGO",
    "BRAILLE_SPINNER_FRAMES",
    # Colors
    "COLOR_BG",
    "COLOR_SURFACE",
    "COLOR_SURFACE_ALT",
    "COLOR_SURFACE_INPUT",
    "COLOR_BORDER",
    "COLOR_BORDER_MUTED",
    "COLOR_BORDER_FOCUS",
    "COLOR_BORDER_SUBTLE",
    "COLOR_TEXT",
    "COLOR_TEXT_MUTED",
    "COLOR_TEXT_DIM",
    "COLOR_TEXT_FAINT",
    "COLOR_SUCCESS",
    "COLOR_SUCCESS_BG",
    "COLOR_ERROR",
    "COLOR_ERROR_BG",
    "COLOR_WARNING",
    "COLOR_INFO",
    "COLOR_ACCENT",
    "COLOR_PURPLE",
    # Roles & Data Structures
    "StatusRole",
    "AgentMode",
    "StatusStyle",
    "STATUS_STYLES",
    # Helpers
    "format_status",
    "format_header",
    "format_pill",
    "format_separator",
    "format_keycap",
    "format_duration",
    "is_single_cell_glyph",
]
