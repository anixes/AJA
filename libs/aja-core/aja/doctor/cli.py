"""
libs/aja-core/aja/doctor/cli.py
===============================
CLI rendering for `aja doctor` command using Rich.
"""
from rich.console import Console
from rich.table import Table
from rich.box import ROUNDED
from aja.doctor.checks import run_all_checks

def doctor_command(console: Console = None) -> None:
    """Execute preflight doctor checks and display a rich formatted table."""
    if console is None:
        console = Console()

    report = run_all_checks()
    table = Table(
        title="🏥 AJA Preflight System Doctor",
        box=ROUNDED,
        border_style="cyan",
        title_style="bold cyan",
    )
    table.add_column("Subsystem", style="cyan", width=22)
    table.add_column("Path / Identifier", style="white", min_width=35)
    table.add_column("Status", justify="center", width=12)

    for key, info in report.items():
        if info.get("access_denied"):
            status_str = "[bold red]! ACCESS DENIED[/]"
        elif info.get("status"):
            status_str = "[bold green]✔ OK[/]"
        else:
            status_str = "[bold yellow]! UNCONFIGURED[/]"
        target = info.get("path") or info.get("model") or "N/A"
        table.add_row(key, target, status_str)

    console.print(table)
