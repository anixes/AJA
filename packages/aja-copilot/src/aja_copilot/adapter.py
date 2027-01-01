"""
GitHub Copilot provider adapter.
=================================
Encapsulates all GitHub Copilot specific wire formats, token exchanges,
and endpoint negotiation (/v1/responses vs /v1/chat/completions).

Keeps LLMGateway strictly model-agnostic and provider-agnostic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, AsyncIterator, Dict, List, Optional

import aiohttp

from aja.orchestration.providers.base import (
    LLMResponse,
    ToolCall,
    events_from_llm_response,
    normalize_usage,
)
from aja.orchestration.providers.openai_compat import (
    OpenAICompatAdapter,
    _accumulate_tool_call_deltas,
    _finalize_tool_calls,
)
from aja.utils.redact import redact_secrets

try:
    from aja.gateway.client_factory import PLACEHOLDER_API_KEY
except ImportError:
    PLACEHOLDER_API_KEY = "no-key-required"


logger = logging.getLogger(__name__)

_AUTH_STATUS_TEXT_RE = re.compile(
    r"(?:error\s+code[:\s]+|status(?:\s+code)?[:\s]+|http(?:\s+error)?\s+)(?:401|403)\b",
    re.IGNORECASE,
)


def _is_auth_error(exc: Exception) -> bool:
    """Return True only for explicit HTTP 401/403 authentication errors."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return True
    if status is not None:
        return False
    return bool(_AUTH_STATUS_TEXT_RE.search(str(exc)))


