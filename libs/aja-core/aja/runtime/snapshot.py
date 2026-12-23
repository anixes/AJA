"""Atomic snapshot management for AJA runtime journals.

Implements a self-validating, checksummed snapshot blob structure with bounded
Windows retry loop for atomic renames (handling file lock collisions).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
import contextlib

__all__ = ["MAGIC_HEADER", "write_snapshot_atomic", "read_snapshot_validated"]

MAGIC_HEADER = b"AJASNAP\x01"


def write_snapshot_atomic(path: Path, seq_no: int, schema_version: str, state: dict) -> None:
    """Atomically write self-validating snapshot with bounded Windows rename retries."""
    payload = json.dumps(
        {
            "seq": seq_no,
            "schema_version": schema_version,
            "state": state,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    checksum = hashlib.sha256(payload).digest()
    blob = MAGIC_HEADER + len(payload).to_bytes(4, "big") + checksum + payload

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(
        f".tmp.{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex}"
    )

    try:
        with open(tmp_path, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())

        # Bounded retry loop for Windows file lock contention
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                time.sleep(0.02 * (2**attempt))

        raise IOError(f"Could not acquire file lock to rename snapshot {tmp_path} -> {path}")
    finally:
        if tmp_path.exists():
            with contextlib.suppress(Exception):
                tmp_path.unlink()


def read_snapshot_validated(path: Path) -> Optional[Dict[str, Any]]:
    """Reads and validates snapshot blob, returning None if corrupted or incomplete."""
    if not path.exists():
        return None

    try:
        data = path.read_bytes()
        min_header_len = len(MAGIC_HEADER) + 4 + 32
        if len(data) < min_header_len or not data.startswith(MAGIC_HEADER):
            return None

        offset = len(MAGIC_HEADER)
        payload_len = int.from_bytes(data[offset : offset + 4], "big")
        offset += 4
        expected_checksum = data[offset : offset + 32]
        offset += 32
        payload = data[offset : offset + payload_len]

        if hashlib.sha256(payload).digest() != expected_checksum:
            return None

        return json.loads(payload.decode("utf-8"))
    except Exception:
        return None

