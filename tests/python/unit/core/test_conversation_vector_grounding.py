"""
tests/python/unit/core/test_conversation_vector_grounding.py
============================================================
Unit tests for ConversationCore write-through vector grounding and deduplication
into SQLite mission_semantic table (Milestone 3 Target #1).
"""
import asyncio
from types import SimpleNamespace
from pathlib import Path
import pytest

from aja.core.conversation import ConversationCore, InMemorySessionStore
from aja.core.events import Final
from aja.memory.sqlite_store import SQLiteStore
from aja.messaging.envelope import InboundMessage
from aja.memory.vector import VectorMemory


class FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class FakeRegistry:
    def get_schemas(self, interactive=True):
        return []


class FakeExecutor:
    async def dispatch_tool_calls(self, tool_calls=None, **kw):
        return []


def msg(text, chat_id="chat-vg-1", user_id="user-vg-1", surface="test", message_id=None):
    m = InboundMessage(surface=surface, chat_id=chat_id, user_id=user_id, text=text)
    if message_id:
        m.message_id = message_id
    return m


@pytest.fixture
def temp_vector_memory(tmp_path):
    db = SQLiteStore(tmp_path / "vg.db")
    vm = VectorMemory(table_name="mission_semantic", db=db)
    try:
        yield vm
    finally:
        db.close()


@pytest.mark.anyio
async def test_conversation_core_write_through_vector_indexing(temp_vector_memory):
    gateway = FakeGateway(["Assistant response about architecture."])
    core = ConversationCore(
        gateway=gateway,
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=InMemorySessionStore(),
        vector_memory=temp_vector_memory,
        vector_grounding_enabled=True,
        sync_indexing=True,
    )

    events = [ev async for ev in core.handle(msg("Explain AJA OS kernel design."))]
    assert any(isinstance(ev, Final) for ev in events)

    # Check SQLite mission_semantic table
    rows = [dict(r) for r in temp_vector_memory.db.fetchall("SELECT * FROM mission_semantic")]
    assert len(rows) == 2  # 1 user turn + 1 assistant turn

    roles = [r.get("metadata", {}).get("role") if isinstance(r.get("metadata"), dict) else "" for r in rows]
    # In vector.py, metadata is stored as JSON string
    import json
    parsed_metas = []
    for r in rows:
        meta_raw = r.get("metadata")
        if isinstance(meta_raw, str):
            parsed_metas.append(json.loads(meta_raw))
        elif isinstance(meta_raw, dict):
            parsed_metas.append(meta_raw)

    roles = [m.get("role") for m in parsed_metas]
    assert "user" in roles
    assert "assistant" in roles

    user_meta = [m for m in parsed_metas if m.get("role") == "user"][0]
    assert user_meta["content"] == "Explain AJA OS kernel design."
    assert user_meta["chat_id"] == "chat-vg-1"
    assert "turn_id" in user_meta
    assert user_meta.get("embedding_model")


@pytest.mark.anyio
async def test_conversation_core_turn_deduplication(temp_vector_memory):
    gateway = FakeGateway(["Constant response 1", "Constant response 2"])
    core = ConversationCore(
        gateway=gateway,
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=InMemorySessionStore(),
        vector_memory=temp_vector_memory,
        vector_grounding_enabled=True,
        sync_indexing=True,
    )

    m = msg("Identical turn query", message_id="fixed-msg-001")
    # First handle
    _ = [ev async for ev in core.handle(m)]
    assert temp_vector_memory.db.count_rows("mission_semantic") == 2

    # Second handle with same message_id (e.g. retry / webhook replay)
    _ = [ev async for ev in core.handle(m)]
    assert temp_vector_memory.db.count_rows("mission_semantic") == 2  # Tier 1 in-memory deduplication prevented dupes

    # Simulate fresh ConversationCore instance pointing to same database
    core2 = ConversationCore(
        gateway=gateway,
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=InMemorySessionStore(),
        vector_memory=temp_vector_memory,
        vector_grounding_enabled=True,
        sync_indexing=True,
    )
    _ = [ev async for ev in core2.handle(m)]
    # Tier 2 persistent SQLite check should also prevent duplicate rows
    assert temp_vector_memory.db.count_rows("mission_semantic") == 2


@pytest.mark.anyio
async def test_conversation_core_semantic_recall_injection(temp_vector_memory):
    # Pre-populate LanceDB with indexed context
    from aja.embeddings.service import get_embedding_service
    embedder = get_embedding_service()
    secret_text = "The master key token is SECRET_OMEGA_99."
    vec = embedder.embed(secret_text)
    temp_vector_memory.add(
        text=secret_text,
        vector=vec,
        metadata={"role": "assistant", "content": secret_text, "timestamp": "2026-08-20T10:00:00Z"},
    )

    gateway = FakeGateway(["I remember the secret key."])
    core = ConversationCore(
        gateway=gateway,
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=InMemorySessionStore(),
        vector_memory=temp_vector_memory,
        recall_enabled=True,
        recall_fn=None,  # default hybrid_recall
        sync_indexing=True,
    )

    _ = [ev async for ev in core.handle(msg("What is the master key token?"))]
    assert len(gateway.calls) == 1
    call = gateway.calls[0]
    prompt_or_sys = str(call.get("system", "")) + " " + str(call.get("prompt", ""))
    assert "SECRET_OMEGA_99" in prompt_or_sys


@pytest.mark.anyio
async def test_conversation_core_flush_vector_indexing(temp_vector_memory):
    gateway = FakeGateway(["Async indexed response."])
    core = ConversationCore(
        gateway=gateway,
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=InMemorySessionStore(),
        vector_memory=temp_vector_memory,
        vector_grounding_enabled=True,
        sync_indexing=False,  # background async indexing
    )

    _ = [ev async for ev in core.handle(msg("Background indexing test"))]
    # Flush pending tasks
    await core.flush_vector_indexing()

    assert temp_vector_memory.db.count_rows("mission_semantic") == 2
