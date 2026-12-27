"""
OpenAI-compatible provider adapter.

Implements ProviderAdapter against any Chat Completions endpoint
(OpenAI, OpenRouter, Groq, Together, NVIDIA, llama.cpp, Ollama).
Extracted from the legacy gateway monolith so providers live behind the
adapter protocol instead of provider-specific branches.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from typing import Any, AsyncIterator, Dict, List, Optional

from aja.utils.redact import redact_secrets

try:
    from openai import AsyncOpenAI
except ImportError:  # pragma: no cover - openai is a core dep, defensive only
    AsyncOpenAI = None

from aja.orchestration.providers.base import (
    LLMResponse,
    ToolCall,
    events_from_llm_response,
    normalize_usage,
)

logger = logging.getLogger(__name__)

# Mirrors the gateway's known-provider table. Env-overridable for local servers.
PROVIDER_BASE_URLS: Dict[str, str] = {
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "together": "https://api.together.xyz/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "llama_cpp": "http://localhost:8080/v1",
    "ollama": "http://localhost:11434/v1",
    "lm_studio": "http://localhost:1234/v1",
    "gate": "https://gateway.constellationgate.ai/v1",
    "constellation": "https://gateway.constellationgate.ai/v1",
}

_PROVIDER_ENV_KEYS: Dict[str, tuple] = {
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY"),
    "together": ("TOGETHER_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY", "AI_KEY"),
    "gate": ("GATE_API_KEY", "GATEWAY_KEY", "CONSTELLATION_API_KEY"),
    "constellation": ("CONSTELLATION_API_KEY", "GATEWAY_KEY", "GATE_API_KEY"),
}

# Deterministic client errors that will fail identically on retry.
_NON_RETRYABLE_STATUS = (400, 401, 403, 404, 422)


from aja.gateway.client_factory import (
    PLACEHOLDER_API_KEY,
    aclose_cached_client,
    llm_timeout_s as _llm_timeout_s,
    backoff_sleep_seconds as _backoff_sleep_seconds,
    backoff_sleep as _backoff_sleep,
    get_async_openai_client,
)


def _accumulate_tool_call_deltas(
    tc_deltas: Any, tc_acc: Dict[int, Dict[str, str]]
) -> None:
    """Merge streaming OpenAI tool_call delta fragments keyed by index."""
    if not tc_deltas:
        return
    try:
        items = enumerate(tc_deltas)
    except TypeError:
        return
    for pos, tc_delta in items:
        raw_idx = getattr(tc_delta, "index", None)
        idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else pos
        entry = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        tc_id = getattr(tc_delta, "id", None)
        if isinstance(tc_id, str) and tc_id:
            entry["id"] = tc_id
        fn = getattr(tc_delta, "function", None)
        if fn is not None:
            fn_name = getattr(fn, "name", None)
            if isinstance(fn_name, str) and fn_name:
                if not entry["name"]:
                    entry["name"] = fn_name
                elif fn_name != entry["name"]:
                    entry["name"] += fn_name
            fn_args = getattr(fn, "arguments", None)
            if isinstance(fn_args, str) and fn_args:
                entry["arguments"] += fn_args


def _finalize_tool_calls(tc_acc: Dict[int, Dict[str, str]]) -> List[Dict[str, str]]:
    """Return accumulated tool calls ordered by stream index."""
    return [
        {
            "id": tc_acc[i]["id"] or f"call_{i}",
            "name": tc_acc[i]["name"],
            "arguments": tc_acc[i]["arguments"] or "{}",
        }
        for i in sorted(tc_acc)
    ]


class OpenAICompatAdapter:
    """ProviderAdapter over any OpenAI-compatible Chat Completions endpoint."""

    def __init__(
        self,
        provider: str = "openai",
        api_key: str = "",
        base_url: str = "",
        client_getter: Any = None,
        backoff_sleep_func: Any = None,
        extra_headers: Optional[Dict[str, str]] = None,
        **kwargs,
    ):
        self.provider_name = (provider or "openai").lower()
        self.provider = self.provider_name
        _env_url_override = {
            "llama_cpp": os.getenv("LLAMA_CPP_URL"),
            "ollama": os.getenv("OLLAMA_URL"),
            "lm_studio": os.getenv("LM_STUDIO_URL"),
        }.get(self.provider)
        self.base_url = (
            base_url
            or (_env_url_override.strip() if _env_url_override and _env_url_override.strip() else "")
            or PROVIDER_BASE_URLS.get(self.provider)
            or ""
        ).rstrip("/")
        if not self.base_url:
            raise ValueError(
                f"Unknown provider '{provider}'. Please provide a base_url for custom endpoints."
            )
        self.extra_headers: Dict[str, str] = dict(extra_headers or {})
        self.api_key = self._resolve_api_key(api_key)
        self._client_getter = client_getter
        self._backoff_sleep_func = backoff_sleep_func
        self._client: Optional["AsyncOpenAI"] = None
        self._client_loop = None
        self._owns_cached_client = False

    # ------------------------------------------------------------------ auth

    def _resolve_api_key(self, api_key: str) -> str:
        if api_key:
            raw_key = api_key
        else:
            env_names = _PROVIDER_ENV_KEYS.get(self.provider, ())
            raw_key = next(
                (os.getenv(name) for name in env_names if os.getenv(name)), ""
            )

        return raw_key or PLACEHOLDER_API_KEY

    # ---------------------------------------------------------------- client

    def _effective_client_headers(self) -> Dict[str, str]:
        extra_headers = {
            "HTTP-Referer": "https://github.com/anixes/AJA",
            "X-Title": "AJA Swarm Toolkit",
        }
        extra_headers.update(getattr(self, "extra_headers", {}) or {})
        return extra_headers

    def _get_client(self) -> "AsyncOpenAI":
        """Loop-aware lazy AsyncOpenAI client (recreated across event loops)."""
        if self._client_getter is not None:
            return self._client_getter()
        self._owns_cached_client = True
        return get_async_openai_client(
            base_url=self.base_url,
            api_key=self.api_key or PLACEHOLDER_API_KEY,
            extra_headers=self._effective_client_headers(),
            timeout=_llm_timeout_s(),
        )

    # ----------------------------------------------------------------- chat

    def _build_messages(
        self,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
    ) -> List[Dict[str, Any]]:
        """Build OpenAI-compatible message list preserving tool_calls and tool_call_id."""
        return [
            {"role": "system", "content": system},
            *[
                {
                    "role": m.get("role", "user"),
                    "content": m.get("content", m.get("text", "")),
                    **(
                        {"tool_calls": m["tool_calls"]}
                        if m.get("tool_calls") is not None
                        else {}
                    ),
                    **(
                        {"tool_call_id": m["tool_call_id"]}
                        if m.get("tool_call_id") is not None
                        else {}
                    ),
                }
                for m in (messages or [])
            ],
        ]

    def _build_kwargs(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        include_usage: bool = False,
    ) -> Dict[str, Any]:
        """Build chat.completions.create kwargs (including llama_cpp GBNF grammar)."""
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": self._build_messages(messages, system=system),
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if tools is not None:
            kwargs["tools"] = tools
            if self.provider == "llama_cpp":
                kwargs.setdefault("tool_choice", "auto")
                if os.getenv("AJA_LLAMA_CONSTRAIN_TOOLS", "1") == "1":
                    try:
                        from aja.models.gbnf import build_tool_call_grammar

                        grammar = build_tool_call_grammar(tools)
                        if kwargs.get("extra_body") is None:
                            kwargs["extra_body"] = {}
                        kwargs["extra_body"].setdefault("grammar", grammar)
                    except Exception as e:
                        logger.debug("[llama_cpp] Failed to build GBNF grammar: %s", e)
        if extra_body is not None:
            if isinstance(kwargs.get("extra_body"), dict) and isinstance(extra_body, dict):
                merged_extra = dict(kwargs["extra_body"])
                merged_extra.update(extra_body)
                kwargs["extra_body"] = merged_extra
            else:
                kwargs["extra_body"] = extra_body
        if stream:
            kwargs["stream"] = True
            if include_usage:
                kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    async def chat(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        retries: int = 1,
    ) -> LLMResponse:
        kwargs = self._build_kwargs(
            model=model,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            extra_body=extra_body,
        )
        merged_messages = kwargs["messages"]

        attempts = max(1, int(retries))
        attempt = 0
        overflow_retries = 0
        max_overflow_retries = 3
        while attempt < attempts:
            try:
                response = await self._get_client().chat.completions.create(**kwargs)
                # Some providers (e.g. Claude passthrough, llama.cpp usage
                # chunks) legally return choices: [] — degrade to an empty
                # LLMResponse instead of IndexError.
                if not getattr(response, "choices", None):
                    logger.warning(
                        "[%s] Provider returned empty choices (model=%s)",
                        self.provider, model,
                    )
                    return LLMResponse(content="", model=model)
                msg = response.choices[0].message
                tool_calls: List[ToolCall] = []
                content = getattr(msg, "content", None) or ""

                if getattr(msg, "tool_calls", None):
                    for tc in msg.tool_calls:
                        tool_calls.append(
                            ToolCall(
                                id=tc.id,
                                name=tc.function.name,
                                arguments=tc.function.arguments,
                            )
                        )
                elif self.provider == "llama_cpp" and content:
                    try:
                        from aja.models.gbnf import parse_constrained_tool_response
                        clean_content, parsed_tools = parse_constrained_tool_response(content)
                        if parsed_tools:
                            for pt in parsed_tools:
                                tool_calls.append(
                                    ToolCall(
                                        id=pt["id"],
                                        name=pt["name"],
                                        arguments=pt["arguments"],
                                    )
                                )
                            content = clean_content
                    except Exception as e:
                        logger.debug("[llama_cpp] Fallback tool parsing exception: %s", e)

                usage = normalize_usage(getattr(response, "usage", None))
                return LLMResponse(
                    content=content,
                    tool_calls=tool_calls,
                    model=model,
                    usage=usage,
                )
            except Exception as e:
                status_code = (
                    getattr(e, "status_code", None)
                    or getattr(e, "status", None)
                    or getattr(getattr(e, "response", None), "status_code", None)
                )

                err_str = str(e).lower()
                is_rate_limit = (
                    status_code == 429
                    or "rate_limit" in err_str
                    or "rate limit" in err_str
                    or "per minute" in err_str
                    or "tpm" in err_str
                    or "rpm" in err_str
                    or "quota" in err_str
                    or "too many requests" in err_str
                )
                is_token_overflow = (
                    not is_rate_limit
                    and (
                        ("token" in err_str and ("exceed" in err_str or "limit" in err_str or "maximum" in err_str or "too long" in err_str))
                        or "context_length_exceeded" in err_str
                        or "model_max_prompt_tokens_exceeded" in err_str
                        or "max_tokens" in err_str
                    )
                )

                if is_token_overflow and len(merged_messages) > 3 and overflow_retries < max_overflow_retries:
                    overflow_retries += 1
                    logger.warning(
                        "[%s] Prompt token limit exceeded (%s). Pruning history (overflow retry %d/%d)...",
                        self.provider, redact_secrets(str(e)), overflow_retries, max_overflow_retries,
                    )
                    from aja.orchestration.context_window import atomic_prune_messages

                    mid_count = len(merged_messages) - 3
                    drop_count = max(1, mid_count // 2)
                    atomic_prune_messages(merged_messages, target_drops=drop_count, preserve_first=2)
                    continue

                if is_rate_limit:
                    logger.warning(
                        "[%s] Rate limit encountered (%s). Backing off (attempt %d/%d)...",
                        self.provider, redact_secrets(str(e)), attempt + 1, attempts,
                    )
                    if attempt == attempts - 1:
                        return LLMResponse(content="", model=model)
                    await self._sleep(attempt)
                    attempt += 1
                    continue

                if (
                    isinstance(status_code, int)
                    and status_code in (401, 403)
                    and getattr(self, "_raise_on_auth_error", False)
                ):
                    logger.error(
                        "[%s] Auth error (%s %s): %s",
                        self.provider, type(e).__name__, status_code,
                        redact_secrets(str(e)),
                    )
                    raise

                if isinstance(status_code, int) and status_code in _NON_RETRYABLE_STATUS:
                    logger.error(
                        "[%s] Non-retryable provider error (%s %s): %s",
                        self.provider, type(e).__name__, status_code,
                        redact_secrets(str(e)),
                    )
                    return LLMResponse(content="", model=model)



                logger.warning(
                    "[%s] Error on attempt %d/%d: %s",
                    self.provider, attempt + 1, attempts, redact_secrets(str(e)),
                )
                if attempt == attempts - 1:
                    return LLMResponse(content="", model=model)
                await self._sleep(attempt)
                attempt += 1

        return LLMResponse(content="", model=model)

    async def _sleep(self, attempt: int) -> None:
        if self._backoff_sleep_func is not None:
            res = self._backoff_sleep_func(attempt)
            if asyncio.iscoroutine(res):
                await res
        else:
            await _backoff_sleep(attempt)

    # --------------------------------------------------------------- stream

    async def stream(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[str]:
        kwargs = self._build_kwargs(
            model=model,
            messages=messages,
            system=system,
            temperature=temperature,
            extra_body=extra_body,
            stream=True,
        )

        yielded_any = False
        try:
            response_stream = await self._get_client().chat.completions.create(**kwargs)
            async for chunk in response_stream:
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    delta = getattr(choices[0], "delta", None)
                    content = getattr(delta, "content", None)
                    if isinstance(content, str) and content:
                        yielded_any = True
                        yield content
            return
        except Exception as e:
            if yielded_any:
                raise
            status_code = (
                getattr(e, "status_code", None)
                or getattr(e, "status", None)
                or getattr(getattr(e, "response", None), "status_code", None)
            )
            if (
                isinstance(status_code, int)
                and status_code in (401, 403)
                and getattr(self, "_raise_on_auth_error", False)
            ):
                raise
            logger.debug(
                "[%s] stream error, falling back to non-streamed chat: %s",
                self.provider, redact_secrets(str(e)),
            )

        full_res = await self.chat(
            model=model,
            messages=messages,
            system=system,
            temperature=temperature,
            extra_body=extra_body,
        )
        if full_res and full_res.content:
            yield full_res.content

    async def stream_events(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        kwargs = self._build_kwargs(
            model=model,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            extra_body=extra_body,
            stream=True,
            include_usage=True,
        )

        yielded_any = False
        retried_without_stream_options = False
        tc_acc: Dict[int, Dict[str, str]] = {}
        usage_dict: Dict[str, int] = {}
        finish_reason: Optional[str] = None

        while True:
            try:
                response_stream = await self._get_client().chat.completions.create(**kwargs)
                async for chunk in response_stream:
                    chunk_usage = normalize_usage(getattr(chunk, "usage", None))
                    if chunk_usage:
                        usage_dict = chunk_usage
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    choice0 = choices[0]
                    fr = getattr(choice0, "finish_reason", None)
                    if isinstance(fr, str) and fr:
                        finish_reason = fr
                    delta = getattr(choice0, "delta", None)
                    if delta is None:
                        continue
                    reasoning = getattr(delta, "reasoning_content", None)
                    if isinstance(reasoning, str) and reasoning:
                        yielded_any = True
                        yield {"type": "thinking", "delta": reasoning}
                    content = getattr(delta, "content", None)
                    if isinstance(content, str) and content:
                        yielded_any = True
                        yield {"type": "text", "delta": content}
                    _accumulate_tool_call_deltas(getattr(delta, "tool_calls", None), tc_acc)
                break
            except Exception as e:
                status_code = (
                    getattr(e, "status_code", None)
                    or getattr(e, "status", None)
                    or getattr(getattr(e, "response", None), "status_code", None)
                )
                if (
                    not yielded_any
                    and not retried_without_stream_options
                    and "stream_options" in kwargs
                    and status_code == 400
                ):
                    retried_without_stream_options = True
                    kwargs.pop("stream_options", None)
                    tc_acc.clear()
                    usage_dict = {}
                    finish_reason = None
                    logger.debug(
                        "[%s] stream_options rejected with HTTP 400; retrying without stream_options",
                        self.provider,
                    )
                    continue
                if yielded_any:
                    raise
                if (
                    isinstance(status_code, int)
                    and status_code in (401, 403)
                    and getattr(self, "_raise_on_auth_error", False)
                ):
                    raise
                logger.debug(
                    "[%s] stream_events error, falling back to non-streamed chat: %s",
                    self.provider, redact_secrets(str(e)),
                )
                full_res = await self.chat(
                    model=model,
                    messages=messages,
                    system=system,
                    tools=tools,
                    temperature=temperature,
                    extra_body=extra_body,
                )
                async for ev in events_from_llm_response(full_res):
                    yield ev
                return

        if tc_acc:
            yield {"type": "tool_call", "tool_calls": _finalize_tool_calls(tc_acc)}
        if usage_dict:
            yield {"type": "usage", "usage": usage_dict}
        yield {"type": "done", "finish_reason": finish_reason}

    # ---------------------------------------------------------------- close

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            except Exception as exc:  # best-effort teardown
                logger.debug("[%s] client close error: %s", self.provider, exc)
            self._client = None
            self._client_loop = None
        if getattr(self, "_owns_cached_client", False):
            self._owns_cached_client = False
            try:
                await aclose_cached_client(
                    self.base_url,
                    self.api_key or PLACEHOLDER_API_KEY,
                    extra_headers=self._effective_client_headers(),
                )
            except Exception as exc:  # best-effort teardown
                logger.debug("[%s] cached client close error: %s", self.provider, exc)
