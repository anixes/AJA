"""
context_window.py — Context Window Management for AJA DirectSession
====================================================================
Provides three utilities for keeping shared session_history safely within
the active LLM's token limit:

  1. estimate_tokens(text)            — fast character-based heuristic
  2. truncate_tool_result(raw, max)   — head+tail truncation with clear marker
  3. compress_history(history, ...)   — sliding-window trim on the shared list

No heavy dependencies (no tiktoken, no sentencepiece required).
Token estimates are deliberately conservative (~3.5 chars/token).
"""

from __future__ import annotations

import json
import os
import re
from typing import List, Dict, Optional, Any
import contextlib

# Lazy-import AJA config at module level so tests can patch `CONFIG` directly.
# Silently set to None if unavailable (test isolation, fresh installs, etc.).
try:
    from aja.config import CONFIG as CONFIG
except Exception:
    CONFIG = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Maximum characters kept per tool result before head+tail truncation.
# Overridable at runtime via AJA_MAX_TOOL_RESULT_CHARS env var.
MAX_TOOL_RESULT_CHARS: int = int(
    os.environ.get("AJA_MAX_TOOL_RESULT_CHARS", "8000")
)

# How many lines to keep at the head and tail of a truncated tool result.
_HEAD_LINES: int = 40
_TAIL_LINES: int = 40

# Characters-per-token estimate (conservative; real ratio is ~4 for English).
_CHARS_PER_TOKEN: float = 3.5

# Safety ceiling — never use more than this fraction of the model's token limit.
_BUDGET_FRACTION: float = 0.80

# Known model context windows (in tokens).  Keys are lowercased model-name
# substrings; matched in order — first hit wins.
_MODEL_LIMITS: Dict[str, int] = {
    # Anthropic / Claude
    "claude-3.5-sonnet":  200_000,
    "claude-3-5-sonnet":  200_000,
    "claude-3.7-sonnet":  200_000,
    "claude-3-7-sonnet":  200_000,
    "claude-3.5-haiku":   200_000,
    "claude-3-5-haiku":   200_000,
    "claude-haiku":       200_000,
    "claude-sonnet":      200_000,
    "claude-opus":        200_000,
    "claude":             200_000,
    # OpenAI (specific prefixes must precede "gpt-4": 8_192)
    "gpt-5.4-nano":       400_000,
    "gpt-5":              128_000,
    "gpt-4.1":            128_000,
    "gpt-4o":             128_000,
    "gpt-4-turbo":        128_000,
    "gpt-4":               8_192,
    "gpt-3.5":            16_385,
    "o1":                 200_000,
    "o3":                 200_000,
    # Qwen
    "qwen":               128_000,
    # GLM / Zhipu
    "glm":                128_000,
    # DeepSeek
    "deepseek":            64_000,
    # Google / Gemini
    "gemini-2.5":       1_000_000,
    "gemini-2.0":       1_000_000,
    "gemini-1.5":       1_000_000,
    "gemini-1.0":         32_768,
    "gemini":             32_768,
    # Local / llama
    "llama-3":             8_192,
    "llama":               4_096,
    "gemma":               8_192,
}

# Default when model is unknown.
_DEFAULT_LIMIT: int = 12_288


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def estimate_tokens(text: str) -> int:
    """
    Conservative heuristic token count for *text*.

    Uses character-count / 3.5.  No external libraries required.
    Deliberately over-estimates to stay safely under provider limits.
    """
    if not text:
        return 0
    return max(1, int(len(text) / _CHARS_PER_TOKEN))


