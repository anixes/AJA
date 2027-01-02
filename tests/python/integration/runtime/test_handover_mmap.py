import json

from aja.runtime.baton_state import read_baton
from aja.runtime.handover import BatonManager


def test_baton_unified_json_serialization(tmp_path):
    # Setup BatonManager with custom path
    manager = BatonManager()
    manager.baton_dir = tmp_path

    objective = "Test unified atomic JSON baton serialization"
    state = {
        "run_id": "test_json_run_123",
        "history": [
            {"role": "user", "content": "Hello AJA"},
            {"role": "assistant", "content": "I am ready to help you!"},
        ],
        "metadata": {
            "source": "unit_test",
            "iterations": 42,
        },
    }

    # 1. Capture to unified JSON baton
    code = manager.capture(objective, state)
    assert len(code) == 6

    # 2. Verify single unified JSON file exists (no companion .arrow file)
    json_path = tmp_path / f"baton_{code}.json"
    arrow_path = tmp_path / f"baton_{code}.arrow"
    assert json_path.exists()
    assert not arrow_path.exists()
    assert list(tmp_path.glob("*.json")) == [json_path]

    # 3. Inspect raw JSON and read via baton_state.read_baton (mmap no-op)
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert raw["code"] == code
    assert raw["objective"] == objective
    assert raw["run_id"] == state["run_id"]
    assert raw["history"] == state["history"]
    assert raw["metadata"]["source"] == state["metadata"]["source"]
    assert raw["metadata"]["iterations"] == state["metadata"]["iterations"]
    assert "trace_id" in raw["metadata"]

    direct = read_baton(json_path, mmap=True)
    assert direct["objective"] == objective

    # 4. Pickup using BatonManager (cache and cold disk paths)
    thawed = manager.pickup(code)
    assert thawed is not None
    assert thawed["objective"] == objective
    assert thawed["run_id"] == state["run_id"]
    assert thawed["history"] == state["history"]
    assert thawed["metadata"]["source"] == state["metadata"]["source"]
    assert thawed["metadata"]["iterations"] == state["metadata"]["iterations"]
    assert "trace_id" in thawed["metadata"]

    manager.clear_memory_cache()
    cold = manager.pickup(code)
    assert cold is not None
    assert cold.to_state() == thawed.to_state()
