"""
AJA Serve Entrypoint
====================
Single-process composition of the three long-running AJA surfaces:

* Gateway adapters (Telegram/Discord/Slack)   -> aja.gateway.server.run_gateway
* Autonomy goals + heartbeats                 -> aja.runtime.autonomous_loop.main_loop
* Persisted cron scheduler tick loop          -> aja.scheduler.cron_scheduler.CronScheduler

All components share ONE process because the EventBus is an in-process
module singleton. A single stop event (fed by SIGTERM/SIGINT) tears every
child down gracefully.
"""

import asyncio
import logging
import signal
import threading
from pathlib import Path
from typing import Optional, Set

from aja.gateway.server import run_gateway
from aja.runtime.autonomous_loop import main_loop
from aja.scheduler.cron_scheduler import CronScheduler
import contextlib

logger = logging.getLogger(__name__)

# Grace period before the first background maintenance pass so startup I/O
# (gateway, scheduler, autonomy, MCP, web bridge) completes uncontested and
# short-lived runs stop cleanly without kicking off compaction/reflection.
_MAINTENANCE_STARTUP_DELAY_SECONDS = 30.0


def _install_signal_handlers(stop_event: asyncio.Event):
    """Route SIGTERM/SIGINT into ``stop_event``.

    Prefers ``loop.add_signal_handler`` (POSIX); falls back to
    ``signal.signal`` on Windows Proactor where add_signal_handler raises
    NotImplementedError. Both registrations are best-effort.

    The stop event is always set via ``loop.call_soon_threadsafe`` so the
    wakeup happens on the loop's thread even if the handler is ever invoked
    from another thread.

    Windows caveat: external SIGTERM delivery does not exist on win32 — only
    in-process signals (SIGINT/SIGBREAK via Ctrl+C/Ctrl+Break) reach these
    handlers, and ``docker stop`` on Windows containers will not deliver
    SIGTERM here. Graceful teardown on Windows therefore relies on
    KeyboardInterrupt or the stop-event plumbing (e.g. the Docker healthcheck /
    stop-event side channel), not OS signals.
    """
    loop = asyncio.get_running_loop()
    _restorers = []

    def _handle() -> None:
        logger.info("Shutdown signal received - stopping AJA serve...")
        # Always wake the loop from its own thread: safe if the handler is
        # installed or invoked from a non-loop thread.
        loop.call_soon_threadsafe(stop_event.set)

    def _cleanup() -> None:
        import contextlib

        for sig, previous in _restorers:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError, OSError):
                loop.remove_signal_handler(sig)
            if previous is not None:
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, previous)

    registered_any = False
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous = signal.getsignal(sig)
            loop.add_signal_handler(sig, _handle)
            _restorers.append((sig, previous))
            registered_any = True
        except (NotImplementedError, RuntimeError, AttributeError):
            try:
                previous = signal.getsignal(sig)
                signal.signal(sig, lambda *_: _handle())
                _restorers.append((sig, previous))
                registered_any = True
            except (ValueError, OSError):
                logger.debug("Could not register handler for %s", sig)
    if not registered_any:
        logger.warning("No signal handlers installed; rely on KeyboardInterrupt to stop.")
    return _cleanup


