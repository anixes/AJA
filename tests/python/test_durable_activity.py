"""Tests for Phase 2: Content-Addressed Activity Replay Identity."""
import pytest

from aja.runtime.execution.activity import (
    ActivityContext,
    durable_activity,
    set_activity_context,
)


def _run_coro(coro):
    """Drive pure coroutines without requiring platform socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        return e.value


class MockEmitter:
    def __init__(self):
        self.events = []

    def emit(self, event_type: str, data: dict):
        self.events.append({"event_type": event_type, **data})


def test_activity_id_deterministic_content_addressing():
    ctx = ActivityContext()

    id1 = ctx.activity_id_for("fetch_record", args=("user_123",), kwargs={"details": True})
    # Another call with same signature increments sequence counter
    id2 = ctx.activity_id_for("fetch_record", args=("user_123",), kwargs={"details": True})

    assert id1.startswith("fetch_record_")
    assert id2.startswith("fetch_record_")
    assert id1.endswith("_0")
    assert id2.endswith("_1")

    # Prefix digest should be identical because args are identical
    digest1 = id1.split("_")[2]
    digest2 = id2.split("_")[2]
    assert digest1 == digest2


def test_activity_id_distinct_for_different_names():
    ctx = ActivityContext()
    id_a = ctx.activity_id_for("action_a", args=(1,))
    id_b = ctx.activity_id_for("action_b", args=(1,))
    assert id_a != id_b


def test_next_recorded_activity_strict_matching_removes_base_fallback():
    """Verify that having the same function prefix does not cause accidental replay collision."""
    events = [
        {
            "event_type": "EXECUTION_ACTIVITY",
            "activity_id": "step_func_differenthash_0",
            "activity_name": "step_func",
            "result": "wrong_step_result",
        },
        {
            "event_type": "EXECUTION_ACTIVITY",
            "activity_id": "step_func_targethash_0",
            "activity_name": "step_func",
            "result": "correct_step_result",
        },
    ]

    ctx = ActivityContext(is_replay=True, replay_events=events)

    # Looking for targethash must NOT return step 0 just because it shares base name 'step_func'
    found = ctx.next_recorded_activity("step_func_targethash_0")
    assert found is not None
    assert found["result"] == "correct_step_result"
    assert found["activity_id"] == "step_func_targethash_0"


def test_durable_activity_live_and_replay_cycle():
    emitter = MockEmitter()
    live_ctx = ActivityContext(is_replay=False, emitter=emitter)

    execution_count = 0

    @durable_activity("compute_val")
    async def sample_activity(x: int):
        nonlocal execution_count
        execution_count += 1
        return x * 10

    # 1. Live Run
    token = set_activity_context(live_ctx)
    try:
        res = _run_coro(sample_activity(5))
        assert res == 50
        assert execution_count == 1
        assert len(emitter.events) == 1
        event = emitter.events[0]
        assert event["status"] == "success"
        assert event["result"] == 50
        recorded_id = event["activity_id"]
    finally:
        set_activity_context(None)

    # 2. Replay Run
    replay_ctx = ActivityContext(is_replay=True, replay_events=emitter.events)
    token = set_activity_context(replay_ctx)
    try:
        replay_res = _run_coro(sample_activity(5))
        # Should return recorded value without executing underlying function
        assert replay_res == 50
        assert execution_count == 1  # Not incremented
    finally:
        set_activity_context(None)


def test_durable_activity_replay_divergence_error():
    # Empty replay events should raise RuntimeError on replay
    replay_ctx = ActivityContext(is_replay=True, replay_events=[])
    token = set_activity_context(replay_ctx)

    @durable_activity("missing_step")
    def sync_act():
        return "val"

    try:
        with pytest.raises(RuntimeError, match="Replay divergence"):
            sync_act()
    finally:
        set_activity_context(None)


if __name__ == "__main__":
    test_activity_id_deterministic_content_addressing()
    print("test_activity_id_deterministic_content_addressing: OK")
    test_activity_id_distinct_for_different_names()
    print("test_activity_id_distinct_for_different_names: OK")
    test_next_recorded_activity_strict_matching_removes_base_fallback()
    print("test_next_recorded_activity_strict_matching_removes_base_fallback: OK")
    test_durable_activity_live_and_replay_cycle()
    print("test_durable_activity_live_and_replay_cycle: OK")
    test_durable_activity_replay_divergence_error()
    print("test_durable_activity_replay_divergence_error: OK")
    print("ALL TESTS IN test_durable_activity.py PASSED!")
