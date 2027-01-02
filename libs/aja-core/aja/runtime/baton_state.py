"""
Unified Atomic JSON Baton Schema v2 — pure-Python mission-state batons.

v1 legacy layout: JSON dict with objective/run_id/history/metadata (no
schema_version, or schema_version == 1).

v2 layout: single unified atomic JSON file (`baton_<code>.json`) carrying
envelope metadata (code, timestamp, ttl, reflected) alongside mission state:
    schema_version  int      (= SCHEMA_VERSION == 2)
    created_at      str      (ISO-8601 UTC timestamp)
    objective       str
    run_id          str
    trace_id        str
    history         list     (verbatim turn entries)
    metadata        dict     (arbitrary metadata + task-level keys)

Writes go through a same-directory temp file with flush() + os.fsync() +
close + os.replace() (with brief retry on transient Windows PermissionError)
so readers scanning `BATON_DIR.glob("*.json")` never see partial files or
double-count companion files.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

SCHEMA_VERSION = 2

_CORE_STATE_KEYS = ("objective", "run_id", "history", "metadata")
_ENVELOPE_KEYS = ("code", "timestamp", "ttl", "reflected")
_RESERVED_TOP_KEYS = (
    *_CORE_STATE_KEYS,
    "schema_version",
    "created_at",
    "trace_id",
    *_ENVELOPE_KEYS,
)


class BatonCorruptionError(ValueError):
    """Raised when a baton file is truncated, unreadable, or malformed."""


def atomic_write_json(path: Union[str, Path], payload: Dict[str, Any], *, indent: Optional[int] = None) -> None:
    """Atomically write a JSON object to ``path`` using a same-dir temp file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        last_err: Optional[PermissionError] = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _turn_timestamp(turn: Dict[str, Any], fallback: Optional[float] = None) -> float:
    """Best-effort per-turn timestamp extraction from common key spellings."""
    base = fallback if fallback is not None else time.time()
    for key in ("timestamp", "time", "ts"):
        raw = turn.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return float(base)


def _ts_from_turn_dict(turn: Dict[str, Any]) -> Optional[float]:
    for key in ("timestamp", "time", "ts"):
        raw = turn.get(key)
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str):
            try:
                return float(raw)
            except ValueError:
                continue
    return None


