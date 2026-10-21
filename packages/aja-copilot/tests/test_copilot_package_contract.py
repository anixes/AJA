"""
Unit tests for the Copilot package contract (Phase 2 Task 8).

Verifies:
1. Entry point discovery for the 'copilot' adapter via aja-copilot package.
2. Deprecation warnings emitted by legacy backward-compatibility shims.
3. Behavior when the copilot package is missing (ProviderUnavailableError with pip install advice).
"""

import sys
import warnings
from unittest.mock import patch

import pytest

from aja.orchestration.providers import (
    ProviderUnavailableError,
    get_adapter_class,
    reset_registry,
)


@pytest.fixture(autouse=True)
def clean_registry():
    reset_registry()
    yield
    reset_registry()


@pytest.mark.anyio
async def test_copilot_entry_point_discovery():
    """Verify that get_adapter_class('copilot') resolves to CopilotAdapter via entry point."""
    from aja_copilot.adapter import CopilotAdapter

    resolved_class = get_adapter_class("copilot")
    assert resolved_class is CopilotAdapter
    assert resolved_class.provider_name == "copilot"


@pytest.mark.anyio
async def test_copilot_shims_emit_deprecation_warning():
    """Verify that importing legacy shims emits DeprecationWarning."""
    # Test aja.copilot_auth shim
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        if "aja.copilot_auth" in sys.modules:
            del sys.modules["aja.copilot_auth"]

        import aja.copilot_auth  # noqa: F401

        deprecation_warnings = [
            item for item in w if issubclass(item.category, DeprecationWarning)
        ]
        assert len(deprecation_warnings) > 0
        assert any("deprecated" in str(item.message).lower() for item in deprecation_warnings)

    # Test aja.orchestration.providers.copilot_adapter shim
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        if "aja.orchestration.providers.copilot_adapter" in sys.modules:
            del sys.modules["aja.orchestration.providers.copilot_adapter"]

        import aja.orchestration.providers.copilot_adapter  # noqa: F401

        deprecation_warnings = [
            item for item in w if issubclass(item.category, DeprecationWarning)
        ]
        assert len(deprecation_warnings) > 0
        assert any("deprecated" in str(item.message).lower() for item in deprecation_warnings)


@pytest.mark.anyio
async def test_uninstalled_copilot_raises_provider_unavailable():
    """When entry_points has no copilot provider, get_adapter_class raises ProviderUnavailableError."""
    import aja.orchestration.providers as prov_mod

    with patch("aja.orchestration.providers.entry_points", return_value=[]):
        prov_mod._REGISTRY.pop("copilot", None)
        prov_mod._ENTRY_POINTS_LOADED = False

        with pytest.raises(ProviderUnavailableError) as exc_info:
            get_adapter_class("copilot")

        error_message = str(exc_info.value)
        assert "pip install" in error_message.lower()
        assert "copilot" in error_message.lower()
