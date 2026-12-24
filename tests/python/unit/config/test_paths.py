# tests/python/unit/config/test_paths.py
import os
from pathlib import Path
from aja.paths import AJAPaths

def test_resolves_env_vault_override(monkeypatch):
    custom_vault = "/tmp/my_test_vault"
    monkeypatch.setenv("AJA_VAULT_PATH", custom_vault)
    AJAPaths.reset_cache()
    assert AJAPaths.get_vault_path() == Path(custom_vault)

def test_default_vault_does_not_contain_drive_e(monkeypatch):
    monkeypatch.delenv("AJA_VAULT_PATH", raising=False)
    monkeypatch.delenv("OBSIDIAN_VAULT_PATH", raising=False)
    AJAPaths.reset_cache()
    vault = AJAPaths.get_vault_path()
    assert not str(vault).upper().startswith("E:")

def test_models_dir_resolves_env_or_default(monkeypatch):
    monkeypatch.setenv("AJA_MODELS_DIR", "/custom/models")
    AJAPaths.reset_cache()
    assert AJAPaths.get_models_dir() == Path("/custom/models")

    monkeypatch.delenv("AJA_MODELS_DIR", raising=False)
    AJAPaths.reset_cache()
    default_dir = AJAPaths.get_models_dir()
    import platformdirs

    assert default_dir == Path(platformdirs.user_data_dir("AJA", "Anixes")) / "models"
    assert "models" in str(default_dir).lower()
    assert not str(default_dir).upper().startswith("E:")

def test_config_reexport():
    from aja.config import AJAPaths as ConfigAJAPaths
    assert ConfigAJAPaths is AJAPaths
