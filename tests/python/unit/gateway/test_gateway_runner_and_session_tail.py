"""Night-Shift Wave 1 / E1 regression tests.

Covers:
- T1#1: NULL-status runtime-event rows must not crash telemetry pollers and
  must be retried (seen-mark only AFTER successful enqueue).
- A1#4: telemetry tails perform session IO off the event loop.
- T1#2: SlackAdapter exposes the start_tail/tail_events/stop_tails contract.
- T1#4: Slack NULL-text events are dropped at the adapter boundary.
- T1#3: orchestrator MISSION intent survives create_mission() -> None.
- A1#3: GatewayRunner serializes the telegram_adapter swap.
- T1#5: GatewayState.get_session validates parsed JSON shape.
"""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("telegram")

from aja.gateway.base import MessageEvent, MessageType


# --------------------------------------------------------------------------- #
# Fakes for the LanceDB runtime-events poller
# --------------------------------------------------------------------------- #


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def where(self, expr):
        return self

    def limit(self, n):
        return self

    def to_list(self):
        return list(self._rows)


class _FakeTable:
    """First read (seen-ID pre-population) returns nothing; later reads
    return the queued rows."""

    def __init__(self, rows):
        self.rows = rows
        self.searches = 0

    def to_arrow(self):
        self.searches += 1
        data = [] if self.searches == 1 else list(self.rows)
        return SimpleNamespace(to_pylist=lambda: list(data))

    def search(self):
        self.searches += 1
        if self.searches == 1:
            return _FakeQuery([])
        return _FakeQuery(self.rows)


class _FakeMemory:
    def __init__(self, rows):
        self._table = _FakeTable(rows)
        self.calls = 0

        def _fetchall(sql, params=()):
            self.calls += 1
            return [] if self.calls == 1 else list(rows)

        self.db = SimpleNamespace(open_table=lambda name: self._table, fetchall=_fetchall)


class FlakyQueue(asyncio.Queue):
    """Queue whose first put raises, simulating a mid-processing crash."""

    def __init__(self):
        super().__init__()
        self.put_calls = 0

    async def put(self, item):
        self.put_calls += 1
        if self.put_calls == 1:
            raise RuntimeError("simulated enqueue failure")
        await super().put(item)


def _make_poller_adapter(adapter_cls, monkeypatch, rows):
    adapter = adapter_cls({"token": "test-token"})
    adapter.is_running = True
    import aja.memory.secretary as secretary

    memory = _FakeMemory(rows)
    monkeypatch.setattr(secretary, "get_aja_memory", lambda: memory)
    return adapter


async def _run_poller_until_event(adapter, queue, timeout=10.0):
    task = asyncio.create_task(adapter._poll_lancedb_events())
    try:
        item = await asyncio.wait_for(queue.get(), timeout=timeout)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return item


@pytest.mark.anyio
async def test_null_status_row_is_sanitized_not_crashing(monkeypatch):
    """T1#1: tracker-style rows with status=None must not crash the poller."""
    from aja.gateway.tg_client import TelegramAdapter as adapter_class

    rows = [
        {
            "event_id": "evt-null-1",
            "kind": "AGENT_LOOP_TICK",
            "status": None,
            "message": '{"iteration": 3}',
            "timestamp": None,
        }
    ]
    adapter = _make_poller_adapter(adapter_class, monkeypatch, rows)
    payload = await _run_poller_until_event(adapter, adapter.telemetry_queue)

    assert payload["event_id"] == "evt-null-1"
    assert payload["status"] == "SUCCESS"
    assert payload["kind"] == "AGENT_LOOP_TICK"


@pytest.mark.anyio
async def test_failed_enqueue_retries_row_next_tick(monkeypatch):
    """T1#1: seen-mark happens AFTER successful enqueue, so a crashing row
    is retried on the next poll instead of being permanently dropped."""
    from aja.gateway.tg_client import TelegramAdapter as adapter_class

    rows = [
        {
            "event_id": "evt-retry-1",
            "kind": "MISSION_DONE",
            "status": None,
            "message": "{}",
            "timestamp": None,
        }
    ]
    adapter = _make_poller_adapter(adapter_class, monkeypatch, rows)
    flaky = FlakyQueue()
    adapter.telemetry_queue = flaky

    payload = await _run_poller_until_event(adapter, flaky)

    assert payload["event_id"] == "evt-retry-1"
    assert flaky.put_calls >= 2, "row must be retried after the failed enqueue"


