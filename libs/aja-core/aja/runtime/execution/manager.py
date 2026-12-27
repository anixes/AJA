from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from aja.config import PROJECT_ROOT, DATA_DIR
from aja.observability.telemetry import get_trace_id
from aja.runtime.event_bus import EVENTS, bus
from aja.runtime.events import NullRuntimeEventSink, RuntimeEventSink
from aja.runtime.execution.contracts import (
    ExecutionManifest,
    ExecutionRequest,
    ExecutionResult,
    ExecutionSession,
    ExecutionState,
    ExecutionStreamEvent,
    utc_now,
)
from aja.runtime.execution.governance import GovernancePolicy
from aja.runtime.execution.sequencer import decode_timeline_line
from aja.runtime.execution.supervisor import snapshot_process, terminate_tree
from aja.runtime.execution.workspace import WorkspaceManager, _validate_session_id

logger = logging.getLogger(__name__)


class ExecutionManager:
    """Canonical async execution runtime with streaming and cleanup semantics."""

    def __init__(
        self,
        project_root: Optional[Path] = None,
        event_sink: Optional[RuntimeEventSink] = None,
        workspace_manager: Optional[WorkspaceManager] = None,
        governance_policy: Optional[GovernancePolicy] = None,
        base_dir: Optional[Path] = None,
    ):
        self.project_root = (project_root or PROJECT_ROOT).resolve()
        self.base_dir = base_dir if base_dir is not None else DATA_DIR / "executions"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.event_sink = event_sink or NullRuntimeEventSink()
        self.workspace_manager = workspace_manager or WorkspaceManager(self.project_root)
        self.governance = governance_policy or GovernancePolicy()
        self._sessions: Dict[str, ExecutionSession] = {}
        import threading
        self._lock = threading.Lock()
        # Phase 1: Detect sessions that died without writing a terminal event.
        # This runs synchronously at construction; it only reads/writes disk
        # and does not interact with the event loop.
        self._detect_and_mark_orphaned_sessions()

    async def start(self, request: ExecutionRequest) -> ExecutionSession:
        session_id = request.metadata.get("session_id")
        if not session_id:
            run_id = request.metadata.get("run_id") or request.env.get("AJA_RUN_ID")
            node_id = request.metadata.get("node_id") or request.env.get("AJA_NODE_ID")
            if run_id and node_id:
                from aja.runtime.replay_guards import derive_session_id
                session_id = derive_session_id(run_id, node_id)
            else:
                session_id = f"exec-{uuid.uuid4().hex[:12]}"
        session_id = _validate_session_id(session_id)
        root = self.base_dir / session_id
        root.mkdir(parents=True, exist_ok=True)
        session = ExecutionSession(
            session_id=session_id,
            request=request,
            state="created",
            trace_id=get_trace_id(),
            run_id=request.metadata.get("run_id"),
            root=root,
            manifest_path=root / "manifest.json",
            stdout_path=root / "stdout.log",
            stderr_path=root / "stderr.log",
        )
        with self._lock:
            self._sessions[session_id] = session
        session.task = asyncio.create_task(self._run_session(session), name=f"aja-execution-{session_id}")
        return session

    from aja.runtime.execution.activity import durable_activity

    @durable_activity("subprocess.dispatch")
    async def run(self, request: ExecutionRequest) -> ExecutionResult:
        session = await self.start(request)
        return await self.wait(session.session_id)

    async def wait(self, session_id: str) -> ExecutionResult:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"Unknown execution session: {session_id}")
        if session.task:
            try:
                await session.task
            except asyncio.CancelledError:
                await self.cancel(session_id)
        if session.result is None:
            raise RuntimeError(f"Execution session {session_id} did not produce a result")
        self._prune_session(session_id)
        return session.result

    def _prune_session(self, session_id: str) -> None:
        """Removes a terminal session from the in-memory registry to bound memory usage."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session and session.state in {
                "completed",
                "failed",
                "cancelled",
                "timeout",
                "cleanup_failed",
                "crashed",
            }:
                self._sessions.pop(session_id, None)

    async def cancel(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or session.state in {
                "completed",
                "failed",
                "cancelled",
                "timeout",
                "cleanup_failed",
                "crashed",
                "graceful_shutdown",
                "force_kill",
            }:
                return
        await self._shutdown_process(session, "cancelled")

    async def send_stdin(self, session_id: str, data: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
            proc = session.process if session else None
        if not proc or not proc.stdin:
            return False
        try:
            proc.stdin.write(data.encode())
            await proc.stdin.drain()
            return True
        except Exception as exc:
            logger.warning("Failed sending stdin to session %s: %s", session_id, exc)
            if session is not None:
                await self._emit(
                    session,
                    "EXECUTION_STDIN_FAILED",
                    "Stdin delivery to process failed",
                    {"error": str(exc)},
                    level="warning",
                    status="failed",
                )
            return False

    def list_active(self) -> List[Dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [
            session.snapshot()
            for session in sessions
            if session.state in {"created", "starting", "running", "graceful_shutdown", "force_kill"}
        ]

    def get_timeline(self, session_id: str) -> List[Dict[str, Any]]:
        session_id = _validate_session_id(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
            if session:
                return list(session.timeline)
        timeline_path = self.base_dir / session_id / "timeline.jsonl"
        if not timeline_path.exists():
            return []
        events = []
        for line in timeline_path.read_text(encoding="utf-8", errors="replace").splitlines():
            decoded = decode_timeline_line(line)
            if decoded is not None:
                events.append(decoded)
        return events

    def get_diff(self, session_id: str) -> Dict[str, Any]:
        session_id = _validate_session_id(session_id)
        path = self.base_dir / session_id / "workspace_diff.json"
        if not path.exists():
            return {"session_id": session_id, "diff_text": "", "untracked_files": [], "artifact_files": []}
        return json.loads(path.read_text(encoding="utf-8"))

    def cleanup_stale(self) -> List[str]:
        return self.workspace_manager.cleanup_stale()

    async def _run_session(self, session: ExecutionSession) -> None:
        started = utc_now()
        session.started_at = started
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []
        final_state: ExecutionState = "failed"
        exit_code = -1
        error: Optional[str] = None
        error_logged = False

        # Apply Governance Policy Limits
        limits = self.governance.apply(session.request)
        backend = "docker" if limits.use_docker else self._backend_name()

        try:
            await self._set_state(session, "starting", "Execution session starting")
            try:
                workspace = self.workspace_manager.create(session.session_id, session.request.workspace_mode)
            except Exception as ws_exc:
                # Fail closed: a sandboxing failure must never silently downgrade
                # to executing against the live project root.
                logging.getLogger(__name__).error(
                    "WorkspaceManager.create() failed (%s); failing session closed.", ws_exc
                )
                raise RuntimeError(
                    f"Workspace sandbox creation failed for session {session.session_id}; "
                    f"refusing to execute without isolation: {ws_exc}"
                ) from ws_exc
            session.workspace = workspace
            cwd = self._resolve_cwd(session.request.cwd, workspace)
            
            manifest = ExecutionManifest.create(
                session_id=session.session_id,
                request=session.request,
                trace_id=session.trace_id,
                run_id=session.run_id,
                cwd=cwd,
                backend=backend,
                workspace=workspace,
                applied_limits=limits.to_dict(),
            )
            self._write_json(session.manifest_path, manifest.to_dict())
            await self._emit(session, "EXECUTION_WORKSPACE_CREATED", "Workspace prepared", {"workspace": workspace.to_dict()})
            await self._set_state(session, "running", "Execution session running")

            command, shell = self._command_for_request(session.request, workspace, limits)
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NO_WINDOW

            # NOTE: preexec_fn is deliberately NOT used here. The stdlib documents
            # it as deadlock-prone in multi-threaded programs (this manager owns
            # threading.Locks), and asyncio subprocess support for it is fragile.
            # POSIX resource limiting is enforced by Docker mode instead; the
            # local backend relies on GovernancePolicy timeout clamping.
            if not limits.use_docker and os.name == "posix" and (
                getattr(limits, "memory_bytes", None) or getattr(limits, "cpu_seconds", None)
            ):
                logging.getLogger(__name__).warning(
                    "Session %s requested resource limits but is running on the local "
                    "backend; limits require Docker mode. Proceeding with timeout-only control.",
                    session.session_id,
                )
            
            env = os.environ.copy()
            env.update(session.request.env)
            env["AJA_EXECUTION_SESSION_ID"] = session.session_id
            env["AJA_TRACE_ID"] = session.trace_id or ""
            if getattr(session, "run_id", None):
                env["AJA_RUN_ID"] = session.run_id

            proc = None
            if getattr(session.request, "use_pty", False) and os.name == "nt":
                transport = None
                try:
                    from aja.runtime.execution.pty_windows import WindowsPTYTransport, pywinpty
                    if pywinpty is not None:
                        cmd_str = command if isinstance(command, str) else " ".join(shlex.quote(str(p)) for p in command)
                        transport = WindowsPTYTransport(command=cmd_str, cwd=str(cwd), env=env)
                        await transport.start()
                        proc = transport
                except Exception as e:
                    if transport is not None:
                        with contextlib.suppress(Exception):
                            transport.close()
                    # Graceful fallback to subprocess: MUST reset proc so a
                    # half-constructed transport is never used downstream
                    # (its StreamReader would never reach EOF -> wedge).
                    logging.getLogger(__name__).warning(
                        "PTY start failed for session %s; falling back to pipe transport: %s",
                        session.session_id, e,
                    )
                    proc = None

            kwargs = {
                "cwd": str(cwd),
                "env": env,
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if creationflags:
                kwargs["creationflags"] = creationflags

            if proc is None:
                if shell:
                    proc = await asyncio.create_subprocess_shell(
                        command if isinstance(command, str) else " ".join(shlex.quote(str(p)) for p in command),
                        **kwargs
                    )
                else:
                    proc = await asyncio.create_subprocess_exec(
                        *command,
                        **kwargs
                    )

            session.process = proc
            session.pid = proc.pid
            await self._emit(session, "EXECUTION_PROCESS_STARTED", "Process started", {"pid": proc.pid})

            if session.request.stdin and proc.stdin:
                try:
                    proc.stdin.write(session.request.stdin.encode())
                    await proc.stdin.drain()
                    proc.stdin.close()
                except Exception as e:
                    # A failed stdin write means the command may hang waiting for
                    # input or read EOF unexpectedly — this must be diagnosable.
                    logging.getLogger(__name__).warning(
                        "Failed to deliver stdin to session %s: %s", session.session_id, e
                    )
                    await self._emit(
                        session, "EXECUTION_STDIN_FAILED",
                        "Stdin delivery to process failed",
                        {"error": str(e)}, level="warning", status="failed",
                    )

            readers = []
            if proc.stdout:
                readers.append(asyncio.create_task(self._read_stream(session, "stdout", proc.stdout, stdout_chunks)))
            if proc.stderr:
                readers.append(asyncio.create_task(self._read_stream(session, "stderr", proc.stderr, stderr_chunks)))
            try:
                await asyncio.wait_for(proc.wait(), timeout=limits.timeout)
                if session.state in {"cancelled", "timeout", "force_kill", "graceful_shutdown"}:
                    final_state = "cancelled" if session.state in {"cancelled", "force_kill", "graceful_shutdown"} else "timeout"
                    exit_code = -1
                    error = error or f"Execution {final_state}."
                else:
                    if proc.returncode is None:
                        exit_code = -1
                        final_state = "failed"
                        error = error or "Process exited without a return code."
                    else:
                        exit_code = int(proc.returncode)
                        final_state = "completed" if exit_code == 0 else "failed"
            except asyncio.TimeoutError:
                error = f"Command timed out after {limits.timeout}s."
                await self._shutdown_process(session, "timeout")
                exit_code = -1
                final_state = "timeout"
            except asyncio.CancelledError:
                error = "Execution cancelled."
                await self._shutdown_process(session, "cancelled")
                exit_code = -1
                final_state = "cancelled"
                raise
            finally:
                if readers:
                    # Bounded wait: PTY reader tasks can block inside a native
                    # pty.read(4096, True) call that cancellation cannot
                    # interrupt. Waiting unboundedly here wedged the whole
                    # pytest worker when a session ended while such a read was
                    # still parked. 5s is generous for normal EOF draining.
                    done, pending = await asyncio.wait(readers, timeout=5.0)
                    if pending:
                        names = ", ".join(sorted(t.get_name() for t in pending))
                        logging.getLogger(__name__).warning(
                            "Session %s: stream reader task(s) did not complete within 5s "
                            "(likely blocked in a native PTY read); cancelling defensively: %s",
                            session.session_id,
                            names,
                        )
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            logging.getLogger(__name__).debug(
                                "Session %s: stream reader task raised: %s",
                                session.session_id,
                                exc,
                            )

            session.returncode = exit_code
            manifest.process = snapshot_process(session.pid, exit_code)
            self._write_json(session.manifest_path, manifest.to_dict())
            await self._emit(
                session,
                "EXECUTION_PROCESS_EXITED",
                "Process exited",
                {"pid": session.pid, "exit_code": exit_code, "state": final_state},
            )

        except asyncio.CancelledError:
            if final_state not in {"timeout", "cancelled"}:
                final_state = "cancelled"
            error = error or "Execution cancelled."
            exit_code = -1
            raise
        except Exception as exc:
            import traceback
            # Only overwrite final_state if we don't already have a terminal state set
            if final_state not in {"timeout", "cancelled", "completed", "cleanup_failed", "crashed"}:
                final_state = "failed"
            error = str(exc)
            full_error = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            await self._emit(session, "EXECUTION_ERROR", error, {"error": full_error}, level="error")
            self._append_text(session.stderr_path, full_error)
            error_logged = True
        finally:
            workspace_diff = None
            if session.workspace:
                try:
                    workspace_diff = self.workspace_manager.diff(session.workspace)
                    self._write_json(session.root / "workspace_diff.json", workspace_diff.to_dict())
                    await self._emit(
                        session,
                        "EXECUTION_WORKSPACE_DIFF",
                        "Workspace diff captured",
                        {
                            "untracked_count": len(workspace_diff.untracked_files),
                            "artifact_count": len(workspace_diff.artifact_files),
                            "diff_bytes": len(workspace_diff.diff_text.encode("utf-8")),
                        },
                    )
                except Exception as exc:
                    await self._emit(session, "EXECUTION_WORKSPACE_DIFF_FAILED", str(exc), level="warning")
                try:
                    self.workspace_manager.cleanup(session.workspace)
                    await self._emit(session, "EXECUTION_WORKSPACE_CLEANED", "Workspace cleaned")
                except Exception as exc:
                    final_state = "cleanup_failed" if final_state == "completed" else final_state
                    await self._emit(session, "EXECUTION_WORKSPACE_CLEANUP_FAILED", str(exc), level="error")

            ended = utc_now()
            session.ended_at = ended
            duration_ms = self._duration_ms(session.started_at or started, ended)
            stdout = "".join(stdout_chunks)
            stderr = "".join(stderr_chunks)
            if error and final_state in {"timeout", "cancelled", "failed"} and not stderr:
                stderr = error
                if not error_logged:
                    self._append_text(session.stderr_path, stderr + "\n")

            success = final_state == "completed" and exit_code == 0
            await self._set_state(session, final_state, f"Execution {final_state}")
            session.result = ExecutionResult(
                session_id=session.session_id,
                success=success,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                state=final_state,
                started_at=session.started_at or started,
                ended_at=ended,
                duration_ms=duration_ms,
                mode=backend,
                manifest_path=str(session.manifest_path),
                workspace_diff=workspace_diff,
                error=error,
            )
            self._write_json(session.root / "result.json", session.result.to_dict())
            await self._emit(
                session,
                "EXECUTION_SESSION_FINISHED",
                f"Execution {final_state}",
                {"exit_code": exit_code, "duration_ms": duration_ms, "state": final_state},
                level="error" if not success else "info",
                status="success" if success else "failed",
            )

    async def _read_stream(self, session: ExecutionSession, stream: str, reader: Any, chunks: List[str]) -> None:
        if reader is None:
            return
        path = session.stdout_path if stream == "stdout" else session.stderr_path
        sequence = 0
        while True:
            raw = await reader.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace")
            chunks.append(text)
            self._append_text(path, text)
            event = ExecutionStreamEvent(session.session_id, stream, text.rstrip("\r\n"), sequence, trace_id=session.trace_id)
            sequence += 1
            await self._record_timeline(session, f"EXECUTION_{stream.upper()}_LINE", event.to_dict())
            await self._emit(
                session,
                f"EXECUTION_{stream.upper()}",
                event.line,
                {"stream": stream, "line": event.line, "sequence": event.sequence},
            )

    async def _shutdown_process(self, session: ExecutionSession, reason: ExecutionState) -> None:
        def _close_transport() -> None:
            proc = session.process
            if proc is None:
                return
            for method_name in ("stop", "close"):
                fn = getattr(proc, method_name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        logger.debug(
                            "Transport %s() failed for session %s",
                            method_name,
                            session.session_id,
                            exc_info=True,
                        )
                    break

        await self._set_state(session, "graceful_shutdown", f"Execution {reason}: graceful shutdown")
        await asyncio.to_thread(terminate_tree, session.pid, False)
        try:
            if session.process:
                await asyncio.wait_for(session.process.wait(), timeout=2.0)
                await asyncio.to_thread(_close_transport)
                await self._set_state(session, reason, f"Execution {reason}")
                return
        except asyncio.TimeoutError:
            pass
        except Exception:
            logger.warning("Unexpected error during graceful process shutdown on session %s", session.session_id, exc_info=True)
        await self._set_state(session, "force_kill", f"Execution {reason}: force cleanup")
        await asyncio.to_thread(terminate_tree, session.pid, True)
        await asyncio.to_thread(_close_transport)
        if session.process:
            try:
                await asyncio.wait_for(session.process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            except Exception:
                logger.warning("Unexpected error during force kill on session %s", session.session_id, exc_info=True)
        await self._set_state(session, reason, f"Execution {reason}")

    async def _set_state(self, session: ExecutionSession, state: ExecutionState, message: str) -> None:
        session.state = state
        await self._emit(session, "EXECUTION_STATE_CHANGED", message, {"state": state})

    async def _emit(
        self,
        session: ExecutionSession,
        event_type: str,
        message: str,
        metadata: Optional[Dict[str, Any]] = None,
        level: str = "info",
        status: str = "success",
    ) -> None:
        payload = {
            "event_type": event_type,
            "tool": "execution",
            "message": message,
            "level": level,
            "status": status,
            "trace_id": session.trace_id,
            "run_id": session.run_id,
            "metadata": {"session_id": session.session_id, **(metadata or {})},
        }
        await self._record_timeline(session, event_type, payload)
        try:
            self.event_sink.emit(payload)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Event sink dropped %s for session %s: %s", event_type, session.session_id, e
            )
        try:
            bus.publish(event_type, payload)
        except Exception as e:
            logging.getLogger(__name__).debug(
                "Event bus publish failed for %s (session %s): %s", event_type, session.session_id, e
            )

    async def _record_timeline(self, session: ExecutionSession, event_type: str, payload: Dict[str, Any]) -> None:
        import zlib

        with self._lock:
            seq = len(session.timeline)
            event = {
                "timestamp": utc_now(),
                "event_schema_version": "1.0",
                "sequence": seq,
                "session_id": session.session_id,
                "event_type": event_type,
                **payload,
            }
            # Ensure monotonic sequence is never overwritten by caller payload keys
            event["sequence"] = seq
            session.timeline.append(event)
            payload_str = json.dumps(event, default=str)
            payload_bytes = payload_str.encode("utf-8")
            length = len(payload_bytes)
            crc32 = zlib.crc32(payload_bytes) & 0xFFFFFFFF
            framed_line = f"FRAME:{length:08x}:{crc32:08x}:{payload_str}\n"
            self._append_text(session.root / "timeline.jsonl", framed_line)

    def _command_for_request(self, request: ExecutionRequest, workspace: Any, limits: Any) -> tuple[Any, bool]:
        if not limits.use_docker:
            return request.command, request.shell
        network = "bridge" if limits.allow_network else "none"
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            f"--network={network}",
            f"--memory={limits.memory_str}",
            f"--cpus={limits.cpus}",
            "-v",
            f"{workspace.execution_root}:/workspace",
            "-w",
            "/workspace",
            request.docker_image,
            "bash",
            "-c",
            request.command,
        ]
        return docker_cmd, False

    def _resolve_cwd(self, requested_cwd: Optional[str], workspace: Any) -> str:
        if not requested_cwd:
            return workspace.execution_root
        requested = Path(requested_cwd).resolve()
        if workspace.mode != "direct":
            try:
                relative = requested.relative_to(self.project_root)
                mapped = Path(workspace.execution_root) / relative
                if mapped.exists():
                    return str(mapped)
            except Exception:
                # Best effort: requested cwd outside project root falls back to execution_root
                pass
            return workspace.execution_root
        return str(requested)

    def _backend_name(self) -> str:
        if os.name == "posix":
            return "posix_pty_stream"
        return "windows_async_subprocess_stream"

    def _write_json(self, path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")

    def _append_text(self, path: Optional[Path], text: str) -> None:
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(text)

    def _duration_ms(self, start: str, end: str) -> int:
        from datetime import datetime

        s = datetime.fromisoformat(start)
        e = datetime.fromisoformat(end)
        return int((e - s).total_seconds() * 1000)


    def _detect_and_mark_orphaned_sessions(self) -> None:
        """Phase 1: Scans session directories on startup to mark orphaned sessions as crashed."""
        import zlib
        if not self.base_dir.exists():
            return
        
        for session_dir in self.base_dir.iterdir():
            if not session_dir.is_dir():
                continue
            timeline_path = session_dir / "timeline.jsonl"
            if not timeline_path.exists() or timeline_path.stat().st_size == 0:
                continue
            
            # Read timeline and check for terminal events
            try:
                content = timeline_path.read_text(encoding="utf-8")
            except Exception:
                logger.warning(
                    "Could not read timeline for %s; skipping orphan detection",
                    session_dir.name,
                    exc_info=True,
                )
                continue
            
            has_terminal = False
            last_seq = -1
            trace_id = None
            
            lines = content.splitlines()
            for line in lines:
                evt = decode_timeline_line(line)
                if evt is None:
                    continue
                last_seq = max(last_seq, evt.get("sequence", -1))
                trace_id = evt.get("trace_id") or trace_id

                if evt.get("event_type") in {"EXECUTION_SESSION_FINISHED", "EXECUTION_SESSION_CRASHED"}:
                    has_terminal = True
                    break
            
            if not has_terminal:
                # Mark as crashed!
                crashed_event = {
                    "event_type": "EXECUTION_SESSION_CRASHED",
                    "event_schema_version": "1.0",
                    "sequence": last_seq + 1,
                    "session_id": session_dir.name,
                    "trace_id": trace_id,
                    "timestamp": utc_now(),
                    "message": "Session orphaned due to unexpected runtime termination.",
                    "level": "error",
                    "status": "failed",
                }
                
                # Write CRC32 framed event using same frame protocol
                payload_str = json.dumps(crashed_event, default=str)
                payload_bytes = payload_str.encode("utf-8")
                length = len(payload_bytes)
                crc32 = zlib.crc32(payload_bytes) & 0xFFFFFFFF
                framed_line = f"FRAME:{length:08x}:{crc32:08x}:{payload_str}\n"
                
                try:
                    with timeline_path.open("a", encoding="utf-8") as f:
                        f.write(framed_line)
                except Exception:
                    logger.error(
                        "Failed to write crashed marker for %s",
                        session_dir.name,
                        exc_info=True,
                    )


_DEFAULT_MANAGER: Optional[ExecutionManager] = None


def get_default_execution_manager() -> ExecutionManager:
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        _DEFAULT_MANAGER = ExecutionManager()
    return _DEFAULT_MANAGER


for event_name in [
    "EXECUTION_STATE_CHANGED",
    "EXECUTION_WORKSPACE_CREATED",
    "EXECUTION_PROCESS_STARTED",
    "EXECUTION_STDOUT",
    "EXECUTION_STDERR",
    "EXECUTION_PROCESS_EXITED",
    "EXECUTION_WORKSPACE_DIFF",
    "EXECUTION_WORKSPACE_CLEANED",
    "EXECUTION_SESSION_FINISHED",
    "EXECUTION_SESSION_CRASHED",
]:
    EVENTS.setdefault(event_name, event_name)
