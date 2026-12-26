"""
Provider adapter registry.

Maps provider names to adapter classes. Adding a provider = implementing
ProviderAdapter in a new module and registering it here, or exposing it via
the ``aja.providers`` entry-point group in your package metadata.

Entry-point discovery is performed lazily and is thread-safe: the first call
to :func:`get_adapter_class` (or :func:`available_adapters`) scans installed
distributions for ``aja.providers`` entry points and caches the results.

Exceptions:
    ProviderError: Base class for all provider-registry errors.
    ProviderUnavailableError: Requested provider is unknown or invalid.
    ProviderLoadError: A provider entry point exists but failed to load.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional, Tuple, Type

from importlib.metadata import entry_points

from aja.orchestration.providers.base import ProviderAdapter, ModelSpec

__all__ = [
    "ProviderError",
    "ProviderUnavailableError",
    "ProviderLoadError",
    "register_adapter",
    "get_adapter_class",
    "available_adapters",
    "register_model_spec",
    "resolve_model_spec",
    "available_model_specs",
    "reset_registry",
]

_LOGGER = logging.getLogger(__name__)

#: Entry-point group scanned for third-party provider adapters.
ENTRY_POINT_GROUP = "aja.providers"

_REGISTRY: Dict[str, Type[ProviderAdapter]] = {}
_MODEL_SPECS: Dict[str, ModelSpec] = {}

#: Backwards-compatible alias for the adapter registry.
_adapter_cache: Dict[str, Type[ProviderAdapter]] = _REGISTRY

# Guards lazy entry-point discovery so concurrent first lookups are safe.
_DISCOVERY_LOCK = threading.RLock()
_ENTRY_POINTS_LOADED = False


class ProviderError(Exception):
    """Base class for all provider-registry errors."""


class ProviderUnavailableError(ProviderError):
    """Raised when an unknown or invalid provider is requested."""


class ProviderLoadError(ProviderError):
    """Raised when a provider entry point exists but fails to load."""


def _normalize_name(name: str) -> str:
    """Return the canonical (lower-cased, stripped) form of a provider name.

    Args:
        name: Raw provider name.

    Returns:
        Normalized provider name.

    Raises:
        ProviderUnavailableError: If ``name`` is not a non-empty string.
    """
    if not isinstance(name, str) or not name.strip():
        raise ProviderUnavailableError(
            f"Provider name must be a non-empty string, got: {name!r}"
        )
    return name.strip().lower()


def _iter_entry_points(group: str) -> List[Any]:
    """Return all entry points in ``group`` across supported Python versions.

    Handles the API change introduced in Python 3.10 where
    ``importlib.metadata.entry_points`` accepts keyword arguments, and falls
    back to the legacy dict-like interface for older interpreters.

    Args:
        group: Entry-point group name (e.g. ``"aja.providers"``).

    Returns:
        A list of :class:`importlib.metadata.EntryPoint` objects.
    """
    try:
        # Python >= 3.10: keyword-filtered selection.
        return list(entry_points(group=group))
    except TypeError:
        # Python < 3.10: entry_points() returns a dict-like structure.
        all_eps = entry_points()
        if hasattr(all_eps, "select"):
            # Python 3.9-style EntryPoints object without kwargs support.
            return list(all_eps.select(group=group))
        return list(all_eps.get(group, []))


def _load_entry_point(entry_point: Any) -> Tuple[str, Type[ProviderAdapter]]:
    """Load a single provider entry point.

    Args:
        entry_point: An ``importlib.metadata.EntryPoint`` instance.

    Returns:
        A ``(name, adapter_class)`` tuple.

    Raises:
        ProviderLoadError: If the entry point cannot be loaded or the loaded
            object is not a :class:`ProviderAdapter` subclass.
    """
    try:
        loaded = entry_point.load()
    except Exception as exc:  # noqa: BLE001 - surface any load failure uniformly
        raise ProviderLoadError(
            f"Failed to load provider entry point {entry_point.name!r} "
            f"({entry_point.value!r}): {exc}"
        ) from exc

    if not isinstance(loaded, type) or not hasattr(loaded, "chat"):
        raise ProviderLoadError(
            f"Entry point {entry_point.name!r} resolved to {loaded!r}, which "
            "is not a ProviderAdapter."
        )

    return entry_point.name, loaded


def _discover_entry_point_providers() -> None:
    """Scan installed distributions for ``aja.providers`` entry points.

    Thread-safe: guarded by :data:`_DISCOVERY_LOCK` and executed at most once
    per process. Individual entry points that fail to load are logged and
    skipped so a single broken plugin cannot break the whole registry.
    """
    global _ENTRY_POINTS_LOADED

    with _DISCOVERY_LOCK:
        if _ENTRY_POINTS_LOADED:
            return

        for entry_point in _iter_entry_points(ENTRY_POINT_GROUP):
            try:
                name, adapter_cls = _load_entry_point(entry_point)
            except ProviderLoadError as exc:
                _LOGGER.warning("Skipping provider entry point: %s", exc)
                continue
            register_adapter(name, adapter_cls)

        _ENTRY_POINTS_LOADED = True


def reset_registry() -> None:
    """Reset the provider registry and discovery flag to initial default state (useful for tests)."""
    global _ENTRY_POINTS_LOADED
    with _DISCOVERY_LOCK:
        _REGISTRY.clear()
        _ENTRY_POINTS_LOADED = False
        _register_defaults()


def register_adapter(name: str, cls: Type[Any]) -> None:
    """Register an adapter class under the given provider name.

    Args:
        name: Provider name (case-insensitive; stored lower-cased).
        cls: The adapter class implementing :class:`ProviderAdapter`.

    Raises:
        ProviderLoadError: If ``cls`` is not a class.
    """
    if not isinstance(cls, type):
        raise ProviderLoadError(
            f"Cannot register {cls!r} as provider {name!r}: not a class."
        )
    _REGISTRY[_normalize_name(name)] = cls


def get_adapter_class(provider: str) -> Type[ProviderAdapter]:
    """Return the adapter class registered for ``provider``.

    The lookup is case-insensitive. If the provider is not yet known, the
    ``aja.providers`` entry-point group is scanned (once, thread-safe) before
    failing.

    Args:
        provider: Provider name (e.g. ``"openai"``).

    Returns:
        The registered adapter class.

    Raises:
        ProviderUnavailableError: If the provider is unknown or the requested
            name is invalid.
    """
    key = _normalize_name(provider)

    adapter_cls = _REGISTRY.get(key)
    if adapter_cls is not None:
        return adapter_cls

    # Lazy, one-time discovery of third-party providers.
    _discover_entry_point_providers()

    adapter_cls = _REGISTRY.get(key)
    if adapter_cls is None:
        hint = ""
        if key == "copilot":
            hint = " Provider 'copilot' requires the 'aja-copilot' package. Run 'pip install aja-copilot' to enable it."
        raise ProviderUnavailableError(
            f"Unknown provider {provider!r}. Available providers: "
            f"{', '.join(available_adapters()) or '<none>'}.{hint}"
        )
    return adapter_cls


def available_adapters() -> List[str]:
    """Return a sorted list of all registered provider names.

    Ensures entry-point discovery has run so third-party providers are
    included.

    Returns:
        Sorted list of provider names.
    """
    _discover_entry_point_providers()
    return sorted(_REGISTRY.keys())


def register_model_spec(spec: ModelSpec) -> None:
    """Register a model specification, keyed by its (lower-cased) id.

    Args:
        spec: The :class:`ModelSpec` to register.
    """
    _MODEL_SPECS[spec.id.lower()] = spec


def resolve_model_spec(model_id: str) -> Optional[ModelSpec]:
    """Look up a registered model specification by id (case-insensitive).

    Args:
        model_id: The model identifier.

    Returns:
        The matching :class:`ModelSpec`, or ``None`` if not found.
    """
    return _MODEL_SPECS.get(model_id.lower())


def available_model_specs() -> Dict[str, ModelSpec]:
    """Return a copy of all registered model specifications.

    Returns:
        Mapping of lower-cased model id to :class:`ModelSpec`.
    """
    return dict(_MODEL_SPECS)


# Lazy registrations (avoid importing heavy modules at package load).
def _register_defaults() -> None:
    """Register the built-in adapters shipped with aja-core."""
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter

    for name in ("openai", "openrouter", "together", "groq", "nvidia",
                 "llama_cpp", "ollama", "lm_studio", "gate", "constellation"):
        register_adapter(name, OpenAICompatAdapter)

    try:
        from aja.orchestration.providers.google_adapter import GoogleAdapter
        register_adapter("google", GoogleAdapter)
    except ImportError:
        pass


    try:
        from aja.orchestration.providers.anthropic_adapter import AnthropicAdapter
        register_adapter("anthropic", AnthropicAdapter)
    except ImportError:
        pass


_register_defaults()
