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


@pytest.mark.anyio
async def test_direct_loop_short_dispatch_results_single_and_multi_tool(tmp_path: Path):
    """Short or None dispatch_tool_calls() results must produce structured errors, never StopIteration."""
    from aja.orchestration.tools.scoped import ScopedToolExecutor

    class _ShortExecutor:
        def __init__(self, mode: str):
            self.mode = mode

        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            if self.mode == "empty":
                return []
            if self.mode == "none":
                return None
            # Return only 1 result for a multi-tool call
            tc0 = tool_calls[0]
            return [SimpleNamespace(tool=tc0["tool"], success=True, data="ok-0", error=None)]

    for mode, requested, expected_ok, expected_err in [
        (
            "empty",
            [{"id": "c1", "name": "ping", "arguments": "{}"}],
            0,
            1,
        ),
        (
            "none",
            [{"id": "c1", "name": "ping", "arguments": "{}"}],
            0,
            1,
        ),
        (
            "partial",
            [
                {"id": "c1", "name": "ping", "arguments": "{}"},
                {"id": "c2", "name": "ping", "arguments": "{}"},
                {"id": "c3", "name": "ping", "arguments": "{}"},
            ],
            1,
            2,
        ),
    ]:
        turn = 0
        tool_results = []

        class _MultiCallGateway:
            async def chat(self, **kw):
                nonlocal turn
                turn += 1
                if turn == 1:
                    return {
                        "content": "",
                        "tool_calls": requested,
                    }
                return {"content": "recovered", "tool_calls": []}

        history = [{"role": "user", "content": "run tools"}]
        kwargs = _loop_kwargs()
        kwargs["executor"] = _ShortExecutor(mode)
        res = await run_direct_loop(
            "run tools",
            gateway=_MultiCallGateway(),
            session_history=history,
            hooks=DirectLoopHooks(on_tool_result=tool_results.append),
            **kwargs,
        )

        assert res["status"] == "completed", f"mode={mode}: {res}"
        assert len(tool_results) == len(requested), f"mode={mode}"
        assert sum(1 for r in tool_results if r.success) == expected_ok, f"mode={mode}"
        assert sum(1 for r in tool_results if not r.success and "did not return a result" in (r.error or "")) == expected_err, f"mode={mode}"
        tool_msgs = [m for m in history if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == [tc["id"] for tc in requested]

    # ScopedToolExecutor wildcard branch also pads short / None / missing dispatch_tool_calls
    scoped_short = ScopedToolExecutor(_ShortExecutor("partial"), allowed_tools=["*"])
    out_short = await scoped_short.dispatch_tool_calls(
        tool_calls=[
            {"id": "a", "tool": "t1", "args": {}},
            {"id": "b", "tool": "t2", "args": {}},
        ]
    )
    assert len(out_short) == 2
    assert out_short[0].success is True
    assert out_short[1].success is False
    assert out_short[1].tool == "t2"

    scoped_missing = ScopedToolExecutor(SimpleNamespace(), allowed_tools=["*"])
    out_missing = await scoped_missing.dispatch_tool_calls(
        tool_calls=[{"id": "x", "tool": "t1", "args": {}}]
    )
    assert len(out_missing) == 1
    assert out_missing[0].success is False
    assert "does not implement" in out_missing[0].error

    # Wildcard branch replaces embedded None element with structured error
    class _NoneElemExecutor:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            return [SimpleNamespace(tool="t1", success=True, data="ok", error=None), None]

    scoped_none_elem = ScopedToolExecutor(_NoneElemExecutor(), allowed_tools=["*"])
    out_none_elem = await scoped_none_elem.dispatch_tool_calls(
        tool_calls=[
            {"id": "n1", "name": "t1", "args": {}},
            {"id": "n2", "name": "t2", "args": {}},
        ]
    )
    assert len(out_none_elem) == 2
    assert out_none_elem[0].success is True
    assert out_none_elem[1].success is False
    assert out_none_elem[1].tool == "t2"
    assert out_none_elem[1].call_id == "n2"

    # Non-wildcard branch also replaces None/short results with call_id and name fallback
    scoped_narrow = ScopedToolExecutor(_ShortExecutor("empty"), allowed_tools=["read_file"])
    out_narrow = await scoped_narrow.dispatch_tool_calls(
        tool_calls=[{"id": "rw1", "name": "read_file", "args": {}}]
    )
    assert len(out_narrow) == 1
    assert out_narrow[0].success is False
    assert out_narrow[0].tool == "read_file"
    assert out_narrow[0].call_id == "rw1"

    # ladder_verify=True + probe_overrides + short [None] return in run_direct_loop
    import json as _json

    probe_turn = 0
    probe_results = []

    class _ProbeGateway:
        async def chat(self, **kw):
            nonlocal probe_turn
            probe_turn += 1
            if probe_turn == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "p1", "name": "ping", "arguments": "{}"},
                        {"id": "p2", "name": "write_file", "arguments": _json.dumps({"path": "bad.py", "content": "def x(:\n"})},
                        {"id": "p3", "name": "ping", "arguments": "{}"},
                    ],
                }
            return {"content": "probe-recovered", "tool_calls": []}

    class _SingleNoneExec:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            return [None]

    probe_history = [{"role": "user", "content": "go"}]
    probe_kwargs = _loop_kwargs()
    probe_kwargs["executor"] = _SingleNoneExec()
    probe_kwargs["ladder_verify"] = True
    probe_kwargs["workspace_root"] = tmp_path
    probe_kwargs["check_git"] = False
    probe_res = await run_direct_loop(
        "go",
        gateway=_ProbeGateway(),
        session_history=probe_history,
        hooks=DirectLoopHooks(on_tool_result=probe_results.append),
        **probe_kwargs,
    )
    assert probe_res["status"] == "completed"
    assert len(probe_results) == 3
    assert all(not r.success for r in probe_results)
    assert "Probe Pre-Write Syntax Failure" in (probe_results[1].error or "")
    assert [m["tool_call_id"] for m in probe_history if m.get("role") == "tool"] == ["p1", "p2", "p3"]


