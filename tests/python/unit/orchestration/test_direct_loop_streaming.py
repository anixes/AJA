"""Unit tests for direct_loop incremental <think> splitting, streaming hooks,
fallback safety, usage accumulation, and TUI/REPL interleaving fixes.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aja.orchestration.direct_loop import (
    DirectLoopHooks,
    _IncrementalThinkSplitter,
    _accumulate_usage,
    run_direct_loop,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CORE_LIB = REPO_ROOT / "libs" / "aja-core"


class _FakeRegistry:
    def get_schemas(self, interactive=True, profile=None):
        return [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}]


class _FakeExecutor:
    def __init__(self):
        self.calls = []

    async def dispatch_tool_calls(self, tool_calls=None, **kw):
        self.calls.extend(tool_calls or [])
        return [
            SimpleNamespace(tool=tc["tool"], success=True, data="pong", error=None)
            for tc in (tool_calls or [])
        ]


def _loop_kwargs():
    return dict(
        tools_registry=_FakeRegistry(),
        executor=_FakeExecutor(),
        history_compressor=lambda h, **kw: None,
        result_truncator=lambda s: s,
        trace_id_fn=lambda: "trace-test",
        system_prompt="You are a test assistant.",
    )


# --------------------------------------------------------------------------- #
# Incremental <think> splitter unit tests
# --------------------------------------------------------------------------- #


def test_splitter_handles_split_tags_across_chunks():
    splitter = _IncrementalThinkSplitter()
    events = []
    for chunk in ("<thi", "nk>reason", "</th", "ink>\nanswer"):
        events.extend(splitter.feed(chunk))
    events.extend(splitter.flush())

    thinking = "".join(t for k, t in events if k == "thinking")
    text = "".join(t for k, t in events if k == "text")
    assert thinking == "reason"
    assert text == "answer"


def test_splitter_handles_multiple_blocks_and_literal_angles():
    splitter = _IncrementalThinkSplitter()
    events = []
    for chunk in ("a < b ", "<thi", "s is prose ", "<think>r1</th", "ink> mid ", "<think>r2</think>", " end"):
        events.extend(splitter.feed(chunk))
    events.extend(splitter.flush())

    thinking = "".join(t for k, t in events if k == "thinking")
    text = "".join(t for k, t in events if k == "text")
    assert thinking == "r1r2"
    assert text == "a < b <this is prose  mid  end"


def test_splitter_flushes_unclosed_think_and_trailing_prefix():
    s1 = _IncrementalThinkSplitter()
    e1 = s1.feed("<think>partial</th") + s1.flush()
    assert "".join(t for k, t in e1 if k == "thinking") == "partial</th"
    assert "".join(t for k, t in e1 if k == "text") == ""

    s2 = _IncrementalThinkSplitter()
    e2 = s2.feed("answer <th") + s2.flush()
    assert "".join(t for k, t in e2 if k == "text") == "answer <th"
    assert "".join(t for k, t in e2 if k == "thinking") == ""


def test_splitter_preserves_leading_ws_only_after_initial_think_close():
    splitter = _IncrementalThinkSplitter()
    e = []
    e.extend(splitter.feed("<think>r</think>"))
    e.extend(splitter.feed("\n  "))
    e.extend(splitter.feed("  hello"))
    e.extend(splitter.feed(" world"))
    e.extend(splitter.flush())
    assert "".join(t for k, t in e if k == "thinking") == "r"
    assert "".join(t for k, t in e if k == "text") == "hello world"


def test_splitter_nested_false_start_tags():
    splitter = _IncrementalThinkSplitter()
    e = splitter.feed("<thi<think>r</thi</think>ok") + splitter.flush()
    assert "".join(t for k, t in e if k == "text") == "<thiok"
    assert "".join(t for k, t in e if k == "thinking") == "r</thi"


# --------------------------------------------------------------------------- #
# Usage normalization
# --------------------------------------------------------------------------- #


def test_accumulate_usage_normalizes_openai_and_anthropic_and_ignores_bool():
    acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    _accumulate_usage(acc, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    _accumulate_usage(acc, {"input_tokens": 20, "output_tokens": 7})
    _accumulate_usage(acc, {"prompt_tokens": True, "completion_tokens": False})
    assert acc == {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42}


# --------------------------------------------------------------------------- #
# direct_loop streaming behavior
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_direct_loop_streams_split_think_and_accumulates_anthropic_usage():
    deltas = []
    thoughts = []

    class StreamGateway:
        def __init__(self):
            self.chat_called = False
            self.stream_calls = []

        async def chat(self, **kw):
            self.chat_called = True
            raise AssertionError("chat() should not be called when streaming is active")

        async def chat_stream_events(self, **kw):
            self.stream_calls.append(kw)
            yield {"type": "text", "delta": "<thi"}
            yield {"type": "text", "delta": "nk>plan</th"}
            yield {"type": "text", "delta": "ink>\nHello "}
            yield {"type": "text", "delta": "world!"}
            yield {"type": "usage", "usage": {"input_tokens": 12, "output_tokens": 8}}
            yield {"type": "done", "finish_reason": "stop"}

    gw = StreamGateway()
    hooks = DirectLoopHooks(
        on_delta=deltas.append,
        on_thinking=lambda text, title=None: thoughts.append(text),
    )
    history = [{"role": "user", "content": "hi"}]
    res = await run_direct_loop(
        "hi",
        gateway=gw,
        session_history=history,
        model="anthropic:claude-test",
        hooks=hooks,
        **_loop_kwargs(),
    )

    assert not gw.chat_called
    assert len(gw.stream_calls) == 1
    assert "".join(thoughts) == "plan"
    assert "".join(deltas) == "Hello world!"
    assert res["status"] == "completed"
    assert res["attribution"]["token_usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "total_tokens": 20,
    }
    assert history[-1] == {"role": "assistant", "content": "Hello world!"}


@pytest.mark.anyio
async def test_direct_loop_streaming_tool_call_interleaving_and_usage_sum():
    deltas = []
    thoughts = []
    turn_idx = 0

    class MultiTurnStreamGateway:
        async def chat_stream_events(self, **kw):
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx == 1:
                yield {"type": "thinking", "delta": "Need "}
                yield {"type": "thinking", "delta": "ping"}
                yield {"type": "text", "delta": "Checking..."}
                yield {
                    "type": "tool_call",
                    "tool_calls": [{"id": "c1", "name": "ping", "arguments": "{}"}],
                }
                yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}}
                yield {"type": "done", "finish_reason": "tool_calls"}
            else:
                yield {"type": "text", "delta": "Got "}
                yield {"type": "text", "delta": "pong."}
                yield {"type": "usage", "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26}}
                yield {"type": "done", "finish_reason": "stop"}

    executor = _FakeExecutor()
    hooks = DirectLoopHooks(
        on_delta=deltas.append,
        on_thinking=lambda text, title=None: thoughts.append(text),
    )
    res = await run_direct_loop(
        "ping test",
        gateway=MultiTurnStreamGateway(),
        tools_registry=_FakeRegistry(),
        executor=executor,
        history_compressor=lambda h, **kw: None,
        result_truncator=lambda s: s,
        trace_id_fn=lambda: "t1",
        system_prompt="sys",
        model="copilot:gpt-4.1",
        hooks=hooks,
    )

    assert len(executor.calls) == 1
    assert thoughts == ["Need ", "ping"]
    assert deltas == ["Checking...", "Got ", "pong."]
    assert res["status"] == "completed"
    assert res["turns"] == 2
    assert res["attribution"]["token_usage"] == {
        "prompt_tokens": 30,
        "completion_tokens": 10,
        "total_tokens": 40,
    }


@pytest.mark.anyio
async def test_direct_loop_zero_chunk_stream_error_falls_back():
    deltas = []
    fallbacks = []

    class FallbackStreamGateway:
        def __init__(self):
            self.models = []

        async def chat_stream_events(self, **kw):
            model = kw["model"]
            self.models.append(model)
            if model == "copilot:bad":
                if False:
                    yield {}
                raise RuntimeError("503 service unavailable")
            yield {"type": "text", "delta": "recovered"}
            yield {"type": "done", "finish_reason": "stop"}

    gw = FallbackStreamGateway()
    hooks = DirectLoopHooks(
        on_delta=deltas.append,
        on_model_fallback=lambda frm, to, err, attempt: fallbacks.append((frm, to)),
    )
    res = await run_direct_loop(
        "hello",
        gateway=gw,
        fallback_chain=["copilot:bad", "copilot:good"],
        hooks=hooks,
        **_loop_kwargs(),
    )

    assert gw.models == ["copilot:bad", "copilot:good"]
    assert fallbacks == [("copilot:bad", "copilot:good")]
    assert "".join(deltas) == "recovered"
    assert res["status"] == "completed"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["text", "thinking"])
async def test_direct_loop_partial_chunk_stream_error_does_not_fall_back(kind):
    seen = []
    fallbacks = []

    class PartialFailGateway:
        def __init__(self):
            self.models = []

        async def chat_stream_events(self, **kw):
            self.models.append(kw["model"])
            yield {"type": kind, "delta": "partial-chunk"}
            raise RuntimeError("503 service unavailable mid-stream")

    gw = PartialFailGateway()
    hooks = DirectLoopHooks(
        on_delta=seen.append,
        on_thinking=lambda text, title=None: seen.append(text),
        on_model_fallback=lambda frm, to, err, attempt: fallbacks.append((frm, to)),
    )

    with pytest.raises(RuntimeError, match="mid-stream"):
        await run_direct_loop(
            "hello",
            gateway=gw,
            fallback_chain=["copilot:first", "copilot:second"],
            hooks=hooks,
            **_loop_kwargs(),
        )

    assert gw.models == ["copilot:first"]
    assert fallbacks == []
    assert seen == ["partial-chunk"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    ["no_on_delta", "dry_run", "output_contract", "no_stream_method"],
)
async def test_direct_loop_uses_non_streaming_chat_when_ineligible(case):
    class DualGateway:
        def __init__(self):
            self.chat_calls = 0
            self.stream_calls = 0

        async def chat(self, **kw):
            self.chat_calls += 1
            if case == "output_contract" and kw.get("prompt") and "Return ONLY JSON" in str(kw["prompt"]):
                return '{"answer": "ok"}'
            return {"content": "non-stream reply", "tool_calls": []}

        async def chat_stream_events(self, **kw):
            self.stream_calls += 1
            yield {"type": "text", "delta": "should not stream"}

    class ChatOnlyGateway:
        def __init__(self):
            self.chat_calls = 0
            self.stream_calls = 0

        async def chat(self, **kw):
            self.chat_calls += 1
            return {"content": "legacy reply", "tool_calls": []}

    gw = ChatOnlyGateway() if case == "no_stream_method" else DualGateway()
    hooks = DirectLoopHooks(on_delta=None if case == "no_on_delta" else (lambda c: None))
    extra = {}
    if case == "dry_run":
        extra["dry_run"] = True
    if case == "output_contract":
        extra["output_contract"] = {"type": "object", "properties": {"answer": {"type": "string"}}}

    res = await run_direct_loop(
        "test",
        gateway=gw,
        model="copilot:gpt-4.1",
        hooks=hooks,
        **extra,
        **_loop_kwargs(),
    )

    assert res["status"] == "completed"
    assert gw.stream_calls == 0
    assert gw.chat_calls >= 1


def test_direct_loop_import_purity():
    code = (
        f"import sys; sys.path.insert(0, {str(CORE_LIB)!r}); "
        "import aja.orchestration.direct_loop; "
        "assert 'aja.config' not in sys.modules, 'aja.config leaked at import'; "
        "assert 'lancedb' not in sys.modules, 'lancedb leaked at import'; "
        "print('PURE')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "PURE" in proc.stdout


# --------------------------------------------------------------------------- #
# TUI & REPL interleaving regressions
# --------------------------------------------------------------------------- #


def test_tui_tool_started_resets_active_assistant_msg():
    from aja.core.events import Delta, ToolStarted
    from aja.interface.tui_app import AJATuiApp

    app = AJATuiApp()
    mounted = []
    app.conversation_viewport = MagicMock()
    app.conversation_viewport.mount = mounted.append
    app.conversation_viewport.scroll_end = MagicMock()
    app._dismiss_thinking_spinner = MagicMock()
    app._details_expanded = False

    app._dispatch_core_event(Delta(text="Turn 1 "))
    first_msg = app._active_assistant_msg
    assert first_msg is not None

    app._dispatch_core_event(ToolStarted(name="get_datetime", args_summary=""))
    assert app._active_assistant_msg is None

    app._dispatch_core_event(Delta(text="Turn 2"))
    second_msg = app._active_assistant_msg
    assert second_msg is not None
    assert second_msg is not first_msg
    # Order mounted: AssistantMessage #1 -> ToolExecutionCard -> AssistantMessage #2
    assert len(mounted) == 3
    assert mounted[0] is first_msg
    assert mounted[2] is second_msg


def test_repl_end_stream_clears_stream_parts():
    from aja.interface.repl import TerminalREPL

    repl = TerminalREPL(console=MagicMock())
    repl._stream_parts.extend(["Turn 1", " prose"])
    live_mock = MagicMock()
    repl._live = live_mock
    repl._needs_newline = False

    repl._end_stream()

    live_mock.stop.assert_called_once()
    assert repl._live is None
    assert repl._stream_parts == []


# --------------------------------------------------------------------------- #
# Edge cases: MagicMock/AsyncMock gateways, tool_call partial fail, usage-only
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize("mock_kind", ["MagicMock", "AsyncMock"])
async def test_direct_loop_ignores_unconfigured_mock_stream_attr(mock_kind):
    from unittest.mock import AsyncMock

    gw = MagicMock() if mock_kind == "MagicMock" else AsyncMock()
    gw.chat = AsyncMock(return_value={"content": "hello from chat", "tool_calls": []})

    deltas = []
    res = await run_direct_loop(
        "hi",
        gateway=gw,
        model="copilot:gpt-4.1",
        hooks=DirectLoopHooks(on_delta=deltas.append),
        **_loop_kwargs(),
    )

    assert res["status"] == "completed"
    gw.chat.assert_awaited_once()
    assert deltas == []


@pytest.mark.anyio
async def test_direct_loop_streams_when_magicmock_stream_side_effect_configured():
    async def fake_stream(**kw):
        yield {"type": "text", "delta": "streamed-ok"}
        yield {"type": "done", "finish_reason": "stop"}

    gw = MagicMock()
    gw.chat_stream_events.side_effect = fake_stream

    deltas = []
    res = await run_direct_loop(
        "hi",
        gateway=gw,
        model="copilot:gpt-4.1",
        hooks=DirectLoopHooks(on_delta=deltas.append),
        **_loop_kwargs(),
    )

    assert res["status"] == "completed"
    assert deltas == ["streamed-ok"]
    assert not gw.chat.called


@pytest.mark.anyio
async def test_direct_loop_tool_call_only_stream_error_does_not_fall_back():
    fallbacks = []

    class ToolCallFailGateway:
        def __init__(self):
            self.models = []

        async def chat_stream_events(self, **kw):
            self.models.append(kw["model"])
            yield {
                "type": "tool_call",
                "tool_calls": [{"id": "c1", "name": "ping", "arguments": "{}"}],
            }
            raise RuntimeError("503 after tool_call")

    gw = ToolCallFailGateway()
    hooks = DirectLoopHooks(
        on_delta=lambda c: None,
        on_model_fallback=lambda frm, to, err, attempt: fallbacks.append((frm, to)),
    )

    with pytest.raises(RuntimeError, match="after tool_call"):
        await run_direct_loop(
            "hi",
            gateway=gw,
            fallback_chain=["copilot:first", "copilot:second"],
            hooks=hooks,
            **_loop_kwargs(),
        )

    assert gw.models == ["copilot:first"]
    assert fallbacks == []


@pytest.mark.anyio
async def test_direct_loop_usage_only_stream_returns_empty_response_with_usage():
    class UsageOnlyGateway:
        async def chat_stream_events(self, **kw):
            yield {"type": "usage", "usage": {"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7}}
            yield {"type": "done", "finish_reason": "stop"}

    res = await run_direct_loop(
        "hi",
        gateway=UsageOnlyGateway(),
        model="copilot:gpt-4.1",
        hooks=DirectLoopHooks(on_delta=lambda c: None),
        **_loop_kwargs(),
    )

    assert res["status"] == "empty_response"
    assert res["attribution"]["token_usage"] == {
        "prompt_tokens": 7,
        "completion_tokens": 0,
        "total_tokens": 7,
    }
