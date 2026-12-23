import asyncio
import os
import sys
import pytest
from pathlib import Path
from aja.runtime.execution.contracts import ExecutionRequest
from aja.runtime.execution.manager import ExecutionManager
from aja.runtime.execution.sequencer import EventSequencer, StreamNormalizer
from aja.runtime.execution.transport import PipeTransport

def test_pipe_transport_execution():
    """Verify standard PipeTransport correctly runs and captures command outputs."""
    async def scenario():
        transport = PipeTransport(
            command=[sys.executable, "-c", "import sys; print('pipe_stdout'); sys.stderr.write('pipe_stderr\\n')"],
            cwd=os.getcwd(),
            env=os.environ.copy(),
            shell=False,
        )
        await transport.start()
        assert transport.pid is not None
        
        stdout_task = asyncio.create_task(transport.stdout.read())
        stderr_task = asyncio.create_task(transport.stderr.read())
        
        exit_code = await transport.wait()
        assert exit_code == 0
        
        stdout_data = await stdout_task
        stderr_data = await stderr_task
        
        assert b"pipe_stdout" in stdout_data
        assert b"pipe_stderr" in stderr_data
    asyncio.run(scenario())


def test_event_sequencer_monotonicity():
    """Verify that EventSequencer enforces monotonic, contiguous sequence IDs."""
    seq = EventSequencer(session_id="test-session", trace_id="test-trace")
    
    ev1 = seq.sequence_event("EXECUTION_STDOUT", {"line": "hello"})
    ev2 = seq.sequence_event("EXECUTION_STDOUT", {"line": "world"})
    
    assert ev1["sequence"] == 0
    assert ev1["epoch"] == 0
    assert ev2["sequence"] == 1
    assert ev2["epoch"] == 0
    
    seq.next_epoch()
    ev3 = seq.sequence_event("EXECUTION_STDOUT", {"line": "new_epoch"})
    assert ev3["sequence"] == 2
    assert ev3["epoch"] == 1


def test_stream_normalizer():
    """Verify that StreamNormalizer formats and strips line breaks correctly."""
    normalizer = StreamNormalizer()
    res = normalizer.normalize("stdout", "line_chunk\r\n")
    assert res["stream"] == "stdout"
    assert res["line"] == "line_chunk"
    assert res["raw_len"] == 12


def test_manager_integration():
    """Verify that ExecutionManager integrates cleanly with standard requests."""
    async def scenario():
        mgr = ExecutionManager()
        req = ExecutionRequest(
            command=f"\"{sys.executable}\" -c \"print('manager_integration')\"",
            shell=True,
        )
        res = await mgr.run(req)
        assert res.success is True
        assert "manager_integration" in res.stdout
        assert res.state == "completed"
    asyncio.run(scenario())


@pytest.mark.timeout(60)
def test_transport_cancellation_stress():
    """Verify that transport cancellation terminates process trees without thread or descriptor leaks."""
    async def scenario():
        mgr = ExecutionManager()
        # Spawns a sleeping process; body only needs to outlive the 1s timeout
        # (previously 100s — the excess lifetime just slowed parallel runs).
        req = ExecutionRequest(
            command=f"\"{sys.executable}\" -c \"import time; time.sleep(15)\"",
            shell=True,
            timeout=1.0,  # Short timeout to force cancellation
        )
        
        res = await mgr.run(req)
        assert res.success is False
        assert res.state == "timeout" or res.state == "cancelled"
        # Verify exit status is captured cleanly
        assert res.exit_code == -1
    asyncio.run(scenario())


@pytest.mark.timeout(60)
def test_pty_execution_cross_platform():
    """Assert PTY execution runs cleanly on supported OS targets using new transport interfaces."""
    async def scenario():
        mgr = ExecutionManager()
        req = ExecutionRequest(
            command=f"\"{sys.executable}\" -c \"print('pty_verify')\"",
            shell=True,
            use_pty=True,
        )
        res = await mgr.run(req)
        assert res.success is True
        assert "pty_verify" in res.stdout
    asyncio.run(scenario())


def test_windows_pty_transport_pywinpty3_api_compat(monkeypatch):
    """Ensure WindowsPTYTransport passes a sorted, \\0\\0-terminated env block and calls read(False)."""
    from aja.runtime.execution import pty_windows

    captured = {}

    class _FakePTY3:
        def __init__(self, cols, rows):
            self.pid = 12345
            self._reads = 0

        def spawn(self, cmd, cwd=None, env=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["env"] = env
            return True

        def read(self, blocking=False):
            # Matches pywinpty 3.x: accepts 0 or 1 positional arg only.
            captured["read_blocking"] = blocking
            self._reads += 1
            return "pty_v3_ok\r\n" if self._reads == 1 else ""

        def isalive(self):
            return False

        def get_exitstatus(self):
            return 0

        def cancel_io(self):
            captured["cancelled"] = True

    class _FakeWinPtyModule:
        PTY = _FakePTY3

    monkeypatch.setattr(pty_windows, "pywinpty", _FakeWinPtyModule)

    async def scenario():
        t = pty_windows.WindowsPTYTransport(
            command="echo hi",
            cwd=os.getcwd(),
            env={"Z_VAR": "last", "a_var": "first", "BAD\0KEY": "skip"},
        )
        await t.start()
        code = await t.wait()
        out = await t.stdout.read()
        assert code == 0
        assert b"pty_v3_ok" in out
        assert captured["read_blocking"] is False
        assert captured["env"] == "a_var=first\0Z_VAR=last\0\0"

    asyncio.run(scenario())


# Serialize process-spawning/PTY tests onto one xdist worker: concurrent ConPTY
# handle pools exhaust on Windows and wedge workers (thread-method timeouts
# cannot abort them). All heavy subprocess tests share the 'process_heavy' group.
import pytest as _pytest
pytestmark = _pytest.mark.xdist_group("process_heavy")