@pytest.mark.anyio
async def test_direct_loop_probe_rejected_write_does_not_fail_clean_git_repo(tmp_path: Path):
    """A probe-rejected write_file must not pollute touched_files and fail Tier 3 on a clean repo."""
    import json as _json

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "README.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=ci@example.com", "-c", "user.name=CI", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    turn = 0
    results = []

    class _ProbeRejectGateway:
        async def chat(self, **kw):
            nonlocal turn
            turn += 1
            if turn == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "p_bad",
                            "name": "write_file",
                            "arguments": _json.dumps({"path": "bad.py", "content": "def x(:\n"}),
                        }
                    ],
                }
            return {"content": "aborted cleanly", "tool_calls": []}

    kwargs = _loop_kwargs()
    kwargs["ladder_verify"] = True
    kwargs["check_git"] = True
    kwargs["workspace_root"] = tmp_path

    res = await run_direct_loop(
        "go",
        gateway=_ProbeRejectGateway(),
        hooks=DirectLoopHooks(on_tool_result=results.append),
        **kwargs,
    )
    assert res["status"] == "completed", res
    assert turn == 2
    assert len(results) == 1
    assert not results[0].success
    assert "Probe Pre-Write Syntax Failure" in (results[0].error or "")


def _init_clean_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=ci@example.com", "-c", "user.name=CI", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name,args,exec_mode",
    [
        ("write_file", {"path": "good.py", "content": "x = 1\n"}, "failed"),
        ("write_file", {"path": "good.py", "content": "x = 1\n"}, "none"),
        ("edit_file", {"path": "README.md", "replacement": "updated"}, "empty"),
        ("write_file", {"filepath": "bad.py", "content": "def x(:\n"}, "probe"),
    ],
)
async def test_direct_loop_unsuccessful_write_does_not_fail_clean_git_repo(
    tmp_path: Path,
    tool_name: str,
    args: dict,
    exec_mode: str,
):
    """Failed, short/None, empty-dispatched, and filepath-keyed probe-rejected writes must not pollute touched_files."""
    import json as _json

    _init_clean_git_repo(tmp_path)

    turn = 0
    results = []
    dispatched = []

    class _Gateway:
        async def chat(self, **kw):
            nonlocal turn
            turn += 1
            if turn == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "w1",
                            "name": tool_name,
                            "arguments": _json.dumps(args),
                        }
                    ],
                }
            return {"content": "handled failure", "tool_calls": []}

    class _Exec:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            dispatched.extend(tool_calls or [])
            if exec_mode == "failed":
                return [SimpleNamespace(tool=tool_name, success=False, data=None, error="Permission denied")]
            if exec_mode == "none":
                return [None]
            return []

    kwargs = _loop_kwargs()
    kwargs["executor"] = _Exec()
    kwargs["ladder_verify"] = True
    kwargs["check_git"] = True
    kwargs["workspace_root"] = tmp_path

    res = await run_direct_loop(
        "go",
        gateway=_Gateway(),
        hooks=DirectLoopHooks(on_tool_result=results.append),
        **kwargs,
    )
    assert res["status"] == "completed", res
    assert turn == 2
    assert len(results) == 1
    assert not results[0].success
    if exec_mode == "probe":
        assert dispatched == []
        assert "Probe Pre-Write Syntax Failure" in (results[0].error or "")


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["same_turn_mixed", "multi_turn_reject_after_accept"])
async def test_direct_loop_preserves_touched_file_when_other_call_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
):
    """A probe-rejected call for a file must not drop that file from touched_files if another write succeeded."""
    import json as _json
    import aja.orchestration.direct_loop as dl

    _init_clean_git_repo(tmp_path)

    captured_calls = []
    orig_verify = dl._run_verification_checks

    async def _spy_verify(**kw):
        captured_calls.append(kw)
        return await orig_verify(**kw)

    monkeypatch.setattr(dl, "_run_verification_checks", _spy_verify)

    turn = 0

    class _Gateway:
        async def chat(self, **kw):
            nonlocal turn
            turn += 1
            if scenario == "same_turn_mixed":
                if turn == 1:
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "bad", "name": "write_file", "arguments": _json.dumps({"path": "a.py", "content": "def x(:\n"})},
                            {"id": "ok", "name": "write_file", "arguments": _json.dumps({"path": "a.py", "content": "x = 1\n"})},
                        ],
                    }
                return {"content": "done", "tool_calls": []}
            if turn == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "ok", "name": "write_file", "arguments": _json.dumps({"path": "a.py", "content": "x = 1\n"})},
                    ],
                }
            if turn == 2:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "bad", "name": "write_file", "arguments": _json.dumps({"path": "a.py", "content": "def x(:\n"})},
                    ],
                }
            return {"content": "done", "tool_calls": []}

    class _WritingExec:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            out = []
            for tc in tool_calls or []:
                (tmp_path / tc["args"]["path"]).write_text(tc["args"]["content"], encoding="utf-8")
                out.append(SimpleNamespace(tool=tc["tool"], success=True, data="written", error=None))
            return out

    kwargs = _loop_kwargs()
    kwargs["executor"] = _WritingExec()
    kwargs["ladder_verify"] = True
    kwargs["check_git"] = True
    kwargs["workspace_root"] = tmp_path

    res = await run_direct_loop("go", gateway=_Gateway(), **kwargs)
    assert res["status"] == "completed", res
    assert len(captured_calls) == 1
    assert captured_calls[0]["files_to_check"] == ["a.py"]
    assert captured_calls[0]["task_type"] == "MODIFY"
