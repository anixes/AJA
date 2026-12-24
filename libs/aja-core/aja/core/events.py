"""Typed conversation-core events.

Adapters iterate ``AsyncIterator[CoreEvent]`` yielded by
``ConversationCore.handle`` and render each event natively per platform.
Stdlib-only: this module must stay importable without any AJA heavy deps.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Union

__all__ = [
    "Delta",
    "ThinkingDelta",
    "ToolStarted",
    "ToolFinished",
    "ApprovalRequested",
    "Error",
    "Final",
    "CoreEvent",
]


@dataclass
class Delta:
    """Incremental text chunk (streaming token or intermediate answer part)."""

    text: str


@dataclass
class ThinkingDelta:
    """Incremental reasoning/thinking token from the model's chain-of-thought.

    Emitted before the final answer delta stream begins.
    Rendered as a collapsible 'Thinking...' block in the TUI.
    title is set once when the first reasoning summary header is detected,
    following OpenCode's reasoningSummary(**Title**\\n\\nbody) convention.
    """

    text: str
    title: Optional[str] = None  # bold heading extracted from reasoning summary


@dataclass
class ToolStarted:
    """A tool invocation has been dispatched."""

    name: str
    args_summary: str = ""
    call_id: Optional[str] = None


@dataclass
class ToolFinished:
    """A tool invocation completed."""

    name: str
    success: bool
    duration_ms: float = 0
    diff_output: Optional[str] = None   # unified diff string when tool edited files
    output_path: Optional[str] = None   # file path that was modified
    call_id: Optional[str] = None
    output: Optional[str] = None        # truncated stdout/result preview for card expansion


@dataclass
class ApprovalRequested:
    """An operator approval gate was raised (render approve/reject UI)."""

    approval_id: str
    reason: str


@dataclass
class Error:
    """Structured failure surfaced to the adapter."""

    code: str
    message: str
    recoverable: bool = True


@dataclass
class Final:
    """Terminal event of a turn: the complete reply plus optional artifacts."""

    text: str
    artifacts: Dict[str, Any] = field(default_factory=dict)
    usage: Optional[Any] = None     # token usage object (provider-specific)


CoreEvent = Union[
    Delta,
    ThinkingDelta,
    ToolStarted,
    ToolFinished,
    ApprovalRequested,
    Error,
    Final,
]
