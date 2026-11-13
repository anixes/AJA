"""Tests for Phase 1: Conversation Core session store immutability and boundary freezing."""
import types
from types import MappingProxyType
import pytest

from aja.core.conversation import InMemorySessionStore, _freeze_recursive, ConversationCore
from aja.messaging.envelope import InboundMessage


def _run_coro(coro):
    """Drive pure coroutines without requiring platform socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        return e.value


def test_freeze_recursive_primitives():
    assert _freeze_recursive(42) == 42
    assert _freeze_recursive("test") == "test"
    assert _freeze_recursive(True) is True
    assert _freeze_recursive(None) is None


def test_freeze_recursive_nested_structures():
    data = {
        "a": [1, 2, {"b": 3}],
        "c": {"d": [4, 5]},
        "e": {6, 7},
    }
    frozen = _freeze_recursive(data)

    assert isinstance(frozen, MappingProxyType)
    assert isinstance(frozen["a"], tuple)
    assert isinstance(frozen["a"][2], MappingProxyType)
    assert frozen["a"][2]["b"] == 3
    assert isinstance(frozen["c"], MappingProxyType)
    assert isinstance(frozen["c"]["d"], tuple)
    assert isinstance(frozen["e"], tuple)

    # Verify mutations are blocked
    with pytest.raises(TypeError):
        frozen["new_key"] = "forbidden"

    with pytest.raises(TypeError):
        frozen["a"][0] = 99


def test_in_memory_session_store_load_immutability():
    store = InMemorySessionStore()
    snapshot = _run_coro(store.load("chat-123"))

    assert isinstance(snapshot, MappingProxyType)
    assert isinstance(snapshot["history"], tuple)
    assert isinstance(snapshot["tasks"], tuple)

    # Direct mutation on snapshot mapping must fail
    with pytest.raises(TypeError):
        snapshot["surface"] = "cli"

    # Direct mutation on collections must fail
    assert not hasattr(snapshot["history"], "append")
    with pytest.raises(TypeError):
        snapshot["history"][0] = "test"


def test_in_memory_session_store_save_and_isolation():
    store = InMemorySessionStore()
    state = {
        "history": [{"role": "user", "content": "msg 1"}],
        "tasks": ["task 1"],
        "surface": "tui",
        "user_id": "u123",
    }
    _run_coro(store.save("chat-123", state))

    # Mutating the input state after save must NOT affect the store
    state["history"].append({"role": "user", "content": "msg 2"})
    state["tasks"].append("task 2")

    snapshot = _run_coro(store.load("chat-123"))
    assert len(snapshot["history"]) == 1
    assert snapshot["history"][0]["content"] == "msg 1"
    assert len(snapshot["tasks"]) == 1
    assert snapshot["tasks"][0] == "task 1"


def test_conversation_core_stage_intake_unpacks_frozen_snapshot():
    store = InMemorySessionStore()
    _run_coro(store.save("chat-intake", {
        "history": [{"role": "user", "content": "previous turn"}],
        "tasks": ["existing task"],
        "surface": "cli",
        "user_id": "u1",
    }))

    core = ConversationCore(
        gateway=None,
        tools_registry=None,
        executor=None,
        sessions=store,
    )

    msg = InboundMessage(
        surface="cli",
        user_id="u1",
        chat_id="chat-intake",
        text="hello",
    )

    session = _run_coro(core._stage_intake(msg))

    # Working session returned must be a mutable dict with list history and tasks
    assert isinstance(session, dict)
    assert isinstance(session["history"], list)
    assert isinstance(session["tasks"], list)
    assert session["surface"] == "cli"
    assert session["user_id"] == "u1"
    assert session["_chat_id"] == "chat-intake"

    # Mutating the working session during the turn must succeed
    session["history"].append({"role": "assistant", "content": "reply"})
    assert len(session["history"]) == 2

    # But store must remain unaffected until save
    snapshot = _run_coro(store.load("chat-intake"))
    assert len(snapshot["history"]) == 1


if __name__ == "__main__":
    test_freeze_recursive_primitives()
    print("test_freeze_recursive_primitives: OK")
    test_freeze_recursive_nested_structures()
    print("test_freeze_recursive_nested_structures: OK")
    test_in_memory_session_store_load_immutability()
    print("test_in_memory_session_store_load_immutability: OK")
    test_in_memory_session_store_save_and_isolation()
    print("test_in_memory_session_store_save_and_isolation: OK")
    test_conversation_core_stage_intake_unpacks_frozen_snapshot()
    print("test_conversation_core_stage_intake_unpacks_frozen_snapshot: OK")
    print("ALL TESTS IN test_conversation_purity.py PASSED!")
