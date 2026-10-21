"""
Shim for backward compatibility.
=================================
aja.copilot_auth has been extracted into the standalone package 'aja-copilot'.
This shim maintains backward compatibility for v2.x and will be removed in v3.0.
"""

from __future__ import annotations

import warnings

warnings.warn(
    "aja.copilot_auth is deprecated and has been moved to aja_copilot.auth. "
    "This backward-compatibility shim will be removed in AJA v3.0.",
    DeprecationWarning,
    stacklevel=2,
)

try:
    from aja_copilot.auth import *  # noqa: F401, F403
    from aja_copilot.auth import (
        copilot_request_headers,
        get_copilot_api_token,
        invalidate_copilot_cache,
        resolve_copilot_token,
    )
except ImportError as exc:
    raise ImportError(
        "GitHub Copilot features require the 'aja-copilot' package. "
        "Install it with: pip install aja-copilot"
    ) from exc
