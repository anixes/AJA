"""
Unified Atomic JSON Baton Schema v2 — contract test matrix.

Covers:
- v2 round-trip fidelity (varied turn shapes, unicode, empty history)
- v1 legacy file readability via pickup -> LegacyJSONState
- v1 -> v2 upgrade read path
- truncated/malformed .json -> BatonCorruptionError (never a silent {})
- fleet loop on v2: capture -> transmit-format payload -> HMAC receive -> pickup
- RAM-cache path identical to disk path
- AJA_BATON_SCHEMA=1 still writes v1 files; reader stays compat both ways
- Single unified baton_<code>.json file (never companion .arrow/.json pairs)
"""

import base64
import hashlib
import hmac
import json
import uuid

import pytest

from aja.runtime.baton_state import (
    SCHEMA_VERSION,
    BatonCorruptionError,
    ColumnarBatonState,
    LegacyJSONState,
    read_baton,
    state_from_buffer,
)
from aja.runtime.handover import BatonManager


@pytest.fixture
def manager():
    return BatonManager()


def _write_v1_file(json_path, objective, run_id, history, metadata, *, code=None):
    doc = {
        "objective": objective,
        "run_id": run_id,
        "history": history,
        "metadata": metadata,
    }
    if code is not None:
        doc["code"] = code
        doc["timestamp"] = 0.0
        doc["ttl"] = 3600
    json_path.write_text(json.dumps(doc), encoding="utf-8")


def _seed_v1_baton(manager, code="V1CON1", history=None, metadata=None):
    baton_path = manager.baton_dir / f"baton_{code}.json"
    _write_v1_file(
        baton_path,
        "Legacy contract objective",
        "v1-run",
        history if history is not None else [{"role": "user", "content": "legacy hello"}],
        metadata if metadata is not None else {"trace_id": "trace-v1"},
        code=code,
    )
    return code


# ---------------------------------------------------------------------------
# 1. v2 round-trip fidelity
# ---------------------------------------------------------------------------

VARIED_HISTORY = [
    {"role": "user", "content": "héllo 世界 🚀 unicode content"},
    {"role": "assistant", "content": "with timestamp", "timestamp": 1234.5},
    {"role": "user", "content": "string ts", "ts": "1700000000.25"},
    {"role": "tool", "content": "alt key", "time": 7},
    {
        "role": "assistant",
        "content": "extra payload keys",
        "tool_calls": [{"name": "run_shell_command", "args": {"cmd": "ls"}}],
    },
]


@pytest.mark.parametrize("history", [
    VARIED_HISTORY,
    [],
    [{"content": "no role key"}],
    ["non-dict turn survives verbatim", {"role": "user", "content": "mixed"}],
])
def test_v2_round_trip_fidelity(manager, monkeypatch, history):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    state_in = {
        "run_id": f"rt-{uuid.uuid4().hex[:8]}",
        "history": history,
        "metadata": {"k": "v", "nested": {"π": 3.14}},
    }
    code = manager.capture("Round-trip objective ✅", state_in, trace_id="trace-rt")
    assert (manager.baton_dir / f"baton_{code}.json").exists()
    assert not (manager.baton_dir / f"baton_{code}.arrow").exists()

    # RAM-cache path
    cached = manager.pickup(code)
    assert isinstance(cached, ColumnarBatonState)
    assert cached.schema_version == SCHEMA_VERSION == 2
    assert cached.to_state() == {
        "objective": "Round-trip objective ✅",
        "run_id": state_in["run_id"],
        "history": history,
        "metadata": {**state_in["metadata"], "trace_id": "trace-rt"},
    }

    # Cold disk path is identical
    manager.clear_memory_cache()
    cold = manager.pickup(code)
    assert cold.to_state() == cached.to_state()

    # Per-turn access agrees with the exact history for dict turns
    assert len(cold) == len(history)
    for i, expected in enumerate(history):
        if isinstance(expected, dict):
            turn = cold.turn(i)
            assert turn["content"] == str(expected.get("content", "") if expected.get("content") is not None else "")
            assert turn["role"] == expected.get("role", "")


