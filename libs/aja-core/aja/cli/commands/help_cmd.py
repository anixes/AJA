"""
AJA CLI Command: help
=====================
Displays the AJA Command Suite overview.
"""

import json
from pathlib import Path
from aja.config import PROJECT_ROOT
from aja.interface.modern import console


def parse_frontmatter_meta(file_path: Path) -> dict:
    if not file_path.exists():
        return {}
    try:
        content = file_path.read_text(encoding="utf-8")
        import re

        match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
        if match:
            metadata = {}
            for line in match.group(1).split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    metadata[k.strip()] = v.strip().strip('"').strip("'")
            return metadata
    except Exception:
        pass
    return {}


def show_help(agent_mode: bool = False):
    """Displays the AJA Command Suite."""
    if agent_mode:
        rules = []
        skills = []

        brief_text = "AJA Orchestration Engine"
        brief_path = PROJECT_ROOT / "agent" / "brief.md"
        if brief_path.exists():
            brief_text = brief_path.read_text(encoding="utf-8").strip()

        rules_dir = PROJECT_ROOT / "agent" / "rules"
        if rules_dir.exists():
            for p in rules_dir.glob("*.md"):
                meta = parse_frontmatter_meta(p)
                rules.append(
                    {
                        "name": meta.get("name", p.stem),
                        "description": meta.get(
                            "description", "AJA trigger/workflow constraint rules file."
                        ),
                    }
                )

        skills_dir = PROJECT_ROOT / "agent" / "skills"
        if skills_dir.exists():
            for p in skills_dir.glob("*.md"):
                meta = parse_frontmatter_meta(p)
                skills.append(
                    {
                        "name": meta.get("name", p.stem),
                        "description": meta.get(
                            "description", "AJA extended skills documentation."
                        ),
                    }
                )

        help_json = {
            "help": brief_text,
            "commands": [
                {
                    "name": "run",
                    "description": "Start an autonomous mission with the given objective.",
                    "parameters": [
                        {"name": "<objective>", "type": "string", "required": True},
                        {
                            "name": "--dry-run",
                            "type": "boolean",
                            "required": False,
                            "description": "Run simulation without making mutations",
                        },
                        {
                            "name": "--bg",
                            "type": "boolean",
                            "required": False,
                            "description": "Run in background process group",
                        },
                        {
                            "name": "--swarm",
                            "type": "boolean",
                            "required": False,
                            "description": "Run mission with multi-agent swarm coordination",
                        },
                        {
                            "name": "--no-plan",
                            "type": "boolean",
                            "required": False,
                            "description": "Skip HTN planning phase and execute directly",
                        },
                        {
                            "name": "--model",
                            "type": "string",
                            "required": False,
                            "description": "Override the active model for this run (alias: -m)",
                        },
                    ],
                },
                {
                    "name": "chat",
                    "description": "Launch the interactive conversational assistant loop.",
                },
                {
                    "name": "status",
                    "description": "Show active swarm health, batons, and pending tasks.",
                },
                {
                    "name": "doctor",
                    "description": "Run environment readiness and diagnostics checks.",
                    "parameters": [
                        {
                            "name": "--ci",
                            "type": "boolean",
                            "required": False,
                            "description": "Non-interactive CI mode; exit non-zero on failure",
                        },
                        {
                            "name": "--fix",
                            "type": "boolean",
                            "required": False,
                            "description": "Attempt automatic remediation for fixable checks",
                        },
                    ],
                },
                {
                    "name": "serve",
                    "description": "Run the headless 24/7 daemon (gateway + cron + autonomy).",
                },
                {
                    "name": "briefing",
                    "description": "Manage ambient morning/evening daily briefings (status, enable, disable, now).",
                },
                {
                    "name": "eval",
                    "description": "Evaluation framework: run a case or gate against a baseline.",
                },
                {
                    "name": "setup",
                    "description": "Run the interactive configuration wizard.",
                },
                {
                    "name": "healthcheck",
                    "description": "Lightweight liveness probe; exits non-zero on failure.",
                    "parameters": [
                        {
                            "name": "--quick",
                            "type": "boolean",
                            "required": False,
                            "description": "Minimal in-memory checks only",
                        }
                    ],
                },
                {
                    "name": "models",
                    "description": "Select and persist the active planner/worker model.",
                },
                {
                    "name": "local",
                    "description": "Discover and manage local LLM backends (Ollama, llama.cpp, LM Studio).",
                },
                {
                    "name": "tui",
                    "description": "Force launch the full-screen Textual TUI.",
                },
                {
                    "name": "mcp",
                    "description": "Manage external MCP servers and tools (list, tools, test, install, remove, reload).",
                },
                {
                    "name": "acp",
                    "description": "Run the Agent Client Protocol (ACP) stdio server.",
                },
                {
                    "name": "exec",
                    "description": "Execute a one-shot helper command.",
                },
                {
                    "name": "index-vault",
                    "description": "Index Obsidian vault notes into the vector memory store.",
                },
                {
                    "name": "reindex-embeddings",
                    "description": "Rebuild stored vector embeddings for the active embedding model.",
                },
            ],
            "rules": rules
            if rules
            else [
                {
                    "name": "trigger",
                    "description": "When should an agent use this tool",
                },
                {"name": "workflow", "description": "Step-by-step usage flow"},
                {"name": "writeback", "description": "How to write feedback back"},
            ],
            "skills": skills
            if skills
            else [
                {
                    "name": "getting-started",
                    "description": "Technical onboarding guide to write durable activities",
                }
            ],
        }
        print(json.dumps(help_json, indent=2), flush=True)
        return

    from rich.panel import Panel

    help_text = """
[bold cyan]Daily Use[/]
[green]aja[/]                  → Full-screen Textual TUI (default on TTY)
[green]tui[/]                  → Force full-screen Textual TUI
[green]chat[/]                 → Lightweight streaming REPL (SSH / pipes / minimal terminals)
[green]serve[/]              → Headless 24/7 daemon (gateway + cron + autonomy)
[green]run[/] <objective> [--dry-run] [--bg] [--swarm] [--no-plan] [--model|-m <id>] → One-shot autonomous mission

[bold cyan]System & Ops[/]
[yellow]doctor[/] [--ci] [--fix] → Diagnostics (incl. projection verification & auto-fix)
[yellow]setup[/]              → Configuration wizard
[yellow]status[/]             → System status (missions, workers, batons)
[yellow]eval[/] <case>        → Evaluation framework (`--mode=list`, `--baseline=<f>` gate)
[yellow]briefing[/] <subcmd>  → Manage daily briefings (`status`, `enable`, `disable`, `now`)
[yellow]healthcheck[/] [--quick] → Lightweight liveness probe (container-safe)

[bold cyan]Models & Indexing[/]
[green]models[/] \\[model]    → Select and persist the active model
[green]local[/] \\[subcmd]    → Discover and manage local models (Ollama, llama.cpp, LM Studio)
[yellow]index-vault[/]        → Index Obsidian vault notes into vector memory
[yellow]reindex-embeddings[/] → Rebuild stored embeddings for the active model

[dim]Also available: mcp (MCP server tools), acp (ACP stdio server), exec (helper), pickup <code> (internal baton resume).[/]

[dim bold]Migrations (removed aliases):[/]
[dim]  ws / daemon → aja serve · direct → aja chat[/dim]
[dim]  live / ui → aja (full-screen TUI) · rebuild-projections → aja doctor[/dim]
    """
    console.print(Panel(help_text, title="AJA Command Suite", border_style="cyan"))
