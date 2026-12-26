"""Unit tests for Wave 2 Plan 03 — structured streaming, usage, extra_body, and ModelRouter dispatch."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aja.llm import ModelRouter
from aja.orchestration.errors import AuthenticationError
from aja.orchestration.gateway import LLMGateway
from aja.orchestration.providers.anthropic_adapter import AnthropicAdapter
from aja.orchestration.providers.base import (
    LLMResponse,
    ProviderAdapter,
    ToolCall,
    normalize_usage,
)
from aja.orchestration.providers.google_adapter import GoogleAdapter
from aja.orchestration.providers.openai_compat import OpenAICompatAdapter


def _async_iter(items):
    async def _gen():
        for item in items:
            yield item

    return _gen()


def _failing_async_iter(items_before_error, exc):
    async def _gen():
        for item in items_before_error:
            yield item
        raise exc

    return _gen()


def _run(coro):
    return asyncio.run(coro)


def _collect(agen):
    async def _gather():
        return [item async for item in agen]

    return _run(_gather())


# ---------------------------------------------------------------------------
# normalize_usage & ProviderAdapter default stream_events
# ---------------------------------------------------------------------------


def test_normalize_usage_variants_and_guards():
    assert normalize_usage(None) == {}
    assert normalize_usage({}) == {}
    assert normalize_usage("invalid") == {}
    assert normalize_usage({"prompt_tokens": True, "completion_tokens": False}) == {}
    assert normalize_usage({"prompt_tokens": 10, "completion_tokens": 5}) == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    assert normalize_usage({"input_tokens": 7, "output_tokens": 3}) == {
        "prompt_tokens": 7,
        "completion_tokens": 3,
        "total_tokens": 10,
    }
    assert normalize_usage(
        {"promptTokenCount": 4, "candidatesTokenCount": 6, "totalTokenCount": 11}
    ) == {
        "prompt_tokens": 4,
        "completion_tokens": 6,
        "total_tokens": 11,
    }
    obj = SimpleNamespace(prompt_tokens=2, completion_tokens=8, total_tokens=10)
    assert normalize_usage(obj) == {
        "prompt_tokens": 2,
        "completion_tokens": 8,
        "total_tokens": 10,
    }


def test_anthropic_and_google_adapters_inherit_default_stream_events():
    anthropic = AnthropicAdapter(api_key="test-key")
    google = GoogleAdapter(api_key="test-key")

    assert isinstance(anthropic, ProviderAdapter)
    assert isinstance(google, ProviderAdapter)

    sample = LLMResponse(
        content="hi",
        tool_calls=[ToolCall(id="t1", name="ping", arguments='{"a":1}')],
        model="claude-3",
        usage={"input_tokens": 12, "output_tokens": 8},
    )
    with patch.object(anthropic, "chat", new_callable=AsyncMock, return_value=sample) as mock_chat:
        events = _collect(
            anthropic.stream_events(
                model="claude-3",
                messages=[{"role": "user", "content": "yo"}],
                tools=[{"type": "function", "function": {"name": "ping"}}],
                extra_body={"seed": 7},
            )
        )
    assert mock_chat.await_args.kwargs["extra_body"] == {"seed": 7}
    assert events == [
        {"type": "text", "delta": "hi"},
        {
            "type": "tool_call",
            "tool_calls": [{"id": "t1", "name": "ping", "arguments": '{"a":1}'}],
        },
        {
            "type": "usage",
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        },
        {"type": "done", "finish_reason": "tool_calls"},
    ]

    g_sample = LLMResponse(content="gemini ok", model="gemini-2.5-flash")
    with patch.object(google, "chat", new_callable=AsyncMock, return_value=g_sample):
        g_events = _collect(
            google.stream_events(
                model="gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
            )
        )
    assert g_events == [
        {"type": "text", "delta": "gemini ok"},
        {"type": "done", "finish_reason": "stop"},
    ]


# ---------------------------------------------------------------------------
# OpenAICompatAdapter streaming
# ---------------------------------------------------------------------------


def test_openai_compat_stream_preserves_tool_messages_and_blocks_post_yield_fallback():
    messages = [
        {"role": "user", "content": "Check weather"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "weather", "arguments": '{"city":"NYC"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "72F sunny"},
    ]
    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="72F"))])
    create_mock = AsyncMock(return_value=_async_iter([chunk]))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    out = _collect(adapter.stream(model="gpt-4o", messages=messages, system="sys"))
    assert out == ["72F"]
    sent = create_mock.await_args.kwargs["messages"]
    assert sent[2]["tool_calls"][0]["id"] == "call_1"
    assert sent[3]["tool_call_id"] == "call_1"

    # Partial yield followed by stream failure must raise, never fall back to self.chat().
    fail_create = AsyncMock(
        return_value=_failing_async_iter([chunk], RuntimeError("socket reset"))
    )
    adapter2 = OpenAICompatAdapter(
        provider="openai",
        api_key="k",
        client_getter=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fail_create))
        ),
    )
    with patch.object(adapter2, "chat", new_callable=AsyncMock) as chat_mock:
        with pytest.raises(RuntimeError, match="socket reset"):
            _collect(adapter2.stream(model="gpt-4o", messages=messages))
        chat_mock.assert_not_called()


def test_openai_compat_stream_events_thinking_text_indexed_tools_usage_done():
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(reasoning_content="plan ", content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(reasoning_content=None, content="Sure ", tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content=None,
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=1,
                                id="call_b",
                                function=SimpleNamespace(name="second", arguments='{"y":'),
                            ),
                            SimpleNamespace(
                                index=0,
                                id="call_a",
                                function=SimpleNamespace(name="first", arguments='{"x":1'),
                            ),
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content=None,
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=1,
                                id=None,
                                function=SimpleNamespace(name=None, arguments="2}"),
                            ),
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name=None, arguments="}"),
                            ),
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=15, completion_tokens=9, total_tokens=24),
        ),
    ]
    create_mock = AsyncMock(return_value=_async_iter(chunks))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    events = _collect(
        adapter.stream_events(
            model="gpt-4o",
            messages=[
                {"role": "tool", "tool_call_id": "prev", "content": "ok"},
            ],
            tools=[{"type": "function", "function": {"name": "first"}}],
            extra_body={"seed": 42},
        )
    )
    assert events == [
        {"type": "thinking", "delta": "plan "},
        {"type": "text", "delta": "Sure "},
        {
            "type": "tool_call",
            "tool_calls": [
                {"id": "call_a", "name": "first", "arguments": '{"x":1}'},
                {"id": "call_b", "name": "second", "arguments": '{"y":2}'},
            ],
        },
        {
            "type": "usage",
            "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
        },
        {"type": "done", "finish_reason": "tool_calls"},
    ]
    kw = create_mock.await_args.kwargs
    assert kw["stream"] is True
    assert kw["stream_options"] == {"include_usage": True}
    assert kw["extra_body"] == {"seed": 42}
    assert kw["messages"][1]["tool_call_id"] == "prev"


def test_openai_compat_stream_events_retries_400_without_stream_options():
    err_400 = RuntimeError("stream_options not supported")
    err_400.status_code = 400
    ok_chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")],
        usage=None,
    )
    create_mock = AsyncMock(side_effect=[err_400, _async_iter([ok_chunk])])
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    events = _collect(adapter.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}]))
    assert events == [
        {"type": "text", "delta": "ok"},
        {"type": "done", "finish_reason": "stop"},
    ]
    assert create_mock.call_count == 2
    assert "stream_options" in create_mock.call_args_list[0].kwargs
    assert "stream_options" not in create_mock.call_args_list[1].kwargs


def test_openai_compat_stream_events_no_fallback_after_partial_yield():
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content="part"), finish_reason=None)],
        usage=None,
    )
    create_mock = AsyncMock(return_value=_failing_async_iter([chunk], RuntimeError("mid-stream boom")))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    with patch.object(adapter, "chat", new_callable=AsyncMock) as chat_mock:
        with pytest.raises(RuntimeError, match="mid-stream boom"):
            _collect(adapter.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}]))
        chat_mock.assert_not_called()


def test_openai_compat_stream_events_preserves_llama_cpp_gbnf(monkeypatch):
    monkeypatch.setenv("AJA_LLAMA_CONSTRAIN_TOOLS", "1")
    ok_chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")],
        usage=None,
    )
    create_mock = AsyncMock(return_value=_async_iter([ok_chunk]))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(
        provider="llama_cpp",
        api_key="k",
        base_url="http://localhost:8080/v1",
        client_getter=lambda: fake_client,
    )
    with patch("aja.models.gbnf.build_tool_call_grammar", return_value="root ::= \"ok\""):
        events = _collect(
            adapter.stream_events(
                model="qwen",
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
                extra_body={"temperature_ext": 0.5},
            )
        )
    assert events[-1] == {"type": "done", "finish_reason": "stop"}
    kw = create_mock.await_args.kwargs
    assert kw["tool_choice"] == "auto"
    assert kw["extra_body"] == {"grammar": 'root ::= "ok"', "temperature_ext": 0.5}


def test_openai_compat_stream_events_ignores_magicmock_reasoning():
    chunk = MagicMock()
    chunk.choices = [MagicMock(delta=MagicMock(content="real"), finish_reason="stop")]
    chunk.usage = None
    create_mock = AsyncMock(return_value=_async_iter([chunk]))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    events = _collect(adapter.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}]))
    assert events == [
        {"type": "text", "delta": "real"},
        {"type": "done", "finish_reason": "stop"},
    ]


def test_openai_compat_stream_events_dedupes_repeated_tool_name_and_status_attr_400():
    err_400 = RuntimeError("stream_options unsupported")
    err_400.status = 400  # aiohttp-style .status attribute (no .status_code)
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content=None,
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(name="read_file", arguments='{"pa'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content=None,
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name="read_file", arguments='th":"a.py"}'),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
    ]
    create_mock = AsyncMock(side_effect=[err_400, _async_iter(chunks)])
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)

    events = _collect(
        adapter.stream_events(
            model="gpt-4o",
            messages=[{"role": "user", "content": "read a.py"}],
        )
    )
    assert events == [
        {
            "type": "tool_call",
            "tool_calls": [
                {"id": "call_1", "name": "read_file", "arguments": '{"path":"a.py"}'}
            ],
        },
        {"type": "done", "finish_reason": "tool_calls"},
    ]
    assert create_mock.call_count == 2
    assert "stream_options" in create_mock.call_args_list[0].kwargs
    assert "stream_options" not in create_mock.call_args_list[1].kwargs


def test_events_from_llm_response_ignores_non_string_content():
    from aja.orchestration.providers.base import events_from_llm_response

    resp = LLMResponse(content=MagicMock(), model="m")  # type: ignore[arg-type]
    assert _collect(events_from_llm_response(resp)) == [{"type": "done", "finish_reason": "stop"}]


def test_gateway_chat_stream_forwards_extra_body_through_openai_compat_adapter():
    gw = LLMGateway(provider="openai", api_key="k")
    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="tok"))])
    create_mock = AsyncMock(return_value=_async_iter([chunk]))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    adapter = OpenAICompatAdapter(provider="openai", api_key="k", client_getter=lambda: fake_client)
    with patch.object(gw, "_get_adapter", return_value=adapter):
        chunks = _collect(gw.chat_stream(model="gpt-4o", prompt="hi", extra_body={"seed": 99}))
    assert chunks == ["tok"]
    assert create_mock.await_args.kwargs["extra_body"] == {"seed": 99}
    assert "seed" not in create_mock.await_args.kwargs


# ---------------------------------------------------------------------------
# LLMGateway usage, extra_body, chat_stream_events
# ---------------------------------------------------------------------------


def test_gateway_chat_forwards_usage_and_nests_extra_body():
    gw = LLMGateway(provider="openai", api_key="test-key")
    tools = [{"type": "function", "function": {"name": "ping"}}]

    # 1. Adapter path
    mock_adapter = MagicMock()
    mock_adapter.chat = AsyncMock(
        return_value=LLMResponse(
            content="hi",
            tool_calls=[ToolCall(id="c1", name="ping", arguments="{}")],
            usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        )
    )
    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        res = _run(gw.chat(model="gpt-4o", prompt="hi", tools=tools))
    assert res["usage"] == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}

    # Without tools, still returns plain string
    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        res_str = _run(gw.chat(model="gpt-4o", prompt="hi"))
    assert res_str == "hi"

    # 2. Direct client path: forwards usage & nests extra_body
    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="direct", tool_calls=[]))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12),
    )
    create_mock = AsyncMock(return_value=fake_resp)
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    with (
        patch.object(gw, "_get_adapter", return_value=None),
        patch.object(gw, "_get_openai_client", return_value=fake_client),
    ):
        res_direct = _run(
            gw.chat(model="gpt-4o", prompt="hi", tools=tools, extra_body={"grammar": "root"})
        )
    assert res_direct["usage"] == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
    assert create_mock.await_args.kwargs["extra_body"] == {"grammar": "root"}
    assert "grammar" not in create_mock.await_args.kwargs


def test_gateway_google_forwards_usage_metadata():
    gw = LLMGateway(provider="google", api_key="g-key")
    payload = {
        "candidates": [{"content": {"parts": [{"text": "hello"}]}}],
        "usageMetadata": {
            "promptTokenCount": 5,
            "candidatesTokenCount": 6,
            "totalTokenCount": 11,
        },
    }

    class _FakeResp:
        status = 200

        async def json(self):
            return payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    fake_session = MagicMock()
    fake_session.post = MagicMock(return_value=_FakeResp())
    with patch.object(gw, "_get_session", return_value=fake_session):
        res = _run(
            gw.chat(
                model="gemini-2.5-flash",
                prompt="hi",
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
            )
        )
    assert res["content"] == "hello"
    assert res["usage"] == {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11}


def test_gateway_chat_stream_nests_extra_body():
    gw = LLMGateway(provider="openrouter", api_key="k", base_url="https://openrouter.ai/api/v1")
    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="tok"))])
    create_mock = AsyncMock(return_value=_async_iter([chunk]))
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    with (
        patch.object(gw, "_get_adapter", return_value=None),
        patch.object(gw, "_get_openai_client", return_value=fake_client),
    ):
        chunks = _collect(gw.chat_stream(model="m", prompt="hi", extra_body={"seed": 99}))
    assert chunks == ["tok"]
    assert create_mock.await_args.kwargs["extra_body"] == {"seed": 99}
    assert "seed" not in create_mock.await_args.kwargs


def test_gateway_chat_stream_events_adapter_fallback_and_errors():
    gw = LLMGateway(provider="openai", api_key="k")

    # 1. Adapter stream_events path
    mock_adapter = MagicMock()

    async def _ev_gen(**kwargs):
        yield {"type": "text", "delta": "hi"}
        yield {"type": "done", "finish_reason": "stop"}

    mock_adapter.stream_events = _ev_gen
    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        evs = _collect(gw.chat_stream_events(model="openai:gpt-4o", messages=[{"role": "user", "content": "hi"}]))
    assert evs == [
        {"type": "text", "delta": "hi"},
        {"type": "done", "finish_reason": "stop"},
    ]

    # 2. Legacy adapter without stream_events wraps adapter.chat()
    class _LegacyAdapter:
        async def chat(self, **kwargs):
            return LLMResponse(content="legacy", usage={"prompt_tokens": 1, "completion_tokens": 2})

    with patch.object(gw, "_get_adapter", return_value=_LegacyAdapter()):
        evs = _collect(gw.chat_stream_events(model="gpt-4o", prompt="hi"))
    assert evs == [
        {"type": "text", "delta": "legacy"},
        {"type": "usage", "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}},
        {"type": "done", "finish_reason": "stop"},
    ]

    # 3. Direct client fallback nests extra_body & retries 400 stream_options
    err_400 = RuntimeError("no stream_options")
    err_400.status_code = 400
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content="direct"), finish_reason="stop")],
        usage=None,
    )
    create_mock = AsyncMock(side_effect=[err_400, _async_iter([chunk])])
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    with (
        patch.object(gw, "_get_adapter", return_value=None),
        patch.object(gw, "_get_openai_client", return_value=fake_client),
    ):
        evs = _collect(
            gw.chat_stream_events(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hi"}],
                extra_body={"seed": 3},
            )
        )
    assert evs == [
        {"type": "text", "delta": "direct"},
        {"type": "done", "finish_reason": "stop"},
    ]
    assert create_mock.call_args_list[0].kwargs["extra_body"] == {"seed": 3}
    assert "seed" not in create_mock.call_args_list[0].kwargs
    assert "stream_options" not in create_mock.call_args_list[1].kwargs

    # 4. Partial yield from adapter raises instead of falling back
    partial_adapter = MagicMock()

    async def _partial_gen(**kwargs):
        yield {"type": "text", "delta": "first"}
        raise RuntimeError("dropped")

    partial_adapter.stream_events = _partial_gen
    with (
        patch.object(gw, "_get_adapter", return_value=partial_adapter),
        patch.object(
            gw,
            "_get_openai_client",
            side_effect=AssertionError("must not fall back after partial yield"),
        ),
        pytest.raises(RuntimeError, match="dropped"),
    ):
        _collect(gw.chat_stream_events(model="gpt-4o", messages="hi"))

    # 5. Preserves TOSAcknowledgmentRequiredError, CircuitBreakerOpenError, AuthenticationError
    for cls_name in ("TOSAcknowledgmentRequiredError", "CircuitBreakerOpenError"):
        custom_exc_cls = type(cls_name, (Exception,), {})
        blk_adapter = MagicMock()

        async def _blk_gen(_exc_cls=custom_exc_cls, **kwargs):
            raise _exc_cls("blocked")
            yield  # pragma: no cover

        blk_adapter.stream_events = _blk_gen
        with (
            patch.object(gw, "_get_adapter", return_value=blk_adapter),
            patch.object(
                gw,
                "_get_openai_client",
                side_effect=AssertionError("must not fall back on blocker"),
            ),
            pytest.raises(custom_exc_cls),
        ):
            _collect(gw.chat_stream_events(model="gpt-4o", messages="hi"))

    auth_adapter = MagicMock()
    auth_err = RuntimeError("Unauthorized")
    auth_err.status_code = 401

    async def _auth_gen(**kwargs):
        raise auth_err
        yield  # pragma: no cover

    auth_adapter.stream_events = _auth_gen
    with (
        patch.object(gw, "_get_adapter", return_value=auth_adapter),
        pytest.raises(AuthenticationError) as exc_info,
    ):
        _collect(gw.chat_stream_events(model="gpt-4o", messages="hi"))
    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# ModelRouter explicit chat_stream & chat_stream_events dispatch
# ---------------------------------------------------------------------------


def test_model_router_dispatches_fallback_streams_to_target_gateway():
    router = ModelRouter(default_model="openai:gpt-4o")
    fallback_gw = MagicMock()

    async def _fb_stream(**kwargs):
        assert kwargs["model"] == "gemini-2.5-flash"
        assert kwargs["extra_body"] == {"seed": 5}
        yield "from-gemini"

    async def _fb_events(**kwargs):
        assert kwargs["model"] == "gemini-2.5-flash"
        assert kwargs["tools"] == [{"type": "function", "function": {"name": "t"}}]
        yield {"type": "text", "delta": "ev-gemini"}
        yield {"type": "done", "finish_reason": "stop"}

    fallback_gw.chat_stream = _fb_stream
    fallback_gw.chat_stream_events = _fb_events

    with patch("aja.llm.get_gateway_for_model", return_value=(fallback_gw, "gemini-2.5-flash")) as mock_get:
        chunks = _collect(
            router.chat_stream(
                model="google:gemini-2.5-flash",
                prompt="hi",
                extra_body={"seed": 5},
            )
        )
        assert chunks == ["from-gemini"]
        mock_get.assert_called_with("google:gemini-2.5-flash")

        evs = _collect(
            router.chat_stream_events(
                model="google:gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "t"}}],
            )
        )
        assert evs == [
            {"type": "text", "delta": "ev-gemini"},
            {"type": "done", "finish_reason": "stop"},
        ]
        mock_get.assert_called_with("google:gemini-2.5-flash")