def resolve_model_limit(model: str = "", provider: str = "") -> int:
    """
    Determine the conservative token budget for *model* / *provider*.

    Resolution order (first win):

    1. **aja.json override** — ``swarm_settings.context_limit_tokens``
       Set this in your ``aja.json`` to use the real limit for any model,
       including custom, fine-tuned, or yet-to-be-released ones::

           "swarm_settings": {"context_limit_tokens": 1000000}

    2. **Dynamic Provider Registry** — queries ``resolve_model_spec()``
       registered dynamically by adapters.

    3. **Built-in lookup table** — ``_MODEL_LIMITS`` substring match on the
       lowercased model / provider string.  Updated periodically; not
       exhaustive.

    4. **Safe default floor** — ``_DEFAULT_LIMIT`` (12,288 tokens), used
       when none of the above matches.

    The ``_BUDGET_FRACTION`` safety ceiling (80%) is applied in all cases
    to leave headroom for the system prompt and the model's next reply.
    """
    # --- Tier 1: aja.json explicit override ---------------------------------
    try:
        limit_override = getattr(
            getattr(CONFIG, "swarm_settings", None),
            "context_limit_tokens",
            None,
        )
        if limit_override and limit_override > 0:
            return int(limit_override * _BUDGET_FRACTION)
    except Exception:
        pass  # CONFIG unavailable or misconfigured — continue to next tier

    # --- Tier 2: Exact Model Spec in Dynamic Provider Registry --------------
    provider_spec = None
    try:
        from aja.orchestration.providers import resolve_model_spec
        if model:
            spec = resolve_model_spec(model)
            if spec is not None and spec.context_window > 0:
                return int(spec.context_window * _BUDGET_FRACTION)
        if provider:
            provider_spec = resolve_model_spec(provider)
    except Exception:
        provider_spec = None

    # --- Tier 3: Built-in lookup table + provider ceiling -------------------
    model_needle = (model or "").lower()
    provider_needle = (provider or "").lower()

    model_limit = None
    for key, cap in _MODEL_LIMITS.items():
        if key in model_needle:
            model_limit = cap
            break

    provider_cap = (
        provider_spec.context_window
        if provider_spec is not None and provider_spec.context_window > 0
        else None
    )

    if model_limit is not None:
        limit = min(model_limit, provider_cap) if provider_cap is not None else model_limit
    elif provider_cap is not None:
        limit = provider_cap
    else:
        limit = None
        for key, cap in _MODEL_LIMITS.items():
            if key in provider_needle:
                limit = cap
                break
        if limit is None:
            limit = _DEFAULT_LIMIT

    return int(limit * _BUDGET_FRACTION)


