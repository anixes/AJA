"""
AJA CLI Command Registry
========================
Dispatches subcommands to modular command implementations.

Consolidated user-facing surface (17 commands):
    aja            -> interactive TUI (TTY) or chat REPL
    aja tui        -> force full-screen Textual TUI
    aja chat       -> force terminal REPL mode
    aja serve      -> headless 24/7 daemon (gateway + cron + autonomy)
    aja run        -> one-shot mission
    aja doctor     -> diagnostics
    aja setup      -> configuration wizard
    aja status     -> system status
    aja eval       -> evaluation framework
    aja briefing   -> daily morning/evening briefings
    aja healthcheck -> lightweight container liveness probe
    aja models     -> select and persist active model
    aja local      -> discover and manage local LLM backends
    aja index-vault -> index Obsidian vault notes into vector memory
    aja reindex-embeddings -> rebuild stored vector embeddings
    aja mcp        -> manage external MCP servers and tools
    aja acp        -> run Agent Client Protocol (ACP) stdio server
Plus hidden helpers: exec, pickup (internal baton resume).
"""

import sys
from typing import List, Callable, Dict, Optional
from aja.interface.modern import print_error, print_info


# Legacy command -> (replacement hint, target behavior)
_MIGRATION_HINTS: Dict[str, str] = {
    "ws": "use 'aja serve' (workspace scheduling now runs inside the serve daemon)",
    "workspace": "use 'aja serve'",
    "workspaces": "use 'aja serve'",
    "live": "use 'aja' (default full-screen TUI) or 'aja chat' (lightweight REPL)",
    "ui": "use 'aja' (default full-screen TUI) or 'aja chat' (lightweight REPL)",
    "direct": "use 'aja chat'",
    "daemon": "use 'aja serve'",
    "rebuild-projections": "use 'aja doctor' (projections verified as part of diagnostics)",
}

_ALIASES: Dict[str, str] = {
    "ws": "serve",
    "workspace": "serve",
    "workspaces": "serve",
    "live": "chat",
    "ui": "tui",
    "direct": "chat",
    "daemon": "serve",
    "repl": "chat",
}


def _launch_tui():
    """Launches the modern OpenCode-parity Textual desktop TUI app."""
    from aja.interface.tui_app import run_tui_app

    run_tui_app()


