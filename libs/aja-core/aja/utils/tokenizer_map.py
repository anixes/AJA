"""
Per-provider/model-family token estimation.

The Rust tokenizer (aja_native) is exact for cl100k families (OpenAI, Copilot)
but wrong by 10-30% for other model families (Gemini, Llama/Gemma/Qwen
sentencepiece variants). This module maps provider/model to the right
estimation strategy so context-window decisions stay honest across
cloud + local dual-model setups.
"""

import json
from typing import Any, Dict, List, Optional

# chars-per-token heuristics per family (empirical midpoints; ±15% typical).
_FAMILY_CHARS_PER_TOKEN = {
    "cl100k": 3.9,        # OpenAI/Copilot — also the aja_native exact path
    "gemini": 4.0,        # SentencePiece-ish; empirical Google guidance ~4 ch/tok
    "llama": 3.5,         # Llama/Qwen/Mistral sentencepiece BPE denser on code
    "gemma": 4.0,
}

_CLOUD_PROVIDERS = {"google", "openai", "openrouter", "copilot", "anthropic", "gate", "constellation"}
_LOCAL_PROVIDERS = {"llama_cpp", "ollama"}

_LOCAL_MODEL_HINTS = {
    "qwen": "llama",
    "mistral": "llama",
    "llama": "llama",
    "deepseek": "llama",
    "phi": "llama",
    "gemma": "gemma",
}


def tokenizer_family(provider: str = "", model: str = "") -> str:
    """Maps (provider, model) to an estimation family."""
    provider_l = (provider or "").lower()
    model_l = (model or "").lower()

    if provider_l in _LOCAL_PROVIDERS:
        for hint, family in _LOCAL_MODEL_HINTS.items():
            if hint in model_l:
                return family
        return "llama"  # local servers overwhelmingly host llama-family models

    if provider_l == "anthropic":
        return "cl100k"  # Claude's tokenizer tracks cl100k density closely
    if provider_l in ("google",):
        return "gemini"
    return "cl100k"


def _native_count(text: str) -> Optional[int]:
    """Exact cl100k count via the Rust extension; None when unavailable."""
    try:
        from aja import aja_native

        if hasattr(aja_native, "count_tokens"):
            return int(aja_native.count_tokens(text))
    except Exception:
        pass
    return None


def estimate_tokens(text: str, provider: str = "", model: str = "") -> int:
    """
    Estimates token count for text under the given provider/model.

    - cl100k family: exact via aja_native (Rust), Python char-heuristic fallback
    - other families: chars-per-token heuristic
    """
    family = tokenizer_family(provider, model)
    if not text:
        return 0
    if family == "cl100k":
        exact = _native_count(text)
        if exact is not None:
            return exact
    chars_per_tok = _FAMILY_CHARS_PER_TOKEN[family]
    return max(1, round(len(text) / chars_per_tok))


def _native_count_batch(texts: List[str]) -> Optional[List[int]]:
    """Exact cl100k batch counts via the Rust extension; None when unavailable."""
    try:
        from aja import aja_native

        if aja_native is not None and hasattr(aja_native, "count_tokens_batch"):
            return [int(c) for c in aja_native.count_tokens_batch(texts)]
    except Exception:
        pass
    return None


def _message_text_parts(msg: Dict[str, Any]) -> List[str]:
    """Collect text segments of a chat message (role, content, tool/function calls)."""
    parts: List[str] = []
    role = msg.get("role")
    if isinstance(role, str) and role:
        parts.append(role)

    content = msg.get("content", "")
    if isinstance(content, str):
        if content:
            parts.append(content)
    elif isinstance(content, (list, tuple)):
        # Multimodal/content-block shapes: extract text blocks only so image
        # data URLs are never tokenized.
        text_blocks: List[str] = []
        for b in content:
            if isinstance(b, dict):
                t = b.get("text", "")
                if isinstance(t, str) and t:
                    text_blocks.append(t)
            elif isinstance(b, str) and b:
                text_blocks.append(b)
        if text_blocks:
            parts.append(" ".join(text_blocks))
    elif isinstance(content, dict):
        t = content.get("text", "")
        if isinstance(t, str) and t:
            parts.append(t)
    elif content is not None:
        s = str(content)
        if s:
            parts.append(s)

    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            name = fn.get("name", "")
            args = fn.get("arguments", "")
            if isinstance(name, str) and name:
                parts.append(name)
            if isinstance(args, str) and args:
                parts.append(args)
            elif args:
                parts.append(json.dumps(args, default=str))

    function_call = msg.get("function_call")
    if isinstance(function_call, dict):
        name = function_call.get("name", "")
        args = function_call.get("arguments", "")
        if isinstance(name, str) and name:
            parts.append(name)
        if isinstance(args, str) and args:
            parts.append(args)
        elif args:
            parts.append(json.dumps(args, default=str))
    elif isinstance(function_call, str) and function_call:
        parts.append(function_call)

    return parts


def estimate_messages_tokens(
    messages: List[Dict[str, Any]],
    provider: str = "",
    model: str = "",
    overhead_per_message: int = 4,
) -> int:
    """
    Estimates total tokens for a chat message list, including role, content
    (skipping non-text multimodal blocks), tool_calls, function_call, and
    per-message framing overhead.

    For the cl100k family, uses a single batched ``aja_native.count_tokens_batch``
    call across all message text segments.
    """
    if not messages:
        return 0

    family = tokenizer_family(provider, model)
    all_parts: List[str] = []
    for msg in messages:
        all_parts.extend(_message_text_parts(msg))

    total = overhead_per_message * len(messages)
    if not all_parts:
        return total

    if family == "cl100k":
        batch = _native_count_batch(all_parts)
        if batch is not None:
            return total + sum(batch)

    chars_per_tok = _FAMILY_CHARS_PER_TOKEN[family]
    return total + sum(max(1, round(len(part) / chars_per_tok)) for part in all_parts)