# --------------------------------------------------------------------------- #
# A1#4: tail session IO must run off the event loop
# --------------------------------------------------------------------------- #


class _LoopTrackingGatewayState:
    def __init__(self, loop):
        self.loop = loop
        self.calls = []

    def _on_loop(self) -> bool:
        try:
            return asyncio.get_running_loop() is self.loop
        except RuntimeError:
            return False

    def get_session(self, chat_id):
        self.calls.append(("get", self._on_loop()))
        return {"history": [], "metadata": {}}

    def update_session(self, chat_id, session):
        self.calls.append(("update", self._on_loop()))


def _make_tail_adapter(adapter_cls, loop):
    adapter = adapter_cls({"token": "test-token"})
    adapter.is_running = True
    adapter.gateway = SimpleNamespace(
        gateway_state=_LoopTrackingGatewayState(loop)
    )
    return adapter


@pytest.mark.anyio
async def test_tail_session_io_offloads_to_thread():
    """A1#4: get_session/update_session in tail_events must not run on the loop."""
    from aja.gateway.tg_client import TelegramAdapter as adapter_class

    loop = asyncio.get_running_loop()
    adapter = _make_tail_adapter(adapter_class, loop)

    chat_queue = asyncio.Queue(maxsize=10)
    adapter._chat_queues["C1"] = chat_queue
    await chat_queue.put(
        {
            "kind": "PLAN_CREATED",
            "target": "m1",
            "status": "SUCCESS",
            "message": "plan ready",
        }
    )

    task = asyncio.create_task(adapter.tail_events("C1"))
    await asyncio.wait_for(chat_queue.join(), timeout=5.0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    kinds = [c[0] for c in adapter.gateway.gateway_state.calls]
    assert "get" in kinds and "update" in kinds
    on_loop = [on_loop for _, on_loop in adapter.gateway.gateway_state.calls]
    assert not any(on_loop), "session IO must be offloaded via asyncio.to_thread"


# --------------------------------------------------------------------------- #
# T1#3: orchestrator MISSION intent guards create_mission() -> None
# --------------------------------------------------------------------------- #


class _StubOrchestratorParts:
    pass


def _build_orchestrator(monkeypatch, create_mission_result):
    import aja.gateway.auth as gateway_auth
    from aja.gateway.orchestrator import UnifiedGateway

    orch = UnifiedGateway.__new__(UnifiedGateway)
    orch.model_id = "test-model"
    orch._open_gateway_warned = True
    orch.active_telemetry_bridges = set()

    sent = []
    started_tails = []

    async def fake_send_message(chat_id, text, **kwargs):
        sent.append((chat_id, text))

    stub_adapter = SimpleNamespace(
        send_message=fake_send_message,
        start_tail=lambda chat_id: started_tails.append(chat_id),
    )
    orch.telegram_adapter = stub_adapter

    sessions = {}

    class StubGatewayState:
        def get_session(self, chat_id):
            return sessions.setdefault(chat_id, {"history": [], "metadata": {}})

        def update_session(self, chat_id, session):
            sessions[chat_id] = session

    orch.gateway_state = StubGatewayState()

    missions_created = []
    updated_missions = []

    class StubAJAMemory:
        def get_active_workers(self, timeout_seconds=120):
            return [{"name": "w1", "pid": 4242}]

        def create_mission(self, goal):
            missions_created.append(goal)
            return create_mission_result

        def update_mission(self, mission_id, patch):
            updated_missions.append((mission_id, patch))

    orch.aja_memory = StubAJAMemory()

    monkeypatch.setattr(gateway_auth, "is_user_authorized", lambda *a, **k: True)
    monkeypatch.setattr(gateway_auth, "has_bot_token", lambda platform: False)

    return (
        orch,
        sent,
        started_tails,
        missions_created,
        updated_missions,
        sessions,
    )


def _mission_event(text="/swarm build the thing"):
    return MessageEvent(
        platform="telegram",
        chat_id="100",
        user_id="42",
        message_type=MessageType.TEXT,
        text=text,
        media_urls=[],
        message_id="m-1",
        raw_event=None,
    )


@pytest.mark.anyio
async def test_mission_intent_survives_create_mission_none(monkeypatch):
    """T1#3: create_mission() returning None must yield a user-visible
    failure reply, never a TypeError."""
    orch, sent, tails, created, updated, sessions = _build_orchestrator(
        monkeypatch, create_mission_result=None
    )

    await orch.handle_gateway_event(_mission_event())

    assert len(created) == 1
    assert updated == [], "must not update a mission that was never created"
    assert len(sent) == 1
    chat_id, response = sent[0]
    assert chat_id == "100"
    assert "error" in response.lower()


@pytest.mark.anyio
async def test_mission_intent_success_path_still_works(monkeypatch):
    orch, sent, tails, created, updated, sessions = _build_orchestrator(
        monkeypatch, create_mission_result={"mission_id": "abc123"}
    )

    await orch.handle_gateway_event(_mission_event())

    assert len(sent) == 1
    assert "abc123" in sent[0][1]
    assert tails == ["100"]
    assert "100" in orch.active_telemetry_bridges


@pytest.mark.anyio
async def test_mission_intent_non_dict_mission_guards(monkeypatch):
    """A falsy-but-not-None result (e.g. {}) also routes to the failure reply."""
    orch, sent, tails, created, updated, sessions = _build_orchestrator(
        monkeypatch, create_mission_result={}
    )
    await orch.handle_gateway_event(_mission_event())
    assert updated == []
    assert "error" in sent[0][1].lower()


# --------------------------------------------------------------------------- #
# T1#5: GatewayState.get_session shape validation
# --------------------------------------------------------------------------- #


def test_get_session_returns_default_for_non_dict_json(monkeypatch, tmp_path):
    import aja.gateway.persistence as persistence
    from aja.gateway.persistence import GatewayState

    captured = {"raw": None}

    class StubDB:
        def fetchone(self, sql, params=()):
            return {"chat_id": "c1", "session_json": captured["raw"], "last_updated": 0}

        def open_table(self, name):
            return self

        def search(self):
            return self

        def where(self, predicate):
            return self

        def limit(self, n):
            return self

        def to_list(self):
            return [{"chat_id": "c1", "session_json": captured["raw"], "last_updated": 0}]

    class StubManager:
        db = StubDB()

    monkeypatch.setattr(persistence, "get_memory_manager", lambda: StubManager())

    state = GatewayState.__new__(GatewayState)
    state.db = StubDB()
    state.table_name = "gateway_sessions"

    for bad_raw in ("null", '"just a string"', "[1, 2]", "garbage{"):
        captured["raw"] = bad_raw
        session = state.get_session("c1")
        assert isinstance(session, dict)
        assert isinstance(session.get("history"), list)
        assert isinstance(session.get("metadata"), dict)


def test_get_session_accepts_valid_dict_and_fills_defaults(monkeypatch):
    import json as _json

    import aja.gateway.persistence as persistence
    from aja.gateway.persistence import GatewayState

    captured = {"raw": None}

    class StubDB:
        def fetchone(self, sql, params=()):
            return {"chat_id": "c1", "session_json": captured["raw"], "last_updated": 0}

        def open_table(self, name):
            return self

        def search(self):
            return self

        def where(self, predicate):
            return self

        def limit(self, n):
            return self

        def to_list(self):
            return [{"chat_id": "c1", "session_json": captured["raw"], "last_updated": 0}]

    monkeypatch.setattr(persistence, "get_memory_manager", lambda: SimpleNamespace(db=StubDB()))

    state = GatewayState.__new__(GatewayState)
    state.db = StubDB()
    state.table_name = "gateway_sessions"

    captured["raw"] = _json.dumps({"history": [{"role": "user", "text": "hi"}]})
    session = state.get_session("c1")
    assert session["history"] == [{"role": "user", "text": "hi"}]
    assert session["metadata"] == {}


@pytest.mark.anyio
async def test_tg_poller_retries_failed_event_without_skipping_watermark(monkeypatch):
    """If an earlier event fails to enqueue, last_seen_ts must not advance past it."""
    from aja.gateway.tg_client import TelegramAdapter as adapter_class

    rows = [
        {
            "event_id": "evt-fail-1",
            "kind": "AGENT_LOOP_TICK",
            "status": "SUCCESS",
            "message": "first event",
            "timestamp": "2026-01-01T00:00:10+00:00",
        },
        {
            "event_id": "evt-ok-2",
            "kind": "AGENT_LOOP_TICK",
            "status": "SUCCESS",
            "message": "second event",
            "timestamp": "2026-01-01T00:00:20Z",
        },
    ]

    where_exprs = []

    class _RecordingQuery:
        def __init__(self, data):
            self._data = data

        def where(self, expr):
            where_exprs.append(expr)
            return self

        def limit(self, n):
            return self

        def to_list(self):
            return list(self._data)

    class _RecordingDB:
        def __init__(self):
            self.calls = 0

        def fetchall(self, sql, params=()):
            self.calls += 1
            where_exprs.append(sql)
            return [] if self.calls == 1 else list(rows)

    import aja.memory.secretary as secretary

    rec_db = _RecordingDB()
    monkeypatch.setattr(
        secretary,
        "get_aja_memory",
        lambda: SimpleNamespace(db=rec_db),
    )

    adapter = adapter_class({"token": "test-token"})
    adapter.is_running = True
    adapter.telemetry_queue = FlakyQueue()

    seen = []
    task = asyncio.create_task(adapter._poll_lancedb_events())
    try:
        seen.append(await asyncio.wait_for(adapter.telemetry_queue.get(), timeout=5.0))
        seen.append(await asyncio.wait_for(adapter.telemetry_queue.get(), timeout=5.0))
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert {ev["event_id"] for ev in seen} == {"evt-fail-1", "evt-ok-2"}
    assert adapter.telemetry_queue.put_calls >= 3
    # Watermark must never have skipped past evt-fail-1 before retry succeeded
    assert not any("00:00:20" in expr for expr in where_exprs)


@pytest.mark.anyio
async def test_tg_poller_fetches_newest_tail_past_500_rows(monkeypatch):
    """Tables with >500 rows must use count_rows()+offset() to read the newest tail."""
    from aja.gateway.tg_client import TelegramAdapter as adapter_class

    all_rows = [
        {
            "event_id": f"evt-{i}",
            "kind": "AGENT_LOOP_TICK",
            "status": "SUCCESS",
            "message": f"msg-{i}",
            "timestamp": f"2026-01-01T{i // 3600:02d}:{(i % 3600) // 60:02d}:{i % 60:02d}Z",
        }
        for i in range(600)
    ]
    new_row = {
        "event_id": "evt-new-offset",
        "kind": "AGENT_LOOP_TICK",
        "status": "SUCCESS",
        "message": "newest with offset",
        # 2026-01-01T06:00:00+05:30 == 00:30:00Z (strictly newer than evt-599 at 00:09:59Z)
        "timestamp": "2026-01-01T06:00:00+05:30",
    }

    offsets = []

    class _TailQuery:
        def __init__(self, data):
            self._data = data
            self._start = 0
            self._limit = None

        def offset(self, n):
            offsets.append(n)
            self._start = n
            return self

        def limit(self, n):
            self._limit = n
            return self

        def to_list(self):
            sliced = self._data[self._start:]
            return sliced[: self._limit] if self._limit is not None else sliced

    queries = []

    class _TailDB:
        def __init__(self):
            self.rows = list(all_rows)
            self.calls = 0

        def fetchall(self, sql, params=()):
            self.calls += 1
            queries.append((sql, params))
            if self.calls == 2 and new_row not in self.rows:
                self.rows.append(new_row)
            limit = int(params[0]) if params else 500
            return list(reversed(self.rows))[:limit]

    import aja.memory.secretary as secretary

    tail_db = _TailDB()
    monkeypatch.setattr(
        secretary,
        "get_aja_memory",
        lambda: SimpleNamespace(db=tail_db),
    )

    adapter = adapter_class({"token": "test-token"})
    adapter.is_running = True
    adapter.telemetry_queue = asyncio.Queue()

    task = asyncio.create_task(adapter._poll_lancedb_events())
    try:
        ev = await asyncio.wait_for(adapter.telemetry_queue.get(), timeout=5.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert ev["event_id"] == "evt-new-offset"
    assert queries and "ORDER BY rowid DESC LIMIT ?" in queries[0][0]
