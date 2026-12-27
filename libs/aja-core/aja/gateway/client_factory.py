"""
libs/aja-core/aja/gateway/client_factory.py - Centralized Client Factory & Shared Gateway Kernel.

Provides canonical exponential backoff with full jitter, loop-aware cached AsyncOpenAI
clients, dynamic project root discovery, and standard request timeouts.
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import contextlib

try:
    from openai import AsyncOpenAI
except ImportError:
    AsyncOpenAI = None  # type: ignore

# Thread/loop-safe client cache keyed by (base_url, api_key, id(event_loop)) -> (loop_weakref, client)
_CLIENT_CACHE: Dict[Tuple[str, str, int], Tuple[weakref.ref, Any]] = {}

# Shared sentinel used when a local or unauthenticated OpenAI-compatible endpoint
# requires a non-empty api_key string.
PLACEHOLDER_API_KEY = "no-key-required"


def llm_timeout_s() -> float:
    """Return per-request LLM timeout in seconds from environment knob or default 120s."""
    try:
        return float(os.getenv("AJA_LLM_TIMEOUT_S", "120"))
    except ValueError:
        return 120.0


def backoff_sleep_seconds(attempt: int, max_delay: float = 30.0) -> float:
    """Return jittered exponential backoff duration in seconds.

    Bounds: [0.5x, 1.0x] * min(max_delay, 2**attempt).
    Full-jitter bounds prevent fleet-wide thundering-herd synchronization.
    """
    base = min(max_delay, 2.0 ** max(0, attempt))
    return base * (0.5 + random.random() / 2.0)


async def backoff_sleep(attempt: int, max_delay: float = 30.0) -> None:
    """Asynchronously sleep for jittered backoff seconds."""
    await asyncio.sleep(backoff_sleep_seconds(attempt, max_delay=max_delay))


def find_project_root() -> Path:
    """Find the project repository root from CWD or module location checking aja.json and .git."""
    candidates = [Path.cwd(), *Path(__file__).resolve().parents]
    for current in candidates:
        if (current / "aja.json").exists() or (current / ".git").exists():
            return current
    return Path.cwd()


def _is_client_closed(client: Any) -> bool:
    """Return True if an AsyncOpenAI client (or wrapped httpx client) is closed."""
    is_closed_fn = getattr(client, "is_closed", None)
    if callable(is_closed_fn):
        try:
            return bool(is_closed_fn())
        except Exception:
            pass
    inner = getattr(client, "_client", None)
    if inner is not None and hasattr(inner, "is_closed"):
        return bool(inner.is_closed)
    return False


async def _close_best_effort(client: Any) -> None:
    """Close an AsyncOpenAI client, swallowing dead-loop transport errors."""
    if _is_client_closed(client):
        return
    close_fn = getattr(client, "close", None) or getattr(client, "aclose", None)
    if close_fn is None:
        return
    try:
        res = close_fn()
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


def _close_client_off_loop(client: Any) -> None:
    """Run async client close in a dedicated throwaway loop (safe when another loop is running)."""
    def _worker() -> None:
        with contextlib.suppress(Exception):
            asyncio.run(_close_best_effort(client))

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=2.0)


def _close_client_safely(client: Any, loop_ref: Optional[weakref.ref] = None) -> None:
    """Synchronously close or schedule closure of a cached client without cross-loop leaks."""
    if _is_client_closed(client):
        return

    owner_loop = loop_ref() if loop_ref is not None else None
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if owner_loop is not None and not owner_loop.is_closed():
        if owner_loop is running_loop:
            try:
                owner_loop.create_task(_close_best_effort(client))
                return
            except Exception:
                pass
        elif running_loop is None and not owner_loop.is_running():
            try:
                owner_loop.run_until_complete(_close_best_effort(client))
                return
            except Exception:
                pass

    # Owning loop is closed/gone or a different loop is currently running:
    # never schedule aclose() onto an unrelated running loop (AsyncHttpxClientWrapper
    # transport teardown raises RuntimeError('Event loop is closed') on that loop).
    if running_loop is None:
        with contextlib.suppress(Exception):
            asyncio.run(_close_best_effort(client))
    else:
        _close_client_off_loop(client)


def _headers_cache_key(
    extra_headers: Optional[Dict[str, str]],
) -> Tuple[Tuple[str, str], ...]:
    """Canonical hashable representation of request headers for cache keying."""
    if not extra_headers:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in extra_headers.items()))


def _prune_closed_clients() -> None:
    """Evict and close cached clients whose owning event loops are dead/closed."""
    stale: List[Tuple[Tuple[Any, ...], weakref.ref, Any]] = []
    for key, entry in list(_CLIENT_CACHE.items()):
        loop_ref, client = entry
        owner_loop = loop_ref()
        if owner_loop is None or owner_loop.is_closed() or _is_client_closed(client):
            stale.append((key, loop_ref, client))

    for key, loop_ref, client in stale:
        _CLIENT_CACHE.pop(key, None)
        _close_client_safely(client, loop_ref)


def get_async_openai_client(
    base_url: str,
    api_key: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> Any:
    """Return a loop-aware, thread-safe cached AsyncOpenAI client instance.

    Recreates client if the running event loop changes, preventing cross-loop runtime errors.
    """
    if AsyncOpenAI is None:
        raise RuntimeError("The 'openai' package is required for AsyncOpenAI client creation")

    _prune_closed_clients()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    resolved_key = api_key or PLACEHOLDER_API_KEY
    cache_key = (
        base_url.rstrip("/"),
        resolved_key,
        id(loop),
        _headers_cache_key(extra_headers),
    )

    existing = _CLIENT_CACHE.get(cache_key)
    if existing is not None:
        loop_ref, cached_client = existing
        if loop_ref() is loop and not loop.is_closed() and not _is_client_closed(cached_client):
            return cached_client
        _CLIENT_CACHE.pop(cache_key, None)
        _close_client_safely(cached_client, loop_ref)

    headers = {
        "HTTP-Referer": "https://github.com/anixes/AJA",
        "X-Title": "AJA Swarm Toolkit",
    }
    if extra_headers:
        headers.update(extra_headers)

    client = AsyncOpenAI(
        api_key=resolved_key,
        base_url=base_url,
        default_headers=headers,
        timeout=timeout if timeout is not None else llm_timeout_s(),
        max_retries=0,  # Application layer handles retries with backoff_sleep
    )

    _CLIENT_CACHE[cache_key] = (weakref.ref(loop), client)
    return client


async def aclose_cached_client(
    base_url: str,
    api_key: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> None:
    """Pop and close cached AsyncOpenAI client(s) for the current event loop.

    When ``extra_headers`` is omitted (``None``), closes all header-keyed
    entries matching ``(base_url.rstrip('/'), resolved_key, id(loop))``.
    """
    _prune_closed_clients()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    resolved_key = api_key or PLACEHOLDER_API_KEY
    prefix = (base_url.rstrip("/"), resolved_key, id(loop))
    if extra_headers is not None:
        target_keys = [prefix + (_headers_cache_key(extra_headers),)]
    else:
        target_keys = [key for key in list(_CLIENT_CACHE) if key[:3] == prefix]

    for cache_key in target_keys:
        entry = _CLIENT_CACHE.pop(cache_key, None)
        if entry is None:
            continue
        loop_ref, client = entry
        if loop_ref() is loop and not loop.is_closed():
            await _close_best_effort(client)
        else:
            _close_client_safely(client, loop_ref)


def clear_client_cache() -> None:
    """Clear and close cached AsyncOpenAI client instances (hygiene for testing)."""
    entries = list(_CLIENT_CACHE.values())
    _CLIENT_CACHE.clear()
    for loop_ref, client in entries:
        _close_client_safely(client, loop_ref)
