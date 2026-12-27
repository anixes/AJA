"""Shared helpers, command registry, leader map, and honest metadata for AJA TUI."""

from __future__ import annotations

import importlib.metadata
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from aja.config import PROJECT_ROOT
except ImportError:
    PROJECT_ROOT = Path.cwd()

try:
    from aja.llm import resolve_active_model_string
except ImportError:
    def resolve_active_model_string() -> str:
        return "unconfigured"


def get_app_version() -> str:
    """Read installed package version for 'aja', falling back to 'dev'."""
    try:
        return importlib.metadata.version("aja")
    except Exception:
        return "dev"


def get_git_branch(cwd: Optional[Path] = None) -> str:
    """Safely resolve current git branch or short HEAD SHA; '' outside a git repo."""
    target_cwd = cwd or Path.cwd()
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True,
            text=True,
            cwd=target_cwd,
            timeout=3,
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
            if branch:
                return branch
            # Detached HEAD: check short SHA
            sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                cwd=target_cwd,
                timeout=3,
            )
            if sha.returncode == 0 and sha.stdout.strip():
                return sha.stdout.strip()
    except Exception:
        pass
    return ""


def format_compact_path(path: Path | str) -> str:
    """Format path replacing home directory with ~ and using forward slashes."""
    p = Path(path).resolve()
    try:
        home = Path.home().resolve()
        if p == home:
            return "~"
        if p.is_relative_to(home):
            return f"~/{p.relative_to(home).as_posix()}"
    except Exception:
        pass
    return p.as_posix()


def get_context_window(model_name: str) -> Optional[int]:
    """Return approximate context window size in tokens for known models, else None."""
    if not model_name:
        return None
    low = model_name.lower()
    if "gemini-" in low:
        return 1_000_000
    if "claude-" in low:
        return 200_000
    if "gpt-5.4-nano" in low:
        return 400_000
    if any(k in low for k in ("gpt-4o", "gpt-5", "gpt-4.1", "o1", "o3", "o4", "codex")):
        return 128_000
    if any(k in low for k in ("qwen", "glm", "deepseek", "llama")):
        return 128_000
    return None


def format_context_window(tokens: Optional[int]) -> str:
    """Format token count concisely (e.g. 128k, 200k, 1M) or '' when unknown."""
    if not tokens or tokens <= 0:
        return ""
    if tokens >= 1_000_000:
        val = tokens / 1_000_000
        return f"{int(val)}M" if val.is_integer() else f"{val:.1f}M"
    return f"{tokens // 1000}k"


def format_token_count(tokens: int) -> str:
    """Format a token count compactly (e.g. 0, 842, 1.2k, 128k)."""
    if tokens < 1000:
        return str(tokens)
    if tokens < 10_000:
        return f"{tokens / 1000:.1f}k"
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    return f"{tokens // 1000}k"


@dataclass(frozen=True)
class CommandSpec:
    """Single source of truth entry for slash commands, autocomplete, and palette."""

    slash: str
    category: str
    title: str
    description: str
    shortcut: str
    action: str


COMMAND_REGISTRY: Tuple[CommandSpec, ...] = (
    CommandSpec("/new",      "SESSION",    "New Session",                "Start a fresh conversation session",      "Ctrl+X n", "new_session"),
    CommandSpec("/sessions", "SESSION",    "Manage Sessions",            "Browse, switch, rename, delete sessions", "Ctrl+X l", "sessions"),
    CommandSpec("/models",   "CORE",       "Select Active Model",        "Search and switch LLM engine",            "Ctrl+X m", "models"),
    CommandSpec("/agent",    "SPECIALIST", "Select Specialist Role",     "Switch Coder / Researcher / SysAdmin",    "Ctrl+X a", "agent"),
    CommandSpec("/build",    "CORE",       "Switch to BUILD Mode",       "Autonomous tool execution & editing",     "Tab",      "build"),
    CommandSpec("/plan",     "CORE",       "Switch to PLAN Mode",        "Read-only architectural planning",        "Tab",      "plan"),
    CommandSpec("/compact",  "SESSION",    "Compact Context",            "Summarize older messages in session",     "Ctrl+X c", "compact"),
    CommandSpec("/details",  "VIEW",       "Toggle All Details",         "Expand/collapse tool & thinking cards",   "Ctrl+X d", "details"),
    CommandSpec("/export",   "SESSION",    "Export Session Markdown",    "Write session transcript to a .md file",  "Ctrl+X x", "export"),
    CommandSpec("/clear",    "CORE",       "Clear Conversation Viewport","Reset visible timeline (keeps session)",  "Ctrl+L",   "clear"),
    CommandSpec("/doctor",   "SYSTEM",     "Run System Diagnostics",     "Quick environment & provider health",     "",         "doctor"),
    CommandSpec("/status",   "SYSTEM",     "Show Runtime Status",        "Workspace, model, tokens, and session",   "",         "status"),
    CommandSpec("/mcp",      "SYSTEM",     "MCP Server Status",          "Inspect connected MCP servers & tools",   "",         "mcp"),
    CommandSpec("/local",    "SYSTEM",     "Local LLM Backends",         "Probe Ollama / llama.cpp / LM Studio",    "",         "local"),
    CommandSpec("/briefing", "ASSISTANT",  "Daily Briefing",             "Compose morning/evening summary",         "",         "briefing"),
    CommandSpec("/reminders","ASSISTANT",  "List Reminders",             "View scheduled reminders and jobs",       "",         "reminders"),
    CommandSpec("/help",     "CORE",       "Show Keyboard Help",         "Open categorized shortcut cheat-sheet",   "Ctrl+X h", "help"),
    CommandSpec("/exit",     "CORE",       "Exit AJA OS Workspace",      "Quit the full-screen TUI",                "Ctrl+Q",   "exit"),
)

SLASH_COMMANDS: List[str] = [spec.slash for spec in COMMAND_REGISTRY]

# Ctrl+X OpenCode-style leader chord dispatch map (key -> AJATuiApp action method name)
LEADER_MAP: Dict[str, str] = {
    "n": "new_session",
    "l": "session_list",
    "m": "model_selector",
    "a": "agent_selector",
    "b": "toggle_sidebar",
    "d": "toggle_all_details",
    "c": "compact_session",
    "e": "external_editor",
    "x": "export_session",
    "h": "show_help",
    "q": "quit",
}

__all__ = [
    "PROJECT_ROOT",
    "resolve_active_model_string",
    "get_app_version",
    "get_git_branch",
    "format_compact_path",
    "get_context_window",
    "format_context_window",
    "format_token_count",
    "CommandSpec",
    "COMMAND_REGISTRY",
    "SLASH_COMMANDS",
    "LEADER_MAP",
]