def truncate_tool_result(raw: str, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    """
    Truncate *raw* tool output to at most *max_chars* characters.

    Short outputs (≤ max_chars) are returned unchanged.
    Long outputs are replaced by:
        <first HEAD_LINES lines>
        [... truncated X chars — showing first/last N lines only ...]
        <last TAIL_LINES lines>

    This ensures the LLM still sees useful context (the beginning of a file
    listing or the end of a shell trace) without poisoning the token budget.
    """
    if len(raw) <= max_chars:
        return raw

    lines = raw.splitlines()
    total = len(lines)

    if total <= _HEAD_LINES + _TAIL_LINES:
        # Enough lines to show all; just cap by chars
        return raw[:max_chars] + f"\n[... truncated at {max_chars} chars ...]"

    head = lines[:_HEAD_LINES]
    tail = lines[-_TAIL_LINES:]
    skipped = total - _HEAD_LINES - _TAIL_LINES
    marker = (
        f"\n[... {skipped} lines ({len(raw):,} chars total) truncated — "
        f"showing first {_HEAD_LINES} and last {_TAIL_LINES} lines only ...]\n"
    )
    truncated = "\n".join(head) + marker + "\n".join(tail)

    # Final safety cap in case head+tail themselves are huge
    if len(truncated) > max_chars * 2:
        truncated = truncated[: max_chars * 2] + "\n[... further truncated ...]"

    return truncated


def _pop_leading_tool_messages(messages: List[Dict[str, Any]], start_idx: int = 1) -> int:
    """Pop consecutive role='tool' messages at start_idx to maintain valid turn pairing."""
    dropped = 0
    while len(messages) > start_idx + 1 and messages[start_idx].get("role") == "tool":
        messages.pop(start_idx)
        dropped += 1
    return dropped


def atomic_prune_messages(
    messages: List[Dict[str, Any]], target_drops: int = 1, preserve_first: int = 1
) -> int:
    """Safely drop at least `target_drops` older turns/steps starting after `preserve_first`,
    preserving messages[:preserve_first] (e.g. initial prompt / objective, or system + user task).

    Guarantees that an assistant message with `tool_calls` and all its
    corresponding `role == 'tool'` response messages are pruned together
    atomically, never leaving orphaned tool_calls or role='tool' messages.
    Also defensively cleans up any orphaned tool responses at index preserve_first.

    Returns the number of messages dropped.
    """
    if not isinstance(messages, list) or len(messages) <= preserve_first + 1:
        return 0

    dropped = 0
    while len(messages) > preserve_first + 1 and dropped < target_drops:
        messages.pop(preserve_first)
        dropped += 1
        dropped += _pop_leading_tool_messages(messages, start_idx=preserve_first)

    # Defensive final sweep: ensure index preserve_first is not an orphaned role="tool"
    dropped += _pop_leading_tool_messages(messages, start_idx=preserve_first)

    return dropped


TRUNCATION_NOTICE_PREFIX: str = "[Context Truncation Notice]"


def compress_history(
    history: List[dict],
    model: str = "",
    provider: str = "",
    reserve_tokens: int = 2_048,
    system_prompt: str = "",
    tools: Optional[List[dict]] = None,
    **kwargs: Any,
) -> None:
    """Slide the rolling window on *history* (mutated **in-place**) so the
    estimated total token count stays within the model's safe budget.

    Strategy:
    - Always preserve the **first message** (it contains the task objective).
    - If a prior truncation notice is present at index 1, extract its trimmed count
      and remove it before calculating tokens or pruning, to prevent notice duplication.
    - Atomically drop older turns from index 1 forward.
    - If turns were pruned (or prior trimmed count existed), insert/update a single
      synthetic truncation notice at index 1 referencing PLAN.md.
    - If `system_prompt` and `tools` are passed, calculate explicit overhead
      so tool schemas (~5,000 tokens) do not blow past provider limits.
    - For small context models (e.g. <= 16k total cap), reserve adequate
      headroom so multi-turn sessions never cause prompt overflow.
    - Stop when only 2 messages remain (first + last), regardless of budget.

    Args:
        history:        The shared session_history list (mutated in-place).
        model:          Lowercase model name string for limit resolution.
        provider:       Lowercase provider name string (fallback for limit).
        reserve_tokens: Tokens to hold back for system prompt + response.
        system_prompt:  Optional system prompt text to compute baseline overhead.
        tools:          Optional tool schema list to compute tool token overhead.
    """
    if len(history) <= 2:
        return

    # 1. Detect and temporarily remove existing synthetic truncation notice to avoid duplicate stacking
    prior_dropped = 0
    if len(history) > 1 and (
        history[1].get("_synthetic")
        or str(history[1].get("content") or "").startswith(TRUNCATION_NOTICE_PREFIX)
    ):
        if history[1].get("_trimmed_count") is not None:
            try:
                prior_dropped = int(history[1]["_trimmed_count"])
            except (ValueError, TypeError):
                prior_dropped = 1
        else:
            content = str(history[1].get("content") or "")
            m = re.search(r"(\d+)\s+prior interaction turn", content)
            if m:
                try:
                    prior_dropped = int(m.group(1))
                except ValueError:
                    prior_dropped = 1
            else:
                prior_dropped = 1
        history.pop(1)

    raw_limit = resolve_model_limit(model, provider)
    is_small_window = raw_limit <= 16_384

    # Calculate explicit overhead from system prompt and tool schemas if provided
    overhead = 0
    if system_prompt:
        overhead += estimate_tokens(system_prompt)
    if tools:
        with contextlib.suppress(Exception):
            overhead += estimate_tokens(json.dumps(tools))

    # If overhead not explicitly provided, apply realistic reserve for models with small windows
    if overhead == 0 and is_small_window:
        # Small window models (<= 16k total cap). Native tool schemas (~5,100 tokens)
        # plus standard system prompt (~1,800 tokens) consume ~6,900 tokens.
        effective_reserve = max(reserve_tokens, 6_500)
    else:
        effective_reserve = reserve_tokens + overhead

    limit = raw_limit - effective_reserve
    # History floor: guarantee enough budget for multi-turn history even with heavy tool/prompt overhead
    if overhead > 0:
        history_floor = 800 if is_small_window else 1_500
        if limit < history_floor:
            limit = history_floor
    else:
        history_floor = 2_500 if is_small_window else 4_096
        if limit < history_floor:
            limit = max(history_floor, int(raw_limit * 0.35))

    def _msg_tokens(msg: Dict[str, Any]) -> int:
        content = msg.get("content")
        if isinstance(content, list):
            tokens = 0
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    tokens += 1_000
                elif isinstance(part, dict) and part.get("type") == "text":
                    tokens += estimate_tokens(str(part.get("text") or ""))
                else:
                    tokens += estimate_tokens(str(part or ""))
        else:
            tokens = estimate_tokens(str(content or ""))
        if msg.get("tool_calls"):
            tokens += estimate_tokens(str(msg.get("tool_calls")))
        return tokens

    total_tokens = sum(_msg_tokens(msg) for msg in history)
    dropped_this_run = 0

    while total_tokens > limit and len(history) > 2:
        before_len = len(history)
        atomic_prune_messages(history, target_drops=1)
        after_len = len(history)
        if after_len >= before_len:
            break
        dropped_this_run += (before_len - after_len)
        total_tokens = sum(_msg_tokens(msg) for msg in history)

    # Re-insert or update synthetic truncation notice if any messages were pruned
    total_dropped = prior_dropped + dropped_this_run
    if total_dropped > 0 and len(history) >= 1:
        notice_content = (
            f"{TRUNCATION_NOTICE_PREFIX}\n"
            f"{total_dropped} prior interaction turn(s) were trimmed to stay within the token budget.\n"
            f"Refer to the Living Disk State (PLAN.md) snapshot for current progress and completed tasks."
        )
        history.insert(
            1,
            {
                "role": "user",
                "content": notice_content,
                "_synthetic": True,
                "_trimmed_count": total_dropped,
            },
        )
