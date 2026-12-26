"""
AJA CLI Command: mcp
====================
Manage external MCP servers and tools (client mode).
"""

import asyncio
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from aja.interface.modern import console, print_error, print_info, print_success
from aja.utils.redact import redact_secrets

_USAGE = (
    "Usage: aja mcp [list | tools [server_id] | test <server_id> | "
    "install <server_name> | remove <server_id> | reload [server_id]]"
)


def _bridge_base_url() -> str:
    host = os.environ.get("AJA_BRIDGE_HOST", "127.0.0.1")
    raw_port = os.environ.get("AJA_BRIDGE_PORT", "8000").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"Invalid AJA_BRIDGE_PORT '{raw_port}': expected integer port.") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid AJA_BRIDGE_PORT '{raw_port}': must be between 1 and 65535.")
    return f"http://{host}:{port}"


def _bridge_request(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    url = f"{_bridge_base_url()}{path}"
    headers = {"Accept": "application/json"}
    token = os.environ.get("AJA_API_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(body) if body else {}


def _config_display_name() -> str:
    try:
        import aja.config

        return aja.config.CONFIG_PATH.name or "aja.json"
    except Exception:
        return "aja.json"


def _load_configured_servers():
    from aja.config import load_and_validate_config

    cfg = load_and_validate_config(strict=True)
    return list(getattr(cfg, "mcp_servers", []) or [])


async def _probe_server(server: Any) -> Dict[str, Any]:
    from aja.api.mcp_client import MCPClientManager

    manager = MCPClientManager()
    t0 = time.monotonic()
    try:
        timeout = float(getattr(server, "timeout_s", 30.0) or 30.0)
        await asyncio.wait_for(manager.connect_config(server), timeout=timeout)
        tools = [
            {
                "server_id": t.server_id,
                "name": t.name,
                "registry_name": t.registry_name,
                "description": t.description,
                "permission_scope": t.permission_scope,
            }
            for t in manager.tools.values()
            if t.server_id == server.server_id
        ]
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "tools": tools, "latency_ms": latency_ms, "error": None}
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "tools": [],
            "latency_ms": latency_ms,
            "error": redact_secrets(str(exc)) or exc.__class__.__name__,
        }
    finally:
        await manager.disconnect_all()


def _cmd_list() -> None:
    from aja.api.mcp_client import _redact_url

    servers = _load_configured_servers()
    if not servers:
        print_info(f"No MCP servers configured in {_config_display_name()}. Use 'aja mcp install <name>' to add one.")
        return
    console.print(f"[bold]Configured MCP servers ({len(servers)}):[/bold]")
    for srv in servers:
        state = "enabled" if srv.enabled else "disabled"
        target = srv.command if srv.transport == "stdio" else (_redact_url(srv.url) or "")
        env_keys = sorted(str(k) for k in (getattr(srv, "env", None) or {}))
        env_info = f" env=[{', '.join(env_keys)}]" if env_keys else ""
        scope = srv.permission_scope or f"mcp.{srv.server_id}"
        console.print(
            f"  - [cyan]{srv.server_id}[/cyan] ({srv.transport}, {state}) "
            f"target={target!r} scope={scope} budget={srv.max_token_budget} timeout={srv.timeout_s}s{env_info}"
        )


def _cmd_tools(server_id: Optional[str]) -> None:
    # Prefer live bridge if reachable and authorized.
    if os.environ.get("AJA_API_TOKEN", "").strip():
        query = f"?server_id={urllib.parse.quote(server_id, safe='')}" if server_id else ""
        try:
            _, data = _bridge_request("GET", f"/mcp/tools{query}", timeout=5.0)
            tools = data.get("tools", [])
            if not tools:
                print_info("No MCP tools discovered on running bridge.")
                return
            console.print(f"[bold]Live MCP tools ({len(tools)}):[/bold]")
            for t in tools:
                console.print(
                    f"  - [cyan]{t['registry_name']}[/cyan] (scope={t.get('permission_scope', '')}) "
                    f"{t.get('description', '')}"
                )
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                print_error(
                    "Running aja serve bridge returned HTTP 401. "
                    "Export AJA_API_TOKEN matching the server and retry."
                )
                raise SystemExit(1) from exc
        except (urllib.error.URLError, http.client.InvalidURL, OSError, TimeoutError):
            pass

    servers = _load_configured_servers()
    if server_id:
        targets = [s for s in servers if s.server_id == server_id]
        if not targets:
            print_error(f"MCP server '{server_id}' not found in configuration.")
            raise SystemExit(1)
    else:
        targets = [s for s in servers if s.enabled]

    if not targets:
        print_info("No enabled MCP servers configured.")
        return

    all_tools: List[Dict[str, Any]] = []
    for srv in targets:
        probe = asyncio.run(_probe_server(srv))
        if not probe["ok"]:
            print_error(f"Failed to probe '{srv.server_id}': {probe['error']}")
            continue
        all_tools.extend(probe["tools"])

    if not all_tools:
        print_info("No MCP tools discovered.")
        return
    console.print(f"[bold]Discovered MCP tools ({len(all_tools)}):[/bold]")
    for t in all_tools:
        console.print(
            f"  - [cyan]{t['registry_name']}[/cyan] (scope={t['permission_scope']}) "
            f"{t['description']}"
        )


