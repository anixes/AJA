"""Unit tests for the CLI unified model selector command."""

import json
from unittest.mock import MagicMock

import aja.cli.commands.models as models_cmd


def test_handle_models_command_args_sets_unified_active_model(tmp_path, monkeypatch):
    cfg_path = tmp_path / "project" / "aja.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        json.dumps(
            {
                "swarm_settings": {
                    "models": {
                        "planner": "old:planner",
                        "worker": "old:worker",
                        "critic": "old:critic",
                        "vision": "google:gemini-2.5-flash",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)

    console = MagicMock()
    models_cmd.handle_models_command("copilot:gpt-5.4", console=console)

    project_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert project_cfg["swarm_settings"]["active_model"] == "copilot:gpt-5.4"
    # Legacy planner/worker/critic keys pruned while vision key preserved
    assert project_cfg["swarm_settings"]["models"] == {"vision": "google:gemini-2.5-flash"}

    global_cfg = json.loads((data_dir / "aja.json").read_text(encoding="utf-8"))
    assert global_cfg["swarm_settings"]["active_model"] == "copilot:gpt-5.4"


def test_handle_models_command_interactive_single_prompt(tmp_path, monkeypatch):
    cfg_path = tmp_path / "aja.json"
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(models_cmd.sys.stdin, "isatty", lambda: True)

    prompts = []
    expected_model = "copilot:gpt-4o-mini"
    expected_choice = str(
        [mid for mid, _ in models_cmd.CURATED_MODELS].index(expected_model) + 1
    )

    def fake_ask(prompt_text, choices=None, default=None):
        prompts.append((prompt_text, choices))
        return expected_choice

    monkeypatch.setattr(models_cmd.Prompt, "ask", fake_ask)

    console = MagicMock()
    models_cmd.handle_models_command("", console=console)

    # Single active model prompt (no stale second worker prompt)
    assert len(prompts) == 1
    assert "Active Model" in prompts[0][0]
    assert expected_choice in prompts[0][1]
    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["swarm_settings"]["active_model"] == expected_model


def test_handle_models_command_rejects_blank_custom_model(tmp_path, monkeypatch):
    cfg_path = tmp_path / "aja.json"
    cfg_path.write_text(
        json.dumps({"swarm_settings": {"active_model": "copilot:gpt-4.1", "fallback_chain": ["copilot:gpt-4.1", "copilot:gpt-4o-mini"]}}),
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(models_cmd.sys.stdin, "isatty", lambda: True)

    custom_choice = str(len(models_cmd.CURATED_MODELS) + 2)
    answers = iter([custom_choice, "   "])
    monkeypatch.setattr(models_cmd.Prompt, "ask", lambda *args, **kwargs: next(answers))

    console = MagicMock()
    models_cmd.handle_models_command("", console=console)

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["swarm_settings"]["active_model"] == "copilot:gpt-4.1"
    assert written["swarm_settings"]["fallback_chain"] == ["copilot:gpt-4.1", "copilot:gpt-4o-mini"]