class CopilotAdapter(OpenAICompatAdapter):
    """
    ProviderAdapter specialized for GitHub Copilot.
    Handles device token exchange, token rotation with concurrency locks,
    and protocol translation between Chat Completions and Responses endpoints.
    """

    provider_name: str = "copilot"
    BASE_URL = "https://api.githubcopilot.com"
    _raise_on_auth_error: bool = True

    def __init__(
        self,
        provider: str = "copilot",
        api_key: str = "",
        base_url: str = "",
        session_getter: Any = None,
        token_is_exchanged: bool = False,
        **kwargs,
    ):
        self._token_is_exchanged = token_is_exchanged
        base_url = (base_url or self.BASE_URL).rstrip("/")
        super().__init__(provider="copilot", api_key=api_key, base_url=base_url, **kwargs)
        self._refresh_lock = asyncio.Lock()
        self._session_getter = session_getter
        self._session: Optional[aiohttp.ClientSession] = None
        try:
            from aja_copilot.circuit_breaker import AuthCircuitBreaker
            self.circuit_breaker = AuthCircuitBreaker(failure_threshold=3, recovery_timeout=300.0)
        except ImportError:
            self.circuit_breaker = None

    def is_circuit_open(self) -> bool:
        """Return True if the circuit breaker is currently open."""
        if self.circuit_breaker:
            return self.circuit_breaker.is_circuit_open()
        return False

    def _resolve_api_key(self, api_key: str) -> str:
        if api_key and api_key != PLACEHOLDER_API_KEY:
            raw_token = api_key
        else:
            raw_token = os.getenv("COPILOT_GITHUB_TOKEN") or ""
        return self._resolve_copilot_key(raw_token)

    def _resolve_copilot_key(self, raw_key: str) -> str:
        """Resolve COPILOT_GITHUB_TOKEN / keyring into an exchanged API token."""
        try:
            from .auth import (
                copilot_request_headers,
                get_copilot_api_token,
                is_copilot_api_token,
                resolve_copilot_token,
            )

            self.extra_headers = {
                **copilot_request_headers(is_agent_turn=True),
                **getattr(self, "extra_headers", {}),
            }

            raw_token = raw_key if raw_key and raw_key != PLACEHOLDER_API_KEY else ""
            if raw_token and (self._token_is_exchanged or is_copilot_api_token(raw_token)):
                return raw_token
            if not raw_token:
                raw_token, _ = resolve_copilot_token()
            if raw_token:
                if is_copilot_api_token(raw_token):
                    return raw_token
                exchanged = get_copilot_api_token(raw_token)
                return exchanged or raw_token
        except Exception as exc:
            logger.debug("Copilot auth resolution failed: %s", redact_secrets(str(exc)))
        return raw_key or PLACEHOLDER_API_KEY

    def _refresh_copilot_auth(self) -> bool:
        """Invalidate cached copilot credentials and rebuild the client."""
        try:
            from .auth import (
                get_copilot_api_token,
                invalidate_copilot_cache,
                is_copilot_api_token,
                resolve_copilot_token,
            )

            old_key = self.api_key
            invalidate_copilot_cache()
            raw_token, _ = resolve_copilot_token()
            if not raw_token:
                return False
            exchanged = get_copilot_api_token(raw_token)
            if not exchanged:
                return False
            if exchanged == raw_token and not is_copilot_api_token(raw_token):
                return False
            if exchanged == old_key:
                return False
            self.api_key = exchanged
            self._client = None
            return True
        except Exception as exc:
            logger.debug("Copilot token refresh failed: %s", redact_secrets(str(exc)))
            return False

    def _normalize_copilot_model(self, model: Optional[str]) -> str:
        """Map user-facing aliases to canonical models supported by GitHub Copilot."""
        if not model or model.lower() in ("copilot", "github-copilot", "default"):
            return "gpt-4o"
        if model.lower() in ("copilot-mini", "copilot-fast", "mini"):
            return "gpt-4o-mini"
        if model.startswith("copilot:"):
            return model[8:]
        return model

    @staticmethod
    def _messages_have_images(messages: Optional[List[Dict[str, Any]]]) -> bool:
        return bool(
            messages
            and any(
                isinstance(m, dict)
                and isinstance(m.get("content"), list)
                and any(
                    isinstance(p, dict) and p.get("type") == "image_url"
                    for p in m["content"]
                )
                for m in messages
            )
        )

    def _should_use_responses_api(self, model: str, messages: List[Dict[str, Any]]) -> bool:
        """Determine whether the model/payload requires the GitHub Copilot /v1/responses preview endpoint."""
        m_lower = (model or "").lower()
        if "/" in m_lower:
            m_lower = m_lower.rsplit("/", 1)[-1]

        if "claude" in m_lower:
            return True

        if (
            m_lower.startswith("gpt-")
            and not m_lower.startswith("gpt-5-mini")
            and m_lower
            not in (
                "gpt-3.5-turbo",
                "gpt-4-turbo",
                "gpt-4o-mini",
                "gpt-4o",
                "gpt-4",
                "gpt-4.1",
                "gpt-4.1-mini",
                "gpt-4.1-nano",
            )
        ):
            return True

        # Multimodal payloads with image parts require responses API
        return self._messages_have_images(messages)

    async def _get_http_session(self) -> aiohttp.ClientSession:
        if self._session_getter is not None:
            sess = self._session_getter()
            if asyncio.iscoroutine(sess):
                return await sess
            return sess
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        return self._session

    async def _refresh_auth_locked(self) -> bool:
        async with self._refresh_lock:
            return self._refresh_copilot_auth()

    async def _gate_request(self) -> None:
        try:
            from aja_copilot.tos_gate import check_tos_acknowledgment
            check_tos_acknowledgment()
        except ImportError:
            pass

        if self.circuit_breaker:
            allowed = await self.circuit_breaker.allow_request_async()
            if not allowed:
                from aja_copilot.circuit_breaker import CircuitBreakerOpenError
                raise CircuitBreakerOpenError(
                    "GitHub Copilot circuit breaker is OPEN due to repeated authentication failures (HTTP 401/403)."
                )

    async def chat(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        retries: int = 2,
    ) -> LLMResponse:
        await self._gate_request()
        return await self._chat_ungated(
            model=model,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            extra_body=extra_body,
            retries=retries,
        )

    async def _chat_ungated(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        retries: int = 2,
    ) -> LLMResponse:
        canonical_model = self._normalize_copilot_model(model)
        cb_settled = False

        try:
            if not self._should_use_responses_api(canonical_model, messages):
                # Standard OpenAI-compatible path (refresh once on 401/403)
                try:
                    resp = await super().chat(
                        model=canonical_model,
                        messages=messages,
                        system=system,
                        tools=tools,
                        temperature=temperature,
                        extra_body=extra_body,
                        retries=retries,
                    )
                except Exception as first_exc:
                    old_key = self.api_key
                    if (
                        _is_auth_error(first_exc)
                        and retries > 1
                        and await self._refresh_auth_locked()
                        and self.api_key != old_key
                    ):
                        resp = await super().chat(
                            model=canonical_model,
                            messages=messages,
                            system=system,
                            tools=tools,
                            temperature=temperature,
                            extra_body=extra_body,
                            retries=1,
                        )
                    else:
                        raise
            else:
                # Copilot Responses preview API path
                resp = await self._chat_responses_api(
                    model=canonical_model,
                    messages=messages,
                    system=system,
                    tools=tools,
                    temperature=temperature,
                    extra_body=extra_body,
                    retries=retries,
                )
            if self.circuit_breaker:
                self.circuit_breaker.record_success()
                cb_settled = True
            return resp
        except Exception as exc:
            if _is_auth_error(exc) and self.circuit_breaker:
                self.circuit_breaker.record_failure()
                cb_settled = True
            raise
        finally:
            if not cb_settled and self.circuit_breaker and hasattr(self.circuit_breaker, "release_half_open_probe"):
                self.circuit_breaker.release_half_open_probe()

    async def stream(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[str]:
        await self._gate_request()
        canonical_model = self._normalize_copilot_model(model)
        cb_settled = False
        try:
            # OpenAICompatAdapter.stream accepts (model, messages, system, temperature)
            # and falls back to self.chat() on error; call _chat_ungated directly on
            # failure / responses-api models so a HALF_OPEN canary is not double-gated.
            if self._should_use_responses_api(canonical_model, messages) or tools or extra_body:
                try:
                    full_res = await self._chat_ungated(
                        model=canonical_model,
                        messages=messages,
                        system=system,
                        tools=tools,
                        temperature=temperature,
                        extra_body=extra_body,
                    )
                finally:
                    cb_settled = True
                if full_res and full_res.content:
                    yield full_res.content
                return

            kwargs = self._build_kwargs(
                model=canonical_model,
                messages=messages,
                system=system,
                temperature=temperature,
                stream=True,
            )

            for attempt in range(2):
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
                    if self.circuit_breaker:
                        self.circuit_breaker.record_success()
                        cb_settled = True
                    return
                except Exception as stream_exc:
                    if _is_auth_error(stream_exc):
                        old_key = self.api_key
                        if (
                            attempt == 0
                            and not yielded_any
                            and await self._refresh_auth_locked()
                            and self.api_key != old_key
                        ):
                            continue
                        raise
                    if yielded_any:
                        raise
                    logger.debug(
                        "[CopilotAdapter] stream error, falling back to non-streamed chat: %s",
                        redact_secrets(str(stream_exc)),
                    )
                    try:
                        full_res = await self._chat_ungated(
                            model=canonical_model,
                            messages=messages,
                            system=system,
                            temperature=temperature,
                        )
                    finally:
                        cb_settled = True
                    if full_res and full_res.content:
                        yield full_res.content
                    return
        except Exception as exc:
            if not cb_settled and _is_auth_error(exc) and self.circuit_breaker:
                self.circuit_breaker.record_failure()
                cb_settled = True
            raise
        finally:
            if not cb_settled and self.circuit_breaker and hasattr(self.circuit_breaker, "release_half_open_probe"):
                self.circuit_breaker.release_half_open_probe()

    async def stream_events(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream structured events; streams /chat/completions even with tools/extra_body."""
        await self._gate_request()
        canonical_model = self._normalize_copilot_model(model)
        cb_settled = False
        try:
            if self._should_use_responses_api(canonical_model, messages):
                try:
                    full_res = await self._chat_ungated(
                        model=canonical_model,
                        messages=messages,
                        system=system,
                        tools=tools,
                        temperature=temperature,
                        extra_body=extra_body,
                    )
                finally:
                    cb_settled = True
                async for ev in events_from_llm_response(full_res):
                    yield ev
                return

            kwargs = self._build_kwargs(
                model=canonical_model,
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                extra_body=extra_body,
                stream=True,
                include_usage=True,
            )

            auth_retried = False
            stream_options_retried = False
            yielded_any = False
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
                    if self.circuit_breaker:
                        self.circuit_breaker.record_success()
                        cb_settled = True
                    break
                except Exception as stream_exc:
                    if _is_auth_error(stream_exc):
                        old_key = self.api_key
                        if (
                            not auth_retried
                            and not yielded_any
                            and await self._refresh_auth_locked()
                            and self.api_key != old_key
                        ):
                            auth_retried = True
                            tc_acc.clear()
                            usage_dict = {}
                            finish_reason = None
                            continue
                        raise
                    status_code = (
                        getattr(stream_exc, "status_code", None)
                        or getattr(stream_exc, "status", None)
                        or getattr(getattr(stream_exc, "response", None), "status_code", None)
                    )
                    if (
                        not yielded_any
                        and not stream_options_retried
                        and "stream_options" in kwargs
                        and status_code == 400
                    ):
                        stream_options_retried = True
                        kwargs.pop("stream_options", None)
                        tc_acc.clear()
                        usage_dict = {}
                        finish_reason = None
                        logger.debug(
                            "[CopilotAdapter] stream_options rejected with HTTP 400; retrying without stream_options"
                        )
                        continue
                    if yielded_any:
                        raise
                    logger.debug(
                        "[CopilotAdapter] stream_events error, falling back to non-streamed chat: %s",
                        redact_secrets(str(stream_exc)),
                    )
                    try:
                        full_res = await self._chat_ungated(
                            model=canonical_model,
                            messages=messages,
                            system=system,
                            tools=tools,
                            temperature=temperature,
                            extra_body=extra_body,
                        )
                    finally:
                        cb_settled = True
                    async for ev in events_from_llm_response(full_res):
                        yield ev
                    return

            if tc_acc:
                yield {"type": "tool_call", "tool_calls": _finalize_tool_calls(tc_acc)}
            if usage_dict:
                yield {"type": "usage", "usage": usage_dict}
            yield {"type": "done", "finish_reason": finish_reason}
        except Exception as exc:
            if not cb_settled and _is_auth_error(exc) and self.circuit_breaker:
                self.circuit_breaker.record_failure()
                cb_settled = True
            raise
        finally:
            if not cb_settled and self.circuit_breaker and hasattr(self.circuit_breaker, "release_half_open_probe"):
                self.circuit_breaker.release_half_open_probe()

    async def _chat_responses_api(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: Optional[float],
        extra_body: Optional[Dict[str, Any]],
        retries: int,
    ) -> LLMResponse:
        input_items = []
        for m in (messages or []):
            role = m.get("role", "user")
            content = m.get("content", m.get("text", ""))
            if role == "user":
                if isinstance(content, list):
                    parts = []
                    for part in content:
                        if isinstance(part, str):
                            parts.append({"type": "input_text", "text": part})
                        elif isinstance(part, dict):
                            ptype = part.get("type")
                            if ptype == "text":
                                parts.append({"type": "input_text", "text": part.get("text", "")})
                            elif ptype == "image_url":
                                img_url = (
                                    part.get("image_url", {}).get("url")
                                    if isinstance(part.get("image_url"), dict)
                                    else part.get("image_url")
                                )
                                parts.append({"type": "input_image", "image_url": img_url})
                    input_items.append({"role": "user", "content": parts})
                else:
                    input_items.append({"role": "user", "content": [{"type": "input_text", "text": str(content)}]})
            elif role in ("system", "assistant"):
                if content or not m.get("tool_calls"):
                    text_str = "" if content is None else str(content)
                    input_items.append({"role": role, "content": [{"type": "input_text", "text": text_str}]})
                if role == "assistant" and m.get("tool_calls"):
                    for tc in m["tool_calls"]:
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function", {}) if isinstance(tc.get("function"), dict) else {}
                        call_id = tc.get("id") or tc.get("call_id") or ""
                        name = fn.get("name") or tc.get("name") or ""
                        arguments = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "{}")
                        if not isinstance(arguments, str):
                            arguments = json.dumps(arguments)
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": call_id,
                                "name": name,
                                "arguments": arguments,
                            }
                        )
            elif role == "tool":
                output_str = (
                    ""
                    if content is None
                    else (content if isinstance(content, str) else json.dumps(content, default=str))
                )
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": m.get("tool_call_id") or m.get("call_id") or "",
                        "output": output_str,
                    }
                )

        payload: Dict[str, Any] = {
            "model": model,
            "input": input_items,
        }
        if system:
            payload["instructions"] = system
        if tools:
            resp_tools = []
            for t in tools:
                fn = t.get("function", t) if isinstance(t, dict) else {}
                if fn.get("name"):
                    resp_tools.append(
                        {
                            "type": "function",
                            "name": fn["name"],
                            "description": fn.get("description", ""),
                            "parameters": fn.get("parameters")
                            or {"type": "object", "properties": {}},
                        }
                    )
            if resp_tools:
                payload["tools"] = resp_tools
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if extra_body:
            payload.update(extra_body)

        base = (self.base_url or "https://api.githubcopilot.com").rstrip("/")
        url = f"{base}/v1/responses"
        session = await self._get_http_session()

        attempts = max(1, int(retries))
        has_vision = self._messages_have_images(messages)
        auth_refreshed = False
        for attempt in range(attempts):
            req_headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                **getattr(self, "extra_headers", {}),
            }
            if has_vision:
                req_headers["Copilot-Vision-Request"] = "true"

            try:
                async with session.post(url, json=payload, headers=req_headers) as resp:
                    if resp.status in (401, 403) and attempt < attempts - 1 and not auth_refreshed:
                        logger.info("[CopilotAdapter] Token expired on Responses API; refreshing...")
                        old_key = self.api_key
                        if await self._refresh_auth_locked() and self.api_key != old_key:
                            auth_refreshed = True
                            continue

                    if resp.status != 200:
                        detail = await resp.text()
                        logger.error(
                            "[CopilotAdapter] Responses API error HTTP %d: %s",
                            resp.status, redact_secrets(detail),
                        )
                        err = RuntimeError(f"Copilot Responses API error HTTP {resp.status}: {redact_secrets(detail)}")
                        err.status_code = resp.status
                        raise err

                    data = await resp.json()

                output_items = data.get("output", [])
                resp_content = ""
                resp_tool_calls: List[ToolCall] = []

                for item in output_items:
                    itype = item.get("type")
                    if itype == "message":
                        for part in item.get("content", []):
                            if part.get("type") == "output_text":
                                resp_content += part.get("text", "")
                    elif itype == "function_call":
                        call_id = item.get("call_id") or f"fc_{item.get('id', '')}"
                        resp_tool_calls.append(
                            ToolCall(
                                id=call_id,
                                name=item.get("name", ""),
                                arguments=item.get("arguments", "{}"),
                            )
                        )

                return LLMResponse(
                    content=resp_content,
                    tool_calls=resp_tool_calls,
                    model=model,
                    usage=normalize_usage(data.get("usage")),
                )
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status is None:
                    status = getattr(e, "status", None)
                if status is not None and status != 429:
                    raise
                logger.warning(
                    "[CopilotAdapter] Error on attempt %d/%d: %s",
                    attempt + 1, attempts, redact_secrets(str(e)),
                )
                if attempt == attempts - 1:
                    raise
                await asyncio.sleep(1.0 * (attempt + 1))

        raise RuntimeError(f"Copilot Responses API failed after {attempts} attempts")

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None
        await super().close()


def _register_copilot_model_specs() -> None:
    try:
        from aja.orchestration.providers import register_model_spec
        from aja.orchestration.providers.base import ModelSpec

        # Do not register a blanket cap on bare "copilot" so individual models
        # resolve to their true context window rather than being throttled.
        specs = (
            ("copilot:gpt-4.1", 128_000, 16_384),
            ("copilot:gpt-4o", 128_000, 16_384),
            ("copilot:gpt-4o-mini", 128_000, 16_384),
            ("copilot:gpt-5.4-nano", 400_000, 16_384),
            ("copilot:claude-3.5-sonnet", 200_000, 8_192),
            ("copilot-mini", 128_000, 16_384),
            ("copilot-fast", 128_000, 16_384),
        )
        for model_id, context_window, max_output_tokens in specs:
            register_model_spec(
                ModelSpec(
                    id=model_id,
                    context_window=context_window,
                    max_output_tokens=max_output_tokens,
                    supports_streaming=True,
                    supports_tools=True,
                )
            )
    except Exception:
        pass


_register_copilot_model_specs()
