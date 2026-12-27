"""
server.py - Agent Client Protocol (ACP) Server for AJA.
======================================================
Implements the open Agent Client Protocol (co-designed by Zed and JetBrains)
over JSON-RPC 2.0 stdio, allowing Zed IDE to spawn and control AJA as an
in-editor AI agent.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import sys
import threading
import uuid
from typing import Any, Dict, List, Optional, TextIO
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

ACP_PROTOCOL_VERSION = "2024-11-05"


def _get_agent_version() -> str:
    try:
        return importlib.metadata.version("aja")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"
    except Exception:
        return "0.1.0"


def _extract_prompt_text(raw_prompt: Any) -> str:
    """Normalize string or content-block array ACP prompt payloads into plain text."""
    if isinstance(raw_prompt, str):
        return raw_prompt
    if isinstance(raw_prompt, list):
        parts: List[str] = []
        for item in raw_prompt:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = str(item.get("type", "")).lower()
                if item_type in ("", "text", "resource_link") and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item_type == "resource" and isinstance(item.get("resource"), dict):
                    res_text = item["resource"].get("text")
                    if isinstance(res_text, str):
                        parts.append(res_text)
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if raw_prompt is None:
        return ""
    return str(raw_prompt)


def _resolve_workspace_root(workspace_folders: Any) -> Optional[str]:
    """Extract the first usable workspace directory path from ACP workspaceFolders."""
    if not isinstance(workspace_folders, list):
        return None
    for folder in workspace_folders:
        if isinstance(folder, str) and folder.strip():
            raw = folder.strip()
        elif isinstance(folder, dict):
            raw = str(folder.get("path") or folder.get("uri") or "").strip()
        else:
            continue
        if not raw:
            continue
        if raw.startswith("file://"):
            parsed = urlparse(raw)
            path = unquote(parsed.path or "")
            # Handle Windows drive URIs like file:///C:/repo
            if len(path) >= 3 and path[0] == "/" and path[2] == ":":
                path = path[1:]
            return path or None
        return raw
    return None


class ACPServer:
    """
    JSON-RPC 2.0 ACP Server handling stdio communication with editor clients.
    """

    def __init__(
        self,
        in_stream: Optional[TextIO] = None,
        out_stream: Optional[TextIO] = None,
        gateway=None,
        tools_registry=None,
        executor=None,
        dry_run: bool = False,
    ):
        self.in_stream = in_stream or sys.stdin
        self.out_stream = out_stream or sys.stdout
        self.gateway = gateway
        self.tools_registry = tools_registry
        self.executor = executor
        self.dry_run = dry_run
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.active_tasks: Dict[str, asyncio.Task] = {}
        self._write_lock = threading.Lock()

    def _write_line(self, line: str) -> None:
        """Thread and coroutine-safe serialized write to out_stream."""
        with self._write_lock:
            self.out_stream.write(line)
            self.out_stream.flush()

    def _resolve_components(self):
        if self.gateway is None:
            from aja.orchestration.gateway import LLMGateway

            self.gateway = LLMGateway()
        if self.tools_registry is None:
            from aja.orchestration.tools.native import NativeToolRegistry

            self.tools_registry = NativeToolRegistry(engine=None)
        if self.executor is None:
            from aja.orchestration.tools.executor import ToolExecutor

            self.executor = ToolExecutor()

    def send_notification(self, method: str, params: Dict[str, Any]):
        """Send a JSON-RPC notification (no id)."""
        msg = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        self._write_line(json.dumps(msg, ensure_ascii=False) + "\n")

    def send_response(self, req_id: Any, result: Any = None, error: Any = None):
        """Send a JSON-RPC response."""
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self._write_line(json.dumps(msg, ensure_ascii=False) + "\n")

    async def handle_message(self, raw_line: str) -> Optional[Dict[str, Any]]:
        """Parse and route a single JSON-RPC message. Returns the response dict if request."""
        raw_line = raw_line.strip()
        if not raw_line:
            return None

        try:
            req = json.loads(raw_line)
        except json.JSONDecodeError as e:
            err = {"code": -32700, "message": f"Parse error: {e}"}
            return {"jsonrpc": "2.0", "id": None, "error": err}

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params", {})

        try:
            if method == "initialize":
                res = self._handle_initialize(params)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            elif method == "session/new":
                res = self._handle_session_new(params)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            elif method == "session/prompt":
                res = await self._handle_session_prompt(params)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            elif method == "session/cancel":
                res = self._handle_session_cancel(params)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
        except Exception as e:
            logger.exception("Error handling ACP method %s: %s", method, e)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"Internal error: {e}"},
            }

    def _handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handshake: negotiate version and declare capabilities."""
        client_info = params.get("clientInfo", {})
        logger.info("ACP Client connected: %s", client_info)
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentInfo": {
                "name": "AJA",
                "version": _get_agent_version(),
                "vendor": "Antigravity/AJA",
            },
            "capabilities": {
                "prompts": True,
                "sessions": True,
                "streaming": True,
                "tools": True,
            },
        }

    def _handle_session_new(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Create a new session context bound to workspace roots."""
        session_id = f"acp-{uuid.uuid4().hex[:8]}"
        workspace_folders = params.get("workspaceFolders", [])
        self.sessions[session_id] = {
            "id": session_id,
            "workspaceFolders": workspace_folders,
            "history": [],
        }
        return {"sessionId": session_id}

    async def _handle_session_prompt(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Execute an interactive prompt in the session using AJA's direct loop."""
        session_id = params.get("sessionId")
        prompt_text = _extract_prompt_text(params.get("prompt", ""))

        if not session_id or session_id not in self.sessions:
            raise ValueError(f"Unknown or missing sessionId: {session_id}")

        session = self.sessions[session_id]
        history = session["history"]
        workspace_root = _resolve_workspace_root(session.get("workspaceFolders"))

        self._resolve_components()

        # Emit start notification
        self.send_notification(
            "session/update",
            {
                "sessionId": session_id,
                "state": "running",
                "message": f"Processing prompt: {prompt_text[:60]}...",
            },
        )

        from aja.config import CONFIG
        from aja.orchestration.direct_loop import DirectLoopHooks, run_direct_loop

        def _on_delta(chunk: str) -> None:
            if not chunk:
                return
            self.send_notification(
                "session/update",
                {
                    "sessionId": session_id,
                    "state": "running",
                    "message": chunk,
                    "type": "delta",
                    "delta": chunk,
                },
            )

        def _on_thinking(text: str, title: Optional[str] = None) -> None:
            self.send_notification(
                "session/update",
                {
                    "sessionId": session_id,
                    "state": "running",
                    "message": text,
                    "type": "thinking",
                    "title": title or "Thinking",
                },
            )

        def _on_step_start(step_index: int, description: str) -> None:
            self.send_notification(
                "session/update",
                {
                    "sessionId": session_id,
                    "state": "running",
                    "message": description,
                    "type": "step_start",
                    "step": step_index,
                },
            )

        def _on_tool_result(result_obj: Any) -> None:
            tool_name = getattr(result_obj, "name", None) or getattr(result_obj, "tool", None)
            success = getattr(result_obj, "success", None)
            if isinstance(result_obj, dict):
                tool_name = result_obj.get("name") or result_obj.get("tool") or tool_name
                if "success" in result_obj:
                    success = result_obj.get("success")
            outcome_word = "failed" if success is False else "completed"
            summary = f"Tool {tool_name or 'call'} {outcome_word}."
            self.send_notification(
                "session/update",
                {
                    "sessionId": session_id,
                    "state": "running",
                    "message": summary,
                    "type": "tool_result",
                    "tool": tool_name,
                },
            )

        hooks = DirectLoopHooks(
            on_delta=_on_delta,
            on_thinking=_on_thinking,
            on_step_start=_on_step_start,
            on_tool_result=_on_tool_result,
        )

        loop_coro = run_direct_loop(
            prompt_text,
            gateway=self.gateway,
            tools_registry=self.tools_registry,
            executor=self.executor,
            session_history=history,
            auto_verify=not self.dry_run,
            dry_run=self.dry_run,
            settings=CONFIG.swarm_settings,
            hooks=hooks,
            workspace_root=workspace_root,
        )
        task = asyncio.create_task(loop_coro)
        self.active_tasks[session_id] = task
        from aja.security.permissions import (
            set_current_permission_session,
            reset_current_permission_session,
        )

        perm_token = set_current_permission_session(f"acp:{session_id}")
        try:
            outcome = await task
        except asyncio.CancelledError:
            self.send_notification(
                "session/update",
                {
                    "sessionId": session_id,
                    "state": "cancelled",
                    "message": "Turn cancelled.",
                },
            )
            return {
                "sessionId": session_id,
                "status": "cancelled",
                "verified": False,
                "turns": 0,
                "response": "Cancelled by operator.",
            }
        finally:
            reset_current_permission_session(perm_token)
            self.active_tasks.pop(session_id, None)

        # Emit completion notification
        last_response = ""
        for msg in reversed(history):
            if msg.get("role") == "assistant":
                last_response = msg.get("content", "")
                break

        self.send_notification(
            "session/update",
            {
                "sessionId": session_id,
                "state": "idle",
                "message": "Turn finished.",
            },
        )

        return {
            "sessionId": session_id,
            "status": outcome.get("status") if outcome else "completed",
            "verified": outcome.get("verified", False) if outcome else False,
            "turns": outcome.get("turns", 1) if outcome else 1,
            "response": last_response,
        }

    def _handle_session_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Cancel an ongoing prompt task."""
        session_id = params.get("sessionId")
        if session_id and session_id in self.active_tasks:
            task = self.active_tasks[session_id]
            task.cancel()
            return {"sessionId": session_id, "status": "cancelled"}
        return {"sessionId": session_id, "status": "not_running"}

    async def _process_and_reply(self, raw_line: str) -> None:
        """Process a line and write response to out_stream."""
        try:
            resp = await self.handle_message(raw_line)
            if resp is not None:
                self._write_line(json.dumps(resp, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.exception("Error processing ACP message: %s", e)

    async def run_stdio(self):
        """Run the stdio message loop continuously until EOF."""
        running_tasks = set()
        try:
            while True:
                line = await asyncio.to_thread(self.in_stream.readline)
                if not line:
                    break  # EOF: editor closed pipe

                task = asyncio.create_task(self._process_and_reply(line))
                running_tasks.add(task)
                task.add_done_callback(running_tasks.discard)
        finally:
            if running_tasks:
                await asyncio.gather(*running_tasks, return_exceptions=True)
