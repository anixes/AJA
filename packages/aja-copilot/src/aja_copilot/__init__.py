"""
aja_copilot - Standalone GitHub Copilot Provider Plugin for AJA.
"""

from __future__ import annotations

from aja_copilot.adapter import CopilotAdapter
from aja_copilot.auth import (
    copilot_request_headers,
    get_copilot_api_token,
    invalidate_copilot_cache,
    resolve_copilot_token,
)
from aja_copilot.token_manager import TokenManager

__all__ = [
    "CopilotAdapter",
    "TokenManager",
    "copilot_request_headers",
    "get_copilot_api_token",
    "invalidate_copilot_cache",
    "resolve_copilot_token",
]
