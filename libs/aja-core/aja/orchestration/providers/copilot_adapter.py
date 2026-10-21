"""
Shim for backward compatibility.
=================================
aja.orchestration.providers.copilot_adapter has been moved to 'aja-copilot'.
This shim maintains backward compatibility for v2.x and will be removed in v3.0.
"""

from __future__ import annotations

import warnings

warnings.warn(
    "aja.orchestration.providers.copilot_adapter is deprecated and has been moved to aja_copilot.adapter. "
    "This backward-compatibility shim will be removed in AJA v3.0.",
    DeprecationWarning,
    stacklevel=2,
)

try:
    from aja_copilot.adapter import CopilotAdapter
except ImportError as exc:
    from aja.orchestration.providers import ProviderUnavailableError
    raise ProviderUnavailableError(
        "Provider 'copilot' requires the 'aja-copilot' package. "
        "Install it with: pip install aja-copilot"
    ) from exc

__all__ = ["CopilotAdapter"]
