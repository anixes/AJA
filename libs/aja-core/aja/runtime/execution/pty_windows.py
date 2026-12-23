import asyncio
import contextlib
import logging
import os
import threading
from typing import Optional
from aja.runtime.execution.transport import ExecutionTransport

logger = logging.getLogger(__name__)

try:
    import pywinpty
except ImportError:
    try:
        # The distribution is "pywinpty" but the import name is "winpty".
        import winpty as pywinpty
    except ImportError:
        pywinpty = None


class WindowsPTYTransport(ExecutionTransport):
    """
    Async wrapper around pywinpty subclassing ExecutionTransport.
    Provides true ConPTY streaming semantics on Windows, enabling
    interactive programs, full ANSI color preservation, and cooperative thread cleanup.
    """

    def __init__(self, command: list[str] | str, cwd: str, env: dict):
        super().__init__()
        if pywinpty is None:
            raise RuntimeError("pywinpty is required for Windows PTY execution.")
        
        self.cmd = command if isinstance(command, str) else " ".join(command)
        self.cwd = cwd
        self.env = env
        self.pty = pywinpty.PTY(80, 24)
        
        self.stdout = asyncio.StreamReader()
        self.stderr = None  # PTY multiplexes stderr into stdout
        
        self._exited = asyncio.Event()
        self._read_task = None
        self._poll_task = None
        self._cancelled = False
        self._process_exited = False
        # Guards pty.read() vs pty.close() overlap: pywinpty is not
        # thread-safe for a blocked native read concurrent with close.
        self._io_lock = threading.Lock()
        # Guards the one-shot transition to "closed" so double-close is safe.
        self._close_lock = threading.Lock()
        self._closed = False
        # Cached pywinpty read signature: 3.x uses read(blocking), 2.x uses read(length, blocking).
        self._read_uses_blocking_only: Optional[bool] = None

    async def start(self) -> None:
        # pywinpty 3.x: spawn(appname, cmdline=None, cwd=None, env=None) —
        # env must be a sorted, `\0`-separated, `\0\0`-terminated "name=value"
        # block matching Win32 CreateProcessW (or None), NOT a dict.
        env_arg = None
        if isinstance(self.env, dict) and self.env:
            items = [
                (str(k), str(v))
                for k, v in self.env.items()
                if k and "\0" not in str(k) and "\0" not in str(v)
            ]
            if items:
                items.sort(key=lambda kv: kv[0].upper())
                env_arg = "\0".join(f"{k}={v}" for k, v in items) + "\0\0"
        elif isinstance(self.env, str) and self.env:
            env_arg = self.env if self.env.endswith("\0\0") else self.env.rstrip("\0") + "\0\0"
        self.pty.spawn(
            self.cmd,
            cwd=self.cwd,
            env=env_arg,
        )
        self.pid = self.pty.pid
        
        self._read_task = asyncio.create_task(self._read_loop())
        self._poll_task = asyncio.create_task(self._poll_loop())
        
        class PTYWriter:
            def __init__(self, pty):
                self.pty = pty
            def write(self, data: bytes):
                # Best effort: PTY handle may already be closed if process terminated
                with contextlib.suppress(Exception):
                    self.pty.write(data.decode('utf-8'))
            async def drain(self):
                pass
            def close(self):
                pass
        
        self.stdin = PTYWriter(self.pty)

    async def _read_loop(self) -> None:
        empty_after_exit = 0
        drain_deadline: Optional[float] = None
        try:
            loop = asyncio.get_running_loop()
            while not self._cancelled and not self._closed:
                try:
                    # Non-blocking native read (blocking=True would park the
                    # threadpool worker forever after child exit, since ConPTY
                    # keeps the output handle open until close()).
                    data = await asyncio.to_thread(self._safe_pty_read)
                    if data:
                        empty_after_exit = 0
                        self.stdout.feed_data(data.encode("utf-8"))
                        continue
                    pty = getattr(self, "pty", None)
                    if not pty or self._cancelled or self._closed:
                        break
                    if self._process_exited or not pty.isalive():
                        # ConPTY can flush trailing output slightly after
                        # isalive() turns False; drain briefly before EOF.
                        now = loop.time()
                        if drain_deadline is None:
                            drain_deadline = now + 2.0
                        empty_after_exit += 1
                        if empty_after_exit >= 5 or now >= drain_deadline:
                            break
                        await asyncio.sleep(0.03)
                        continue
                    await asyncio.sleep(0.05)
                except Exception as exc:
                    # Expected on process exit / handle closure
                    logger.debug("ConPTY read loop terminated: %s", exc)
                    break
        finally:
            self.stdout.feed_eof()

    def _safe_pty_read(self) -> Optional[str]:
        # Serialize against _cleanup_native: if cleanup already closed or is
        # closing the handle, do not enter the native read at all.
        with self._io_lock:
            if self._cancelled or self._closed or not getattr(self, 'pty', None):
                return None
            try:
                if self._read_uses_blocking_only is False:
                    return self.pty.read(4096, False)
                try:
                    data = self.pty.read(False)
                    self._read_uses_blocking_only = True
                    return data
                except TypeError:
                    # pywinpty 2.x expects read(length, blocking)
                    data = self.pty.read(4096, False)
                    self._read_uses_blocking_only = False
                    return data
            except Exception as exc:
                # Best effort: PTY handle closed or I/O error during teardown
                logger.debug("ConPTY read failed: %s", exc)
                return None

    async def _poll_loop(self) -> None:
        while getattr(self, 'pty', None) and self.pty.isalive() and not self._cancelled and not self._closed:
            await asyncio.sleep(0.1)

        if not self._cancelled and not self._closed and getattr(self, 'pty', None):
            try:
                exit_code = self.pty.get_exitstatus()
                self.returncode = -1 if exit_code is None else exit_code
            except Exception:
                # Best effort: fallback returncode when exitstatus query fails
                self.returncode = 1
            # Signal natural exit and let _read_loop drain trailing ConPTY output
            # before cancelling the native handle.
            self._process_exited = True
            read_task = self._read_task
            if read_task is not None and not read_task.done():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(read_task, timeout=2.5)
        else:
            self.returncode = -1

        self._exited.set()
        self._teardown()

    def _cleanup_native(self) -> None:
        """Force-close the native ConPTY handle BEFORE touching the read loop.

        A reader thread parked inside a blocking ``pty.read(...)``
        call cannot be interrupted by task cancellation; only closing the
        underlying ConPTY handle makes that native read error out promptly.
        Cancelling tasks first (the old ordering) therefore left readers
        wedged forever. Idempotent via ``_close_lock``.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._cancelled = True

        pty = getattr(self, 'pty', None)
        self.pty = None
        if pty is not None:
            # Prefer serialized close; if a native read is already parked we
            # still force the close after a short grace period — that is what
            # unblocks it. Never wait indefinitely for the io lock here.
            locked = self._io_lock.acquire(timeout=0.5)
            try:
                # pywinpty 3.x PTY has cancel_io() (no close()); cancelling IO
                # and dropping the reference lets Rust Drop release the ConPTY handle.
                with contextlib.suppress(Exception):
                    if hasattr(pty, "cancel_io"):
                        pty.cancel_io()
                    elif hasattr(pty, "close"):
                        pty.close()
            finally:
                if locked:
                    self._io_lock.release()
                del pty

        # Only now cancel/wait on the loops: with the handle gone, any blocked
        # native read has already errored out and the tasks can wind down.
        # Use call_soon_threadsafe so calling stop()/close() from a worker
        # thread wakes the event loop safely.
        for task in (self._read_task, self._poll_task):
            if task is not None and not task.done():
                try:
                    loop = task.get_loop()
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass

    # Alias kept for callers of the previous name.
    def _teardown(self) -> None:
        self._cleanup_native()

    def stop(self) -> None:
        self._cleanup_native()
        try:
            loop = getattr(self._exited, "_loop", None)
            if loop is None and self._read_task is not None:
                loop = self._read_task.get_loop()
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._exited.set)
                return
        except RuntimeError:
            pass
        self._exited.set()

    def close(self) -> None:
        self.stop()

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode or 0

    def terminate(self) -> None:
        self.stop()

    def kill(self) -> None:
        self.terminate()
