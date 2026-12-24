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
        scoped_non_interactive = {
            desanitize_tool_name(s["function"]["name"])
            for s in scoped.get_schemas(interactive=False)
        }
        missing_non_interactive = set(tools) - scoped_non_interactive
        assert not missing_non_interactive, (
            f"Specialist '{role}' ({spec.name}) tools dropped when interactive=False: "
            f"{sorted(missing_non_interactive)}"
        )


def test_no_phantom_tools_in_specialists():
    phantom = {"codeact_executor", "run_shell", "git_tools"}
    for cls in set(CANONICAL_ROLES.values()):
        tools = set(cls().get_available_tools())
        overlap = tools & phantom
        assert not overlap, f"{cls.__name__} still references phantom/drifted tools: {sorted(overlap)}"


def test_setup_command_copilot_models_match_curated_catalog(tmp_path, monkeypatch):
    import aja.cli.commands.setup as setup_cmd

    cfg_path = tmp_path / "aja.json"
    data_dir = tmp_path / "data"
    env_dir = tmp_path / "proj"
    env_dir.mkdir()
    data_dir.mkdir()

    monkeypatch.setattr(setup_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(setup_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(setup_cmd, "PROJECT_ROOT", env_dir)

    printed: list[str] = []
    monkeypatch.setattr(setup_cmd.console, "print", lambda *args, **kwargs: printed.append(" ".join(str(a) for a in args)))

    from rich import prompt as rich_prompt

    monkeypatch.setattr(rich_prompt.Confirm, "ask", lambda *args, **kwargs: False)

    answers = iter(["TestProj", "hybrid", "1", "1", "1", "3"])
    monkeypatch.setattr(rich_prompt.Prompt, "ask", lambda *args, **kwargs: next(answers))

    setup_cmd.cmd_setup()

    rendered = "\n".join(printed)
    for bad in UNSUPPORTED_COPILOT_MODELS:
        assert bad not in rendered
    assert "1) gpt-4.1" in rendered
    assert "2) gpt-4o" in rendered
    assert "3) gpt-4o-mini" in rendered
    assert "4) gpt-5.4-nano" in rendered


def test_add_error_card_escapes_bracketed_code_without_markup_error():
    import asyncio
    from rich.markup import escape
    from aja.interface.tui_app import AJATuiApp

    async def _run():
        app = AJATuiApp()
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            app.conversation_viewport.add_error_card("HTTP[400]", escape("Bad [request] payload"))
            app.conversation_viewport.add_error_card("A]B", escape("Trailing ] bracket"))
            app.conversation_viewport.add_error_card("", escape("No code [x]"))
            await pilot.pause()
            cards = list(app.conversation_viewport.query(".error-card"))
            assert len(cards) == 3
            texts = [str(c.render()) for c in cards]
            assert "Error [HTTP[400]]:" in texts[0]
            assert "Bad [request] payload" in texts[0]
            assert "Error [A]B]:" in texts[1]
            assert "Trailing ] bracket" in texts[1]
            assert "Error:" in texts[2]
            assert "No code [x]" in texts[2]

    asyncio.run(_run())
