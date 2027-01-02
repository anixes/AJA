"""
Unified Atomic JSON Baton Schema v2 tests:
- per-turn access and exact legacy dict shape equivalence
- legacy v1 read compatibility
- AJA_BATON_SCHEMA env gating
- corruption detection (BatonCorruptionError)
- large-history pickup latency ceiling
"""

import json
import time

import pytest

from aja.runtime.baton_state import (
    SCHEMA_VERSION,
    BatonCorruptionError,
    ColumnarBatonState,
    LegacyJSONState,
    read_baton,
    write_baton_v2,
)
from aja.runtime.handover import BatonManager


HISTORY = [
    {"role": "user", "content": "Start the mission"},
    {"role": "assistant", "content": "Planning now", "timestamp": 1234.5},
    {"role": "user", "content": "Proceed"},
]


@pytest.fixture
def manager():
    return BatonManager()


def _capture_default(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    return manager.capture(
        "Columnar mission objective",
        {"run_id": "v2-run-1", "history": HISTORY, "metadata": {"k": "v"}},
        trace_id="trace-v2-1",
    )


def test_v2_round_trip(manager, monkeypatch):
    code = _capture_default(manager, monkeypatch)

    # Cache fast path returns a ColumnarBatonState
    state = manager.pickup(code)
    assert isinstance(state, ColumnarBatonState)
    assert state.schema_version == SCHEMA_VERSION == 2
    assert len(state) == len(HISTORY)
    for i, expected in enumerate(HISTORY):
        turn = state.turn(i)
        assert turn["role"] == expected.get("role", "")
        assert turn["content"] == expected["content"]
        assert isinstance(turn["ts"], float)

    # Cold disk path after cache clear
    manager.clear_memory_cache()
    cold = manager.pickup(code)
    assert isinstance(cold, ColumnarBatonState)
    assert cold.to_list()[1]["content"] == "Planning now"
    assert [t["content"] for t in cold.iter_turns(0, 2)] == [
        "Start the mission",
        "Planning now",
    ]


def test_to_state_legacy_shape_equivalence(manager, monkeypatch):
    code = _capture_default(manager, monkeypatch)
    state = manager.pickup(code)

    assert state["objective"] == "Columnar mission objective"
    assert state["run_id"] == "v2-run-1"
    assert state["metadata"]["trace_id"] == "trace-v2-1"
    assert state.metadata["trace_id"] == "trace-v2-1"

    legacy = state.to_state()
    assert set(legacy.keys()) == {"objective", "run_id", "history", "metadata"}
    assert legacy["history"] == HISTORY
    assert legacy["metadata"]["trace_id"] == "trace-v2-1"


def test_v1_file_still_readable(manager, monkeypatch):
    """A baton written without schema_version is pickup-compatible as v1."""
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    code = "V1AA01"
    baton_path = manager.baton_dir / f"baton_{code}.json"
    history = [{"role": "user", "content": "legacy hello"}]
    baton_path.write_text(
        json.dumps(
            {
                "code": code,
                "objective": "Legacy objective",
                "run_id": "v1-run",
                "history": history,
                "metadata": {"trace_id": "trace-v1"},
            }
        ),
        encoding="utf-8",
    )

    state = manager.pickup(code)
    assert isinstance(state, LegacyJSONState)
    assert state["objective"] == "Legacy objective"
    assert state["history"] == history
    assert state["metadata"]["trace_id"] == "trace-v1"
    assert len(state) == 1
    assert state.turn(0)["content"] == "legacy hello"


def test_env_schema_1_produces_v1_file(manager, monkeypatch):
    monkeypatch.setenv("AJA_BATON_SCHEMA", "1")
    code = manager.capture(
        "v1 forced",
        {"run_id": "force-v1", "history": [{"role": "user", "content": "x"}], "metadata": {}},
        trace_id="trace-f1",
    )
    raw = json.loads((manager.baton_dir / f"baton_{code}.json").read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert "created_at" not in raw
    assert "history" in raw


def test_truncated_baton_raises_corruption(manager, monkeypatch):
    code = _capture_default(manager, monkeypatch)
    manager.clear_memory_cache()
    baton_path = manager.baton_dir / f"baton_{code}.json"
    data = baton_path.read_bytes()
    baton_path.write_bytes(data[: len(data) // 2])

    with pytest.raises(BatonCorruptionError):
        manager.pickup(code)
    with pytest.raises(BatonCorruptionError):
        read_baton(baton_path)


def test_large_history_pickup_latency(manager, monkeypatch):
    monkeypatch.delenv("AJA_BATON_SCHEMA", raising=False)
    big_history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} payload"}
        for i in range(5000)
    ]
    code = manager.capture(
        "large history mission",
        {"run_id": "big-run", "history": big_history, "metadata": {}},
        trace_id="trace-big",
    )
    manager.clear_memory_cache()

    start = time.perf_counter()
    state = manager.pickup(code)
    elapsed = time.perf_counter() - start

    assert isinstance(state, ColumnarBatonState)
    assert len(state) == 5000
    assert state.turn(4999)["content"] == "turn 4999 payload"
    assert elapsed < 0.25, f"pickup took {elapsed*1000:.1f}ms (budget 250ms)"


def test_write_baton_v2_direct(tmp_path):
    path = tmp_path / "direct.json"
    write_baton_v2(
        path,
        {
            "objective": "direct",
            "run_id": "d1",
            "history": [{"role": "user", "content": "hey"}],
            "metadata": {"trace_id": "t9"},
        },
    )
    state = read_baton(path)
    assert isinstance(state, ColumnarBatonState)
    assert state.trace_id == "t9"
    assert state.schema_version == 2