async def serve(
    host_stop_event: Optional[asyncio.Event] = None,
    *,
    bridge_host: Optional[str] = None,
    bridge_port: Optional[int] = None,
) -> None:
    """Run gateway + autonomy loop + cron scheduler until ``host_stop_event``
    is set (or a shutdown signal arrives).

    Cancellation propagates: whichever completes first (external stop event,
    signal-driven stop, or an unexpected child crash) tears down all others.
    """
    stop_event = host_stop_event if host_stop_event is not None else asyncio.Event()
    if bridge_port is not None:
        bridge_port = int(bridge_port)
        if not (1 <= bridge_port <= 65535):
            raise ValueError(
                f"Invalid bridge_port {bridge_port}: must be between 1 and 65535."
            )
    if bridge_host is not None:
        from aja.api.bridge import API_TOKEN, DEFAULT_API_TOKEN, is_loopback_host

        if not is_loopback_host(bridge_host) and API_TOKEN == DEFAULT_API_TOKEN:
            raise SystemExit(
                "Refusing to bind the AJA bridge to a non-loopback address with the "
                "default API token. Set AJA_API_TOKEN explicitly (or drop "
                "AJA_BRIDGE_HOST to bind 127.0.0.1 for local development)."
            )
    restore_signals = _install_signal_handlers(stop_event)

    gateway_task = asyncio.create_task(run_gateway(), name="aja-serve-gateway")
    autonomy_task = asyncio.create_task(main_loop(stop_event), name="aja-serve-autonomy")

    scheduler = CronScheduler()
    try:
        from aja.assistant import register_briefing_jobs

        register_briefing_jobs(scheduler)
    except Exception as exc:  # best-effort: missing calendar deps must not kill serving
        logger.warning("Briefing job registration skipped: %s", exc)
    scheduler.start()

    # File watcher service (optional — requires watchdog + config rules)
    file_watcher = None
    shared_core = None
    try:
        from aja.config import CONFIG

        fw_rules = getattr(getattr(CONFIG, "file_watchers", None), "rules", [])
        if fw_rules:
            from aja.core.conversation import ConversationCore
            from aja.interface.tui_widgets.sessions import FileSessionStore
            from aja.llm import get_gateway_for_model, resolve_active_model_string
            from aja.orchestration.tools.executor import ToolExecutor
            from aja.orchestration.tools.native import NativeToolRegistry
            from aja.automation.file_watcher import FileWatcherService, FileWatcherRule

            gw, _ = get_gateway_for_model(resolve_active_model_string())
            shared_core = ConversationCore(
                gateway=gw,
                tools_registry=NativeToolRegistry(),
                executor=ToolExecutor(),
                sessions=FileSessionStore(),
                loop_overrides={"settings": CONFIG.swarm_settings},
            )
            rules = [
                FileWatcherRule(
                    path=r.path,
                    patterns=r.patterns,
                    goal=r.goal,
                    recursive=r.recursive,
                    debounce_seconds=r.debounce_seconds,
                    enabled=r.enabled,
                )
                for r in fw_rules
            ]
            file_watcher = FileWatcherService(rules=rules, core=shared_core)
            file_watcher.start()
            logger.info("File watcher service started with %d rules.", len(rules))
    except Exception as exc:
        logger.warning("File watcher startup skipped: %s", exc)

    # Register workflow schedules from DATA_DIR/workflows/
    try:
        from aja.config import DATA_DIR

        workflows_dir = DATA_DIR / "workflows"
        if workflows_dir.is_dir():
            import json
            from aja.automation.workflow import load_workflows

            existing_workflows: Set[str] = set()
            store = getattr(scheduler, "store", None)
            if store is not None and hasattr(store, "list_tasks"):
                for t in store.list_tasks(
                    statuses=["scheduled", "scheduled_paused"],
                    limit=10000,
                ):
                    if t.get("owner") != "scheduler":
                        continue
                    try:
                        meta = json.loads(t.get("metadata_json") or "{}")
                    except (TypeError, ValueError):
                        continue
                    if isinstance(meta, dict) and meta.get("workflow_name"):
                        existing_workflows.add(str(meta["workflow_name"]))

            workflows = load_workflows(workflows_dir)
            for wf in workflows:
                if wf.schedule and wf.name not in existing_workflows:
                    scheduler.add_job(
                        goal=f"[workflow] {wf.name}: {wf.description}",
                        schedule_expr=wf.schedule,
                        workflow_name=wf.name,
                    )
                    existing_workflows.add(wf.name)
                    logger.info("Registered workflow schedule: %s (%s)", wf.name, wf.schedule)
    except Exception as exc:
        logger.warning("Workflow schedule registration skipped: %s", exc)

    stop_waiter = asyncio.create_task(stop_event.wait(), name="aja-serve-stop-waiter")
    children: Set[asyncio.Task] = {gateway_task, autonomy_task}

    # Web Dashboard & API Bridge Server
    bridge_server = None
    bridge_task: Optional[asyncio.Task] = None
    try:
        import uvicorn
        from aja.api.app_context import get_app_context
        from aja.api.bridge import (
            API_TOKEN,
            DEFAULT_API_TOKEN,
            app as bridge_app,
            is_loopback_host,
            resolve_bridge_bind,
        )
        import os

        if shared_core is not None:
            bridge_app.state.core = shared_core
        os.environ["AJA_BRIDGE_BACKGROUND_DISABLED"] = "1"
        os.environ["AJA_BRIDGE_PUSH_BUS_ENABLED"] = "1"
        if bridge_host is not None:
            b_host = bridge_host
            b_port = (
                bridge_port
                if bridge_port is not None
                else int(os.getenv("AJA_BRIDGE_PORT", "8000"))
            )
        else:
            b_host, b_port = resolve_bridge_bind()
            if bridge_port is not None:
                b_port = bridge_port
        if not is_loopback_host(b_host) and API_TOKEN == DEFAULT_API_TOKEN:
            raise SystemExit(
                "Refusing to bind the AJA bridge to a non-loopback address with the "
                "default API token. Set AJA_API_TOKEN explicitly (or drop "
                "AJA_BRIDGE_HOST to bind 127.0.0.1 for local development)."
            )
        ctx = get_app_context()
        uv_config = uvicorn.Config(
            bridge_app,
            host=b_host,
            port=b_port,
            log_level="warning",
            access_log=False,
            proxy_headers=True,
            forwarded_allow_ips=ctx.proxy_forwarded_allow_ips,
        )
        bridge_server = uvicorn.Server(uv_config)
        bridge_task = asyncio.create_task(bridge_server.serve(), name="aja-serve-bridge")
        children.add(bridge_task)
        print(f"[*] AJA Web Dashboard & API Bridge: http://{b_host}:{b_port}/app")
    except Exception as exc:
        logger.warning("AJA Web Dashboard startup skipped: %s", exc)

    print("[*] AJA serving: gateway + scheduler + autonomy + web dashboard")

    # Managed maintenance daemon thread (bridge background thread is disabled under aja serve)
    maint_stop = threading.Event()
    maint_thread: Optional[threading.Thread] = None
    try:
        from aja.utils.maintenance import run_maintenance

        def _run_maintenance_after_grace() -> None:
            if _MAINTENANCE_STARTUP_DELAY_SECONDS > 0 and maint_stop.wait(
                timeout=_MAINTENANCE_STARTUP_DELAY_SECONDS
            ):
                return
            run_maintenance(stop_event=maint_stop)

        maint_thread = threading.Thread(
            target=_run_maintenance_after_grace,
            daemon=True,
            name="aja-serve-maintenance",
        )
        maint_thread.start()
    except Exception as exc:
        logger.warning("Maintenance service startup skipped: %s", exc)

    # Periodic Google Calendar graph sync (only when configured and enabled)
    calendar_sync_task = None
    try:
        from aja.config import CONFIG

        gcal_cfg = getattr(CONFIG, "google_calendar", None)
        if gcal_cfg is not None and getattr(gcal_cfg, "enabled", False):
            interval_seconds = max(60.0, float(getattr(gcal_cfg, "sync_interval_minutes", 60)) * 60.0)
            calendar_ids = list(getattr(gcal_cfg, "calendar_ids", None) or ["primary"])

            async def _calendar_sync_loop() -> None:
                from aja.calendar.graph_sync import sync_to_graph

                warned_unavailable = False
                while not stop_event.is_set():
                    try:
                        await asyncio.to_thread(sync_to_graph, calendar_ids=calendar_ids)
                        warned_unavailable = False
                    except (ImportError, RuntimeError) as exc:
                        if not warned_unavailable:
                            logger.info("Google Calendar sync skipped: %s", exc)
                            warned_unavailable = True
                    except Exception as exc:
                        logger.warning("Google Calendar sync failed: %s", exc)
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
                    except asyncio.TimeoutError:
                        continue

            calendar_sync_task = asyncio.create_task(_calendar_sync_loop(), name="aja-serve-calendar-sync")
            logger.info(
                "Google Calendar periodic sync started (interval=%sm, calendars=%s).",
                getattr(gcal_cfg, "sync_interval_minutes", 60),
                calendar_ids,
            )
    except Exception as exc:
        logger.warning("Google Calendar sync startup skipped: %s", exc)

    mcp_boot_task = None
    try:
        from aja.api.mcp_client import ensure_mcp_booted

        mcp_boot_task = asyncio.create_task(ensure_mcp_booted(), name="aja-serve-mcp-boot")
    except Exception as exc:
        logger.warning("MCP startup skipped: %s", exc)

    try:
        await asyncio.wait(
            {stop_waiter, *children},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        restore_signals()
        stop_waiter.cancel()
        maint_stop.set()
        if maint_thread is not None and maint_thread.is_alive():
            maint_thread.join(timeout=2.0)
        if calendar_sync_task is not None and not calendar_sync_task.done():
            calendar_sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await calendar_sync_task
        if mcp_boot_task is not None and not mcp_boot_task.done():
            mcp_boot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await mcp_boot_task
        if bridge_server is not None:
            bridge_server.should_exit = True
            if bridge_task is not None and not bridge_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(bridge_task), timeout=5.0)
                except asyncio.TimeoutError:
                    logger.warning(
                        "Bridge server did not exit gracefully within 5s; cancelling."
                    )
                except (asyncio.CancelledError, Exception) as exc:
                    logger.debug(
                        "Bridge server exited during graceful shutdown wait: %s", exc
                    )
        if file_watcher is not None:
            file_watcher.stop()
        for task in children:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*children, stop_waiter, return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException) and not isinstance(
                r, (asyncio.CancelledError, KeyboardInterrupt)
            ):
                logger.error("Serve component failed during shutdown: %r", r)
        if shared_core is not None and callable(
            getattr(shared_core, "flush_vector_indexing", None)
        ):
            try:
                await asyncio.wait_for(shared_core.flush_vector_indexing(), timeout=5.0)
            except Exception as exc:
                logger.debug("flush_vector_indexing during serve shutdown failed: %s", exc)
        try:
            from aja.api.mcp_client import get_default_mcp_manager

            mgr = get_default_mcp_manager()
            if (
                mgr.sessions
                or mgr.stacks
                or getattr(mgr, "_owners", None)
                or getattr(mgr, "tools", None)
            ):
                await asyncio.wait_for(mgr.disconnect_all(), timeout=5.0)
        except Exception as exc:
            logger.debug("MCP disconnect during shutdown failed: %s", exc)
        await scheduler.stop_async()
        print("[*] AJA serve stopped cleanly.")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve())