def _cmd_test(server_id: str) -> None:
    servers = _load_configured_servers()
    srv = next((s for s in servers if s.server_id == server_id), None)
    if srv is None:
        print_error(f"MCP server '{server_id}' not found in configuration.")
        raise SystemExit(1)

    probe = asyncio.run(_probe_server(srv))
    if probe["ok"]:
        print_success(
            f"MCP server '{server_id}' connected in {probe['latency_ms']}ms "
            f"with {len(probe['tools'])} tool(s)."
        )
    else:
        print_error(
            f"MCP server '{server_id}' test failed after {probe['latency_ms']}ms: {probe['error']}"
        )
        raise SystemExit(1)


def _cmd_install(server_name: str) -> None:
    from aja.mcp import get_catalog, install_mcp_server

    install_mcp_server(server_name)
    entry = get_catalog().get(server_name.lower(), {})
    print_success(
        f"Successfully installed and configured MCP server '{server_name}' in {_config_display_name()}."
    )
    if entry.get("env"):
        keys = ", ".join(sorted(entry["env"].keys()))
        print_info(f"Required environment variable(s): {keys}")
    if entry.get("notes"):
        print_info(entry["notes"])


def _cmd_remove(server_id: str) -> None:
    from aja.mcp import remove_mcp_server

    removed = remove_mcp_server(server_id)
    if removed:
        print_success(f"Removed MCP server '{server_id}' from {_config_display_name()}.")
    else:
        print_error(f"MCP server '{server_id}' was not found in {_config_display_name()}.")
        raise SystemExit(1)


def _cmd_reload(server_id: Optional[str]) -> None:
    payload: Dict[str, Any] = {"server_id": server_id} if server_id else {}
    try:
        _, data = _bridge_request("POST", "/mcp/reload", payload=payload, timeout=15.0)
        label = f"'{server_id}'" if server_id else "all MCP servers"
        print_success(
            f"Reloaded {label} on running aja serve bridge ({data.get('tool_count', 0)} tool(s))."
        )
        return
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            print_error(
                "Running aja serve bridge rejected reload with HTTP 401 Unauthorized. "
                "Export AJA_API_TOKEN matching the running server and retry."
            )
            raise SystemExit(1) from exc
        detail = ""
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = body.get("detail", "")
        except Exception:
            pass
        print_error(f"Bridge reload failed (HTTP {exc.code}): {detail or exc.reason}")
        raise SystemExit(1) from exc
    except TimeoutError as exc:
        print_error(
            "Running aja serve bridge timed out while reloading MCP server(s). "
            "Check bridge logs or server timeout_s settings."
        )
        raise SystemExit(1) from exc
    except (urllib.error.URLError, http.client.InvalidURL, OSError) as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            print_error(
                "Running aja serve bridge timed out while reloading MCP server(s). "
                "Check bridge logs or server timeout_s settings."
            )
            raise SystemExit(1) from exc
        print_info(
            "aja serve not running; validated locally — restart or set AJA_API_TOKEN for live reload"
        )
    except ValueError as exc:
        print_error(str(exc))
        raise SystemExit(1) from exc

    servers = _load_configured_servers()
    if server_id:
        srv = next((s for s in servers if s.server_id == server_id), None)
        if srv is None:
            print_error(f"MCP server '{server_id}' not found in configuration.")
            raise SystemExit(1)
        if not srv.enabled:
            print_info(f"MCP server '{server_id}' is disabled in configuration.")
            return
        targets = [srv]
    else:
        targets = [s for s in servers if s.enabled]

    if not targets:
        print_info("Configuration valid; no enabled MCP servers to test.")
        return

    for srv in targets:
        probe = asyncio.run(_probe_server(srv))
        if probe["ok"]:
            print_success(
                f"Validated MCP server '{srv.server_id}' locally ({len(probe['tools'])} tool(s), {probe['latency_ms']}ms)."
            )
        else:
            print_error(
                f"Local validation failed for MCP server '{srv.server_id}': {probe['error']}"
            )
            raise SystemExit(1)


def cmd_mcp(args: List[str]):
    subcmd = args[0].lower() if args else ""
    if not subcmd or subcmd not in ("list", "tools", "test", "install", "remove", "reload"):
        print_error(_USAGE)
        return

    try:
        if subcmd == "list":
            _cmd_list()
        elif subcmd == "tools":
            _cmd_tools(args[1] if len(args) >= 2 else None)
        elif subcmd == "test":
            if len(args) < 2:
                print_error("Usage: aja mcp test <server_id>")
                return
            _cmd_test(args[1])
        elif subcmd == "install":
            if len(args) < 2:
                print_error("Usage: aja mcp install <server_name>")
                return
            _cmd_install(args[1])
        elif subcmd == "remove":
            if len(args) < 2:
                print_error("Usage: aja mcp remove <server_id>")
                return
            _cmd_remove(args[1])
        elif subcmd == "reload":
            _cmd_reload(args[1] if len(args) >= 2 else None)
    except SystemExit:
        raise
    except Exception as e:
        print_error(f"MCP command '{subcmd}' failed: {redact_secrets(str(e))}")
        raise SystemExit(1) from e
