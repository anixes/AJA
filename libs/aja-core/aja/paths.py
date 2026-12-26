r"""
libs/aja-core/aja/paths.py
==========================
Centralized, cross-platform path resolution engine for AJA.
Eliminates machine-dependent hardcoded drive paths (e.g. E:\).

Resolution Priority:
1. Environment Variable (AJA_VAULT_PATH, AJA_MODELS_DIR, AJA_OBSCURA_PATH, etc.)
2. User configuration file (~/.aja/config.toml)
3. Platform-aware standards via platformdirs
"""
import os
import shutil
from pathlib import Path
from typing import Optional, Dict, Any
import platformdirs

class AJAPaths:
    _config_cache: Optional[Dict[str, Any]] = None

    @classmethod
    def reset_cache(cls) -> None:
        cls._config_cache = None

    @classmethod
    def _load_config(cls) -> Dict[str, Any]:
        if cls._config_cache is not None:
            return cls._config_cache
        cfg_file = Path(os.environ.get("AJA_CONFIG_FILE", Path.home() / ".aja" / "config.toml"))
        if cfg_file.exists():
            try:
                import tomllib
                cls._config_cache = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                try:
                    import tomli
                    cls._config_cache = tomli.loads(cfg_file.read_text(encoding="utf-8"))
                except Exception:
                    cls._config_cache = {}
        else:
            cls._config_cache = {}
        return cls._config_cache

    @classmethod
    def get_vault_path(cls) -> Path:
        """Resolves Obsidian/knowledge vault directory."""
        env = os.environ.get("AJA_VAULT_PATH") or os.environ.get("OBSIDIAN_VAULT_PATH")
        if env:
            return Path(env)
        cfg = cls._load_config().get("paths", {}).get("vault_path")
        if cfg:
            return Path(cfg)
        return Path.home() / "Documents" / "ObsidianVault"

    @classmethod
    def get_data_dir(cls) -> Path:
        """Resolves platform-standard AJA user data directory."""
        return Path(platformdirs.user_data_dir("AJA", "Anixes"))

    @classmethod
    def get_models_dir(cls) -> Path:
        """Resolves directory containing local models (GGUF / sentence-transformers)."""
        env = os.environ.get("AJA_MODELS_DIR")
        if env:
            return Path(env)
        cfg = cls._load_config().get("paths", {}).get("models_dir")
        if cfg:
            return Path(cfg)
        return cls.get_data_dir() / "models"

    @classmethod
    def get_llama_server_path(cls) -> Optional[Path]:
        """Resolves llama-server executable path."""
        env = os.environ.get("AJA_LLAMA_SERVER_PATH")
        if env:
            return Path(env)
        cfg = cls._load_config().get("paths", {}).get("llama_server_path")
        if cfg:
            return Path(cfg)
        found = shutil.which("llama-server") or shutil.which("llama-server.exe")
        return Path(found) if found else None

    @classmethod
    def get_obscura_path(cls) -> Optional[Path]:
        """Resolves Obscura headless browser executable path."""
        env = os.environ.get("AJA_OBSCURA_PATH")
        if env:
            return Path(env)
        cfg = cls._load_config().get("paths", {}).get("obscura_path")
        if cfg:
            return Path(cfg)
        found = shutil.which("obscura") or shutil.which("obscura.exe")
        return Path(found) if found else None
