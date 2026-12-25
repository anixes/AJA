"""Shared model catalog and atomic config writer for CLI and TUI."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from aja.interface.tui_widgets.helpers import get_context_window

logger = logging.getLogger(__name__)

# Single source of truth shared between CLI `aja/cli/commands/models.py` and TUI `ModelSelectorModal`.
# Verified working Copilot models (HTTP 200 + tool calling) appear first.
# Models returning HTTP 400 model_not_supported on the probed token
# (claude-haiku-4.5, claude-sonnet-5.6, gpt-5.3-codex, gpt-5.6-luna, gpt-6-luna,
# mai-code-2-flash, hawk-goshawk, hawk-redtail) are excluded.
CURATED_MODELS: Tuple[Tuple[str, str], ...] = (
    ("copilot:gpt-4.1",           "GitHub Copilot · verified · 128k flagship"),
    ("copilot:gpt-4o",            "GitHub Copilot · verified · flagship multimodal"),
    ("copilot:gpt-4o-mini",       "GitHub Copilot · verified · fast default"),
    ("copilot:gpt-5.4-nano",      "GitHub Copilot · verified · 400k (/responses)"),
    ("copilot:gpt-5-mini",        "GitHub Copilot · reasoning mini (unverified)"),
    ("copilot:gpt-5.4-mini",      "GitHub Copilot · balanced mini (unverified)"),
    ("copilot:gpt-5.4",           "GitHub Copilot · high capability (unverified)"),
    ("copilot:gpt-5.2",           "GitHub Copilot · general (unverified)"),
    ("copilot:gpt-5.5",           "GitHub Copilot · latest preview (unverified)"),
    ("copilot:claude-sonnet-4.5", "GitHub Copilot · balanced Anthropic (unverified)"),
    ("copilot:claude-sonnet-4.6", "GitHub Copilot · latest Sonnet (unverified)"),
    ("copilot:claude-opus-4.7",   "GitHub Copilot · deep reasoning (unverified)"),
    ("copilot:claude-opus-4.8",   "GitHub Copilot · flagship Opus (unverified)"),
    ("copilot:gemini-3.5-flash",  "GitHub Copilot · fast Google (unverified)"),
    ("google:gemini-2.5-flash",   "Google AI · multimodal"),
    ("openai:gpt-4o-mini",        "OpenAI · fast & affordable"),
)


@dataclass(frozen=True)
class ModelEntry:
    """Structured model entry displayed in ModelSelectorModal."""

    id: str
    provider: str
    label: str
    context_window: Optional[int]
    configured: bool
    active: bool
    local: bool = False


def _provider_of(model_id: str) -> str:
    if ":" in model_id:
        return model_id.split(":", 1)[0].lower()
    low = model_id.lower()
    if low.startswith("gemini"):
        return "google"
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith("gpt"):
        return "openai"
    return "custom"


def _has_copilot_cache() -> bool:
    """Check existence of common Copilot auth caches without reading secret values."""
    candidates = [
        Path.home() / ".config" / "github-copilot" / "hosts.json",
        Path.home() / ".config" / "github-copilot" / "apps.json",
        Path.home() / ".aja" / "copilot_token.json",
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "github-copilot" / "hosts.json")
        candidates.append(Path(local_app) / "github-copilot" / "apps.json")
    return any(p.exists() for p in candidates)


def detect_provider_ready(provider: str) -> bool:
    """Boolean credential readiness check — never inspects or returns secret values."""
    p = (provider or "").lower()
    if p == "copilot":
        return bool(
            os.environ.get("COPILOT_GITHUB_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
            or _has_copilot_cache()
        )
    if p == "openai":
        return bool(os.environ.get("OPENAI_API_KEY"))
    if p in ("google", "gemini"):
        return bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))
    if p == "anthropic":
        return bool(os.environ.get("ANTHROPIC_API_KEY"))
    if p == "openrouter":
        return bool(os.environ.get("OPENROUTER_API_KEY"))
    return p in ("ollama", "llama_cpp", "lm_studio", "local")


def list_model_entries(active_model: str = "") -> List[ModelEntry]:
    """Return structured curated model entries with readiness and active markers."""
    seen = set()
    entries: List[ModelEntry] = []
    for mid, label in CURATED_MODELS:
        seen.add(mid)
        provider = _provider_of(mid)
        entries.append(
            ModelEntry(
                id=mid,
                provider=provider,
                label=label,
                context_window=get_context_window(mid),
                configured=detect_provider_ready(provider),
                active=(mid == active_model),
            )
        )
    if active_model and active_model not in seen and active_model != "unconfigured":
        provider = _provider_of(active_model)
        entries.insert(
            0,
            ModelEntry(
                id=active_model,
                provider=provider,
                label="Current active model",
                context_window=get_context_window(active_model),
                configured=detect_provider_ready(provider),
                active=True,
            ),
        )
    return entries


def discover_local_model_entries(active_model: str = "", timeout: float = 1.0) -> List[ModelEntry]:
    """Non-blocking helper to discover local Ollama / llama.cpp / LM Studio models."""
    try:
        from aja.models.local_manager import LocalModelManager

        infos = LocalModelManager.discover_models(timeout=timeout, include_disk=True)
    except Exception as exc:
        logger.debug("Local model discovery failed: %s", exc)
        return []

    out: List[ModelEntry] = []
    for info in infos or []:
        uri = getattr(info, "uri", None) or getattr(info, "name", "")
        if not uri:
            continue
        engine = getattr(info, "engine", "local")
        param = getattr(info, "parameter_size", None)
        quant = getattr(info, "quantization", None)
        meta_parts = [p for p in (engine, param, quant) if p]
        label = f"Local · {' · '.join(meta_parts)}" if meta_parts else "Local model"
        out.append(
            ModelEntry(
                id=str(uri),
                provider=str(engine),
                label=label,
                context_window=get_context_window(str(uri)),
                configured=True,
                active=(str(uri) == active_model),
                local=True,
            )
        )
    return out


def atomic_write_model_config(target_path: Path, model_name: str) -> None:
    """Atomically write swarm_settings.active_model with Windows-safe retry.

    When a non-empty swarm_settings.fallback_chain is already configured, keep
    the newly selected active_model at the front and preserve existing fallbacks
    (deduplicated) so switching models is never shadowed by the old chain head.
    Raises ValueError if model_name is empty or whitespace-only.
    """
    from aja.config_schema import parse_model_chain

    clean_model = model_name.strip() if isinstance(model_name, str) else ""
    if not clean_model:
        raise ValueError("model_name must be a non-empty string")

    cfg_data = {}
    if target_path.exists():
        try:
            with open(target_path, encoding="utf-8") as f:
                cfg_data = json.load(f)
        except Exception as read_err:
            logger.debug("Failed reading existing config at %s: %s", target_path, read_err)

    if not isinstance(cfg_data, dict):
        cfg_data = {}
    if "swarm_settings" not in cfg_data or not isinstance(cfg_data["swarm_settings"], dict):
        cfg_data["swarm_settings"] = {}

    swarm_settings = cfg_data["swarm_settings"]
    swarm_settings["active_model"] = clean_model

    existing_chain = parse_model_chain(swarm_settings.get("fallback_chain"))
    if existing_chain:
        swarm_settings["fallback_chain"] = [
            clean_model,
            *[m for m in existing_chain if m != clean_model],
        ]

    # Clean out legacy zombie role keys if present, preserving other keys like vision
    if "models" in swarm_settings:
        models_dict = swarm_settings.get("models")
        if isinstance(models_dict, dict):
            for k in ("planner", "worker", "critic"):
                models_dict.pop(k, None)
            if not models_dict:
                swarm_settings.pop("models", None)
        else:
            swarm_settings.pop("models", None)

    tmp_path = target_path.with_suffix(".tmp")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg_data, f, indent=4)

    for attempt in range(5):
        try:
            os.replace(tmp_path, target_path)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def persist_active_model(
    model_name: str,
    *,
    config_path: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> None:
    """Persist model_name to CONFIG_PATH (and global DATA_DIR/aja.json) and update aja.config."""
    import aja.config as aja_cfg

    clean_model = model_name.strip() if isinstance(model_name, str) else ""
    if not clean_model:
        raise ValueError("model_name must be a non-empty string")

    effective_data_dir = Path(data_dir) if data_dir is not None else aja_cfg.DATA_DIR
    cfg_path = Path(config_path) if config_path is not None else (aja_cfg.CONFIG_PATH or (effective_data_dir / "aja.json"))
    atomic_write_model_config(cfg_path, clean_model)

    data_cfg = effective_data_dir / "aja.json"
    if cfg_path.resolve() != data_cfg.resolve():
        try:
            atomic_write_model_config(data_cfg, clean_model)
        except Exception as exc:
            logger.warning("Failed to synchronize global config at %s: %s", data_cfg, exc)

    aja_cfg.AJA_ACTIVE_MODEL = clean_model
    aja_cfg.AJA_PLANNER_MODEL = clean_model
    aja_cfg.AJA_WORKER_MODEL = clean_model


__all__ = [
    "CURATED_MODELS",
    "ModelEntry",
    "detect_provider_ready",
    "list_model_entries",
    "discover_local_model_entries",
    "atomic_write_model_config",
    "persist_active_model",
]
