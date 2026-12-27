"""Regression tests for day-one trust bugs: Copilot model catalog and specialist tool names."""

from __future__ import annotations

import pytest

from aja.cli.commands import models as cli_models
from aja.cognitive.specialists import CANONICAL_ROLES, SPECIALIST_CLASSES
from aja.interface.tui_widgets.helpers import get_context_window
from aja.interface.tui_widgets.model_catalog import CURATED_MODELS, list_model_entries
from aja.orchestration.tools.native import NativeToolRegistry, desanitize_tool_name
from aja.orchestration.tools.scoped import ScopedToolRegistry, is_tool_in_scope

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

    from aja.orchestration.providers import resolve_model_spec

    spec = resolve_model_spec("copilot:gpt-4.1")
    assert spec is not None
    assert spec.context_window == 128_000
    assert spec.supports_streaming is True
    assert spec.supports_tools is True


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

        exact_tools = [t for t in tools if not t.endswith(".*")]
        wildcard_tools = [t for t in tools if t.endswith(".*")]
        for tool_name in exact_tools:
            assert tool_name in registered_tools, (
                f"Specialist '{role}' ({spec.name}) declares unregistered tool '{tool_name}'"
            )
            assert tool_name in schema_names, (
                f"Specialist '{role}' ({spec.name}) declares tool '{tool_name}' missing from schemas"
            )
        for pattern in wildcard_tools:
            prefix = pattern[:-1]
            sample_tool = f"{prefix}dummy.tool"
            assert is_tool_in_scope(sample_tool, tools), (
                f"Specialist '{role}' ({spec.name}) wildcard '{pattern}' does not match '{sample_tool}'"
            )

        scoped = ScopedToolRegistry(registry, tools)
        scoped_names = {
            desanitize_tool_name(s["function"]["name"])
            for s in scoped.get_schemas()
        }
        missing = set(exact_tools) - scoped_names
        assert not missing, (
            f"Specialist '{role}' ({spec.name}) tools dropped by ScopedToolRegistry: {sorted(missing)}"
        )
        scoped_non_interactive = {
            desanitize_tool_name(s["function"]["name"])
            for s in scoped.get_schemas(interactive=False)
        }
        missing_non_interactive = set(exact_tools) - scoped_non_interactive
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

    import json

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    swarm = saved["swarm_settings"]
    assert "models" not in swarm
    assert swarm["active_model"] == "copilot:gpt-4.1"
    assert swarm["fallback_chain"] == ["copilot:gpt-4.1", "copilot:gpt-4o-mini"]

    # Switching models via atomic_write_model_config (used by /models) keeps the
    # newly selected model first and preserves existing fallbacks, deduplicated.
    from aja.config_schema import SwarmSettings, resolve_model_chain
    from aja.interface.tui_widgets.model_catalog import atomic_write_model_config

    atomic_write_model_config(cfg_path, "copilot:gpt-4o")
    after_new = json.loads(cfg_path.read_text(encoding="utf-8"))["swarm_settings"]
    assert after_new["active_model"] == "copilot:gpt-4o"
    assert after_new["fallback_chain"] == [
        "copilot:gpt-4o",
        "copilot:gpt-4.1",
        "copilot:gpt-4o-mini",
    ]
    assert resolve_model_chain(
        settings=SwarmSettings.model_validate(after_new), env={}
    ) == ["copilot:gpt-4o", "copilot:gpt-4.1", "copilot:gpt-4o-mini"]

    # Switching to a model already in fallback_chain promotes it without duplicating.
    atomic_write_model_config(cfg_path, "copilot:gpt-4o-mini")
    after_promote = json.loads(cfg_path.read_text(encoding="utf-8"))["swarm_settings"]
    assert after_promote["active_model"] == "copilot:gpt-4o-mini"
    assert after_promote["fallback_chain"] == [
        "copilot:gpt-4o-mini",
        "copilot:gpt-4o",
        "copilot:gpt-4.1",
    ]
    assert resolve_model_chain(
        settings=SwarmSettings.model_validate(after_promote), env={}
    ) == ["copilot:gpt-4o-mini", "copilot:gpt-4o", "copilot:gpt-4.1"]


