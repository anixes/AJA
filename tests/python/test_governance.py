"""Tests for Phase 3 (Atomic Snapshots) & Phase 4 (Windows Subprocess Governance)."""
import asyncio
import os
import sys
from pathlib import Path
import pytest

from aja.runtime.snapshot import (
    MAGIC_HEADER,
    write_snapshot_atomic,
    read_snapshot_validated,
)
from aja.runtime.execution.governance import run_governed_process


def test_atomic_snapshot_roundtrip(tmp_path: Path):
    snap_path = tmp_path / "journal" / "snapshot.snap"
    state_payload = {"count": 42, "items": ["a", "b", "c"], "nested": {"key": "val"}}

    write_snapshot_atomic(
        path=snap_path,
        seq_no=10,
        schema_version="1.0.0",
        state=state_payload,
    )

    assert snap_path.exists()
    raw = snap_path.read_bytes()
    assert raw.startswith(MAGIC_HEADER)

    restored = read_snapshot_validated(snap_path)
    assert restored is not None
    assert restored["seq"] == 10
    assert restored["schema_version"] == "1.0.0"
    assert restored["state"] == state_payload


def test_snapshot_corruption_returns_none(tmp_path: Path):
    snap_path = tmp_path / "corrupted.snap"
    write_snapshot_atomic(
        path=snap_path,
        seq_no=1,
        schema_version="1.0.0",
        state={"ok": True},
    )

    # 1. Truncated header
    snap_path.write_bytes(b"SHORT")
    assert read_snapshot_validated(snap_path) is None

    # 2. Corrupted checksum or payload
    write_snapshot_atomic(
        path=snap_path,
        seq_no=2,
        schema_version="1.0.0",
        state={"ok": True},
    )
    raw = bytearray(snap_path.read_bytes())
    # Flip bytes in the payload
    raw[-1] ^= 0xFF
    snap_path.write_bytes(bytes(raw))
    assert read_snapshot_validated(snap_path) is None


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        test_atomic_snapshot_roundtrip(tp)
        print("test_atomic_snapshot_roundtrip: OK")
        test_snapshot_corruption_returns_none(tp)
        print("test_snapshot_corruption_returns_none: OK")
    print("ALL SNAPSHOT TESTS PASSED!")
