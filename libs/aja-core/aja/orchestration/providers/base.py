"""
Provider adapter protocol and shared response types.

Every LLM provider implements ProviderAdapter, translating its native wire
format to/from the common LLMResponse currency. The gateway resolves the
correct adapter from the registry — zero provider-specific branches there.

Adding a provider = implementing one class in this package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, runtime_checkable


@dataclass
class ToolCall:
    """A single tool invocation requested by the model."""
    id: str
    name: str
    arguments: str  # JSON-encoded string (OpenAI convention)


@dataclass
class LLMResponse:
    """Normalized LLM response across all providers."""
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    model: str = ""
    usage: Dict[str, int] = field(default_factory=dict)

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


@dataclass
class ModelSpec:
    """Specification of an LLM model, registered dynamically by its provider."""
    id: str
    context_window: int = 128000
    max_output_tokens: int = 4096
    supports_streaming: bool = True
    supports_tools: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)



def _read_int_field(source: Any, name: str) -> Optional[int]:
    val = source.get(name) if isinstance(source, dict) else getattr(source, name, None)
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def normalize_usage(raw: Any) -> Dict[str, int]:
    """Normalize provider usage payloads into prompt/completion/total token ints."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) and not any(
        hasattr(raw, attr)
        for attr in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "input_tokens",
            "output_tokens",
            "promptTokenCount",
            "candidatesTokenCount",
            "totalTokenCount",
        )
    ):
        return {}

    usage: Dict[str, int] = {}
    prompt = _read_int_field(raw, "prompt_tokens")
    if prompt is None:
        prompt = _read_int_field(raw, "input_tokens")
    if prompt is None:
        prompt = _read_int_field(raw, "promptTokenCount")

    completion = _read_int_field(raw, "completion_tokens")
    if completion is None:
        completion = _read_int_field(raw, "output_tokens")
    if completion is None:
        completion = _read_int_field(raw, "candidatesTokenCount")

    total = _read_int_field(raw, "total_tokens")
    if total is None:
        total = _read_int_field(raw, "totalTokenCount")

    if prompt is not None:
        usage["prompt_tokens"] = prompt
    if completion is not None:
        usage["completion_tokens"] = completion
    if total is not None:
        usage["total_tokens"] = total
    elif prompt is not None and completion is not None:
        usage["total_tokens"] = prompt + completion
    return usage


async def events_from_llm_response(
    response: Optional[LLMResponse],
    finish_reason: Optional[str] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """Yield normalized stream events from a completed LLMResponse."""
    if response is not None:
        thinking = getattr(response, "reasoning_content", None) or getattr(
            response, "reasoning", None
        )
        if isinstance(thinking, str) and thinking:
            yield {"type": "thinking", "delta": thinking}
        if isinstance(response.content, str) and response.content:
            yield {"type": "text", "delta": response.content}
        if response.tool_calls:
            yield {
                "type": "tool_call",
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in response.tool_calls
                ],
            }
        usage = normalize_usage(response.usage)
        if usage:
            yield {"type": "usage", "usage": usage}
        if finish_reason is None:
            finish_reason = "tool_calls" if response.tool_calls else "stop"
    yield {"type": "done", "finish_reason": finish_reason}


@runtime_checkable
class ProviderAdapter(Protocol):
    """Protocol every provider adapter must satisfy."""

    provider_name: str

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
        """Single completion round-trip. Returns normalized LLMResponse."""
        ...

    async def stream(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        temperature: Optional[float] = None,
    ) -> AsyncIterator[str]:
        """Yields content chunks as they arrive."""
        ...

    async def stream_events(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        system: str = "You are a helpful assistant.",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Yield structured stream events; default wraps self.chat()."""
        response = await self.chat(
            model=model,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            extra_body=extra_body,
        )
        async for event in events_from_llm_response(response):
            yield event

    async def close(self) -> None:
        """Release HTTP sessions/clients."""
        ...
