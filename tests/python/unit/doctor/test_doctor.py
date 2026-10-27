import pytest
from aja.doctor.checks import run_all_checks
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

def test_doctor_command_runs_cleanly(capsys):
    doctor_command()
    captured = capsys.readouterr()
    assert "AJA Preflight System Doctor" in captured.out or len(captured.out) > 0
