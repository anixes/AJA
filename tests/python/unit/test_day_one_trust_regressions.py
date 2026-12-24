"""Regression tests for day-one trust bugs: Copilot model catalog and specialist tool names."""

from __future__ import annotations

import pytest

from aja.cli.commands import models as cli_models
from aja.cognitive.specialists import CANONICAL_ROLES, SPECIALIST_CLASSES
from aja.interface.tui_widgets.helpers import get_context_window
from aja.interface.tui_widgets.model_catalog import CURATED_MODELS, list_model_entries
from aja.orchestration.tools.native import NativeToolRegistry, desanitize_tool_name
from aja.orchestration.tools.scoped import ScopedToolRegistry

VERIFIED_COPILOT_MODELS = (
    "copilot:gpt-4.1",
    "copilot:gpt-4o",
    "copilot:gpt-4o-mini",
    "copilot:gpt-5.4-nano",
)

UNSUPPORTED_COPILOT_MODELS = (
    "claude-haiku-4.5",
    "claude-sonnet-5.6",
    "gpt-5.3-codex",
    "gpt-5.6-luna",
    "gpt-6-luna",
    "mai-code-2-flash",
    "hawk-goshawk",
    "hawk-redtail",
)


def test_curated_models_verified_copilot_first():
    ids = [mid for mid, _ in CURATED_MODELS]
    assert tuple(ids[:4]) == VERIFIED_COPILOT_MODELS
    assert cli_models.CURATED_MODELS is CURATED_MODELS


@pytest.mark.parametrize("bad_model", UNSUPPORTED_COPILOT_MODELS)
def test_curated_models_excludes_unsupported_copilot_models(bad_model: str):
    ids = [mid for mid, _ in CURATED_MODELS]
    assert f"copilot:{bad_model}" not in ids
    assert bad_model not in ids


def test_verified_copilot_context_windows():
    assert get_context_window("copilot:gpt-4.1") == 128_000
    assert get_context_window("copilot:gpt-4o") == 128_000
    assert get_context_window("copilot:gpt-4o-mini") == 128_000
    assert get_context_window("copilot:gpt-5.4-nano") == 400_000

    entries = {e.id: e for e in list_model_entries(active_model="copilot:gpt-4o-mini")}
    assert entries["copilot:gpt-4.1"].context_window == 128_000
    assert entries["copilot:gpt-5.4-nano"].context_window == 400_000
    assert entries["copilot:gpt-4o-mini"].active is True


def test_copilot_adapter_endpoint_routing_for_verified_models():
    from aja_copilot.adapter import CopilotAdapter

    adapter = CopilotAdapter(api_key="test-token")
    assert adapter._should_use_responses_api("gpt-4.1", []) is False
    assert adapter._should_use_responses_api("gpt-4o", []) is False
    assert adapter._should_use_responses_api("gpt-4o-mini", []) is False
    assert adapter._should_use_responses_api("gpt-5.4-nano", []) is True


def test_all_specialist_tools_exist_in_native_registry_and_schemas():
    registry = NativeToolRegistry()
    registered_tools = set(registry.tools.keys())
    schema_names = {
        desanitize_tool_name(s["function"]["name"])
        for s in registry.get_schemas()
    }

    seen_classes = set()
    for role, cls in list(CANONICAL_ROLES.items()) + list(SPECIALIST_CLASSES.items()):
        if cls in seen_classes:
            continue
        seen_classes.add(cls)
        spec = cls()
        tools = spec.get_available_tools()
        assert tools, f"Specialist '{role}' ({spec.name}) declares no tools"
        if "*" in tools:
            continue

        for tool_name in tools:
            assert tool_name in registered_tools, (
                f"Specialist '{role}' ({spec.name}) declares unregistered tool '{tool_name}'"
            )
            assert tool_name in schema_names, (
                f"Specialist '{role}' ({spec.name}) declares tool '{tool_name}' missing from schemas"
            )

        scoped = ScopedToolRegistry(registry, tools)
        scoped_names = {
            desanitize_tool_name(s["function"]["name"])
            for s in scoped.get_schemas()
        }
        missing = set(tools) - scoped_names
        assert not missing, (
            f"Specialist '{role}' ({spec.name}) tools dropped by ScopedToolRegistry: {sorted(missing)}"
        )


def test_no_phantom_tools_in_specialists():
    phantom = {"codeact_executor", "run_shell", "git_tools"}
    for cls in set(CANONICAL_ROLES.values()):
        tools = set(cls().get_available_tools())
        overlap = tools & phantom
        assert not overlap, f"{cls.__name__} still references phantom/drifted tools: {sorted(overlap)}"
