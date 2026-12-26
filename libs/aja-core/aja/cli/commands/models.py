"""
AJA CLI Command: models
=======================
Interactive Copilot model selector for Swarm Planner / Single Agent Worker.
"""

import logging
import sys
from typing import TYPE_CHECKING, Optional

from rich.prompt import Prompt

from aja.config import AJA_PLANNER_MODEL, AJA_WORKER_MODEL, CONFIG_PATH, DATA_DIR
from aja.interface.tui_widgets.model_catalog import CURATED_MODELS, persist_active_model

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from rich.console import Console


def handle_models_command(args: str = "", console: Optional["Console"] = None) -> None:
    """Select and persist new planner/worker models, interactively or via args."""
    if console is None:
        from aja.interface.modern import console  # type: ignore[no-redef]

    if args.strip():
        parts = args.split()
        p_model = parts[0]
    else:
        if not (sys.stdin is not None and sys.stdin.isatty()):
            console.print(
                "[yellow]Interactive model selection requires a TTY.[/yellow] "
                "Specify a model directly, e.g.: [bold]aja models copilot:gpt-4.1[/bold]"
            )
            console.print("[bold]Curated models:[/bold]")
            for mid, desc in CURATED_MODELS:
                console.print(f"  - {mid} ({desc})")
            return
        console.print(
            f"\n[bold cyan]Engine: Swarm Agents (Planner):[/] {AJA_PLANNER_MODEL}"
        )
        console.print(
            f"[bold cyan]Engine: Single Agent (Worker):[/] {AJA_WORKER_MODEL}"
        )
        choices_map = {str(idx): mid for idx, (mid, _) in enumerate(CURATED_MODELS, start=1)}
        local_idx = str(len(CURATED_MODELS) + 1)
        custom_idx = str(len(CURATED_MODELS) + 2)
        cancel_idx = str(len(CURATED_MODELS) + 3)
        choices_map[local_idx] = "Local Models (Scan Ollama, llama.cpp, LM Studio)"
        choices_map[custom_idx] = "Custom / Type your own"
        choices_map[cancel_idx] = "Cancel"

        console.print("[bold]Select new models:[/bold]")
        for k, v in choices_map.items():
            console.print(f"  {k}) {v}")

        p_choice = Prompt.ask(
            "\nSelect [bold cyan]Active Model[/] option",
            choices=list(choices_map.keys()),
            default=cancel_idx,
        )

        if p_choice == cancel_idx:
            return
        elif p_choice == local_idx:
            from aja.cli.commands.local_cmd import cmd_local

            cmd_local(console=console)
            return
        elif p_choice == custom_idx:
            p_model = Prompt.ask("Enter model (e.g. copilot:gpt-4o)")
        else:
            p_model = choices_map[p_choice]

    p_model = p_model.strip()
    if not p_model:
        console.print("[yellow]Model name cannot be empty; keeping current model.[/yellow]")
        return
    if ":" in p_model and not p_model.split(":", 1)[1].strip():
        console.print(
            f"[red]Invalid model '{p_model}': model name after ':' cannot be empty.[/red]"
        )
        return
    from aja.llm import KNOWN_PROVIDERS, resolve_provider_model

    try:
        resolve_provider_model(p_model, "hybrid", "", "")
    except ValueError as e:
        console.print(f"[red]Invalid model '{p_model}': {e}[/red]")
        console.print(
            f"[dim]Registered providers are: {', '.join(sorted(KNOWN_PROVIDERS))}[/dim]"
        )
        return

    persist_active_model(p_model, config_path=CONFIG_PATH, data_dir=DATA_DIR)

    console.print("[green]✔ Successfully updated models![/green]")
    console.print(f"[bold cyan]Engine: Active Model:[/] {p_model}")
