"""
AJA CLI Command: briefing
=========================
Manage ambient daily morning/evening briefings via CronScheduler.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from aja.interface.modern import console, print_error, print_info, print_success

_VALID_SLOTS = ("morning", "evening")
_DEFAULT_CRONS = {
    "morning": "0 7 * * *",
    "evening": "0 19 * * *",
}
_CRON_FIELD_RE = re.compile(r"^[\d*,\-/]+$")


def _show_briefing_help(agent_mode: bool = False) -> None:
    if agent_mode:
        print(
            json.dumps(
                {
                    "command": "briefing",
                    "description": "Manage ambient morning/evening daily briefings.",
                    "subcommands": [
                        {"name": "status", "description": "List registered briefing jobs and schedules."},
                        {
                            "name": "enable",
                            "description": "Enable/schedule briefing jobs.",
                            "options": ["--at <cron>", "--slot morning|evening"],
                        },
                        {
                            "name": "disable",
                            "description": "Pause briefing job(s).",
                            "options": ["--slot morning|evening"],
                        },
                        {"name": "now", "description": "Compose and deliver a briefing immediately."},
                    ],
                },
                indent=2,
            ),
            flush=True,
        )
        return

    console.print(
        "[bold cyan]Usage:[/] aja briefing <status|enable|disable|now> [options]\n\n"
        "[bold]Subcommands:[/]\n"
        "  [green]status[/]                           Show registered briefing jobs\n"
        "  [green]enable[/] [--at CRON] [--slot SLOT] Enable or update morning/evening briefing\n"
        "  [green]disable[/] [--slot SLOT]            Pause briefing job(s)\n"
        "  [green]now[/]                              Compose and send a briefing immediately"
    )


def _validate_schedule_expr(expr: str) -> str:
    from aja.scheduler.cron_scheduler import parse_duration_to_seconds

    cleaned = (expr or "").strip()
    fields = cleaned.split()
    is_cron = len(fields) == 5 and all(_CRON_FIELD_RE.match(f) for f in fields)
    is_dur = parse_duration_to_seconds(cleaned) is not None
    if not (is_cron or is_dur):
        raise ValueError(
            f"Invalid schedule expression '{expr}'. Expected a 5-field cron (e.g. '0 7 * * *') or duration (e.g. 'every 24h')."
        )
    return cleaned


def _parse_options(args: List[str]) -> Tuple[Optional[str], Optional[str]]:
    at_expr: Optional[str] = None
    slot: Optional[str] = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--at="):
            at_expr = arg.split("=", 1)[1].strip()
            if not at_expr:
                print_error("Flag '--at' requires a cron or duration expression.")
                raise SystemExit(2)
            i += 1
        elif arg == "--at":
            if i + 1 >= len(args):
                print_error("Flag '--at' requires a cron or duration expression.")
                raise SystemExit(2)
            at_expr = args[i + 1].strip()
            i += 2
        elif arg.startswith("--slot="):
            slot = arg.split("=", 1)[1].strip().lower()
            i += 1
        elif arg == "--slot":
            if i + 1 >= len(args):
                print_error("Flag '--slot' requires 'morning' or 'evening'.")
                raise SystemExit(2)
            slot = args[i + 1].strip().lower()
            i += 2
        else:
            print_error(f"Unknown option for 'aja briefing': {arg}")
            raise SystemExit(2)

    if slot is not None and slot not in _VALID_SLOTS:
        print_error(f"Invalid --slot '{slot}'. Must be one of: {', '.join(_VALID_SLOTS)}.")
        raise SystemExit(2)
    return at_expr, slot


def _list_briefing_jobs(scheduler: Any) -> List[Dict[str, Any]]:
    tasks = scheduler.store.list_tasks(statuses=["scheduled", "scheduled_paused"])
    jobs: List[Dict[str, Any]] = []
    for task in tasks:
        if task.get("owner") != "scheduler":
            continue
        try:
            meta = json.loads(task.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict) or not meta.get("briefing"):
            continue
        jobs.append(
            {
                "job_id": task["task_id"],
                "slot": meta.get("slot") or "default",
                "schedule_expr": meta.get("schedule_expr") or "",
                "paused": bool(meta.get("paused", False) or task.get("status") == "scheduled_paused"),
                "status": task.get("status") or "scheduled",
                "last_run": meta.get("last_run", 0.0),
                "_meta": meta,
            }
        )
    return jobs


def _public_job_view(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if k != "_meta"}


def cmd_briefing(args: List[str], agent_mode: bool = False) -> None:
    """Entry point for `aja briefing <subcommand>`."""
    if not args or args[0].lower() in ("help", "--help", "-h"):
        _show_briefing_help(agent_mode=agent_mode)
        return

    if any(h in args for h in ("--help", "-h")):
        _show_briefing_help(agent_mode=agent_mode)
        return

    subcmd = args[0].lower()
    rest = args[1:]

    if subcmd not in ("status", "enable", "disable", "now"):
        print_error(f"Unknown briefing subcommand: '{subcmd}'")
        _show_briefing_help(agent_mode=agent_mode)
        raise SystemExit(2)

    if subcmd == "now":
        if rest:
            print_error(f"Unknown option for 'aja briefing now': {rest[0]}")
            raise SystemExit(2)
        from aja.assistant.briefing import send_briefing

        text = send_briefing()
        if agent_mode:
            print(json.dumps({"status": "ok", "action": "now", "briefing": text}, indent=2), flush=True)
        else:
            console.print(text)
        return

    from aja.assistant.briefing import BRIEFING_GOAL, register_briefing_jobs
    from aja.scheduler.cron_scheduler import CronScheduler

    scheduler = CronScheduler()

    if subcmd == "status":
        if rest:
            print_error(f"Unknown option for 'aja briefing status': {rest[0]}")
            raise SystemExit(2)
        jobs = [_public_job_view(j) for j in _list_briefing_jobs(scheduler)]
        if agent_mode:
            print(json.dumps({"jobs": jobs}, indent=2), flush=True)
            return
        if not jobs:
            print_info("No briefing jobs registered. Run 'aja briefing enable' to schedule them.")
            return
        from rich.table import Table

        table = Table(title="AJA Daily Briefings", border_style="cyan")
        table.add_column("Job ID", style="bold cyan")
        table.add_column("Slot", style="white")
        table.add_column("Schedule", style="yellow")
        table.add_column("State", style="green")
        for job in jobs:
            state = "[yellow]paused[/yellow]" if job["paused"] else "[green]active[/green]"
            table.add_row(job["job_id"], str(job["slot"]), str(job["schedule_expr"]), state)
        console.print(table)
        return

    if subcmd == "enable":
        at_expr, slot = _parse_options(rest)
        if at_expr is not None:
            try:
                at_expr = _validate_schedule_expr(at_expr)
            except ValueError as exc:
                print_error(str(exc))
                raise SystemExit(2) from exc

        existing = _list_briefing_jobs(scheduler)
        by_slot = {j["slot"]: j for j in existing}

        if slot is not None or at_expr is not None:
            target_slot = slot or "morning"
            match = by_slot.get(target_slot)
            if match is not None:
                job_id = match["job_id"]
                if at_expr is not None:
                    meta = dict(match["_meta"])
                    meta["schedule_expr"] = at_expr
                    meta["paused"] = False
                    scheduler.store.update_task(
                        job_id,
                        {"status": "scheduled", "metadata_json": json.dumps(meta)},
                    )
                else:
                    scheduler.resume_job(job_id)
            else:
                cron_expr = at_expr or _DEFAULT_CRONS[target_slot]
                scheduler.add_job(BRIEFING_GOAL, cron_expr, briefing=True, slot=target_slot)
        else:
            for job in existing:
                if job["paused"]:
                    scheduler.resume_job(job["job_id"])
            register_briefing_jobs(scheduler)

        updated = [_public_job_view(j) for j in _list_briefing_jobs(scheduler)]
        if agent_mode:
            print(json.dumps({"status": "ok", "action": "enable", "jobs": updated}, indent=2), flush=True)
        else:
            print_success("Daily briefing enabled.")
            for job in updated:
                state = "paused" if job["paused"] else "active"
                print_info(f"  {job['slot']} ({job['job_id']}): {job['schedule_expr']} [{state}]")
        return

    if subcmd == "disable":
        at_expr, slot = _parse_options(rest)
        if at_expr is not None:
            print_error("Option '--at' is not supported with 'aja briefing disable'.")
            raise SystemExit(2)

        existing = _list_briefing_jobs(scheduler)
        targets = [j for j in existing if slot is None or j["slot"] == slot]
        disabled_ids: List[str] = []
        for job in targets:
            if scheduler.pause_job(job["job_id"]):
                disabled_ids.append(job["job_id"])

        if agent_mode:
            print(
                json.dumps(
                    {"status": "ok", "action": "disable", "disabled": disabled_ids},
                    indent=2,
                ),
                flush=True,
            )
        elif disabled_ids:
            print_success(f"Paused {len(disabled_ids)} briefing job(s): {', '.join(disabled_ids)}")
        else:
            print_info("No matching briefing jobs found to pause.")
