import os
import sys
import threading
try:
    import psutil
except ImportError:
    psutil = None
import logging
from pathlib import Path
from typing import List, Tuple

from aja.config import PROJECT_ROOT, DATA_DIR, CONFIG

logger = logging.getLogger("aja.diagnostics")

def run_diagnostics() -> List[Tuple[str, bool, str]]:
    checks = []

    # 1. Config Validation
    config_path = DATA_DIR / "aja.json"
    if not config_path.exists() and (PROJECT_ROOT / "aja.json").exists():
        config_path = PROJECT_ROOT / "aja.json"

    if not config_path.exists():
        checks.append(("Config File", True, f"Missing aja.json in {DATA_DIR} (Will use secure defaults)"))
    else:
        try:
            from aja.config_schema import AJAConfig
            import json
            with config_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            AJAConfig.model_validate(data)
            checks.append(("Config Validation", True, "aja.json is fully valid against Pydantic schema"))
        except Exception as e:
            checks.append(("Config Validation", False, f"Invalid aja.json: {e}"))

    # 2. Native Rust Engine (aja-native offline cl100k_base tokenizer)
    try:
        from aja import aja_native
        if aja_native is None:
            checks.append(("Native Engine", False, "aja_native extension is unavailable (tokenizer will use heuristic fallback)"))
        elif hasattr(aja_native, "count_tokens") and hasattr(aja_native, "count_tokens_batch"):
            sample_count = aja_native.count_tokens("hello world")
            if sample_count == 2:
                checks.append(("Native Engine", True, "aja_native offline cl100k_base tokenizer loaded (PyO3 stable ABI)"))
            else:
                checks.append(("Native Engine", False, f"aja_native tokenizer sanity check failed: expected 2 tokens for 'hello world', got {sample_count}"))
        else:
            checks.append(("Native Engine", False, "aja_native loaded but missing tokenizer functions (count_tokens / count_tokens_batch)"))
    except Exception as e:
        checks.append(("Native Engine", False, f"Failed to load or initialize aja_native Rust module: {e}"))

    # 2b. Execution Transport & PTY Capabilities
    try:
        if os.name == "nt":
            try:
                # Match pty_windows.py resolution: distribution "pywinpty"
                # installs importable module "winpty".
                try:
                    import pywinpty  # noqa: F401
                except ImportError:
                    import winpty  # noqa: F401
                pty_msg = "Windows ConPTY active via pywinpty"
            except ImportError:
                pty_msg = "Windows ConPTY inactive (pywinpty missing, falling back to PipeTransport)"
        else:
            # POSIX pseudo-terminal is always natively supported by standard library
            pty_msg = "POSIX pseudo-terminal natively supported"
        
        try:
            import pyarrow  # noqa: F401
            arrow_msg = "PyArrow zero-copy buffer mapping supported"
        except ImportError:
            arrow_msg = "PyArrow missing (falling back to standard IPC disk read/write)"

        checks.append(("Execution Transport", True, f"PTY: {pty_msg} | Arrow: {arrow_msg}"))
    except Exception as e:
        checks.append(("Execution Transport", False, f"Diagnostics failed: {e}"))

    # 3. LanceDB & Unified Memory Stack
    probe_res: dict = {}
    try:
        from aja.memory.manager import get_memory_manager, list_tables_defensive
    except Exception as e:
        probe_res["error"] = e
        get_memory_manager = None  # type: ignore[assignment]
        list_tables_defensive = None  # type: ignore[assignment]

    try:
        probe_timeout_s = float(os.getenv("AJA_DOCTOR_LANCEDB_TIMEOUT_S", "15.0"))
    except ValueError:
        probe_timeout_s = 15.0

    def _probe_lancedb():
        if "error" in probe_res:
            return
        try:
            mgr = get_memory_manager()
            tables = list_tables_defensive(mgr.db)
            probe_res["mgr"] = mgr
            probe_res["tables"] = tables
        except Exception as e:
            probe_res["error"] = e

    probe_thread = threading.Thread(target=_probe_lancedb, daemon=True)
    probe_thread.start()
    probe_thread.join(timeout=probe_timeout_s)

    if probe_thread.is_alive():
        checks.append((
            "Memory Manager",
            False,
            f"LanceDB probe timed out after {probe_timeout_s:.1f}s (possible sandbox socket/lock deadlock)",
        ))
    elif "error" in probe_res:
        checks.append(("Memory Manager", False, f"Failed to initialize LanceDB connection: {probe_res['error']}"))
    else:
        try:
            mgr = probe_res["mgr"]
            tables = probe_res["tables"]
            expected_tables = {"core_tasks", "core_tool_executions", "core_plans", "core_triggers"}
            missing_tables = expected_tables - set(tables)

            # Verify schema of core_plans has float list of size 384
            plans_tbl = mgr.get_table("core_plans")
            schema = plans_tbl.schema
            vector_type = schema.field("vector").type
            dim = getattr(vector_type, "list_size", getattr(vector_type, "value_length", None))
            if dim == 384:
                vector_status = "Standard 384D Vector schema verified"
            else:
                vector_status = f"Warning: non-standard vector dimension in core_plans: {vector_type} (dim={dim})"
        except Exception as e:
            vector_status = f"Could not verify vector schema: {e}"

        if not missing_tables:
            checks.append(("Memory Manager", True, f"LanceDB active. All tables verified. ({vector_status})"))
        else:
            checks.append(("Memory Manager", False, f"LanceDB active but missing expected tables: {missing_tables}"))

    # 4. LLM & Secrets Configuration
    secrets = []
    provider_groups = [
        ("Google/Gemini", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
        ("OpenAI", ("OPENAI_API_KEY",)),
        ("Anthropic", ("ANTHROPIC_API_KEY",)),
        ("Constellation/Gate", ("GATE_API_KEY", "CONSTELLATION_API_KEY", "GATEWAY_KEY")),
        ("Groq", ("GROQ_API_KEY",)),
        ("Together", ("TOGETHER_API_KEY",)),
        ("NVIDIA", ("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")),
        ("OpenRouter", ("OPENROUTER_API_KEY",)),
    ]

    active_providers = []
    for label, env_candidates in provider_groups:
        matched_key = next((k for k in env_candidates if os.getenv(k, "").strip()), None)
        if matched_key:
            active_providers.append(f"{label} ({matched_key})")

    if active_providers:
        secrets.append(f"Active LLM Provider Keys: {', '.join(active_providers)}")
    else:
        secrets.append("No cloud LLM API keys detected (checked Google/Gemini, OpenAI, Anthropic, Constellation/Gate, Groq, Together, NVIDIA, OpenRouter)")

    # Per-platform gateway authorization posture
    # (token configured + allowlist set = SECURE; token without allowlist =
    # fail-safe deny; no token = local-only, remote disabled anyway)
    try:
        from aja.gateway.auth import (
            PLATFORM_ALLOWLIST_ENVS,
            get_allowlist,
            get_platform_posture,
        )

        postures = []
        for platform in ("telegram", "discord", "slack"):
            token_set, allowlist_set = get_platform_posture(platform)
            if token_set and allowlist_set:
                postures.append(f"{platform}: token configured + allowlist set (SECURE)")
            elif token_set:
                env_names = " or ".join(PLATFORM_ALLOWLIST_ENVS[platform])
                postures.append(
                    f"{platform}: token configured + NO ALLOWLIST "
                    f"({env_names} unset - REMOTE USERS DENIED)"
                )
            else:
                postures.append(f"{platform}: no token (local-only)")

        tg_token_set, tg_allowlist_set = get_platform_posture("telegram")
        if tg_token_set and tg_allowlist_set:
            tg_user = get_allowlist("telegram") or "configured"
            secrets.append(f"Telegram Bot active (Authorized User ID: {tg_user})")
        elif not tg_token_set:
            secrets.append("Telegram Token missing (remote assistant disabled)")

        secrets.append("Gateway Auth Posture: " + " | ".join(postures))
    except Exception as e:
        checks.append(("Gateway Authorization", False, f"Posture check failed: {e}"))

    checks.append(("API & Credentials", True, " | ".join(secrets)))

    # 5. System Resources (CPUs, RAM, Disk)
    try:
        if psutil is not None:
            cpu_count = psutil.cpu_count(logical=True)
            ram = psutil.virtual_memory()
            total_ram_gb = ram.total / (1024 ** 3)
            disk = psutil.disk_usage(str(DATA_DIR))
            free_disk_gb = disk.free / (1024 ** 3)
            sys_details = f"CPUs: {cpu_count} | RAM: {total_ram_gb:.1f} GB | Free Disk: {free_disk_gb:.1f} GB"
            has_min_resources = True
        else:
            cpu_count = os.cpu_count() or 1
            import shutil
            disk = shutil.disk_usage(str(DATA_DIR))
            free_disk_gb = disk.free / (1024 ** 3)
            sys_details = f"CPUs: {cpu_count} | RAM: N/A (psutil missing) | Free Disk: {free_disk_gb:.1f} GB"
            has_min_resources = True

        checks.append(("System Resources", has_min_resources, sys_details))
    except Exception as e:
        checks.append(("System Resources", False, f"Failed to query system resources: {e}"))

    # 6. Daemon & VPS Deployment Status
    try:
        from aja.gateway.daemon_manager import DaemonManager
        mgr = DaemonManager()
        status = mgr.get_status()
        if status["status"] == "running":
            checks.append(("VPS Daemon", True, f"AJA background supervisor active (PID: {status['pid']})"))
        else:
            systemd_file = Path("/etc/systemd/system/aja.service")
            if systemd_file.exists():
                checks.append(("VPS Daemon", True, "systemd unit installed (/etc/systemd/system/aja.service)"))
            else:
                checks.append(("VPS Daemon", True, "Standalone mode (run 'aja serve' or use systemd for 24/7 VPS)"))
    except Exception as e:
        checks.append(("VPS Daemon", True, f"Daemon check skipped: {e}"))

    return checks
