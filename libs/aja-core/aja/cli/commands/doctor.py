"""
AJA CLI Command: doctor
=======================
System health checks, diagnostics, and auto-repair.
"""

import json
import logging
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional
from rich.table import Table
from rich.box import ROUNDED

from aja.interface.modern import console, print_doctor

logger = logging.getLogger(__name__)


def run_auto_repair(
    project_root: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """Self-healing auto-repair engine for AJA workspace and configuration.

    Non-destructive safeguards:
    - Never overwrites existing aja.json or .env.
    - Never deletes existing user notes, vaults, or data files.
    - Prunes only verified dead/stale PID lock files.
    """
    if project_root is None:
        from aja.config import PROJECT_ROOT
        project_root = PROJECT_ROOT
    if data_dir is None:
        from aja.config import DATA_DIR
        data_dir = data_dir or (project_root / ".aja")

    repaired: List[Dict[str, str]] = []

    # 1. Scaffolding .aja workspace root & subdirectories
    try:
        if not data_dir.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            repaired.append({
                "item": str(data_dir.relative_to(project_root) if data_dir.is_relative_to(project_root) else data_dir),
                "action": "Created workspace data directory",
            })
    except Exception as e:
        logger.warning("Failed to create data dir %s: %s", data_dir, e)

    subdirs = ["models", "scratch", "memory", "batons", "worktrees"]
    for sub in subdirs:
        target = data_dir / sub
        try:
            if not target.exists():
                target.mkdir(parents=True, exist_ok=True)
                repaired.append({
                    "item": f".aja/{sub}",
                    "action": f"Created missing workspace directory: {sub}/",
                })
        except Exception as e:
            logger.warning("Failed to scaffold directory %s: %s", target, e)

    # Ensure AJAPaths.get_models_dir() exists for preflight checks
    try:
        from aja.paths import AJAPaths
        models_dir = AJAPaths.get_models_dir()
        if not models_dir.exists():
            models_dir.mkdir(parents=True, exist_ok=True)
            repaired.append({
                "item": str(models_dir),
                "action": "Created local models storage directory",
            })
    except Exception as e:
        logger.debug("Models dir check skipped: %s", e)

    # 2. Scaffolding default aja.json if absent (Strictly Non-Destructive)
    config_file = project_root / "aja.json"
    if not config_file.exists():
        default_cfg = {
            "project_name": "AJA",
            "territories": [
                {
                    "path": "libs/aja-core",
                    "health_cmd": "python -m aja status",
                    "auto_heal": False,
                }
            ],
            "swarm_settings": {
                "offline_mode": False,
                "max_agents": 5,
                "check_interval": 30,
                "active_model": "copilot:gpt-4o-mini",
                "operating_mode": "hybrid",
                "allow_out_of_bounds_paths": False,
            },
            "mcp_servers": [],
        }
        try:
            with open(config_file, "x", encoding="utf-8") as f:
                json.dump(default_cfg, f, indent=4)
            repaired.append({
                "item": "aja.json",
                "action": "Scaffolded default configuration file",
            })
        except FileExistsError:
            pass
        except Exception as e:
            logger.warning("Failed to write default aja.json: %s", e)

    # 3. Scaffolding .env from .env.example if absent (Strictly Non-Destructive)
    env_file = project_root / ".env"
    env_example = project_root / ".env.example"
    if not env_file.exists() and env_example.exists():
        try:
            with open(env_file, "x", encoding="utf-8") as f_out, open(env_example, "r", encoding="utf-8") as f_in:
                f_out.write(f_in.read())
            repaired.append({
                "item": ".env",
                "action": "Scaffolded environment from .env.example (mode 'x')",
            })
        except FileExistsError:
            pass
        except Exception as e:
            logger.warning("Failed to copy .env.example to .env: %s", e)

    # 4. Pruning stale PID locks
    try:
        from aja.runtime.single_instance import _pid_alive
        if data_dir.exists():
            for lock_file in data_dir.glob("*.lock"):
                try:
                    raw = lock_file.read_text(encoding="utf-8").strip()
                    pid = int(raw.split(":", 1)[0]) if raw else -1
                    if pid > 0 and not _pid_alive(pid):
                        lock_file.unlink(missing_ok=True)
                        repaired.append({
                            "item": lock_file.name,
                            "action": f"Pruned stale PID lock (PID {pid} no longer running)",
                        })
                except Exception:
                    pass
    except Exception:
        pass

    # 5. Permission validation
    for d in [data_dir] + [data_dir / s for s in subdirs]:
        if d.exists():
            probe = d / ".perm_probe"
            try:
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
            except Exception as e:
                logger.error("Permission error on %s: %s", d, e)

    return repaired


def _print_startup_checks(results):
    """Render startup check results grouped by severity (errors last, red)."""
    errors = [r for r in results if r.severity == "error"]
    warnings = [r for r in results if r.severity == "warning"]
    oks = [r for r in results if r.severity == "ok"]

    icons = {"error": "✘ ERR", "warning": "! WARN", "ok": "✔ OK"}
    styles = {"error": "bold red", "warning": "yellow", "ok": "dim"}

    console.print("\n[bold cyan]═══ Startup Configuration Validation ═══[/]")
    table = Table(show_header=False, box=ROUNDED, expand=True, border_style="cyan")
    table.add_column("Status", width=8, justify="center")
    table.add_column("Check", style="bold white", width=24)
    table.add_column("Detail")
    for group in (warnings, oks, errors):
        for r in group:
            table.add_row(
                f"[{styles[r.severity]}]{icons[r.severity]}[/]",
                r.name,
                r.detail,
            )
    console.print(table)


CI_CRITICAL_CHECKS = {"Native Engine", "Memory Manager", "Config Validation"}


def cmd_doctor(ci_mode: bool = False, agent_mode: bool = False, fix_mode: bool = False):
    """System health checks, diagnostics, and auto-repair."""
    repaired_items: List[Dict[str, str]] = []
    if fix_mode:
        repaired_items = run_auto_repair()

    from aja.utils.diagnostics import run_diagnostics
    from aja.doctor.checks import run_all_checks
    from aja.utils.startup_checks import CheckResult, run_startup_checks

    diag_checks = run_diagnostics()
    preflight_report = run_all_checks()
    startup_checks = run_startup_checks()

    if ci_mode:
        # On keyless CI runners, missing cloud provider API keys are expected
        # and should not emit status="failed" while exiting 0.
        effective_startup = [
            (
                CheckResult(
                    name=r.name,
                    severity="warning",
                    detail=f"{r.detail} (non-blocking in --ci mode)",
                )
                if r.severity == "error" and r.name.startswith("Model Key (")
                else r
            )
            for r in startup_checks
        ]
    else:
        effective_startup = startup_checks

    critical_failures = [
        name
        for name, status, msg in diag_checks
        if not status and name in CI_CRITICAL_CHECKS
    ]
    non_critical_failures = [
        name
        for name, status, msg in diag_checks
        if not status and name not in CI_CRITICAL_CHECKS
    ]
    non_key_startup_errors = [r.name for r in effective_startup if r.severity == "error"]
    all_diag_passed = all(status for name, status, msg in diag_checks)
    all_startup_passed = all(r.severity != "error" for r in effective_startup)

    if ci_mode:
        ci_should_fail = bool(critical_failures or non_key_startup_errors)
        status_str = "failed" if ci_should_fail else ("warning" if non_critical_failures else "ok")
    else:
        ci_should_fail = False
        status_str = "ok" if (all_diag_passed and all_startup_passed) else "failed"

    if agent_mode:
        output = {
            "status": status_str,
            "fix_mode": fix_mode,
            "repaired": repaired_items,
            "checks": [
                {"name": name, "passed": bool(status), "message": msg}
                for name, status, msg in diag_checks
            ],
            "preflight": preflight_report,
            "startup": [
                {"name": r.name, "severity": r.severity, "detail": r.detail}
                for r in effective_startup
            ],
        }
        print(json.dumps(output, indent=2), flush=True)
        if ci_mode and ci_should_fail:
            sys.exit(1)
        return

    # Human Mode Rendering
    if fix_mode:
        console.print("\n[bold cyan]═══ AJA Doctor Auto-Repair Engine (--fix) ═══[/]")
        if repaired_items:
            repair_table = Table(show_header=False, box=ROUNDED, expand=True, border_style="green")
            repair_table.add_column("Status", width=12, justify="center")
            repair_table.add_column("Target", style="bold white", width=24)
            repair_table.add_column("Action / Detail")
            for rep in repaired_items:
                repair_table.add_row("[bold green]✔ REPAIRED[/]", rep["item"], rep["action"])
            console.print(repair_table)
        else:
            console.print("[bold green]✔ Auto-Repair: Workspace structure and configuration already intact.[/bold green]")

    print_doctor(diag_checks)

    # Preflight subsystem doctor (paths, binaries, models)
    try:
        from aja.doctor.cli import doctor_command as preflight_doctor
        preflight_doctor(console)
    except Exception:
        pass

    # Startup configuration validation
    _print_startup_checks(effective_startup)

    if ci_mode:
        blocking_failures = critical_failures + non_key_startup_errors
        if blocking_failures:
            console.print(
                f"[bold red]CI Mode: Diagnostics failed for: {', '.join(blocking_failures)}[/bold red]"
            )
            sys.exit(1)
        elif non_critical_failures:
            console.print(
                f"[bold yellow]CI Mode: Warnings for: {', '.join(non_critical_failures)} (non-blocking)[/bold yellow]"
            )
        else:
            console.print("[bold green]CI Mode: All diagnostics passed.[/bold green]")


if __name__ == "__main__":
    fix = "--fix" in sys.argv
    ci = "--ci" in sys.argv
    agent = "--agent" in sys.argv or (not sys.stdout.isatty() and "--human" not in sys.argv)
    cmd_doctor(ci_mode=ci, agent_mode=agent, fix_mode=fix)
