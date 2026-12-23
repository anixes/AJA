import os
import sys
import zlib
import json
import pytest
from pathlib import Path
from aja.runtime.execution.contracts import ExecutionRequest, ExecutionSession, StateTransitionError
from aja.runtime.execution.sequencer import EventSequencer, TelemetryEmitter


def test_fsm_transition_contracts(tmp_path):
    """Verify that ExecutionSession enforces strict FSM state transitions."""
    req = ExecutionRequest(command="echo FSM")
    session = ExecutionSession(
        session_id="test-fsm",
        request=req,
        state="created",
        trace_id="test-trace",
        run_id="test-run",
        root=tmp_path,
        manifest_path=tmp_path / "manifest.json",
    )
    
    # Valid shifting: created -> starting -> running -> completed
    session.transition_to("starting")
    assert session.state == "starting"
    
    session.transition_to("running")
    assert session.state == "running"
    
    session.transition_to("completed")
    assert session.state == "completed"

    # Reset state to starting and test invalid shift
    session.state = "starting"
    with pytest.raises(StateTransitionError):
        # Shift directly starting -> completed is prohibited
        session.transition_to("completed")


def test_framed_log_crc32_and_repair(tmp_path):
    """Verify framed append protocol writes checksums and recovers from corrupted log tails cleanly."""
    seq = EventSequencer(session_id="test-repair", trace_id="trace-repair")
    emitter = TelemetryEmitter(tmp_path, seq)

    # 1. Emit three valid framed log entries
    emitter.emit("EXECUTION_START", {"msg": "First"})
    emitter.emit("EXECUTION_STDOUT", {"line": "Second"})
    emitter.emit("EXECUTION_FINISHED", {"status": "Third"})

    # Validate file contains framed signatures
    lines = emitter.timeline_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert all(line.startswith("FRAME:") for line in lines)

    # 2. Append a corrupted truncated frame at the tail
    with open(emitter.timeline_path, "a", encoding="utf-8") as f:
        f.write("FRAME:000000ff:badcrc32:{\"sequence\": 3, \"event_type\": \"EXECUTION_CORRUPT\", \"incomplete...\n")

    # 3. Invoke recovery check
    last_valid_seq = TelemetryEmitter.repair_journal(emitter.timeline_path)
    
    # Must recover and return sequence 2 (since index is 0, 1, 2)
    assert last_valid_seq == 2

    # Verify that the corrupted line was stripped and exactly 3 valid lines remain
    recovered_lines = emitter.timeline_path.read_text(encoding="utf-8").splitlines()
    assert len(recovered_lines) == 3
    assert not any("EXECUTION_CORRUPT" in l for l in recovered_lines)


def test_rust_token_batch_counting():
    """Verify PyO3 batch token counting correctly returns token lengths in a single GIL crossing."""
    try:
        from aja import aja_native
        has_native = True
    except ImportError:
        try:
            import aja_native
            has_native = True
        except ImportError:
            has_native = False

    if not has_native:
        pytest.skip("aja_native module is not installed or available.")

    texts = [
        "AJA is a durable execution runtime.",
        "Deterministic replay depends on sequential event order.",
        "Chunky boundaries optimize PyO3 performance."
    ]

    # Verify batch results match individual tiktoken counts
    batch_res = aja_native.count_tokens_batch(texts)
    assert len(batch_res) == 3
    
    individual_res = [aja_native.count_tokens(t) for t in texts]
    assert batch_res == individual_res


def test_frame_protocol_validates_utf8_byte_length_and_crc32(tmp_path):
    """FRAME: header length uses UTF-8 bytes and corrupt/mismatched frames are rejected."""
    import json
    import zlib
    from aja.runtime.execution.manager import ExecutionManager
    from aja.runtime.execution.sequencer import TelemetryEmitter, EventSequencer

    session_dir = tmp_path / "utf8-sess"
    session_dir.mkdir(parents=True, exist_ok=True)
    timeline = session_dir / "timeline.jsonl"

    # Write a valid raw UTF-8 frame (ensure_ascii=False makes byte len != char len)
    evt = {
        "event_type": "EXECUTION_STDOUT_LINE",
        "event_schema_version": "1.0",
        "sequence": 0,
        "session_id": "utf8-sess",
        "text": "héllo 🚀 мир",
    }
    raw_str = json.dumps(evt, ensure_ascii=False)
    raw_bytes = raw_str.encode("utf-8")
    assert len(raw_bytes) > len(raw_str)
    valid_crc = zlib.crc32(raw_bytes) & 0xFFFFFFFF
    timeline.write_text(
        f"FRAME:{len(raw_bytes):08x}:{valid_crc:08x}:{raw_str}\n"
        # Corrupt terminal event with wrong CRC must be ignored by orphan detector
        + f"FRAME:{len(raw_bytes):08x}:deadbeef:"
        + json.dumps({
            "event_type": "EXECUTION_SESSION_FINISHED",
            "sequence": 1,
            "session_id": "utf8-sess",
        })
        + "\n",
        encoding="utf-8",
    )

    mgr = ExecutionManager(project_root=tmp_path)
    mgr.base_dir = tmp_path
    mgr._detect_and_mark_orphaned_sessions()

    lines = timeline.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    crashed_parts = lines[2].split(":", 3)
    crashed_bytes = crashed_parts[3].encode("utf-8")
    assert int(crashed_parts[1], 16) == len(crashed_bytes)
    assert int(crashed_parts[2], 16) == (zlib.crc32(crashed_bytes) & 0xFFFFFFFF)
    assert json.loads(crashed_parts[3])["event_type"] == "EXECUTION_SESSION_CRASHED"

    # Sequencer emitter + repair_journal also validate UTF-8 byte lengths
    seq_dir = tmp_path / "seq-sess"
    emitter = TelemetryEmitter(seq_dir, EventSequencer("seq-sess"))
    emitter.emit("EXECUTION_STDOUT_LINE", {"text": "café 🚀"})
    last_seq = TelemetryEmitter.repair_journal(emitter.timeline_path)
    assert last_seq == 0
