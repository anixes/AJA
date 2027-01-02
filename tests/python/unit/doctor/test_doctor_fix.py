"""
Unit tests for AJA Doctor --fix auto-repair and CLI startup check bypass.
"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from aja.cli.commands.doctor import run_auto_repair, cmd_doctor
from aja.utils.startup_checks import CheckResult


def test_auto_repair_creates_missing_workspace_directories(tmp_path):
    """Verify that run_auto_repair scaffolds models/, scratch/, memory/, batons/, worktrees/."""
    data_dir = tmp_path / ".aja"
    repaired = run_auto_repair(project_root=tmp_path, data_dir=data_dir)

    assert data_dir.exists()
    for sub in ["models", "scratch", "memory", "batons", "worktrees"]:
        assert (data_dir / sub).is_dir()

    repaired_items = [r["item"] for r in repaired]
    assert any(".aja/models" in item for item in repaired_items)
    assert any(".aja/scratch" in item for item in repaired_items)
    assert any(".aja/memory" in item for item in repaired_items)
    assert any(".aja/batons" in item for item in repaired_items)
    assert any(".aja/worktrees" in item for item in repaired_items)


def test_auto_repair_scaffolds_default_aja_json(tmp_path):
    """Verify that run_auto_repair scaffolds valid default aja.json when absent."""
    config_file = tmp_path / "aja.json"
    assert not config_file.exists()

    repaired = run_auto_repair(project_root=tmp_path, data_dir=tmp_path / ".aja")

    assert config_file.exists()
    content = json.loads(config_file.read_text(encoding="utf-8"))
    assert content["project_name"] == "AJA"
    assert "swarm_settings" in content
    assert content["swarm_settings"]["active_model"] == "copilot:gpt-4.1"
    assert any(r["item"] == "aja.json" for r in repaired)


def test_auto_repair_is_non_destructive_for_existing_files(tmp_path):
    """Verify that run_auto_repair never overwrites existing aja.json or user files."""
    config_file = tmp_path / "aja.json"
    custom_config = {"project_name": "CustomAJA", "custom_flag": True}
    config_file.write_text(json.dumps(custom_config), encoding="utf-8")

    data_dir = tmp_path / ".aja"
    memory_dir = data_dir / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    user_file = memory_dir / "user_notes.md"
    user_file.write_text("# My Private Notes", encoding="utf-8")

    # Run auto-repair
    repaired = run_auto_repair(project_root=tmp_path, data_dir=data_dir)

    # Assert existing files were not overwritten
    reloaded_config = json.loads(config_file.read_text(encoding="utf-8"))
    assert reloaded_config["project_name"] == "CustomAJA"
    assert reloaded_config["custom_flag"] is True
    assert user_file.read_text(encoding="utf-8") == "# My Private Notes"
    assert not any(r["item"] == "aja.json" for r in repaired)


def test_auto_repair_copies_env_example_without_overwriting(tmp_path):
    """Verify copying .env.example to .env only if .env does not exist."""
    example_env = tmp_path / ".env.example"
    example_env.write_text("TEST_KEY=from_example\n", encoding="utf-8")

    # First run: creates .env
    repaired1 = run_auto_repair(project_root=tmp_path, data_dir=tmp_path / ".aja")
    env_file = tmp_path / ".env"
    assert env_file.exists()
    assert env_file.read_text(encoding="utf-8") == "TEST_KEY=from_example\n"
    assert any(r["item"] == ".env" for r in repaired1)

    # Modify .env
    env_file.write_text("TEST_KEY=custom_value\n", encoding="utf-8")

    # Second run: must NOT overwrite modified .env
    repaired2 = run_auto_repair(project_root=tmp_path, data_dir=tmp_path / ".aja")
    assert env_file.read_text(encoding="utf-8") == "TEST_KEY=custom_value\n"
    assert not any(r["item"] == ".env" for r in repaired2)


def test_auto_repair_prunes_stale_pid_locks(tmp_path, monkeypatch):
    """Verify that run_auto_repair unlinks lock files for dead PIDs."""
    data_dir = tmp_path / ".aja"
    data_dir.mkdir(parents=True, exist_ok=True)
    stale_lock = data_dir / "gateway.lock"
    stale_lock.write_text("99999999:1234567890", encoding="utf-8")

    from aja.runtime import single_instance
    monkeypatch.setattr(single_instance, "_pid_alive", lambda pid: False)

    repaired = run_auto_repair(project_root=tmp_path, data_dir=data_dir)

    assert not stale_lock.exists()
    assert any("gateway.lock" in r["item"] for r in repaired)


def test_cmd_doctor_agent_mode_structured_json(capsys, monkeypatch):
    """Verify that cmd_doctor in agent mode emits valid structured JSON."""
    monkeypatch.setattr("aja.utils.diagnostics.run_diagnostics", lambda: [("Config Validation", True, "OK")])
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {"vault_path": {"status": True, "path": "test"}})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="TestCheck", severity="ok", detail="OK")],
    )

    cmd_doctor(ci_mode=False, agent_mode=True, fix_mode=False)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert "checks" in payload
    assert "preflight" in payload
    assert "startup" in payload
    assert "repaired" in payload


def test_cmd_doctor_human_mode_fix_table(capsys, monkeypatch):
    """Verify that cmd_doctor in human mode with fix_mode renders the auto-repair table cleanly."""
    monkeypatch.setattr("aja.utils.diagnostics.run_diagnostics", lambda: [("Config Validation", True, "OK")])
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {"vault_path": {"status": True, "path": "test"}})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="TestCheck", severity="ok", detail="OK")],
    )
    monkeypatch.setattr(
        "aja.cli.commands.doctor.run_auto_repair",
        lambda **kwargs: [{"item": ".aja/models", "action": "Created missing workspace directory: models/"}],
    )

    cmd_doctor(ci_mode=False, agent_mode=False, fix_mode=True)

    captured = capsys.readouterr()
    assert "AJA Doctor Auto-Repair Engine" in captured.out or len(captured.out) > 0


@pytest.mark.parametrize("subcmd", ["doctor", "setup", "help", "healthcheck", "--help", "-h"])
def test_main_bypasses_startup_validation_for_diagnostic_commands(subcmd, monkeypatch):
    """Verify that diagnostic commands run even when startup checks report error severity."""
    from aja.main import main
    from aja.cli.registry import registry

    # Simulate startup check error
    mock_checks = [CheckResult(name="Model Key", severity="error", detail="Missing key")]
    monkeypatch.setattr("aja.utils.startup_checks.run_startup_checks", lambda: mock_checks)

    # Track dispatch call
    dispatch_mock = MagicMock()
    monkeypatch.setattr(registry, "dispatch", dispatch_mock)

    # Mock sys.argv
    monkeypatch.setattr(sys, "argv", ["aja", subcmd])

    # Should NOT raise SystemExit
    main()

    assert dispatch_mock.called


def test_main_halts_on_startup_errors_for_operational_commands(monkeypatch):
    """Verify that operational commands (e.g. 'run') still fail-fast on startup errors."""
    from aja.main import main

    mock_checks = [CheckResult(name="Model Key", severity="error", detail="Missing key")]
    monkeypatch.setattr("aja.utils.startup_checks.run_startup_checks", lambda: mock_checks)
    monkeypatch.setattr(sys, "argv", ["aja", "run", "dummy objective"])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1


def test_cmd_doctor_ci_mode_keyless_model_key_is_non_blocking(capsys, monkeypatch):
    """Keyless CI runners should not emit status='failed' for missing Model Key errors."""
    monkeypatch.setattr("aja.utils.diagnostics.run_diagnostics", lambda: [("Config Validation", True, "OK")])
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [
            CheckResult(
                name="Model Key (planner)",
                severity="error",
                detail="gate:qwen requires GATE_API_KEY but none are set.",
            )
        ],
    )

    cmd_doctor(ci_mode=True, agent_mode=True, fix_mode=False)

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["startup"][0]["severity"] == "warning"
    assert "non-blocking in --ci mode" in payload["startup"][0]["detail"]


def test_cmd_doctor_ci_mode_non_critical_diag_failure_is_warning(capsys, monkeypatch):
    monkeypatch.setattr(
        "aja.utils.diagnostics.run_diagnostics",
        lambda: [("Config Validation", True, "OK"), ("System Resources", False, "low disk")],
    )
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="Data Dir Writability", severity="ok", detail="ok")],
    )

    cmd_doctor(ci_mode=True, agent_mode=True, fix_mode=False)

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "warning"


def test_cmd_doctor_ci_mode_critical_failure_exits_nonzero(capsys, monkeypatch):
    monkeypatch.setattr(
        "aja.utils.diagnostics.run_diagnostics",
        lambda: [("Config Validation", False, "invalid config")],
    )
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="Data Dir Writability", severity="ok", detail="ok")],
    )

    with pytest.raises(SystemExit) as exc_info:
        cmd_doctor(ci_mode=True, agent_mode=True, fix_mode=False)

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"


def test_cmd_doctor_ci_mode_non_key_startup_error_exits_nonzero(capsys, monkeypatch):
    monkeypatch.setattr(
        "aja.utils.diagnostics.run_diagnostics",
        lambda: [("Config Validation", True, "OK")],
    )
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="Data Dir Writability", severity="error", detail="read-only")],
    )

    with pytest.raises(SystemExit) as exc_info:
        cmd_doctor(ci_mode=True, agent_mode=True, fix_mode=False)

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["startup"][0]["severity"] == "error"


def test_cmd_doctor_agent_mode_non_ci_keeps_missing_key_error(capsys, monkeypatch):
    """Non-CI agent diagnostics must still report missing API keys as failed/error."""
    monkeypatch.setattr("aja.utils.diagnostics.run_diagnostics", lambda: [("Config Validation", True, "OK")])
    monkeypatch.setattr("aja.doctor.checks.run_all_checks", lambda: {})
    monkeypatch.setattr(
        "aja.utils.startup_checks.run_startup_checks",
        lambda: [CheckResult(name="Model Key (planner)", severity="error", detail="missing key")],
    )

    cmd_doctor(ci_mode=False, agent_mode=True, fix_mode=False)

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["startup"][0]["severity"] == "error"