def _launch_repl():
    """Boots background components then launches the new streaming TerminalREPL."""
    import asyncio
    import os
    import subprocess

    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
    gateway_proc = None
    worker_proc = None

    if token:
        from aja.runtime.single_instance import is_running

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0

        if not is_running("gateway"):
            gateway_proc = subprocess.Popen(
                [sys.executable, "-m", "aja.gateway.server"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        else:
            print("[*] AJA Gateway already running — attaching without spawning a duplicate.")

        if not is_running("worker"):
            worker_proc = subprocess.Popen(
                [sys.executable, "-m", "aja.runtime.autonomous_loop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )

    try:
        from aja.interface.repl import TerminalREPL

        repl = TerminalREPL()
        asyncio.run(repl.run())
    except KeyboardInterrupt:
        pass
    finally:
        import contextlib

        for proc in (gateway_proc, worker_proc):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:  # best-effort: never block REPL exit on teardown
                    with contextlib.suppress(Exception):
                        proc.kill()


def _cmd_healthcheck(args: List[str]):
    """Lightweight liveness probe (no LanceDB opens) — safe as a container healthcheck."""
    import sys

    quick = "--quick" in args
    try:
        from aja.utils.startup_checks import (
            run_startup_checks,
            format_startup_checks,
            check_data_dir_writable,
        )

        results = []
        if not quick:
            results.append(check_data_dir_writable())
            results.extend(run_startup_checks())
        else:
            results.append(check_data_dir_writable())

        failed = format_startup_checks(results)
        sys.exit(1 if failed else 0)
    except SystemExit:
        raise
    except Exception as e:  # fail loudly: a broken probe must not report healthy
        print_error(f"healthcheck failed: {e}")
        sys.exit(2)


class CommandRegistry:
    """
    Central dispatch registry for AJA CLI subcommands.
    """

    def __init__(self):
        self._handlers: Dict[str, Callable] = {}

    def register(self, name: str, handler: Callable):
        self._handlers[name.lower()] = handler

    def _resolve(self, cmd: str) -> str:
        return _ALIASES.get(cmd, cmd)

    def _migration_notice(self, original: str):
        hint = _MIGRATION_HINTS.get(original)
        if hint:
            print_info(f"'aja {original}' is deprecated: {hint}.")

    def dispatch(self, args: List[str], agent_mode: bool = False):
        if not args:
            if sys.stdout.isatty() and not agent_mode and "--repl" not in sys.argv:
                _launch_tui()
            else:
                _launch_repl()
            return

        raw_cmd = args[0].lower()
        cmd = self._resolve(raw_cmd)

        # Surface deprecation hints for legacy names once, before dispatch.
        if raw_cmd in _MIGRATION_HINTS and raw_cmd != cmd:
            self._migration_notice(raw_cmd)

        if cmd in ("help", "--help", "-h"):
            from aja.cli.commands.help_cmd import show_help

            show_help(agent_mode=agent_mode)
            return

        # NOTE: self._handlers is registration-only API compat; dispatch is
        # intentionally explicit below so per-command flag parsing stays exact.
        if cmd == "run":
            from aja.cli.commands.run import cmd_run

            bg = "--bg" in args
            dry_run = "--dry-run" in args
            swarm = "--swarm" in args
            no_plan = "--no-plan" in args

            model: Optional[str] = None
            filtered_args: List[str] = []
            i = 1
            while i < len(args):
                arg = args[i]
                if arg in ("--bg", "--dry-run", "--swarm", "--no-plan"):
                    i += 1
                    continue
                elif arg.startswith("--model=") or arg.startswith("-m="):
                    model = arg.split("=", 1)[1].strip()
                    i += 1
                    continue
                elif arg in ("--model", "-m"):
                    if i + 1 < len(args):
                        model = args[i + 1].strip()
                        i += 2
                        continue
                    else:
                        print_error(f"Flag '{arg}' requires a model identifier (e.g. 'copilot:gpt-4o-mini', 'google:gemini-2.5-flash').")
                        sys.exit(2)
                else:
                    filtered_args.append(arg)
                    i += 1

            if model:
                from aja.llm import KNOWN_PROVIDERS, resolve_provider_model
                try:
                    resolve_provider_model(model, "hybrid", "", "")
                except ValueError as e:
                    print_error(f"Invalid model override '{model}': {e}")
                    print_error(f"Registered providers are: {', '.join(sorted(KNOWN_PROVIDERS))}")
                    sys.exit(2)

            objective = " ".join(filtered_args)
            cmd_run(
                objective,
                background=bg,
                dry_run=dry_run,
                swarm=swarm,
                no_plan=no_plan,
                model=model,
            )

        elif cmd == "tui":
            _launch_tui()

        elif cmd == "chat":
            _launch_repl()

        elif cmd == "status":
            from aja.cli.commands.status import cmd_status

            cmd_status(agent_mode=agent_mode)

        elif cmd == "setup":
            from aja.cli.commands.setup import cmd_setup

            cmd_setup()

        elif cmd == "doctor":
            from aja.cli.commands.doctor import cmd_doctor

            ci_mode = "--ci" in args
            fix_mode = "--fix" in args
            cmd_doctor(ci_mode=ci_mode, agent_mode=agent_mode, fix_mode=fix_mode)

        elif cmd == "healthcheck":
            _cmd_healthcheck(args[1:])

        elif cmd == "mcp":
            from aja.cli.commands.mcp_cmd import cmd_mcp

            cmd_mcp(args[1:])

        elif cmd == "briefing":
            from aja.cli.commands.briefing_cmd import cmd_briefing

            cmd_briefing(args[1:], agent_mode=agent_mode)

        elif cmd == "acp":
            from aja.cli.commands.acp_cmd import cmd_acp

            cmd_acp(args[1:])

        elif cmd == "local":
            from aja.cli.commands.local_cmd import cmd_local

            cmd_local(" ".join(args[1:]))

        elif cmd == "models":
            from aja.cli.commands.models import handle_models_command

            handle_models_command(" ".join(args[1:]))

        elif cmd == "exec":
            # Hidden helper (not part of the consolidated user surface).
            from aja.cli.commands.exec_cmd import cmd_exec

            cmd_exec(args[1:])

        elif cmd == "serve":
            from aja.cli.commands.serve_cmd import cmd_serve

            cmd_serve(args[1:])

        elif cmd == "eval":
            from aja.cli.commands.eval_cmd import cmd_eval

            mode: Optional[str] = None
            case: Optional[str] = None
            mission_id: Optional[str] = None
            baseline: Optional[str] = None
            session_id: Optional[str] = None
            positionals: List[str] = []

            i = 1
            while i < len(args):
                arg = args[i]
                if arg.startswith(("--mode=", "--mission=", "--baseline=", "--session=")):
                    flag, val = arg.split("=", 1)
                    val = val.strip()
                    if not val:
                        print_error(f"Flag '{flag}' requires a value.")
                        sys.exit(2)
                    if flag == "--mode":
                        mode = val
                    elif flag == "--mission":
                        mission_id = val
                    elif flag == "--baseline":
                        baseline = val
                    elif flag == "--session":
                        session_id = val
                    i += 1
                elif arg in ("--mode", "--mission", "--baseline", "--session"):
                    if i + 1 >= len(args) or args[i + 1].startswith("--") or not args[i + 1].strip():
                        print_error(f"Flag '{arg}' requires a value.")
                        sys.exit(2)
                    val = args[i + 1].strip()
                    if arg == "--mode":
                        mode = val
                    elif arg == "--mission":
                        mission_id = val
                    elif arg == "--baseline":
                        baseline = val
                    elif arg == "--session":
                        session_id = val
                    i += 2
                elif not arg.startswith("--"):
                    positionals.append(arg)
                    i += 1
                else:
                    i += 1

            # Explicit subcommand handling: `aja eval run|gate|list ...`
            if positionals and positionals[0].lower() in ("run", "gate", "list"):
                if mode is None:
                    mode = positionals[0].lower()
                positionals = positionals[1:]
            if positionals:
                case = positionals[0]

            if mode == "gate" or (mode is None and baseline):
                cmd_eval(mode="gate", baseline=baseline)
            elif mode == "list" or (
                mode is None and not case and not mission_id and not session_id
            ):
                cmd_eval(mode="list")
            else:
                cmd_eval(
                    mode="run",
                    case=case,
                    mission_id=mission_id,
                    session_id=session_id,
                )

        elif cmd == "pickup":
            # Internal-only: kept functional for fleet baton handover, hidden from help.
            from aja.cli.commands.pickup import cmd_pickup

            if len(args) < 2:
                print_error("Usage: aja pickup <code>")
            else:
                cmd_pickup(args[1])

        elif cmd == "index-vault":
            from aja.cli.commands.index_vault import cmd_index_vault

            cmd_index_vault(args[1:])

        elif cmd == "reindex-embeddings":
            from aja.cli.commands.reindex_embeddings import cmd_reindex_embeddings

            cmd_reindex_embeddings(args[1:])

        elif cmd == "rebuild-projections":
            # Deprecated: projections verification lives under `aja doctor`.
            self._migration_notice("rebuild-projections")
            from aja.cli.commands.projections import cmd_rebuild_projections

            cmd_rebuild_projections()

        else:
            from aja.cli.commands.help_cmd import show_help

            print_error(f"Unknown command: '{raw_cmd}'")
            show_help(agent_mode=agent_mode)
            sys.exit(2)


# Global singleton registry instance
registry = CommandRegistry()
