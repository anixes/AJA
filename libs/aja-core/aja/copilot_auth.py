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
    import aja_copilot.auth as _auth_mod

    # Re-export all symbols including internal underscored ones for backward compatibility
    for _name in dir(_auth_mod):
        if not _name.startswith("__"):
            globals()[_name] = getattr(_auth_mod, _name)
except ImportError as exc:
    raise ImportError(
        "GitHub Copilot features require the 'aja-copilot' package. "
        "Install it with: pip install aja-copilot"
    ) from exc
