import asyncio
import contextlib
import inspect
import io
import json
import logging
import os
import re
import shutil
import sys
import urllib.parse
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from aja.utils.redact import redact_secrets

logger = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_TRUNCATION_MARKER = "\n...[Truncated by MCP maxTokenBudget]"
_SENSITIVE_QUERY_KEYS = frozenset({
    "api_key",
    "apikey",
    "key",
    "token",
    "access_token",
    "auth",
    "authorization",
    "secret",
    "password",
    "passwd",
    "sig",
    "signature",
})
DEFAULT_MAX_TOKEN_BUDGET = 4096
DEFAULT_TIMEOUT_S = 30.0


def _redact_url(url: Optional[str]) -> Optional[str]:
    """Redact userinfo and secret-bearing query parameters from an MCP URL."""
    if not url:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return redact_secrets(url)

    netloc = parsed.netloc
    if "@" in netloc:
        _, hostpart = netloc.rsplit("@", 1)
        netloc = f"***REDACTED***@{hostpart}"

    query = parsed.query
    if query:
        redacted_pairs: List[Tuple[str, str]] = []
        for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                redacted_pairs.append((k, "***REDACTED***"))
            else:
                redacted_pairs.append((k, redact_secrets(v)))
        query = urllib.parse.urlencode(redacted_pairs, safe="*")

    path = redact_secrets(parsed.path)
    fragment = redact_secrets(parsed.fragment)
    return urllib.parse.urlunsplit((parsed.scheme, netloc, path, query, fragment))


def _expand_env_mapping(raw_env: Optional[Dict[str, str]], *, label: str = "env") -> Dict[str, str]:
    """Resolve ``${VAR}`` / ``$VAR`` references from ``os.environ``.

    Missing variables log a warning (naming only the key and variable, never
    values) and skip that entry rather than crashing or passing a literal
    placeholder downstream.
    """
    if not raw_env:
        return {}
    expanded: Dict[str, str] = {}
    for key, value in raw_env.items():
        if value is None:
            continue
        raw_val = str(value)
        missing: List[str] = []

        def _replace(match: re.Match[str], _missing: List[str] = missing) -> str:
            var_name = match.group(1) or match.group(2)
            if var_name in os.environ:
                return os.environ[var_name]
            _missing.append(var_name)
            return match.group(0)

        resolved = _ENV_VAR_RE.sub(_replace, raw_val)
        if missing:
            logger.warning(
                "Skipping MCP %s entry '%s': unset environment variable(s): %s",
                label,
                key,
                ", ".join(missing),
            )
            continue
        expanded[str(key)] = resolved
    return expanded


def _truncate_text(text: str, max_token_budget: int) -> str:
    """Truncate text to roughly ``max_token_budget`` tokens (~4 chars/token)."""
    raw_budget = DEFAULT_MAX_TOKEN_BUDGET if max_token_budget is None else int(max_token_budget)
    budget = max(1, raw_budget)
    char_limit = budget * 4
    if len(text) > char_limit:
        return text[:char_limit] + _TRUNCATION_MARKER
    return text


def _extract_block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    text_attr = getattr(block, "text", None)
    if isinstance(text_attr, str):
        return text_attr
    if isinstance(block, dict):
        if isinstance(block.get("text"), str):
            return block["text"]
        btype = block.get("type")
        if btype == "image":
            return f"[image: {block.get('mimeType', 'unknown')}]"
        if btype == "audio":
            return f"[audio: {block.get('mimeType', 'unknown')}]"
        if btype == "resource":
            resource = block.get("resource") or {}
            if isinstance(resource, dict) and isinstance(resource.get("text"), str):
                return resource["text"]
            uri = resource.get("uri", "embedded") if isinstance(resource, dict) else "embedded"
            return f"[resource: {uri}]"
        if btype == "resource_link":
            return f"[resource_link: {block.get('uri', '')}]"
        return json.dumps(block, ensure_ascii=False, default=str)

    btype = getattr(block, "type", None)
    if btype == "image":
        return f"[image: {getattr(block, 'mimeType', 'unknown')}]"
    if btype == "audio":
        return f"[audio: {getattr(block, 'mimeType', 'unknown')}]"
    if btype == "resource":
        resource = getattr(block, "resource", None)
        res_text = getattr(resource, "text", None)
        if isinstance(res_text, str):
            return res_text
        return f"[resource: {getattr(resource, 'uri', 'embedded')}]"
    if btype == "resource_link":
        return f"[resource_link: {getattr(block, 'uri', '')}]"
    return str(block)


