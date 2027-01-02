"""
libs/aja-core/aja/orchestration/gateway.py - Deprecated Facade over Universal Gateway.

[DEPRECATED] This module is maintained solely for backward compatibility.
New code must import from `aja.gateway` (UnifiedGateway and client_factory).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import re
import warnings
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Union

import aiohttp

try:
    from openai import AsyncOpenAI
except ImportError:
    AsyncOpenAI = None  # type: ignore

from aja.config import DATA_DIR
from aja.gateway.client_factory import (
    PLACEHOLDER_API_KEY,
    aclose_cached_client,
    backoff_sleep,
    backoff_sleep_seconds,
    find_project_root,
    get_async_openai_client,
    llm_timeout_s,
)
from aja.orchestration.errors import AuthenticationError, GatewayError, _AUTH_PATTERNS
from aja.orchestration.providers.base import events_from_llm_response, normalize_usage
from aja.orchestration.providers.openai_compat import (
    _accumulate_tool_call_deltas,
    _finalize_tool_calls,
)
from aja.runtime.execution.activity import durable_activity
from aja.utils.redact import redact_secrets
import contextlib
import inspect

logger = logging.getLogger(__name__)

# Legacy re-exports for backward compatibility with existing tests and call sites
_llm_timeout_s = llm_timeout_s
_backoff_sleep_seconds = backoff_sleep_seconds
_backoff_sleep = backoff_sleep
PROJECT_ROOT = find_project_root()


def _apply_provider_env_overrides(providers: Dict[str, str]) -> Dict[str, str]:
    """Overlay runtime environment URL overrides on top of provider defaults."""
    resolved = dict(providers)
    env_overrides = {
        "llama_cpp": os.getenv("LLAMA_CPP_URL"),
        "ollama": os.getenv("OLLAMA_URL"),
        "lm_studio": os.getenv("LM_STUDIO_URL"),
        "anthropic": os.getenv("ANTHROPIC_BASE_URL"),
    }
    for key, val in env_overrides.items():
        if val and val.strip():
            resolved[key] = val.strip()
    return resolved


def load_providers() -> Dict[str, str]:
    """Load provider definitions from providers.json, overlaying env overrides."""
    search_paths = [
        Path.cwd() / "providers.json",
        PROJECT_ROOT / "providers.json",
        Path("providers.json"),
    ]
    for path in search_paths:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if "google" in data or "openai" in data:
                    filtered = {
                        k: v
                        for k, v in data.items()
                        if not str(k).startswith("_comment")
                    }
                    return _apply_provider_env_overrides(filtered)
        except Exception:
            continue

    return _apply_provider_env_overrides({
        "nvidia": "https://integrate.api.nvidia.com/v1",
        "groq": "https://api.groq.com/openai/v1",
        "together": "https://api.together.xyz/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "openai": "https://api.openai.com/v1",
        "llama_cpp": "http://localhost:8080/v1",
        "ollama": "http://localhost:11434/v1",
        "lm_studio": "http://localhost:1234/v1",
        "google": "https://generativelanguage.googleapis.com/v1beta/openai",
        "anthropic": "https://api.anthropic.com",
        "copilot": "https://api.githubcopilot.com",
        "gate": "https://gateway.constellationgate.ai/v1",
        "constellation": "https://gateway.constellationgate.ai/v1",
    })


def normalize_google_model(model: str) -> str:
    """Map stale Gemini aliases to currently supported Gemini API model ids."""
    model = (model or "gemini-2.5-flash").strip()
    if model.startswith("models/"):
        model = model.split("/", 1)[1]

    aliases = {
        "gemini-pro": "gemini-2.5-flash",
        "gemini-1.5-pro": "gemini-2.5-pro",
        "gemini-1.5-pro-latest": "gemini-2.5-pro",
        "gemini-1.5-flash": "gemini-2.5-flash",
        "gemini-1.5-flash-latest": "gemini-2.5-flash",
        "gemini-flash-latest": "gemini-2.5-flash",
        "gemini-pro-latest": "gemini-2.5-pro",
    }
    return aliases.get(model, model)


def google_api_key(api_key: str = "") -> str:
    return (
        api_key
        or os.getenv("GOOGLE_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("AI_KEY", "")
    )


def _flatten_google_content(content: Any) -> str:
    """Flatten OpenAI-style content into a single text string for Gemini."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
            elif isinstance(part, str):
                texts.append(part)
        return "\n".join(t for t in texts if t)
    return str(content)


