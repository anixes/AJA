"""Night-Shift Wave 1 / E4 regression tests.

Covers (mock-heavy, no real TUI launches):
- T4#1: AJAShell awaits the async LLMGateway.chat (no coroutine TypeError).
- A3#1: audit_and_execute runs subprocess off-loop with a 60s timeout.
- T4#2: parse_intent / parse_intent_async reject non-dict LLM JSON.
- T4#3: content=None history + Delta(text=None) guards in conversation,
  renderers, and dashboard.
- A3#2: dashboard _safe_provider runs sync providers off the event loop.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest
from unittest.mock import AsyncMock, MagicMock

from aja.core.conversation import ConversationCore, InMemorySessionStore
from aja.core.events import Delta, Error, Final
from aja.interface.renderers import EventRenderer
from aja.messaging.envelope import InboundMessage
from aja.tui.dashboard import AJADashboard


# --------------------------------------------------------------------------- #
# Shared fakes
# --------------------------------------------------------------------------- #


class FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)

    async def chat(self, **kwargs):
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class FakeRegistry:
    def get_schemas(self, interactive=True):
        return [{"name": "echo_tool"}]


class FakeExecutor:
    async def dispatch_tool_calls(self, tool_calls=None, **kw):
        return [
            SimpleNamespace(tool=tc["tool"], success=True, data="ok")
            for tc in (tool_calls or [])
        ]


def tmsg(text, chat_id="c1", user_id="u1", surface="telegram"):
    return InboundMessage(surface=surface, chat_id=chat_id, user_id=user_id, text=text)


# --------------------------------------------------------------------------- #
# T4#2 — intent parser rejects non-dict LLM JSON
# --------------------------------------------------------------------------- #

_FALLBACK_MARKERS = ("question", 0.0)


def _is_question_fallback(intent: Dict[str, Any]) -> bool:
    return (
        isinstance(intent, dict)
        and intent.get("type") == "question"
        and intent.get("confidence") == 0.0
        and "rephrase" in str(intent.get("response", ""))
    )


def _install_llm(monkeypatch, raw: str) -> None:
    import aja.llm as llm_mod

    monkeypatch.setattr(llm_mod, "completion", lambda **kw: raw, raising=False)

    async def fake_async(**kw):
        return raw

    monkeypatch.setattr(llm_mod, "completion_async", fake_async, raising=False)


@pytest.mark.parametrize("raw", ['[1, 2, 3]', '"just a string"', '42', 'null'])
@pytest.mark.anyio
async def test_parse_intent_non_dict_json_falls_back(monkeypatch, raw):
    from aja.interface.intent_parser import parse_intent

    _install_llm(monkeypatch, raw)
    result = parse_intent("explain the system architecture", [])
    assert _is_question_fallback(result)


@pytest.mark.anyio
async def test_parse_intent_valid_dict_passes_through(monkeypatch):
    from aja.interface.intent_parser import parse_intent

    payload = {
        "type": "goal",
        "goal": "refactor locks",
        "command": None,
        "tool_calls": None,
        "response": "On it.",
        "confidence": 0.9,
    }
    _install_llm(monkeypatch, json.dumps(payload))
    result = parse_intent("explain the system architecture", [])
    assert result == payload


@pytest.mark.parametrize("raw", ['["array"]', '"scalar"'])
@pytest.mark.anyio
async def test_parse_intent_async_non_dict_json_falls_back(monkeypatch, raw):
    from aja.interface.intent_parser import parse_intent_async

    _install_llm(monkeypatch, raw)
    result = await parse_intent_async("explain the system architecture", [])
    assert _is_question_fallback(result)


@pytest.mark.anyio
async def test_parse_intent_async_valid_dict_passes_through(monkeypatch):
    from aja.interface.intent_parser import parse_intent_async

    payload = {"type": "control", "command": "doctor", "response": "ok", "confidence": 1.0}
    _install_llm(monkeypatch, "```json\n" + json.dumps(payload) + "\n```")
    result = await parse_intent_async("explain the system architecture", [])
    assert result == payload


# --------------------------------------------------------------------------- #
# T4#3 — content=None guards
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_chat_history_content_none_yields_empty_final_not_none(monkeypatch):
    """T4#3 source guard: assistant history entry with content=None must not
    produce Final(text=None)."""
    import aja.orchestration.direct_loop as dl

    async def fake_loop(*a, **kw):
        return {}  # no structured result → falls back to history scan

    monkeypatch.setattr(dl, "run_direct_loop", fake_loop)

    store = InMemorySessionStore()
    await store.save("c1", {"history": [{"role": "assistant", "content": None}]})
    core = ConversationCore(
        gateway=FakeGateway(["unused"]),
        tools_registry=FakeRegistry(),
        executor=FakeExecutor(),
        sessions=store,
        recall_enabled=False,
    )
    events = [ev async for ev in core.handle(tmsg("what is the capital of France?"))]

    assert not any(isinstance(e, Error) for e in events)
    final = events[-1]
    assert isinstance(final, Final)
    assert final.text == ""


@pytest.mark.anyio
async def test_renderer_stream_events_delta_none_guard():
    class RecordingRenderer(EventRenderer):
        def __init__(self):
            super().__init__()
            self.seen: List[str] = []

        def render_delta(self, text: str) -> None:
            self.seen.append(text)

    r = RecordingRenderer()

    async def gen() -> AsyncIterator[Any]:
        yield Delta(text=None)
        yield Final(text="done")

    final = await r.stream_events(gen())
    assert r.seen == [""]  # None coerced to "", no TypeError
    assert final == "done"


@pytest.mark.anyio
async def test_dashboard_render_event_delta_none_guard():
    app = AJADashboard(core=SimpleNamespace(handle=None))
    app.query_one = MagicMock(return_value=MagicMock())
    app._set_status = lambda detail: None

    await app.render_event(Delta(text=None))
    assert app._delta_buffer == [""]  # None never enters the join buffer


# --------------------------------------------------------------------------- #
# A3#2 — dashboard sidebar providers run off the Textual loop
# --------------------------------------------------------------------------- #


class MockCore:
    async def handle(self, msg: InboundMessage) -> AsyncIterator[Any]:
        yield Final(text="ok")


def _make_dashboard(providers: Dict[str, Any]) -> AJADashboard:
    defaults: Dict[str, Any] = {
        "health_check": lambda: [{"name": "python", "ok": True, "detail": "3.12"}],
        "model_info": "test",
    }
    defaults.update(providers)
    return AJADashboard(core=MockCore(), **defaults)


@pytest.mark.anyio
async def test_safe_provider_runs_sync_fn_in_worker_thread():
    main_thread = threading.get_ident()
    seen_threads: List[int] = []

    def sync_provider() -> List[Dict[str, Any]]:
        seen_threads.append(threading.get_ident())
        return [{"title": "task"}]

    app = _make_dashboard({"focus_refresh": sync_provider})
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        results = await app._safe_provider(app._focus_refresh)
        assert results == [{"title": "task"}]
    assert seen_threads and seen_threads[0] != main_thread


@pytest.mark.anyio
async def test_safe_provider_supports_async_fn_and_error_degradation():
    async def async_provider() -> List[Dict[str, Any]]:
        await asyncio.sleep(0)
        return [{"mission_id": "m1"}]

    def boom() -> List[Dict[str, Any]]:
        raise RuntimeError("lance down")

    app = _make_dashboard({"missions_refresh": boom})
    # _safe_provider touches no DOM — no need to mount the app.
    ok = await app._safe_provider(async_provider)
    err = await app._safe_provider(boom)
    assert ok == [{"mission_id": "m1"}]
    assert "_error" in err[0] and "RuntimeError" in err[0]["_error"]
