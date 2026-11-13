"""
libs/aja-core/aja/doctor/checks.py
==================================
Preflight system health check probes verifying configuration,
machine paths, binaries, and active models.
"""
import os
from pathlib import Path
from typing import Dict, Any, Optional, Union

# Ensure environment overrides from .env are available before path resolution
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from aja.paths import AJAPaths


def _safe_exists(path: Optional[Union[Path, str]]) -> bool:
    """Safely check if a path exists, guarding against None, empty strings, and OS/permission errors."""
    if path is None:
        return False
    raw = str(path).strip()
    if not raw or raw == ".":
        return False
    try:
        return Path(path).exists()
    except (OSError, PermissionError, ValueError):
        return False


def _safe_is_dir(path: Optional[Union[Path, str]]) -> bool:
    """Safely check if a path is an existing directory, guarding against None, empty strings, and OS/permission errors."""
    if path is None:
        return False
    raw = str(path).strip()
    if not raw or raw == ".":
        return False
    try:
        return Path(path).is_dir()
    except (OSError, PermissionError, ValueError):
        return False


def _probe_path(
    path: Optional[Union[Path, str]],
    is_directory: bool = False,
    subsystem_name: str = "Path",
) -> Dict[str, Any]:
    """Probe a path safely, returning status, access_denied, and an actionable remediation hint."""
    if path is None:
        return {
            "path": "Not found in PATH or config",
            "status": False,
            "access_denied": False,
            "remediation_hint": f"{subsystem_name} is not configured or not installed in PATH.",
        }

    raw = str(path).strip()
    if not raw or raw == ".":
        return {
            "path": str(path),
            "status": False,
            "access_denied": False,
            "remediation_hint": f"{subsystem_name} path is empty or unspecified.",
        }

    p = Path(path)
    try:
        if is_directory:
            valid = p.is_dir()
            hint = None if valid else f"Directory '{p}' does not exist."
        else:
            valid = p.is_file() if p.exists() else False
            hint = None if valid else f"Executable binary '{p}' not found."

        return {
            "path": str(p),
            "status": bool(valid),
            "access_denied": False,
            "remediation_hint": hint,
        }
    except (PermissionError, OSError) as e:
        is_permission = (
            isinstance(e, PermissionError)
            or getattr(e, "winerror", None) == 5
            or getattr(e, "errno", None) in (13, 1)
        )
        hint = (
            f"Access denied to '{p}' ([WinError 5]). Grant read/write permissions or configure {subsystem_name.upper().replace(' ', '_')}_PATH."
            if is_permission
            else f"Filesystem error accessing '{p}': {e}"
        )
        return {
            "path": str(p),
            "status": False,
            "access_denied": is_permission,
            "remediation_hint": hint,
        }
    except ValueError as e:
        return {
            "path": str(p),
            "status": False,
            "access_denied": False,
            "remediation_hint": f"Invalid path syntax for {subsystem_name}: {e}",
        }


def run_all_checks() -> Dict[str, Any]:
    """Run preflight health probes and return a structured dictionary."""
    vault = AJAPaths.get_vault_path()
    models = AJAPaths.get_models_dir()
    llama = AJAPaths.get_llama_server_path()
    obscura = AJAPaths.get_obscura_path()

    model_name = "unknown"
    try:
        from aja.llm import resolve_active_model_string
        model_name = resolve_active_model_string()
    except Exception:
        pass

    vault_info = _probe_path(vault, is_directory=True, subsystem_name="Obsidian Vault")
    vault_info["description"] = "Obsidian / Knowledge Vault Directory"

    models_info = _probe_path(models, is_directory=True, subsystem_name="Models Directory")
    models_info["description"] = "Local Models Storage Directory"

    llama_info = _probe_path(llama, is_directory=False, subsystem_name="llama-server")
    llama_info["description"] = "llama-server Local Inference Binary"

    obscura_info = _probe_path(obscura, is_directory=False, subsystem_name="Obscura Browser")
    obscura_info["description"] = "Obscura Headless Browser Binary"

    active_model_status = bool(model_name and model_name != "unknown")
    model_hint = None if active_model_status else "No active LLM model configured. Check aja.json or TRIAD_MODELS."

    return {
        "vault_path": vault_info,
        "models_dir": models_info,
        "llama_server": llama_info,
        "obscura_browser": obscura_info,
        "active_model": {
            "model": model_name,
            "status": active_model_status,
            "access_denied": False,
            "remediation_hint": model_hint,
            "description": "Active LLM Model Configuration",
        },
    }