def normalize_call_result(result: Any, max_token_budget: int = DEFAULT_MAX_TOKEN_BUDGET) -> Dict[str, Any]:
    """Normalize an MCP ``CallToolResult`` (or dict/namespace) into a stable payload.

    Preserves ``isError`` and extracts human/LLM-readable text from content
    blocks or ``structuredContent`` instead of falling back to raw ``repr()``.
    """
    if isinstance(result, dict):
        is_error = bool(result.get("isError", result.get("is_error", False)))
        structured = result.get("structuredContent", result.get("structured"))
        content = result.get("content", result)
    else:
        is_error = bool(getattr(result, "isError", False))
        structured = getattr(result, "structuredContent", None)
        content = getattr(result, "content", result)

    parts: List[str] = []
    if isinstance(content, (list, tuple)):
        for block in content:
            extracted = _extract_block_text(block)
            if extracted != "":
                parts.append(extracted)
        text = "\n".join(parts)
    elif isinstance(content, str):
        text = content
    elif isinstance(content, dict):
        text = json.dumps(content, ensure_ascii=False, default=str)
    elif content is None:
        text = ""
    else:
        text = _extract_block_text(content)

    if not text and structured is not None:
        text = json.dumps(structured, ensure_ascii=False, default=str)

    text = _truncate_text(text, max_token_budget)
    return {
        "ok": not is_error,
        "text": text,
        "is_error": is_error,
        "content": content,
        "structured": structured,
    }


@dataclass
class MCPToolDefinition:
    server_id: str
    name: str
    description: str = ""
    input_schema: Dict[str, Any] = field(default_factory=dict)
    permission_scope: str = ""

    @property
    def registry_name(self) -> str:
        return f"mcp.{self.server_id}.{self.name}"


