"""
libs/aja-core/aja/doctor/checks.py
==================================
Preflight system health check probes verifying configuration,
machine paths, binaries, and active models.
"""
from typing import Dict, Any
from aja.paths import AJAPaths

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

    return {
        "vault_path": {
            "path": str(vault),
            "status": vault.exists(),
            "description": "Obsidian / Knowledge Vault Directory",
        },
        "models_dir": {
            "path": str(models),
            "status": models.exists(),
            "description": "Local Models Storage Directory",
        },
        "llama_server": {
            "path": str(llama) if llama else "Not found in PATH or config",
            "status": llama is not None and llama.exists(),
            "description": "llama-server Local Inference Binary",
        },
        "obscura_browser": {
            "path": str(obscura) if obscura else "Not found in PATH or config",
            "status": obscura is not None and obscura.exists(),
            "description": "Obscura Headless Browser Binary",
        },
        "active_model": {
            "model": model_name,
            "status": bool(model_name and model_name != "unknown"),
            "description": "Active LLM Model Configuration",
        },
    }
