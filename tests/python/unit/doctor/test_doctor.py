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


def test_doctor_checks_import_does_not_import_config():
    """Importing aja.doctor.checks must not eagerly pull in aja.config (DATA_DIR.mkdir side effect)."""
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, aja.doctor.checks; assert 'aja.config' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_doctor_loads_project_root_env_from_outside_cwd(tmp_path):
    """run_all_checks() falls back to PROJECT_ROOT/.env without overriding explicit env vars."""
    import subprocess
    import sys

    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (repo / ".env").write_text(
        "AJA_DOCTOR_TEST_SENTINEL=from_repo\nAJA_DOCTOR_TEST_KEEP=from_repo\n",
        encoding="utf-8",
    )

    code = (
        f"import os; from pathlib import Path; "
        f"os.chdir({str(outside)!r}); "
        f"os.environ.pop('AJA_DOCTOR_TEST_SENTINEL', None); "
        f"os.environ['AJA_DOCTOR_TEST_KEEP'] = 'from_env'; "
        f"import aja.config as cfg; "
        f"cfg.PROJECT_ROOT = Path({str(repo)!r}); "
        f"from aja.doctor.checks import run_all_checks; "
        f"run_all_checks(); "
        f"assert os.environ.get('AJA_DOCTOR_TEST_SENTINEL') == 'from_repo'; "
        f"assert os.environ.get('AJA_DOCTOR_TEST_KEEP') == 'from_env'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_doctor_unknown_model_hint_references_current_env_vars():
    with patch("aja.llm.resolve_active_model_string", return_value="unknown"):
        report = run_all_checks()
    hint = report["active_model"]["remediation_hint"]
    assert report["active_model"]["status"] is False
    assert hint is not None
    assert "TRIAD_MODELS" not in hint
    assert "AJA_ACTIVE_MODEL/AJA_MODEL" in hint