class MCPClientManager:
    """
    Persistent multi-server MCP manager.
    Supports stdio through the official mcp package and SSE when available.
    """

    def __init__(self):
        self.sessions: Dict[str, Any] = {}
        self.stacks: Dict[str, AsyncExitStack] = {}
        self._owners: Dict[
            str, Tuple[asyncio.Task[None], asyncio.Event, asyncio.AbstractEventLoop, asyncio.Event]
        ] = {}
        self.server_configs: Dict[str, Any] = {}
        self.server_status: Dict[str, Dict[str, Any]] = {}
        self.tools: Dict[str, MCPToolDefinition] = {}
        self._boot_locks: Dict[int, asyncio.Lock] = {}

    def _get_boot_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        lock = self._boot_locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._boot_locks[loop_id] = lock
        return lock

    def _record_status(self, server_id: str, **updates: Any) -> None:
        entry = self.server_status.setdefault(server_id, {})
        entry.update(updates)

    async def boot_from_config(
        self,
        config: Optional[Any] = None,
        connect_timeout_s: float = 10.0,
        force: bool = False,
    ) -> None:
        async with self._get_boot_lock():
            if config is None:
                from aja.config import CONFIG
                servers = getattr(CONFIG, "mcp_servers", [])
            else:
                servers = getattr(config, "mcp_servers", config)

            offline = os.environ.get("AJA_OFFLINE", "").strip().lower() in ("1", "true", "yes")

            for server in servers or []:
                server_id = getattr(server, "server_id", "<unknown>")
                self.server_configs[server_id] = server
                enabled = bool(getattr(server, "enabled", True))
                transport = getattr(server, "transport", "stdio")

                if not enabled:
                    self._record_status(server_id, connected=False, enabled=False, last_error=None)
                    continue

                if server_id in self.sessions and not force:
                    self._record_status(server_id, connected=True, enabled=True)
                    continue

                if server_id in self.sessions and force:
                    await self.disconnect(server_id)

                if transport in ("sse", "streamable_http") and offline:
                    logger.info(
                        "Skipping remote %s MCP server '%s' because AJA_OFFLINE is set.",
                        transport,
                        server_id,
                    )
                    self._record_status(
                        server_id,
                        connected=False,
                        enabled=True,
                        last_error="skipped (AJA_OFFLINE=1)",
                    )
                    continue

                if transport == "stdio":
                    command = getattr(server, "command", None)
                    if command and shutil.which(command) is None:
                        msg = f"stdio binary '{command}' not found on PATH"
                        logger.warning("Skipping MCP server '%s': %s.", server_id, msg)
                        self._record_status(
                            server_id,
                            connected=False,
                            enabled=True,
                            last_error=msg,
                        )
                        continue

                timeout = min(
                    float(getattr(server, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S),
                    float(connect_timeout_s),
                ) if connect_timeout_s > 0 else float(
                    getattr(server, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S
                )

                try:
                    await asyncio.wait_for(self.connect_config(server), timeout=timeout)
                except asyncio.TimeoutError:
                    msg = f"Connection timed out after {timeout:.1f}s"
                    logger.warning("MCP server '%s' failed to boot: %s", server_id, msg)
                    await self.disconnect(server_id)
                    self._record_status(
                        server_id,
                        connected=False,
                        enabled=True,
                        last_error=msg,
                    )
                except Exception as exc:
                    err_msg = redact_secrets(str(exc)) or exc.__class__.__name__
                    logger.warning("MCP server '%s' failed to boot: %s", server_id, err_msg)
                    await self.disconnect(server_id)
                    self._record_status(
                        server_id,
                        connected=False,
                        enabled=True,
                        last_error=err_msg,
                    )

    async def connect_config(self, server: Any) -> None:
        server_id = server.server_id
        transport = getattr(server, "transport", "stdio")
        self.server_configs[server_id] = server
        if transport == "stdio":
            await self.connect_stdio(
                server_id,
                getattr(server, "command", None),
                list(getattr(server, "args", []) or []),
                env=getattr(server, "env", None),
            )
        elif transport == "sse":
            await self.connect_sse(
                server_id,
                getattr(server, "url", None),
                headers=getattr(server, "headers", None),
            )
        elif transport == "streamable_http":
            await self.connect_streamable_http(
                server_id,
                getattr(server, "url", None),
                headers=getattr(server, "headers", None),
                timeout_s=float(getattr(server, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S),
            )
        else:
            raise ValueError(f"Unsupported MCP transport: {transport}")
        discovered = await self.discover_tools(server_id)
        self._record_status(
            server_id,
            connected=True,
            enabled=bool(getattr(server, "enabled", True)),
            tool_count=len(discovered),
            last_error=None,
        )

    async def connect_to_server(
        self,
        name: str,
        command: str,
        args: List[str],
        env: Optional[Dict[str, str]] = None,
    ):
        await self.connect_stdio(name, command, args, env=env)
        await self.discover_tools(name)

    @staticmethod
    def _resolve_stdio_errlog(stack: AsyncExitStack) -> Any:
        """Return a stderr stream backed by a real OS file descriptor.

        Textual replaces ``sys.stderr`` with ``_PrintCapture`` (``fileno() == -1``),
        which crashes ``asyncio.create_subprocess_exec`` on Windows with
        ``OSError: [Errno 9] Bad file descriptor`` when ``mcp.client.stdio`` is
        lazily imported inside a mounted TUI. Falling back to ``os.devnull``
        also prevents MCP subprocess stderr from corrupting the TUI screen.
        """
        stderr = sys.stderr
        if stderr is not None:
            try:
                fd = stderr.fileno()
                if isinstance(fd, int) and fd >= 0:
                    os.fstat(fd)
                    return stderr
            except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
                pass
        return stack.enter_context(open(os.devnull, "w", encoding="utf-8", errors="replace"))

    async def _open_managed_connection(
        self,
        server_id: str,
        open_fn: Callable[[AsyncExitStack], Awaitable[Any]],
    ) -> None:
        """Run a server's ``AsyncExitStack`` inside a dedicated owner task.

        ``mcp``'s ``stdio_client`` and ``sse_client`` enter ``anyio`` cancel
        scopes; entering and exiting them from different tasks raises
        ``RuntimeError: Attempted to exit cancel scope in a different task``.
        Keeping enter and close inside one owner task guarantees clean shutdown
        from ``on_unmount()``, REPL exit, ``cmd_run`` cleanup, and hot reload.
        """
        loop = asyncio.get_running_loop()
        ready_event = asyncio.Event()
        stop_event = asyncio.Event()
        ready_error: List[BaseException] = []

        async def _owner() -> None:
            stack = AsyncExitStack()
            session: Any = None
            registered = False
            try:
                session = await open_fn(stack)
                await session.initialize()
                self.sessions[server_id] = session
                self.stacks[server_id] = stack
                registered = True
                ready_event.set()
                await stop_event.wait()
            except BaseException as exc:
                if not registered:
                    ready_error.append(exc)
                    ready_event.set()
                elif not isinstance(exc, asyncio.CancelledError):
                    logger.debug("MCP owner task for '%s' exited with error: %s", server_id, exc)
            finally:
                if self.stacks.get(server_id) is stack:
                    self.stacks.pop(server_id, None)
                if registered and self.sessions.get(server_id) is session:
                    self.sessions.pop(server_id, None)
                try:
                    await stack.aclose()
                except Exception as close_exc:
                    logger.debug("Cleanup failed for MCP server '%s': %s", server_id, close_exc)

        task = loop.create_task(_owner(), name=f"mcp-owner-{server_id}")
        self._owners[server_id] = (task, stop_event, loop, ready_event)
        try:
            await ready_event.wait()
        except BaseException:
            stop_event.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
            if self._owners.get(server_id, (None,))[0] is task:
                self._owners.pop(server_id, None)
            raise

        if ready_error:
            with contextlib.suppress(BaseException):
                await task
            if self._owners.get(server_id, (None,))[0] is task:
                self._owners.pop(server_id, None)
            raise ready_error[0]

    async def connect_stdio(
        self,
        server_id: str,
        command: Optional[str],
        args: List[str],
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        if server_id in self.sessions:
            return
        if not command:
            raise ValueError(f"MCP server '{server_id}' is missing a stdio command.")
        resolved_cmd = shutil.which(command)
        if resolved_cmd is None:
            raise FileNotFoundError(
                f"MCP server '{server_id}' requires stdio binary '{command}', which was not found on PATH."
            )

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import get_default_environment, stdio_client

        expanded_env = _expand_env_mapping(env, label=f"env ({server_id})")
        # Merge onto the SDK's minimal safe baseline env instead of all of
        # os.environ so ambient AJA secrets are not leaked to third-party servers.
        proc_env = {**get_default_environment(), **expanded_env} if expanded_env else None
        server_params = StdioServerParameters(command=resolved_cmd, args=args, env=proc_env)

        async def _open(stack: AsyncExitStack) -> Any:
            errlog = self._resolve_stdio_errlog(stack)
            read, write = await stack.enter_async_context(stdio_client(server_params, errlog=errlog))
            return await stack.enter_async_context(ClientSession(read, write))

        await self._open_managed_connection(server_id, _open)

    async def connect_sse(
        self,
        server_id: str,
        url: Optional[str],
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        if server_id in self.sessions:
            return
        if not url:
            raise ValueError(f"MCP server '{server_id}' is missing an SSE URL.")

        from mcp import ClientSession
        try:
            from mcp.client.sse import sse_client
        except ImportError as exc:
            raise RuntimeError("The installed mcp package does not expose SSE client support.") from exc

        expanded_headers = _expand_env_mapping(headers, label=f"headers ({server_id})")
        sse_kwargs: Dict[str, Any] = {}
        if expanded_headers:
            try:
                if "headers" in inspect.signature(sse_client).parameters:
                    sse_kwargs["headers"] = expanded_headers
                else:
                    logger.warning(
                        "Installed mcp sse_client does not accept 'headers'; omitting headers for '%s'.",
                        server_id,
                    )
            except (TypeError, ValueError):
                sse_kwargs["headers"] = expanded_headers

        async def _open(stack: AsyncExitStack) -> Any:
            read, write = await stack.enter_async_context(sse_client(url, **sse_kwargs))
            return await stack.enter_async_context(ClientSession(read, write))

        await self._open_managed_connection(server_id, _open)

    async def connect_streamable_http(
        self,
        server_id: str,
        url: Optional[str],
        headers: Optional[Dict[str, str]] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        if server_id in self.sessions:
            return
        if not url:
            raise ValueError(f"MCP server '{server_id}' is missing a streamable_http URL.")

        from mcp import ClientSession
        try:
            from mcp.client.streamable_http import streamable_http_client
        except ImportError as exc:
            raise RuntimeError(
                "The installed mcp package does not expose streamable_http client support."
            ) from exc

        expanded_headers = _expand_env_mapping(headers, label=f"headers ({server_id})")

        async def _open(stack: AsyncExitStack) -> Any:
            import httpx

            http_client = await stack.enter_async_context(
                httpx.AsyncClient(headers=expanded_headers or None, timeout=timeout_s)
            )
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(url, http_client=http_client)
            )
            return await stack.enter_async_context(ClientSession(read, write))

        await self._open_managed_connection(server_id, _open)

    async def disconnect(self, server_id: str) -> None:
        owner = self._owners.pop(server_id, None)
        stack = self.stacks.pop(server_id, None)
        self.sessions.pop(server_id, None)
        for key in [key for key, value in self.tools.items() if value.server_id == server_id]:
            self.tools.pop(key, None)
        _clear_server_schemas(server_id)
        if owner is not None:
            task, stop_event, owner_loop, ready_event = owner
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None

            def _signal_stop() -> None:
                stop_event.set()
                if not ready_event.is_set() and not task.done():
                    task.cancel()

            if owner_loop is current_loop:
                _signal_stop()
                if not task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Timed out waiting for MCP server '%s' owner task to close; cancelling.",
                            server_id,
                        )
                        task.cancel()
                        with contextlib.suppress(BaseException):
                            await asyncio.wait_for(task, timeout=2.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("Error closing MCP server '%s': %s", server_id, exc)
                else:
                    with contextlib.suppress(BaseException):
                        task.result()
            elif not task.done():
                if owner_loop.is_running() and not owner_loop.is_closed():
                    try:
                        owner_loop.call_soon_threadsafe(_signal_stop)
                    except RuntimeError:
                        logger.warning(
                            "Cannot cleanly shut down MCP server '%s': owning event loop closed.",
                            server_id,
                        )
                else:
                    logger.warning(
                        "Cannot cleanly shut down MCP server '%s': owning event loop is not running.",
                        server_id,
                    )
        elif stack is not None:
            try:
                await stack.aclose()
            except Exception as exc:
                logger.debug("Error closing MCP server '%s': %s", server_id, exc)
        if server_id in self.server_status:
            self.server_status[server_id]["connected"] = False
            self.server_status[server_id]["tool_count"] = 0

    async def disconnect_all(self):
        server_ids = (
            set(self._owners)
            | set(self.stacks)
            | set(self.sessions)
            | {tool.server_id for tool in self.tools.values()}
        )
        for server_id in list(server_ids):
            await self.disconnect(server_id)

    async def reload(
        self,
        server_id: Optional[str] = None,
        config: Optional[Any] = None,
        connect_timeout_s: Optional[float] = None,
    ) -> List[MCPToolDefinition]:
        def _resolve_timeout(srv: Any) -> float:
            srv_timeout = float(getattr(srv, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S)
            if connect_timeout_s is not None and connect_timeout_s > 0:
                return min(srv_timeout, float(connect_timeout_s))
            return srv_timeout

        async with self._get_boot_lock():
            if config is None:
                from aja.config import load_and_validate_config

                fresh_config = load_and_validate_config(strict=True)
                fresh_servers = {
                    s.server_id: s for s in (getattr(fresh_config, "mcp_servers", []) or [])
                }
            elif isinstance(config, list):
                fresh_servers = {s.server_id: s for s in config}
            elif hasattr(config, "mcp_servers"):
                fresh_servers = {s.server_id: s for s in (getattr(config, "mcp_servers", []) or [])}
            else:
                fresh_servers = {config.server_id: config}

            offline = os.environ.get("AJA_OFFLINE", "").strip().lower() in ("1", "true", "yes")

            if server_id is None:
                try:
                    # Remove/disconnect servers no longer in config
                    existing_ids = (
                        set(self.sessions)
                        | set(self.stacks)
                        | set(self._owners)
                        | set(self.server_configs)
                    )
                    for sid in list(existing_ids):
                        if sid not in fresh_servers:
                            await self.disconnect(sid)
                            self.server_configs.pop(sid, None)
                            self.server_status.pop(sid, None)
                    all_tools: List[MCPToolDefinition] = []
                    for sid, srv in fresh_servers.items():
                        self.server_configs[sid] = srv
                        await self.disconnect(sid)
                        if getattr(srv, "enabled", True):
                            transport = getattr(srv, "transport", "stdio")
                            if transport in ("sse", "streamable_http") and offline:
                                self._record_status(
                                    sid,
                                    connected=False,
                                    enabled=True,
                                    tool_count=0,
                                    last_error="skipped (AJA_OFFLINE=1)",
                                )
                                continue
                            timeout = _resolve_timeout(srv)
                            try:
                                await asyncio.wait_for(self.connect_config(srv), timeout=timeout)
                                all_tools.extend(t for t in self.tools.values() if t.server_id == sid)
                            except asyncio.TimeoutError:
                                err_msg = f"Connection timed out after {timeout:.1f}s"
                                logger.warning("MCP server '%s' failed to reload: %s", sid, err_msg)
                                await self.disconnect(sid)
                                self._record_status(
                                    sid,
                                    connected=False,
                                    enabled=True,
                                    tool_count=0,
                                    last_error=err_msg,
                                )
                            except Exception as exc:
                                err_msg = redact_secrets(str(exc)) or exc.__class__.__name__
                                logger.warning("MCP server '%s' failed to reload: %s", sid, err_msg)
                                await self.disconnect(sid)
                                self._record_status(
                                    sid,
                                    connected=False,
                                    enabled=True,
                                    tool_count=0,
                                    last_error=err_msg,
                                )
                        else:
                            self._record_status(
                                sid,
                                connected=False,
                                enabled=False,
                                tool_count=0,
                                last_error=None,
                            )
                    return all_tools
                finally:
                    sync_registry_schemas(self)

            srv = fresh_servers.get(server_id)
            if srv is None:
                if (
                    server_id in self.sessions
                    or server_id in self.stacks
                    or server_id in self._owners
                    or server_id in self.server_configs
                ):
                    await self.disconnect(server_id)
                    self.server_configs.pop(server_id, None)
                    self.server_status.pop(server_id, None)
                    sync_registry_schemas(self)
                    return []
                raise ValueError(f"No MCP config known for server '{server_id}'.")

            self.server_configs[server_id] = srv
            await self.disconnect(server_id)
            if not getattr(srv, "enabled", True):
                self._record_status(server_id, connected=False, enabled=False, tool_count=0, last_error=None)
                sync_registry_schemas(self)
                return []

            timeout = _resolve_timeout(srv)
            try:
                await asyncio.wait_for(self.connect_config(srv), timeout=timeout)
            except asyncio.TimeoutError as exc:
                err_msg = f"Connection timed out after {timeout:.1f}s"
                await self.disconnect(server_id)
                self._record_status(
                    server_id,
                    connected=False,
                    enabled=True,
                    tool_count=0,
                    last_error=err_msg,
                )
                raise TimeoutError(err_msg) from exc
            except Exception as exc:
                err_msg = redact_secrets(str(exc)) or exc.__class__.__name__
                await self.disconnect(server_id)
                self._record_status(
                    server_id,
                    connected=False,
                    enabled=True,
                    tool_count=0,
                    last_error=err_msg,
                )
                raise
            finally:
                sync_registry_schemas(self)
            return [tool for tool in self.tools.values() if tool.server_id == server_id]

    async def discover_tools(self, server_id: str) -> List[MCPToolDefinition]:
        raw_tools = await self.list_tools(server_id)
        server_config = self.server_configs.get(server_id)
        base_scope = getattr(server_config, "permission_scope", None) or f"mcp.{server_id}"
        discovered: List[MCPToolDefinition] = []
        seen_names = set()
        for raw in raw_tools:
            name = getattr(raw, "name", None) or (raw.get("name") if isinstance(raw, dict) else None)
            if not name:
                continue
            description = getattr(raw, "description", "") or (raw.get("description", "") if isinstance(raw, dict) else "")
            input_schema = (
                getattr(raw, "inputSchema", None)
                or getattr(raw, "input_schema", None)
                or (raw.get("inputSchema", {}) if isinstance(raw, dict) else {})
            )
            tool = MCPToolDefinition(
                server_id=server_id,
                name=name,
                description=description,
                input_schema=input_schema or {"type": "object", "properties": {}},
                permission_scope=f"{base_scope}.{name}",
            )
            self.tools[tool.registry_name] = tool
            seen_names.add(tool.registry_name)
            discovered.append(tool)

        # Prune stale tools previously registered for this server.
        for key in [
            k for k, v in self.tools.items() if v.server_id == server_id and k not in seen_names
        ]:
            self.tools.pop(key, None)

        self._record_status(server_id, tool_count=len(discovered))
        return discovered

    async def list_tools(self, server_name: str) -> List[Any]:
        if server_name not in self.sessions:
            return []
        tools = await self.sessions[server_name].list_tools()
        return getattr(tools, "tools", tools)

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        max_token_budget: Optional[int] = None,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        if server_name not in self.sessions:
            raise ValueError(f"MCP server '{server_name}' is not connected.")
        server_cfg = self.server_configs.get(server_name)
        cfg_budget = getattr(server_cfg, "max_token_budget", None) if server_cfg is not None else None
        budget = (
            max_token_budget
            if max_token_budget is not None
            else (int(cfg_budget) if cfg_budget is not None else DEFAULT_MAX_TOKEN_BUDGET)
        )
        timeout = (
            timeout_s
            if timeout_s is not None
            else float(getattr(server_cfg, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S)
        )
        result = await asyncio.wait_for(
            self.sessions[server_name].call_tool(tool_name, arguments),
            timeout=timeout,
        )
        return normalize_call_result(result, max_token_budget=budget)

    def get_status(self) -> List[Dict[str, Any]]:
        """Return safe status metadata for all known MCP servers (never secret values)."""
        all_ids = sorted(set(self.server_configs) | set(self.sessions) | set(self.server_status))
        statuses: List[Dict[str, Any]] = []
        for sid in all_ids:
            cfg = self.server_configs.get(sid)
            st = self.server_status.get(sid, {})
            connected = sid in self.sessions
            statuses.append({
                "server_id": sid,
                "transport": getattr(cfg, "transport", "stdio") if cfg else "unknown",
                "enabled": bool(getattr(cfg, "enabled", connected)) if cfg else connected,
                "connected": connected,
                "tool_count": sum(1 for t in self.tools.values() if t.server_id == sid),
                "last_error": st.get("last_error"),
                "env_keys": sorted(str(k) for k in (getattr(cfg, "env", None) or {})),
                "header_keys": sorted(str(k) for k in (getattr(cfg, "headers", None) or {})),
                "command": getattr(cfg, "command", None) if cfg else None,
                "url": _redact_url(getattr(cfg, "url", None)) if cfg else None,
                "max_token_budget": int(
                    getattr(cfg, "max_token_budget", DEFAULT_MAX_TOKEN_BUDGET) or DEFAULT_MAX_TOKEN_BUDGET
                ) if cfg else DEFAULT_MAX_TOKEN_BUDGET,
                "timeout_s": float(
                    getattr(cfg, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S
                ) if cfg else DEFAULT_TIMEOUT_S,
                "permission_scope": (getattr(cfg, "permission_scope", None) if cfg else None) or f"mcp.{sid}",
            })
        return statuses

    def get_registry_schemas(self) -> List[Dict[str, Any]]:
        schemas = []
        for tool in self.tools.values():
            schemas.append({
                "type": "function",
                "function": {
                    "name": tool.registry_name,
                    "activity_type": "mcp",
                    "retry_policy": "safe",
                    "required_scope": tool.permission_scope,
                    "description": tool.description or f"MCP tool {tool.name} from {tool.server_id}",
                    "parameters": tool.input_schema or {"type": "object", "properties": {}},
                    "metadata": {"server_id": tool.server_id, "mcp_tool": tool.name},
                },
            })
        return schemas


class MCPToolCapability:
    def __init__(self, manager: MCPClientManager):
        self.manager = manager

    async def execute(self, action: str, **kwargs):
        if action == "connect":
            await self.manager.connect_to_server(
                kwargs.get("name"),
                kwargs.get("command"),
                kwargs.get("args", []),
                env=kwargs.get("env"),
            )
            return f"Connected to {kwargs.get('name')}"
        if action == "list_servers":
            return list(self.manager.sessions.keys())
        if action == "list_tools":
            return await self.manager.list_tools(kwargs.get("server"))
        if action == "call_tool":
            return await self.manager.call_tool(
                kwargs.get("server"),
                kwargs.get("tool"),
                kwargs.get("args", {}),
            )
        if action == "reload":
            return await self.manager.reload(kwargs.get("server"))
        return f"Unknown action: {action}"


_DEFAULT_MCP_MANAGER: Optional[MCPClientManager] = None


def get_default_mcp_manager() -> MCPClientManager:
    global _DEFAULT_MCP_MANAGER
    if _DEFAULT_MCP_MANAGER is None:
        _DEFAULT_MCP_MANAGER = MCPClientManager()
    return _DEFAULT_MCP_MANAGER


def _clear_server_schemas(server_id: str) -> None:
    """Remove ``mcp.<server_id>.*`` schemas from ``NativeToolRegistry``."""
    try:
        from aja.orchestration.tools.native import NativeToolRegistry

        NativeToolRegistry.clear_external_schemas(prefix=f"mcp.{server_id}.")
    except Exception as exc:
        logger.debug("Failed to clear MCP schemas for '%s': %s", server_id, exc)


def sync_registry_schemas(manager: Optional[MCPClientManager] = None) -> None:
    """Replace registered ``mcp.*`` schemas in ``NativeToolRegistry`` with current manager tools."""
    mgr = manager or get_default_mcp_manager()
    try:
        from aja.orchestration.tools.native import NativeToolRegistry

        NativeToolRegistry.clear_external_schemas(prefix="mcp.")
        NativeToolRegistry.register_mcp_tools(mgr)
    except Exception as exc:
        logger.debug("Failed to sync MCP schemas into NativeToolRegistry: %s", exc)


async def ensure_mcp_booted(
    manager: Optional[MCPClientManager] = None,
    config: Optional[Any] = None,
    connect_timeout_s: float = 10.0,
) -> MCPClientManager:
    """Fault-isolated, idempotent startup helper for configured MCP servers."""
    mgr = manager or get_default_mcp_manager()
    try:
        await mgr.boot_from_config(config=config, connect_timeout_s=connect_timeout_s)
    except Exception as exc:
        logger.warning("MCP boot failed safely: %s", redact_secrets(str(exc)))
    sync_registry_schemas(mgr)
    return mgr