def load_config() -> Dict[str, Any]:
    """Load saved config from .aja/config.json."""
    try:
        cfg_path = DATA_DIR / "config.json"
        if cfg_path.exists():
            return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _is_claude_model(model: str) -> bool:
    m = (model or "").lower()
    return "claude" in m


def _build_system_message(provider: str, model: str, system: str) -> Dict[str, Any]:
    use_cache = provider == "anthropic" or (
        provider == "copilot" and _is_claude_model(model)
    )
    if use_cache:
        return {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    return {"role": "system", "content": system}


class LLMGateway:
    """[DEPRECATED] Compatibility facade over aja.orchestration.providers and UnifiedGateway."""

    PROVIDERS = load_providers()

    def __init__(
        self,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ):
        warnings.warn(
            "aja.orchestration.gateway.LLMGateway is deprecated; use aja.gateway.UnifiedGateway.",
            DeprecationWarning,
            stacklevel=2,
        )
        cfg = load_config()
        self.provider = (provider or cfg.get("provider", "openrouter")).lower()
        providers = load_providers() if self.PROVIDERS is LLMGateway.PROVIDERS else _apply_provider_env_overrides(self.PROVIDERS)
        self.base_url = (base_url or providers.get(self.provider, "")).rstrip("/")
        cfg_provider = cfg.get("provider", "").lower()

        if api_key:
            raw_key = api_key
        elif self.provider == cfg_provider:
            raw_key = cfg.get("api_key", "")
        else:
            raw_key = ""

        self.extra_headers = dict(extra_headers or {})
        self._copilot_token_exchanged = False

        if self.provider == "google":
            self.api_key = google_api_key(raw_key)
        elif self.provider == "copilot":
            from aja_copilot.auth import (
                copilot_request_headers,
                get_copilot_api_token,
                resolve_copilot_token,
            )

            raw_token = raw_key if (raw_key and raw_key != PLACEHOLDER_API_KEY) else ""
            if not raw_token:
                raw_token, _ = resolve_copilot_token()

            if raw_token:
                exchanged = get_copilot_api_token(raw_token)
                self.api_key = exchanged or raw_token
                # Mark exchanged (including negative-cached fallback) so CopilotAdapter
                # does not perform a duplicate token exchange on construction.
                self._copilot_token_exchanged = True
            else:
                self.api_key = PLACEHOLDER_API_KEY

            copilot_headers = copilot_request_headers(is_agent_turn=True)
            self.extra_headers = {**copilot_headers, **self.extra_headers}
        elif self.provider == "openai":
            self.api_key = raw_key or os.getenv("OPENAI_API_KEY") or PLACEHOLDER_API_KEY
        elif self.provider == "openrouter":
            self.api_key = raw_key or os.getenv("OPENROUTER_API_KEY") or PLACEHOLDER_API_KEY
        elif self.provider in ("gate", "constellation"):
            self.api_key = (
                raw_key
                or os.getenv("GATE_API_KEY")
                or os.getenv("GATEWAY_KEY")
                or os.getenv("CONSTELLATION_API_KEY")
                or PLACEHOLDER_API_KEY
            )
        elif not raw_key:
            self.api_key = PLACEHOLDER_API_KEY
        else:
            self.api_key = raw_key

        self._adapters: Dict[str, Any] = {}
        self._session: Optional[aiohttp.ClientSession] = None
        self._owns_cached_openai_client = False

        if not self.base_url:
            raise ValueError(
                f"Unknown provider '{self.provider}'. Please provide a base_url for custom endpoints."
            )

    async def aclose(self) -> None:
        """Close cached adapters and HTTP sessions."""
        for adapter in list(self._adapters.values()):
            close = getattr(adapter, "close", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()
        self._adapters.clear()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None
        if getattr(self, "_owns_cached_openai_client", False):
            self._owns_cached_openai_client = False
            await aclose_cached_client(
                self.base_url,
                self.api_key,
                extra_headers=self.extra_headers,
            )

    async def close(self) -> None:
        """Alias for aclose() to support standard closing conventions."""
        await self.aclose()

    async def __aenter__(self) -> "LLMGateway":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=llm_timeout_s())
            )
        return self._session

    def _get_openai_client(self) -> Any:
        self._owns_cached_openai_client = True
        return get_async_openai_client(
            base_url=self.base_url,
            api_key=self.api_key,
            extra_headers=self.extra_headers,
            timeout=llm_timeout_s(),
        )

    def _normalize_prompt_to_messages(self, prompt: Any) -> List[Dict[str, Any]]:
        if isinstance(prompt, list):
            return list(prompt)
        elif isinstance(prompt, str):
            return [{"role": "user", "content": prompt}]
        elif isinstance(prompt, dict):
            return [prompt]
        return [{"role": "user", "content": str(prompt)}]

    async def _google_generate_content(
        self,
        model: str,
        prompt: Any,
        system: str = "You are a helpful assistant.",
        temperature: Optional[float] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        session = self._get_session()
        model_name = normalize_google_model(model)
        api_key = google_api_key(self.api_key)
        if not api_key:
            logger.error("[Gateway] Error: GOOGLE_API_KEY or GEMINI_API_KEY is not configured.")
            return None

        base_url = (
            self.base_url or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        if base_url.endswith("/openai"):
            base_url = base_url[:-7]
        url = f"{base_url}/models/{model_name}:generateContent"

        use_header_auth = True

        if isinstance(prompt, list):
            contents = []
            for m in prompt:
                role_in = m.get("role")
                role = "user" if role_in in ("user", "tool") else "model"
                text = _flatten_google_content(m.get("content", m.get("text", "")))
                if role_in == "tool":
                    text = f"[Tool result for {m.get('tool_call_id') or 'call'}]: {text}"
                contents.append(
                    {
                        "role": role,
                        "parts": [{"text": text}],
                    }
                )
        else:
            contents = [
                {
                    "role": "user",
                    "parts": [{"text": _flatten_google_content(prompt)}],
                }
            ]

        payload: Dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": system or "You are a helpful assistant."}]
            },
            "contents": contents,
        }
        if temperature is not None:
            payload["generationConfig"] = {"temperature": temperature}
        if tools is not None:
            google_tools = []
            for t in tools:
                google_tools.append(
                    {
                        "name": t["function"]["name"],
                        "description": t["function"].get("description", ""),
                        "parameters": t["function"].get("parameters", {}),
                    }
                )
            payload["tools"] = [{"functionDeclarations": google_tools}]

        request_url = url if use_header_auth else f"{url}?key={api_key}"
        headers = {"Content-Type": "application/json"}
        if use_header_auth:
            headers["x-goog-api-key"] = api_key

        try:
            async with session.post(request_url, json=payload, headers=headers) as resp:
                if resp.status in (401, 403):
                    from aja.orchestration.errors import AuthenticationError
                    raise AuthenticationError(
                        f"Authentication failed for google ({resp.status})",
                        model=model,
                        status_code=resp.status,
                    )
                data = await resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return None
                parts = candidates[0].get("content", {}).get("parts") or []
                text_parts = [p.get("text", "") for p in parts if p.get("text")]
                text_out = "\n".join(text_parts).strip() or None
                tool_calls = []
                for idx, p in enumerate(parts):
                    fc = p.get("functionCall")
                    if isinstance(fc, dict) and fc.get("name"):
                        tool_calls.append(
                            {
                                "id": fc.get("id") or f"call_{idx}",
                                "name": fc["name"],
                                "arguments": json.dumps(fc.get("args") or {}),
                            }
                        )
                usage = normalize_usage(data.get("usageMetadata"))
                if tools is not None or tool_calls:
                    result: Dict[str, Any] = {
                        "content": text_out,
                        "tool_calls": tool_calls,
                    }
                    if usage:
                        result["usage"] = usage
                    return result
                return text_out
        except Exception as e:
            if isinstance(e, GatewayError):
                raise
            logger.error("[Gateway Facade] Google request failed: %s", redact_secrets(str(e)))
            return None

    def _get_adapter(self):
        from aja.orchestration.providers import get_adapter_class

        try:
            adapter_cls = get_adapter_class(self.provider)
        except Exception:
            return None
        if adapter_cls is None:
            return None
        if self.provider not in self._adapters:
            extra_kw: Dict[str, Any] = {}
            if self.provider == "copilot" and getattr(self, "_copilot_token_exchanged", False):
                extra_kw["token_is_exchanged"] = True
            try:
                self._adapters[self.provider] = adapter_cls(
                    provider=self.provider,
                    api_key=self.api_key,
                    base_url=self.base_url or "",
                    session_getter=self._get_session,
                    client_getter=self._get_openai_client,
                    backoff_sleep_func=_backoff_sleep,
                    extra_headers=dict(self.extra_headers),
                    **extra_kw,
                )
            except TypeError:
                try:
                    self._adapters[self.provider] = adapter_cls(
                        provider=self.provider,
                        api_key=self.api_key,
                        base_url=self.base_url or "",
                        session_getter=self._get_session,
                        **extra_kw,
                    )
                except TypeError:
                    try:
                        self._adapters[self.provider] = adapter_cls(
                            api_key=self.api_key,
                            base_url=self.base_url or "",
                            session_getter=self._get_session,
                        )
                    except TypeError:
                        self._adapters[self.provider] = adapter_cls(
                            api_key=self.api_key,
                            base_url=self.base_url or "",
                        )
        return self._adapters.get(self.provider)

    @durable_activity("llm.chat")
    async def chat(
        self,
        model: str,
        prompt: Any,
        system: str = "You are a helpful assistant.",
        retries: int = 3,
        temperature: Optional[float] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        if self.provider == "google":
            return await self._google_generate_content(model, prompt, system, temperature, tools)

        adapter = self._get_adapter()
        if adapter is not None:
            try:
                llm_resp = await adapter.chat(
                    model=model,
                    messages=self._normalize_prompt_to_messages(prompt),
                    system=system,
                    tools=tools,
                    temperature=temperature,
                    extra_body=extra_body,
                    retries=retries,
                )
                if tools is not None:
                    result: Dict[str, Any] = {
                        "content": llm_resp.content or None,
                        "tool_calls": [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in llm_resp.tool_calls
                        ],
                    }
                    usage = normalize_usage(getattr(llm_resp, "usage", None))
                    if usage:
                        result["usage"] = usage
                    return result
                return llm_resp.content or None
            except Exception as e:
                exc_name = type(e).__name__
                if exc_name in ("TOSAcknowledgmentRequiredError", "CircuitBreakerOpenError"):
                    # Keep the adapter intact so circuit breaker state is preserved across calls.
                    logger.error(
                        "[Gateway Facade] %s error (%s): %s",
                        self.provider,
                        exc_name,
                        redact_secrets(str(e)),
                    )
                    raise

                failed_adapter = self._adapters.pop(self.provider, None)
                if failed_adapter is not None:
                    close = getattr(failed_adapter, "close", None)
                    if close is not None:
                        with contextlib.suppress(Exception):
                            await close()

                status_code = (
                    getattr(e, "status_code", None)
                    or getattr(e, "status", None)
                    or getattr(getattr(e, "response", None), "status_code", None)
                )
                if status_code in (401, 403) or any(
                    re.search(pat, str(e).lower()) for pat in _AUTH_PATTERNS
                ):
                    if self.provider == "copilot":
                        logger.error(
                            "[Gateway Facade] Copilot authentication/authorization failed (%s): %s",
                            status_code or "auth",
                            redact_secrets(str(e)),
                        )
                    raise AuthenticationError(
                        f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(e))}",
                        model=model,
                        status_code=status_code or 401,
                        cause=e,
                    ) from e
                if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in (401, 403, 429):
                    logger.error(
                        "[Gateway Facade] Non-retryable provider error (%s %s): %s",
                        self.provider, status_code, redact_secrets(str(e))
                    )
                    return None
                logger.debug("[Gateway Facade] Adapter path failed (%s), trying direct client", e)

        # Direct client path with retry loop for OpenAI-compatible fallback
        client = self._get_openai_client()
        messages = [{"role": "system", "content": system}, *self._normalize_prompt_to_messages(prompt)]
        kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = tools
        if extra_body:
            kwargs["extra_body"] = extra_body

        attempt = 0
        while attempt < retries:
            attempt += 1
            try:

                response = await client.chat.completions.create(**kwargs)
                choices = getattr(response, "choices", None) or []
                if not choices:
                    return None
                choice = choices[0].message
                if tools is not None:
                    tool_calls = []
                    if choice.tool_calls:
                        for tc in choice.tool_calls:
                            tool_calls.append(
                                {
                                    "id": tc.id,
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                }
                            )
                    result: Dict[str, Any] = {"content": choice.content or None, "tool_calls": tool_calls}
                    usage = normalize_usage(getattr(response, "usage", None))
                    if usage:
                        result["usage"] = usage
                    return result
                return choice.content or None
            except Exception as exc:
                status_code = (
                    getattr(exc, "status_code", None)
                    or getattr(exc, "status", None)
                    or getattr(getattr(exc, "response", None), "status_code", None)
                )
                if status_code in (401, 403) or any(
                    re.search(pat, str(exc).lower()) for pat in _AUTH_PATTERNS
                ):
                    raise AuthenticationError(
                        f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(exc))}",
                        model=model,
                        status_code=status_code or 401,
                        cause=exc,
                    ) from exc
                if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in (401, 403, 429):
                    logger.error(
                        "[Gateway Facade] Non-retryable provider error (%s %s): %s",
                        self.provider, status_code, redact_secrets(str(exc))
                    )
                    return None
                logger.warning(
                    "[Gateway Facade] Error on attempt %d/%d: %s",
                    attempt, retries, redact_secrets(str(exc))
                )
                if attempt >= retries:
                    return None
                if self.provider == "copilot":
                    # Never wipe Copilot auth/negative caches on transient errors
                    # (e.g. HTTP 500); cache invalidation is reserved for 401/403
                    # auth failures only.
                    try:
                        from aja_copilot.auth import (
                            get_copilot_api_token,
                            resolve_copilot_token,
                        )

                        raw_token, _ = resolve_copilot_token()
                        if raw_token:
                            self.api_key = get_copilot_api_token(raw_token) or raw_token
                        self._openai_client = None
                    except Exception:
                        pass
                await _backoff_sleep(attempt)

        return None

    async def chat_stream(
        self,
        model: str,
        prompt: Any,
        system: str = "You are a helpful assistant.",
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[str]:
        """Stream completion text chunks from adapter or AsyncOpenAI client."""
        if self.provider == "google":
            model = normalize_google_model(model)
        elif ":" in model and model.split(":", 1)[0] == self.provider:
            model = model.split(":", 1)[1]

        messages = self._normalize_prompt_to_messages(prompt)
        adapter = self._get_adapter()
        if adapter is not None and hasattr(adapter, "stream"):
            yielded_any = False
            try:
                stream_kwargs: Dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "system": system,
                    "temperature": temperature,
                }
                if extra_body is not None:
                    try:
                        params = inspect.signature(adapter.stream).parameters
                        if "extra_body" in params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        ):
                            stream_kwargs["extra_body"] = extra_body
                    except (TypeError, ValueError):
                        pass
                async for chunk in adapter.stream(**stream_kwargs):
                    yielded_any = True
                    yield chunk
                return
            except Exception as e:
                exc_name = type(e).__name__
                if exc_name in ("TOSAcknowledgmentRequiredError", "CircuitBreakerOpenError"):
                    logger.error(
                        "[Gateway Facade] %s stream error (%s): %s",
                        self.provider,
                        exc_name,
                        redact_secrets(str(e)),
                    )
                    raise
                status_code = (
                    getattr(e, "status_code", None)
                    or getattr(e, "status", None)
                    or getattr(getattr(e, "response", None), "status_code", None)
                )
                if status_code in (401, 403) or any(
                    re.search(pat, str(e).lower()) for pat in _AUTH_PATTERNS
                ):
                    if self.provider == "copilot":
                        logger.error(
                            "[Gateway Facade] Copilot stream authentication failed (%s): %s",
                            status_code or "auth",
                            redact_secrets(str(e)),
                        )
                    raise AuthenticationError(
                        f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(e))}",
                        model=model,
                        status_code=status_code or 401,
                        cause=e,
                    ) from e
                if yielded_any:
                    raise
                logger.debug(
                    "[Gateway Facade] Adapter stream failed (%s), trying direct client stream",
                    redact_secrets(str(e)),
                )

        # Fallback to direct client stream
        client = self._get_openai_client()
        full_messages = [{"role": "system", "content": system}, *messages]
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": full_messages,
            "stream": True,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if extra_body:
            kwargs["extra_body"] = extra_body

        try:
            stream = await client.chat.completions.create(**kwargs)
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    delta = getattr(choices[0], "delta", None)
                    content = getattr(delta, "content", None)
                    if content:
                        yield content
        except Exception as exc:
            status_code = (
                getattr(exc, "status_code", None)
                or getattr(exc, "status", None)
                or getattr(getattr(exc, "response", None), "status_code", None)
            )
            if status_code in (401, 403) or any(
                re.search(pat, str(exc).lower()) for pat in _AUTH_PATTERNS
            ):
                raise AuthenticationError(
                    f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(exc))}",
                    model=model,
                    status_code=status_code or 401,
                    cause=exc,
                ) from exc
            logger.error("[Gateway Facade] Direct client stream failed: %s", redact_secrets(str(exc)))
            raise

    async def chat_stream_events(
        self,
        model: str,
        messages: Any = None,
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        *,
        prompt: Any = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream structured dict events from adapter.stream_events or AsyncOpenAI client."""
        if self.provider == "google":
            model = normalize_google_model(model)
        elif ":" in model and model.split(":", 1)[0] == self.provider:
            model = model.split(":", 1)[1]

        norm_messages = self._normalize_prompt_to_messages(
            messages if messages is not None else prompt
        )
        adapter = self._get_adapter()
        if adapter is not None:
            yielded_any = False
            try:
                if hasattr(adapter, "stream_events"):
                    async for event in adapter.stream_events(
                        model=model,
                        messages=norm_messages,
                        system=system,
                        tools=tools,
                        temperature=temperature,
                        extra_body=extra_body,
                    ):
                        yielded_any = True
                        yield event
                else:
                    llm_resp = await adapter.chat(
                        model=model,
                        messages=norm_messages,
                        system=system,
                        tools=tools,
                        temperature=temperature,
                        extra_body=extra_body,
                    )
                    async for event in events_from_llm_response(llm_resp):
                        yielded_any = True
                        yield event
                return
            except Exception as e:
                exc_name = type(e).__name__
                if exc_name in ("TOSAcknowledgmentRequiredError", "CircuitBreakerOpenError"):
                    logger.error(
                        "[Gateway Facade] %s stream_events error (%s): %s",
                        self.provider,
                        exc_name,
                        redact_secrets(str(e)),
                    )
                    raise
                status_code = (
                    getattr(e, "status_code", None)
                    or getattr(e, "status", None)
                    or getattr(getattr(e, "response", None), "status_code", None)
                )
                if status_code in (401, 403) or any(
                    re.search(pat, str(e).lower()) for pat in _AUTH_PATTERNS
                ):
                    if self.provider == "copilot":
                        logger.error(
                            "[Gateway Facade] Copilot stream_events authentication failed (%s): %s",
                            status_code or "auth",
                            redact_secrets(str(e)),
                        )
                    raise AuthenticationError(
                        f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(e))}",
                        model=model,
                        status_code=status_code or 401,
                        cause=e,
                    ) from e
                if yielded_any:
                    raise
                logger.debug(
                    "[Gateway Facade] Adapter stream_events failed (%s), trying direct client stream",
                    redact_secrets(str(e)),
                )

        # Fallback to direct OpenAI-compatible client stream
        client = self._get_openai_client()
        full_messages = [{"role": "system", "content": system}, *norm_messages]
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": full_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if tools is not None:
            kwargs["tools"] = tools
        if extra_body is not None:
            kwargs["extra_body"] = extra_body

        yielded_any = False
        stream_options_retried = False
        tc_acc: Dict[int, Dict[str, str]] = {}
        usage_dict: Dict[str, int] = {}
        finish_reason: Optional[str] = None

        while True:
            try:
                stream = await client.chat.completions.create(**kwargs)
                async for chunk in stream:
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
            except Exception as exc:
                status_code = (
                    getattr(exc, "status_code", None)
                    or getattr(exc, "status", None)
                    or getattr(getattr(exc, "response", None), "status_code", None)
                )
                if status_code in (401, 403) or any(
                    re.search(pat, str(exc).lower()) for pat in _AUTH_PATTERNS
                ):
                    raise AuthenticationError(
                        f"Authentication failed for {self.provider} ({status_code or 'auth'}): {redact_secrets(str(exc))}",
                        model=model,
                        status_code=status_code or 401,
                        cause=exc,
                    ) from exc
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
                    continue
                if yielded_any:
                    raise
                logger.error(
                    "[Gateway Facade] Direct client stream_events failed: %s",
                    redact_secrets(str(exc)),
                )
                raise

        if tc_acc:
            yield {"type": "tool_call", "tool_calls": _finalize_tool_calls(tc_acc)}
        if usage_dict:
            yield {"type": "usage", "usage": usage_dict}
        yield {"type": "done", "finish_reason": finish_reason}

    @durable_activity("llm.embed")
    async def embed(self, model: str, text: str) -> List[float]:
        """Generate dense vector embedding for text."""
        try:
            client = self._get_openai_client()
            response = await client.embeddings.create(input=text, model=model)
            return response.data[0].embedding
        except Exception as e:
            logger.error("[Gateway Facade] Embedding error: %s", redact_secrets(str(e)))
            return []


# Backward-compatible alias
UnifiedGateway = LLMGateway

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="LLMGateway CLI")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--url")
    parser.add_argument("--model", required=True)
    parser.add_argument("--prompt", required=True)

    args = parser.parse_args()
    gateway = LLMGateway(args.provider, args.key, args.url)

    async def main():
        print(f"\n--- Result from {args.provider} ({args.model}) ---")
        result = await gateway.chat(args.model, args.prompt)
        print(result)

    asyncio.run(main())