def test_v2_empty_history_len_zero(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    code = manager.capture(
        "empty",
        {"run_id": "e1", "history": [], "metadata": {}},
        trace_id="t-empty",
    )
    state = manager.pickup(code)
    assert len(state) == 0
    assert list(state.iter_turns()) == []
    assert state.to_state()["history"] == []


# ---------------------------------------------------------------------------
# 2 + 3. v1 file readable / v1->v2 upgrade read
# ---------------------------------------------------------------------------

def test_v1_file_pickup_returns_legacy_json_state(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    history = [{"role": "user", "content": "legacy contract"}, {"role": "assistant", "content": "ok"}]
    code = _seed_v1_baton(manager, history=history)

    state = manager.pickup(code)
    assert isinstance(state, LegacyJSONState)
    assert not isinstance(state, ColumnarBatonState)
    assert state["objective"] == "Legacy contract objective"
    assert state["run_id"] == "v1-run"
    assert state["history"] == history
    assert state["metadata"]["trace_id"] == "trace-v1"
    assert state.schema_version == 1


def test_v1_bytes_readable_via_new_reader(tmp_path):
    """v1 JSON bytes read directly by the v2-aware reader still work."""
    path = tmp_path / "upgrade.json"
    history = [{"role": "user", "content": "upgrade me"}]
    _write_v1_file(path, "Upgrade objective", "v1-up", history, {"trace_id": "tr-up"})

    state = read_baton(path)
    assert isinstance(state, LegacyJSONState)
    assert state.to_state()["history"] == history

    from_buffer = state_from_buffer(path.read_bytes())
    assert isinstance(from_buffer, LegacyJSONState)
    assert from_buffer["objective"] == "Upgrade objective"


def test_v2_reader_ignores_env_when_reading_v2_files(manager, monkeypatch):
    """Reader auto-detects: env=1 must not downgrade reads of existing v2 files."""
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    code = manager.capture(
        "detect me",
        {"run_id": "d2", "history": VARIED_HISTORY, "metadata": {}},
        trace_id="t-d2",
    )
    baton_path = manager.baton_dir / f"baton_{code}.json"

    monkeypatch.setenv("AJA_BATON_SCHEMA", "1")
    state = read_baton(baton_path)
    assert isinstance(state, ColumnarBatonState)
    assert state.schema_version == 2


# ---------------------------------------------------------------------------
# 4. Truncated/malformed .json -> BatonCorruptionError
# ---------------------------------------------------------------------------

def test_truncated_baton_raises_corruption_not_empty_dict(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    code = manager.capture(
        "to be truncated",
        {"run_id": "tc", "history": VARIED_HISTORY, "metadata": {}},
        trace_id="t-tc",
    )
    manager.clear_memory_cache()
    baton_path = manager.baton_dir / f"baton_{code}.json"
    data = baton_path.read_bytes()
    baton_path.write_bytes(data[: len(data) // 2])

    with pytest.raises(BatonCorruptionError):
        manager.pickup(code)
    with pytest.raises(BatonCorruptionError):
        read_baton(baton_path)
    with pytest.raises(BatonCorruptionError):
        read_baton(baton_path, mmap=False)

    # Non-dict JSON also raises BatonCorruptionError
    baton_path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(BatonCorruptionError):
        manager.pickup(code)
    with pytest.raises(BatonCorruptionError):
        read_baton(baton_path)


# ---------------------------------------------------------------------------
# 5. Fleet loop on v2 (capture -> transmit-format payload -> HMAC receive -> pickup)
# ---------------------------------------------------------------------------

def test_fleet_loop_v2_end_to_end_with_hmac(manager, tmp_path, monkeypatch):
    secret = "fleet-shared-secret"
    monkeypatch.setenv("AJA_BATON_SECRET", secret)
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)

    sender = manager
    code = sender.capture(
        "Fleet mission objective",
        {"run_id": "fleet-run", "history": VARIED_HISTORY, "metadata": {"origin": "host-a"}},
        trace_id="trace-fleet",
    )

    raw_baton = (sender.baton_dir / f"baton_{code}.json").read_bytes()
    doc = json.loads(raw_baton.decode("utf-8"))
    meta = {k: doc[k] for k in ("code", "timestamp", "ttl") if k in doc}
    payload = {
        "code": code,
        "meta": meta,
        "baton_data_b64": base64.b64encode(raw_baton).decode("utf-8"),
    }
    body = json.dumps(payload).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    receiver = BatonManager()
    receiver.baton_dir = tmp_path / f"remote-{uuid.uuid4().hex}"
    receiver.baton_dir.mkdir(parents=True, exist_ok=True)

    received_code = receiver.receive_baton(payload, signature=signature, raw_body=body)
    assert received_code == code
    assert list(receiver.baton_dir.glob("*.json")) == [receiver.baton_dir / f"baton_{code}.json"]

    state = receiver.pickup(received_code)
    assert isinstance(state, ColumnarBatonState)
    assert state.objective == "Fleet mission objective"
    assert state.metadata["origin"] == "host-a"
    assert state.trace_id == "trace-fleet"

    receiver.clear_memory_cache()
    cold = receiver.pickup(received_code)
    assert cold.to_state() == state.to_state()


def test_fleet_loop_rejects_tampered_payload(manager, tmp_path, monkeypatch):
    monkeypatch.setenv("AJA_BATON_SECRET", "fleet-secret-2")
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)

    code = manager.capture(
        "tamper target",
        {"run_id": "tamper-run", "history": [{"role": "user", "content": "x"}], "metadata": {}},
        trace_id="t-tamper",
    )
    raw_baton = (manager.baton_dir / f"baton_{code}.json").read_bytes()
    doc = json.loads(raw_baton.decode("utf-8"))
    meta = {k: doc[k] for k in ("code", "timestamp", "ttl") if k in doc}
    payload = {
        "code": code,
        "meta": meta,
        "baton_data_b64": base64.b64encode(raw_baton).decode("utf-8"),
    }
    body = json.dumps(payload).encode("utf-8")

    receiver = BatonManager()
    receiver.baton_dir = tmp_path / f"remote-{uuid.uuid4().hex}"
    receiver.baton_dir.mkdir(parents=True, exist_ok=True)

    bad_sig = hmac.new(b"wrong-secret", body, hashlib.sha256).hexdigest()
    with pytest.raises(ValueError, match="[Ss]ignature"):
        receiver.receive_baton(payload, signature=bad_sig, raw_body=body)

    tampered_body = json.dumps({**payload, "meta": {**payload["meta"], "ttl": 1}}).encode("utf-8")
    good_sig_for_original = hmac.new(b"fleet-secret-2", body, hashlib.sha256).hexdigest()
    with pytest.raises(ValueError, match="[Ss]ignature"):
        receiver.receive_baton(payload, signature=good_sig_for_original, raw_body=tampered_body)


def test_receive_rejects_non_json_binary_payload(tmp_path, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SECRET", raising=False)
    receiver = BatonManager()
    receiver.baton_dir = tmp_path
    bad_b64 = base64.b64encode(b"\x00\x01\x02not-json").decode("utf-8")
    with pytest.raises(ValueError, match="JSON"):
        receiver.receive_baton(
            {"code": "BIN001", "meta": {}, "arrow_data_b64": bad_b64},
            allow_unsigned=True,
        )


# ---------------------------------------------------------------------------
# 6. RAM-cache vs disk equivalence
# ---------------------------------------------------------------------------

def test_ram_cache_identical_to_disk(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    code = manager.capture(
        "cache vs disk",
        {"run_id": "cd-run", "history": VARIED_HISTORY, "metadata": {}},
        trace_id="t-cd",
    )

    via_cache = manager.pickup(code)
    assert via_cache is not None
    manager.clear_memory_cache()
    via_disk = manager.pickup(code)

    assert via_disk is not None
    assert via_cache.to_state() == via_disk.to_state()
    assert list(via_cache.iter_turns()) == list(via_disk.iter_turns())


# ---------------------------------------------------------------------------
# 7. AJA_BATON_SCHEMA=1 still produces v1 files
# ---------------------------------------------------------------------------

def test_env_schema_1_writes_v1_and_reads_back_legacy(manager, monkeypatch):
    monkeypatch.setenv("AJA_BATON_SCHEMA", "1")
    code = manager.capture(
        "forced legacy write",
        {"run_id": "f1-run", "history": VARIED_HISTORY, "metadata": {}},
        trace_id="t-f1",
    )
    baton_path = manager.baton_dir / f"baton_{code}.json"
    raw = json.loads(baton_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert "created_at" not in raw
    assert {"objective", "run_id", "history", "metadata"}.issubset(raw.keys())

    manager.clear_memory_cache()
    state = manager.pickup(code)
    assert isinstance(state, LegacyJSONState)
    assert state["objective"] == "forced legacy write"
    assert state.to_state()["history"] == VARIED_HISTORY


# ---------------------------------------------------------------------------
# 8. Pure-Python worker baton reader compatibility & corruption handling
# ---------------------------------------------------------------------------

def test_worker_ipc_reader_handles_variants_and_truncation(tmp_path):
    """
    Worker baton reads handle:
    - legacy single-key {"payload": "<json>"} JSON wrappers
    - plain JSON worker baton dicts
    - truncated/corrupted files raising a clean typed RuntimeError
    """
    from aja.runtime.handover import read_baton_ipc, write_baton_ipc

    # 1. Legacy single-key payload wrapper
    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(
        json.dumps({"payload": json.dumps({"id": "w-guard", "task": "recover", "status": "pending"})}),
        encoding="utf-8",
    )
    recovered = read_baton_ipc(wrapped, mmap=False)
    assert recovered["id"] == "w-guard"
    assert recovered["task"] == "recover"

    # 2. Direct round-trip
    solid = tmp_path / "solid.json"
    write_baton_ipc(solid, {"id": "w-solid", "task": "run", "status": "completed"})
    solid_data = read_baton_ipc(solid, mmap=False)
    assert solid_data["id"] == "w-solid"
    assert solid_data["status"] == "completed"

    # 3. Truncated file: clean typed RuntimeError
    trunc = tmp_path / "trunc.json"
    raw = solid.read_bytes()
    trunc.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(RuntimeError):
        read_baton_ipc(trunc, mmap=False)


def test_pickup_resolves_relative_arrow_ref_with_inline_state(manager):
    """Regression: relative arrow_ref inside baton_dir must resolve relative to baton_dir, not CWD."""
    import time

    code = "REL001"
    baton_path = manager.baton_dir / f"baton_{code}.json"
    baton_path.write_text(
        json.dumps(
            {
                "code": code,
                "timestamp": time.time(),
                "ttl": 3600,
                "schema_version": 2,
                "objective": "inline survives relative arrow_ref",
                "run_id": "run-rel",
                "history": [],
                "metadata": {"trace_id": "tr-rel"},
                "arrow_ref": f"baton_{code}.arrow",
            }
        ),
        encoding="utf-8",
    )
    manager.clear_memory_cache(code)
    loaded = manager.pickup(code)
    assert loaded is not None
    assert loaded["objective"] == "inline survives relative arrow_ref"

    # Non-string arrow_ref must be rejected cleanly
    bad_code = "RELBAD"
    (manager.baton_dir / f"baton_{bad_code}.json").write_text(
        json.dumps({"code": bad_code, "objective": "bad", "arrow_ref": ["../escape"]}),
        encoding="utf-8",
    )
    manager.clear_memory_cache(bad_code)
    assert manager.pickup(bad_code) is None


def test_receive_baton_edge_cases(manager, monkeypatch):
    """Regression: exact 10 MiB limit, null timestamp/ttl fallback, and schema validation."""
    import time

    from aja.runtime.handover import _MAX_RECEIVED_BATON_BYTES

    secret = "contract-edge-secret"
    monkeypatch.setenv("AJA_BATON_SECRET", secret)

    def _sign_and_receive(payload_dict):
        body = json.dumps(payload_dict).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return manager.receive_baton(payload_dict, signature=sig, raw_body=body)

    # 1. Exact _MAX_RECEIVED_BATON_BYTES payload must be accepted
    pad = _MAX_RECEIVED_BATON_BYTES - len('{"a":""}')
    exact_json = ('{"a":"' + "x" * pad + '"}').encode("utf-8")
    assert len(exact_json) == _MAX_RECEIVED_BATON_BYTES
    code_max = _sign_and_receive(
        {
            "code": "MAX10M",
            "meta": {"timestamp": time.time(), "ttl": 3600},
            "baton_data_b64": base64.b64encode(exact_json).decode("utf-8"),
        }
    )
    assert code_max == "MAX10M"

    # 2. decoded timestamp=None / ttl=None must not clobber valid meta values
    null_ts_bytes = json.dumps(
        {"objective": "ok", "schema_version": 2, "history": [], "metadata": {}, "timestamp": None, "ttl": None}
    ).encode("utf-8")
    _sign_and_receive(
        {
            "code": "NTS001",
            "meta": {"timestamp": 1234.5, "ttl": 7200},
            "baton_data_b64": base64.b64encode(null_ts_bytes).decode("utf-8"),
        }
    )
    saved = json.loads((manager.baton_dir / "baton_NTS001.json").read_text(encoding="utf-8"))
    assert saved["timestamp"] == 1234.5
    assert saved["ttl"] == 7200

    # 3. Invalid schema_version or wrong history/metadata types must be rejected on receive
    for bad_doc in (
        {"objective": "bad", "schema_version": 99, "history": [], "metadata": {}},
        {"objective": "bad", "schema_version": 2, "history": "not-a-list", "metadata": {}},
        {"objective": "bad", "schema_version": 2, "history": [], "metadata": "not-a-dict"},
    ):
        with pytest.raises(ValueError):
            _sign_and_receive(
                {
                    "code": "BADSCH",
                    "meta": {"timestamp": time.time(), "ttl": 3600},
                    "baton_data_b64": base64.b64encode(json.dumps(bad_doc).encode("utf-8")).decode("utf-8"),
                }
            )


def test_update_task_v1_preserves_envelope_and_none_fields(tmp_path):
    """Regression: v1 -> v2 upgrade keeps envelope; build_baton_dict handles history=None; v1 turn normalizes None."""
    from aja.runtime.baton_state import build_baton_dict, read_baton, state_from_buffer

    v1_path = tmp_path / "baton_v1.json"
    v1_path.write_text(
        json.dumps(
            {
                "code": "V1UPG1",
                "timestamp": 123.0,
                "ttl": 7200,
                "reflected": True,
                "objective": "legacy task",
                "run_id": "run-v1",
                "history": [{"role": None, "content": None}],
                "metadata": {"k": 1},
            }
        ),
        encoding="utf-8",
    )

    legacy_state = state_from_buffer(v1_path.read_bytes())
    assert legacy_state.turn(0) == {"role": "", "content": "", "ts": 0.0}
    assert legacy_state.envelope == {"code": "V1UPG1", "timestamp": 123.0, "ttl": 7200, "reflected": True}

    manager = BatonManager()
    manager.update_task(v1_path, {"status": "done"})
    upgraded = read_baton(v1_path, mmap=False)
    assert upgraded.schema_version == 2
    assert upgraded["status"] == "done"
    assert upgraded.envelope == {"code": "V1UPG1", "timestamp": 123.0, "ttl": 7200, "reflected": True}

    doc = build_baton_dict({"objective": "x", "history": None, "metadata": None})
    assert doc["history"] == []
    assert doc["metadata"] == {}
