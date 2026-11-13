from pathlib import Path
from unittest.mock import patch
import pytest
from aja.doctor.checks import run_all_checks, _safe_exists, _safe_is_dir
from aja.doctor.cli import doctor_command

def test_doctor_returns_status_report():
    report = run_all_checks()
    assert "vault_path" in report
    assert "models_dir" in report
    assert "llama_server" in report
    assert "obscura_browser" in report
    assert "active_model" in report

    assert isinstance(report["vault_path"]["status"], bool)
    assert isinstance(report["models_dir"]["status"], bool)
    assert isinstance(report["active_model"]["status"], bool)
    assert "path" in report["vault_path"]
    assert "path" in report["models_dir"]
    assert "model" in report["active_model"]
    assert "access_denied" in report["vault_path"]
    assert "remediation_hint" in report["vault_path"]

def test_doctor_command_runs_cleanly(capsys):
    doctor_command()
    captured = capsys.readouterr()
    assert "AJA Preflight System Doctor" in captured.out or len(captured.out) > 0

def test_safe_exists_and_safe_is_dir_edge_cases(tmp_path):
    # None and empty
    assert _safe_exists(None) is False
    assert _safe_exists("") is False
    assert _safe_exists(Path("")) is False
    assert _safe_is_dir(None) is False
    assert _safe_is_dir("") is False
    assert _safe_is_dir(Path("")) is False

    # Valid directory
    assert _safe_exists(tmp_path) is True
    assert _safe_is_dir(tmp_path) is True

    # Valid file
    test_file = tmp_path / "test.txt"
    test_file.write_text("hello", encoding="utf-8")
    assert _safe_exists(test_file) is True
    assert _safe_is_dir(test_file) is False

def test_doctor_handles_permission_error_gracefully():
    with patch.object(Path, "is_dir", side_effect=PermissionError(5, "Access is denied")):
        report = run_all_checks()
        assert report["vault_path"]["status"] is False
        assert report["vault_path"]["access_denied"] is True
        assert "Access denied" in report["vault_path"]["remediation_hint"]