def test_atomic_write_model_config_edge_cases(tmp_path, monkeypatch):
    import json
    import pytest
    import aja.config as aja_cfg
    from aja.interface.tui_widgets.model_catalog import (
        atomic_write_model_config,
        persist_active_model,
    )

    # Missing fallback_chain stays absent (does not invent a chain)
    cfg_absent = tmp_path / "absent.json"
    atomic_write_model_config(cfg_absent, "copilot:gpt-4o")
    swarm = json.loads(cfg_absent.read_text(encoding="utf-8"))["swarm_settings"]
    assert swarm["active_model"] == "copilot:gpt-4o"
    assert "fallback_chain" not in swarm

    # Empty fallback_chain stays empty
    cfg_empty = tmp_path / "empty.json"
    cfg_empty.write_text(
        json.dumps({"swarm_settings": {"active_model": "copilot:gpt-4.1", "fallback_chain": []}}),
        encoding="utf-8",
    )
    atomic_write_model_config(cfg_empty, "copilot:gpt-4o")
    swarm = json.loads(cfg_empty.read_text(encoding="utf-8"))["swarm_settings"]
    assert swarm["active_model"] == "copilot:gpt-4o"
    assert swarm["fallback_chain"] == []

    # String-encoded / duplicate fallback_chain is normalized and deduplicated
    cfg_str = tmp_path / "str.json"
    cfg_str.write_text(
        json.dumps({
            "swarm_settings": {
                "active_model": "m1",
                "fallback_chain": "m1, m2, m1, m3",
                "models": {"planner": "old", "worker": "old", "critic": "old", "vision": "keep:v"},
            }
        }),
        encoding="utf-8",
    )
    atomic_write_model_config(cfg_str, "  m2  ")
    swarm = json.loads(cfg_str.read_text(encoding="utf-8"))["swarm_settings"]
    assert swarm["active_model"] == "m2"
    assert swarm["fallback_chain"] == ["m2", "m1", "m3"]
    assert swarm["models"] == {"vision": "keep:v"}

    # Empty/whitespace-only model_name raises ValueError without corrupting active_model or fallback_chain
    for bad_name in ("", "   ", None):
        with pytest.raises(ValueError):
            atomic_write_model_config(cfg_str, bad_name)  # type: ignore[arg-type]
    swarm_after_bad = json.loads(cfg_str.read_text(encoding="utf-8"))["swarm_settings"]
    assert swarm_after_bad["active_model"] == "m2"
    assert swarm_after_bad["fallback_chain"] == ["m2", "m1", "m3"]

    # persist_active_model trims whitespace in both JSON files and in-memory aja.config globals,
    # and rejects blank model names without mutating globals.
    monkeypatch.setattr(aja_cfg, "AJA_ACTIVE_MODEL", "old-active")
    monkeypatch.setattr(aja_cfg, "AJA_PLANNER_MODEL", "old-planner")
    monkeypatch.setattr(aja_cfg, "AJA_WORKER_MODEL", "old-worker")
    data_dir = tmp_path / "global_data"
    data_dir.mkdir()
    (data_dir / "aja.json").write_text(
        json.dumps({"swarm_settings": {"active_model": "m1", "fallback_chain": ["m1", "m3"]}}),
        encoding="utf-8",
    )
    persist_active_model("  m4  ", config_path=cfg_str, data_dir=data_dir)
    assert aja_cfg.AJA_ACTIVE_MODEL == "m4"
    assert aja_cfg.AJA_PLANNER_MODEL == "m4"
    assert aja_cfg.AJA_WORKER_MODEL == "m4"
    assert json.loads(cfg_str.read_text(encoding="utf-8"))["swarm_settings"]["fallback_chain"] == [
        "m4", "m2", "m1", "m3",
    ]
    assert json.loads((data_dir / "aja.json").read_text(encoding="utf-8"))["swarm_settings"]["fallback_chain"] == [
        "m4", "m1", "m3",
    ]
    with pytest.raises(ValueError):
        persist_active_model("   ", config_path=cfg_str, data_dir=data_dir)
    assert aja_cfg.AJA_ACTIVE_MODEL == "m4"


def test_setup_command_same_primary_and_fallback_leaves_chain_empty(tmp_path, monkeypatch):
    import json
    import aja.cli.commands.setup as setup_cmd
    from aja.config_schema import SwarmSettings, resolve_model_chain
    from rich import prompt as rich_prompt

    cfg_path = tmp_path / "aja.json"
    data_dir = tmp_path / "data"
    env_dir = tmp_path / "proj"
    env_dir.mkdir()
    data_dir.mkdir()

    monkeypatch.setattr(setup_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(setup_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(setup_cmd, "PROJECT_ROOT", env_dir)
    monkeypatch.setattr(setup_cmd.console, "print", lambda *args, **kwargs: None)
    monkeypatch.setattr(rich_prompt.Confirm, "ask", lambda *args, **kwargs: False)

    # Identical primary and fallback: copilot:gpt-4.1 / copilot:gpt-4.1
    answers = iter(["TestProj", "hybrid", "1", "1", "1", "1"])
    monkeypatch.setattr(rich_prompt.Prompt, "ask", lambda *args, **kwargs: next(answers))

    setup_cmd.cmd_setup()

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    swarm = saved["swarm_settings"]
    assert swarm["active_model"] == "copilot:gpt-4.1"
    assert swarm["fallback_chain"] == []
    # Switching active_model later must not be shadowed by a singleton fallback_chain
    updated = SwarmSettings(active_model="copilot:gpt-4o", fallback_chain=swarm["fallback_chain"])
    assert resolve_model_chain(settings=updated, env={}) == ["copilot:gpt-4o"]


def test_add_error_card_escapes_bracketed_code_without_markup_error():
    import asyncio
    from aja.interface.tui_app import AJATuiApp

    async def _run():
        app = AJATuiApp()
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            app.conversation_viewport.add_error_card("HTTP[400]", "Bad [request] payload")
            app.conversation_viewport.add_error_card("A]B", "Trailing ] bracket")
            app.conversation_viewport.add_error_card("", "No code [x]")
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