def _parse_created_at(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _extract_envelope(source: Dict[str, Any]) -> Dict[str, Any]:
    return {k: source[k] for k in _ENVELOPE_KEYS if k in source}


def build_baton_dict(
    state: Dict[str, Any],
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Build a canonical unified JSON v2 baton dict from a mission state dict.

    Expected state shape: ``{"objective": str, "run_id": str,
    "history": [...], "metadata": {...}}``. Extra non-core keys on ``state``
    are folded into ``metadata`` (preserving task-level key delegation);
    keys in ``extra`` (e.g. ``code``, ``timestamp``, ``ttl``, ``reflected``)
    are placed at top level so ``to_state()`` keeps its exact 4-key shape.
    """
    raw_history = state.get("history")
    history = list(raw_history) if raw_history is not None else []
    raw_meta = state.get("metadata", {})
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    for k, v in state.items():
        if k not in _RESERVED_TOP_KEYS:
            metadata[k] = v

    envelope = _extract_envelope(state)
    if extra:
        envelope.update(extra)

    doc: Dict[str, Any] = {
        **envelope,
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "objective": str(state.get("objective", "")),
        "run_id": str(state.get("run_id", "unknown")),
        "trace_id": str(metadata.get("trace_id", "")),
        "history": history,
        "metadata": metadata,
    }
    return doc


def build_baton_v1_dict(
    state: Dict[str, Any],
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a legacy v1 JSON baton dict (used when AJA_BATON_SCHEMA=1)."""
    raw_history = state.get("history")
    history = list(raw_history) if raw_history is not None else []
    raw_meta = state.get("metadata", {})
    metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    for k, v in state.items():
        if k not in _RESERVED_TOP_KEYS:
            metadata[k] = v

    envelope = _extract_envelope(state)
    if extra:
        envelope.update(extra)

    return {
        **envelope,
        "schema_version": 1,
        "objective": str(state.get("objective", "")),
        "run_id": str(state.get("run_id", "unknown")),
        "history": history,
        "metadata": metadata,
    }


def build_baton_buffer(
    state: Dict[str, Any],
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> bytes:
    """Serialize a mission state into UTF-8 JSON v2 bytes (RAM cache)."""
    doc = build_baton_dict(state, extra=extra)
    return json.dumps(doc, ensure_ascii=False).encode("utf-8")


def write_baton_v2(
    path: Union[str, Path],
    state: Dict[str, Any],
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Atomically write a mission state as a unified v2 JSON baton file."""
    atomic_write_json(path, build_baton_dict(state, extra=extra))


def _state_from_dict(data: Dict[str, Any]) -> Any:
    """Construct ColumnarBatonState (v2) or LegacyJSONState (v1) from a parsed dict."""
    if not isinstance(data, dict):
        raise BatonCorruptionError("Baton JSON payload must be an object")

    history = data.get("history", [])
    metadata = data.get("metadata", {})
    if not isinstance(history, list) or not isinstance(metadata, dict):
        raise BatonCorruptionError("Baton history/metadata JSON has wrong types")

    raw_version = data.get("schema_version")
    if raw_version is None or raw_version == 1:
        legacy = LegacyJSONState(
            {
                "objective": str(data.get("objective") or ""),
                "run_id": str(data.get("run_id") or ""),
                "history": history,
                "metadata": metadata,
            }
        )
        legacy._envelope = _extract_envelope(data)
        return legacy

    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise BatonCorruptionError(f"Invalid baton schema_version: {raw_version!r}")

    if raw_version == SCHEMA_VERSION:
        return ColumnarBatonState(data)

    raise BatonCorruptionError(f"Unsupported baton schema_version: {raw_version}")


def state_from_buffer(buffer: Union[bytes, bytearray, memoryview, Dict[str, Any]]) -> Any:
    """Read a state object from UTF-8 JSON bytes (RAM cache fast path) or a dict."""
    if isinstance(buffer, dict):
        return _state_from_dict(copy.deepcopy(buffer))
    try:
        raw_bytes = bytes(buffer)
        text = raw_bytes.decode("utf-8")
        obj = json.loads(text)
    except BatonCorruptionError:
        raise
    except Exception as e:
        raise BatonCorruptionError(f"Unreadable baton JSON payload: {e}") from e

    if not isinstance(obj, dict):
        raise BatonCorruptionError("Baton JSON payload must be an object")

    return _state_from_dict(obj)


def read_baton(path: Union[str, Path], mmap: bool = True) -> Any:
    """
    Read a unified JSON baton file, auto-detecting v2 vs v1.

    ``mmap`` is retained for API compatibility and treated as a no-op.
    Returns ColumnarBatonState (v2) or LegacyJSONState (v1).
    Raises BatonCorruptionError for truncated, unreadable, or corrupt payloads.
    """
    _ = mmap
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError as e:
        raise BatonCorruptionError(f"Corrupt or truncated baton file {path}: {e}") from e
    return state_from_buffer(raw_bytes)


class ColumnarBatonState:
    """
    Pure-Python wrapper over a unified JSON v2 baton dict.

    Retains the public name and API of the former Arrow-backed wrapper,
    supporting both attribute-style access (.objective, .metadata, ...) and
    legacy dict indexing (state["objective"], state["metadata"]["trace_id"]).
    """

    def __init__(self, data: Dict[str, Any]):
        if not isinstance(data, dict):
            raise BatonCorruptionError("Baton v2 state requires a dict")
        raw_version = data.get("schema_version")
        if raw_version != SCHEMA_VERSION or isinstance(raw_version, bool):
            raise BatonCorruptionError(
                f"Not a v2 baton schema_version: {raw_version!r}"
            )
        history = data.get("history", [])
        metadata = data.get("metadata", {})
        if not isinstance(history, list) or not isinstance(metadata, dict):
            raise BatonCorruptionError("Baton history/metadata JSON has wrong types")

        self._objective: str = str(data.get("objective") or "")
        self._run_id: str = str(data.get("run_id") or "")
        self._history: List[Any] = copy.deepcopy(history)
        self._metadata: Dict[str, Any] = copy.deepcopy(metadata)
        self._schema_version: int = SCHEMA_VERSION
        self._created_at: Optional[datetime] = _parse_created_at(data.get("created_at"))
        self._envelope: Dict[str, Any] = _extract_envelope(data)

    # -- scalar properties -------------------------------------------------

    @property
    def objective(self) -> str:
        return self._objective

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def trace_id(self) -> str:
        return self._metadata.get("trace_id", "")

    @property
    def metadata(self) -> Dict[str, Any]:
        return self._metadata

    @property
    def schema_version(self) -> int:
        return self._schema_version

    @property
    def created_at(self) -> Optional[datetime]:
        return self._created_at

    @property
    def envelope(self) -> Dict[str, Any]:
        """Envelope keys (code, timestamp, ttl, reflected) persisted at top level."""
        return dict(self._envelope)

    # -- turn access -------------------------------------------------------

    def __bool__(self) -> bool:
        return True

    def __len__(self) -> int:
        return len(self._history)

    def _normalize_turn(self, turn: Any, fallback_ts: float) -> Dict[str, Any]:
        if not isinstance(turn, dict):
            return {"role": "", "content": str(turn), "ts": fallback_ts}
        role = turn.get("role", "")
        content = turn.get("content", "")
        return {
            "role": str(role) if role is not None else "",
            "content": "" if content is None else str(content),
            "ts": _turn_timestamp(turn, fallback=fallback_ts),
        }

    def turn(self, i: int) -> Dict[str, Any]:
        n = len(self._history)
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError(f"turn index out of range: {i}")
        return self._normalize_turn(self._history[i], fallback_ts=0.0)

    def iter_turns(self, start: int = 0, stop: Optional[int] = None) -> Iterator[Dict[str, Any]]:
        n = len(self._history)
        start = max(0, start)
        stop = n if stop is None else min(stop, n)
        for i in range(start, stop):
            yield self._normalize_turn(self._history[i], fallback_ts=0.0)

    def to_list(self) -> List[Dict[str, Any]]:
        return list(self.iter_turns())

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe snapshot consumed by the activity journal (replay path)."""
        return self.to_state()

    # -- legacy-shape compatibility ----------------------------------------

    def to_state(self) -> Dict[str, Any]:
        """Exact legacy pickup() dict shape (trace_id lives inside metadata)."""
        return {
            "objective": self._objective,
            "run_id": self._run_id,
            "history": copy.deepcopy(self._history),
            "metadata": copy.deepcopy(self._metadata),
        }

    # -- dict-compat surface -----------------------------------------------

    _KEYS: Tuple[str, ...] = _CORE_STATE_KEYS

    def __getitem__(self, key: str) -> Any:
        if key == "objective":
            return self._objective
        if key == "run_id":
            return self._run_id
        if key == "metadata":
            return self._metadata
        if key == "history":
            return copy.deepcopy(self._history)
        if key in self._metadata:
            return self._metadata[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return key in self._KEYS or (isinstance(key, str) and key in self._metadata)

    def keys(self):
        return list(dict.fromkeys(list(self._KEYS) + list(self._metadata.keys())))

    def items(self):
        for k in self.keys():
            yield (k, self.get(k))

    def values(self):
        for k in self.keys():
            yield self.get(k)

    def __iter__(self):
        return iter(self.keys())

    def with_updates(self, updates: Dict[str, Any]) -> ColumnarBatonState:
        """Produce an updated ColumnarBatonState preserving v2 schema and envelope."""
        state = self.to_state()
        metadata = dict(state.get("metadata", {}))
        envelope = dict(self._envelope)
        for k, v in updates.items():
            if k in ("objective", "run_id", "history"):
                state[k] = v
            elif k == "metadata":
                if isinstance(v, dict):
                    metadata.update(v)
            elif k in _ENVELOPE_KEYS:
                envelope[k] = v
            else:
                metadata[k] = v
        state["metadata"] = metadata
        return ColumnarBatonState(build_baton_dict(state, extra=envelope))

    def __repr__(self) -> str:
        return (
            f"ColumnarBatonState(v{self.schema_version}, turns={len(self)}, "
            f"run_id={self.run_id!r})"
        )


class LegacyJSONState(dict):
    """
    v1 baton state: a plain dict in the exact legacy pickup shape
    ({"objective","run_id","history","metadata"}), augmented with the same
    accessor API as ColumnarBatonState.
    """

    @property
    def objective(self) -> str:
        return self.get("objective", "")

    @property
    def run_id(self) -> str:
        return self.get("run_id", "")

    @property
    def metadata(self) -> Dict[str, Any]:
        return self.get("metadata", {})

    @property
    def trace_id(self) -> str:
        return self.metadata.get("trace_id", "")

    @property
    def schema_version(self) -> int:
        return 1

    @property
    def created_at(self) -> Optional[datetime]:
        return None

    @property
    def envelope(self) -> Dict[str, Any]:
        """Envelope keys (code, timestamp, ttl, reflected) persisted at top level."""
        return dict(getattr(self, "_envelope", {}))

    def __bool__(self) -> bool:
        return True

    def __len__(self) -> int:
        return len(self.get("history", []))

    def turn(self, i: int) -> Dict[str, Any]:
        history = self.get("history", [])
        turn = history[i]
        if not isinstance(turn, dict):
            return {"role": "", "content": str(turn), "ts": 0.0}
        role = turn.get("role", "")
        content = turn.get("content", "")
        ts = _ts_from_turn_dict(turn)
        return {
            "role": str(role) if role is not None else "",
            "content": "" if content is None else str(content),
            "ts": float(ts) if ts is not None else 0.0,
        }

    def iter_turns(self, start: int = 0, stop: Optional[int] = None) -> Iterator[Dict[str, Any]]:
        history = self.get("history", [])
        stop = len(history) if stop is None else min(stop, len(history))
        for i in range(max(0, start), stop):
            yield self.turn(i)

    def to_list(self) -> List[Dict[str, Any]]:
        return list(self.iter_turns())

    def to_state(self) -> Dict[str, Any]:
        return dict(self)

    def with_updates(self, updates: Dict[str, Any]) -> "LegacyJSONState":
        new_state = dict(self)
        metadata = dict(new_state.get("metadata", {}))
        envelope = self.envelope
        for k, v in updates.items():
            if k in ("objective", "run_id", "history"):
                new_state[k] = v
            elif k == "metadata":
                if isinstance(v, dict):
                    metadata.update(v)
            elif k in _ENVELOPE_KEYS:
                envelope[k] = v
            else:
                metadata[k] = v
        new_state["metadata"] = metadata
        updated = LegacyJSONState(new_state)
        updated._envelope = envelope
        return updated
