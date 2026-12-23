"""Universal secret redaction utilities for the AJA Copilot package.

This module provides defensive redaction of sensitive credentials (GitHub
tokens, bearer tokens, session identifiers, and JSON Web Tokens) so that
secrets never leak into logs, exception messages, or serialized output.

Components
----------
- :class:`SecretStr`: A wrapper around sensitive strings with a safe
  ``__repr__`` and ``__str__``; the raw value is only accessible via
  :meth:`SecretStr.get_secret_value`.
- :func:`redact_text`: Replace known secret patterns in arbitrary text with
  ``[REDACTED]``.
- :class:`TokenRedactionFilter`: A :class:`logging.Filter` that redacts
  secrets from every emitted log record, with a fast substring gate to keep
  the hot path cheap.
- :func:`sanitize_exception`: Return a copy of an exception whose message has
  been redacted, suitable for safe re-raising or reporting.
- :func:`install_redaction_filter`: Attach the redaction filter to a logger,
  handler, or (by default) the root logger.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import re
from typing import Iterable, Optional, Union

__all__ = [
    "SecretStr",
    "REDACTED_PLACEHOLDER",
    "redact_text",
    "TokenRedactionFilter",
    "sanitize_exception",
    "install_redaction_filter",
]

#: Placeholder substituted for every detected secret.
REDACTED_PLACEHOLDER = "[REDACTED]"

# ---------------------------------------------------------------------------
# Pre-compiled secret patterns
# ---------------------------------------------------------------------------

# GitHub token prefixes: gho_ (OAuth), ghp_ (personal access token classic),
# ghu_ (user-to-server), ghs_ (server-to-server / App installation),
# ghr_ (refresh token). These are 36+ character base62 strings after the
# prefix.
_GITHUB_TOKEN_PATTERN = re.compile(
    r"\bgh[pousr]_[A-Za-z0-9]{36,255}\b"
)

# Fine-grained personal access tokens: github_pat_ followed by
# base62 segments separated by underscores.
_GITHUB_FINE_GRAINED_PATTERN = re.compile(
    r"\bgithub_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}\b"
)

# Authorization headers: "Bearer <token>", "token <token>",
# "Basic <base64>", case-insensitive, capturing the credential portion.
_AUTHORIZATION_HEADER_PATTERN = re.compile(
    r"(?i)\b(bearer|token|basic)\s+[A-Za-z0-9\-._~+/=]{8,}"
)

# Session / tracking identifiers and credential assignments commonly embedded
# in URLs, headers, logs, or JSON, e.g. "tid=abc123", "Token: abc123==", or
# '{"token": "abc123"}'. Skip common non-secret auth status words.
_SESSION_ID_PATTERN = re.compile(
    r"(?i)(\b(?:tid|sid|session_id|sessionid|api_key|apikey|access_token|token|client_secret|secret|password)"
    r"[\"']?\s*[=:]\s*[\"']?)"
    r"(?!(?:expired|invalid|incorrect|missing|required|revoked|denied|failed|unknown|empty|absent|none|null)(?![A-Za-z0-9_~+/=-]))"
    r"[A-Za-z0-9\-._~+/=]{6,}"
)

# JSON Web Tokens: three base64url segments separated by dots. The signature
# segment may include trailing '=' padding.
_JWT_PATTERN = re.compile(
    r"\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{10,}={0,2}\b"
)

# Slack-style tokens (xoxb-, xoxp-, xoxa-, xoxr-) — common in CI environments.
_SLACK_TOKEN_PATTERN = re.compile(
    r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"
)

# AWS access key IDs.
_AWS_ACCESS_KEY_PATTERN = re.compile(
    r"\bAKIA[0-9A-Z]{16}\b"
)

# Generic OpenAI-style keys (sk-...) — frequently present in agent tooling.
_OPENAI_KEY_PATTERN = re.compile(
    r"\bsk-[A-Za-z0-9_-]{20,}\b"
)

#: Ordered tuple of compiled patterns applied by :func:`redact_text`.
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    _GITHUB_FINE_GRAINED_PATTERN,
    _GITHUB_TOKEN_PATTERN,
    _JWT_PATTERN,
    _AUTHORIZATION_HEADER_PATTERN,
    _SESSION_ID_PATTERN,
    _SLACK_TOKEN_PATTERN,
    _AWS_ACCESS_KEY_PATTERN,
    _OPENAI_KEY_PATTERN,
)

# Fast substring gate: if none of these markers appear in a message, we can
# skip the (more expensive) full regex sweep entirely. These are lowercase
# fragments matched against a lowercased copy of the message.
_FAST_GATE_MARKERS: tuple[str, ...] = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "bearer",
    "token",
    "basic",
    "tid",
    "sid",
    "session_id",
    "sessionid",
    "api_key",
    "apikey",
    "access_token",
    "secret",
    "client_secret",
    "password",
    "eyj",
    "xox",
    "akia",
    "sk-",
)


# ---------------------------------------------------------------------------
# SecretStr
# ---------------------------------------------------------------------------


class SecretStr:
    """A string wrapper that hides its value from ``repr`` and ``str``.

    Instances are safe to pass through logging, f-strings, and debuggers
    without leaking the underlying secret. The raw value is only exposed via
    :meth:`get_secret_value`.

    Example
    -------
    >>> secret = SecretStr("<GITHUB_PAT>")
    >>> str(secret)
    '[REDACTED]'
    >>> repr(secret)
    "SecretStr('[REDACTED]')"
    >>> secret.get_secret_value()
    '<GITHUB_PAT>'
    >>> bool(SecretStr("x"))
    True
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        """Initialize the wrapper.

        Parameters
        ----------
        value:
            The sensitive string to wrap. ``None`` is coerced to an empty
            string for convenience when values come from optional config
            lookups.

        Raises
        ------
        TypeError
            If ``value`` is neither a ``str`` nor ``None``.
        """
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise TypeError(
                f"SecretStr expects a str or None, got {type(value).__name__}"
            )
        object.__setattr__(self, "_value", value)

    def get_secret_value(self) -> str:
        """Return the underlying secret value.

        Callers should use this sparingly and only at the boundary where the
        secret is actually consumed (e.g., an HTTP client header).
        """
        return self._value

    def __str__(self) -> str:
        """Return a safe, non-revealing string representation."""
        return REDACTED_PLACEHOLDER

    def __repr__(self) -> str:
        """Return a safe repr that never exposes the secret."""
        return f"{self.__class__.__name__}('{REDACTED_PLACEHOLDER}')"

    def __eq__(self, other: object) -> bool:
        """Compare secrets by their underlying value (constant-ish behavior).

        Comparison against another :class:`SecretStr` compares raw values;
        comparison against a plain ``str`` also compares against the raw
        value so that ``secret == expected`` works in tests. Comparison
        against any other type returns ``False``.
        """
        if isinstance(other, SecretStr):
            return self._value == other._value
        if isinstance(other, str):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        """Hash consistently with :meth:`__eq__` (based on the raw value)."""
        return hash(self._value)

    def __bool__(self) -> bool:
        """Truthiness follows the underlying value."""
        return bool(self._value)

    def __len__(self) -> int:
        """Return the length of the underlying value (safe: no content)."""
        return len(self._value)

    def __setattr__(self, name: str, value: object) -> None:
        """Prevent mutation of the wrapped value after construction."""
        if name == "_value":
            raise AttributeError("SecretStr is immutable; value cannot be replaced")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        """Prevent deletion of the wrapped value."""
        if name == "_value":
            raise AttributeError("SecretStr is immutable; value cannot be deleted")
        object.__delattr__(self, name)


# ---------------------------------------------------------------------------
# redact_text
# ---------------------------------------------------------------------------


def redact_text(text: str) -> str:
    """Redact known secret patterns from ``text``.

    Every substring matching one of the compiled secret patterns (GitHub
    tokens, fine-grained PATs, JWTs, ``Bearer``/``token``/``Basic``
    authorization headers, session identifiers such as ``tid=``, Slack
    tokens, AWS access keys, and OpenAI-style keys) is replaced with
    ``[REDACTED]``.

    Parameters
    ----------
    text:
        The input text to sanitize. ``None`` is treated as an empty string.

    Returns
    -------
    str
        The sanitized text. If no secret markers are present (per the fast
        substring gate), the original string is returned unchanged.

    Example
    -------
    >>> redact_text("using token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456 ok")
    'using token [REDACTED] ok'
    """
    if not text or not isinstance(text, str):
        return text if isinstance(text, str) else ""

    # Fast gate: avoid the regex sweep when no plausible marker exists.
    lowered = text.lower()
    for marker in _FAST_GATE_MARKERS:
        if marker in lowered:
            break
    else:
        return text

    result = text
    for pattern in SECRET_PATTERNS:
        if pattern is _SESSION_ID_PATTERN:
            result = pattern.sub(rf"\1{REDACTED_PLACEHOLDER}", result)
        else:
            result = pattern.sub(REDACTED_PLACEHOLDER, result)
    return result


# ---------------------------------------------------------------------------
# TokenRedactionFilter
# ---------------------------------------------------------------------------


class TokenRedactionFilter(logging.Filter):
    """A :class:`logging.Filter` that redacts secrets from log records.

    The filter rewrites ``record.msg`` and ``record.args`` so that any
    secret patterns are replaced with ``[REDACTED]`` before the record is
    formatted and emitted. A fast substring gate keeps the common
    (secret-free) path nearly free.

    The filter is careful to preserve the semantics of %-style lazy
    formatting: if ``record.args`` is present, the *arguments* are redacted
    individually (string args only) and the message template is redacted,
    so formatting still succeeds.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact secrets from the record in place.

        Parameters
        ----------
        record:
            The log record to sanitize.

        Returns
        -------
        bool
            Always ``True`` — the record is emitted after redaction, never
            dropped.
        """
        # Redaction must never cause logging to fail. Swallow and emit.
        with contextlib.suppress(Exception):  # pragma: no cover - defensive: never break logging
            self._redact_record(record)
        return True

    @staticmethod
    def _redact_record(record: logging.LogRecord) -> None:
        """Apply redaction to a record's message and args.

        Parameters
        ----------
        record:
            The :class:`logging.LogRecord` to mutate in place.
        """
        msg = record.getMessage() if record.args else record.msg

        if isinstance(msg, str):
            record.msg = redact_text(msg)
            # Once the fully-formatted message is redacted, args are no
            # longer needed and could still contain raw secrets if the
            # message template references them positionally in ways the
            # regex missed. Clearing args is safe because getMessage() has
            # already been applied.
            if record.args:
                record.args = ()
        else:
            # Non-string msg (rare, e.g. an object with __str__): redact its
            # string form and replace msg with the sanitized string.
            record.msg = redact_text(str(msg))
            record.args = ()

        # Redact string args defensively in case a downstream formatter
        # re-applies formatting (e.g., style='{' formatters).
        args = record.args
        if args:
            if isinstance(args, dict):
                record.args = {
                    k: redact_text(v) if isinstance(v, str) else v
                    for k, v in args.items()
                }
            elif isinstance(args, tuple):
                record.args = tuple(
                    redact_text(a) if isinstance(a, str) else a for a in args
                )


# ---------------------------------------------------------------------------
# sanitize_exception
# ---------------------------------------------------------------------------


def _sanitize_exception_impl(exc: BaseException, seen: set[int]) -> BaseException:
    if not isinstance(exc, Exception) or id(exc) in seen:
        return exc
    seen.add(id(exc))

    cause = _sanitize_exception_impl(exc.__cause__, seen) if exc.__cause__ is not None else None
    context = _sanitize_exception_impl(exc.__context__, seen) if exc.__context__ is not None else None

    try:
        redacted_args = tuple(
            redact_text(a) if isinstance(a, str) else a for a in exc.args
        )
        args_changed = redacted_args != exc.args
        if not args_changed and cause is exc.__cause__ and context is exc.__context__:
            return exc
        sanitized = type(exc)(*redacted_args)
    except Exception:
        fallback_msg = redact_text(f"{type(exc).__name__}: {exc}")
        sanitized = Exception(fallback_msg)

    # Preserve exception chaining metadata (recursively redacted).
    sanitized.__cause__ = cause
    sanitized.__context__ = context
    sanitized.__suppress_context__ = exc.__suppress_context__

    # Preserve the traceback so the sanitized exception can be re-raised or
    # logged with the original stack information.
    sanitized.__traceback__ = exc.__traceback__

    # Copy arbitrary instance attributes (common on library exceptions such
    # as requests.HTTPError.response) where they can be shallow-copied.
    for key, value in vars(exc).items():
        if key in ("args",):
            continue
        try:
            if isinstance(value, str):
                setattr(sanitized, key, redact_text(value))
            else:
                setattr(sanitized, key, value)
        except Exception:
            # Attribute may be read-only on the new instance; skip it.
            continue

    return sanitized


def sanitize_exception(exc: Exception) -> Exception:
    """Return an exception of the same type with its message redacted.

    The returned exception preserves the original type, args, ``__cause__``,
    and ``__context__`` chains where possible, but every string argument is
    passed through :func:`redact_text`. Non-string args are preserved
    as-is. The original exception object is not mutated.

    Parameters
    ----------
    exc:
        The exception to sanitize.

    Returns
    -------
    Exception
        A new exception instance (or ``exc`` itself if reconstruction is not
        possible and the message contains no secrets) with redacted content.

    Example
    -------
    >>> try:
    ...     raise ValueError("auth failed for ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456")
    ... except ValueError as e:
    ...     safe = sanitize_exception(e)
    >>> "ghp_" not in str(safe)
    True
    """
    return _sanitize_exception_impl(exc, set())  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# install_redaction_filter
# ---------------------------------------------------------------------------

LoggerOrHandler = Union[logging.Logger, logging.Handler]


def _iter_handlers(
    target: Optional[LoggerOrHandler],
) -> Iterable[logging.Handler]:
    """Yield the handlers that should receive the redaction filter.

    Parameters
    ----------
    target:
        A :class:`logging.Logger`, a :class:`logging.Handler`, or ``None``
        (meaning the root logger).

    Yields
    ------
    logging.Handler
        Each handler to which the filter should be attached.
    """
    if target is None:
        root = logging.getLogger()
        yield from root.handlers
    elif isinstance(target, logging.Handler):
        yield target
    elif isinstance(target, logging.Logger):
        yield from target.handlers
    else:
        raise TypeError(
            "install_redaction_filter expects a logging.Logger, "
            f"logging.Handler, or None; got {type(target).__name__}"
        )


def install_redaction_filter(
    logger_or_handler: Optional[LoggerOrHandler] = None,
) -> None:
    """Attach :class:`TokenRedactionFilter` to logging handlers.

    Parameters
    ----------
    logger_or_handler:
        One of:

        - ``None`` (default): attach to all handlers of the root logger.
        - a :class:`logging.Logger`: attach to all of its handlers.
        - a :class:`logging.Handler`: attach directly to that handler.

    Raises
    ------
    TypeError
        If ``logger_or_handler`` is not a Logger, Handler, or None.

    Notes
    -----
    The filter is idempotent: attaching it multiple times to the same
    handler will not stack duplicate filters, because the filter instance
    is a module-level singleton and :meth:`logging.Handler.addFilter`
    deduplicates identical filter objects.

    Example
    -------
    >>> import logging
    >>> handler = logging.StreamHandler()
    >>> install_redaction_filter(handler)  # doctest: +ELLIPSIS
    >>> any(isinstance(f, TokenRedactionFilter) for f in handler.filters)
    True
    """
    shared_filter = _get_shared_filter()
    for handler in _iter_handlers(logger_or_handler):
        if shared_filter not in handler.filters:
            handler.addFilter(shared_filter)


# Module-level singleton so repeated installs are cheap and idempotent.
_SHARED_FILTER: Optional[TokenRedactionFilter] = None


def _get_shared_filter() -> TokenRedactionFilter:
    """Return (lazily creating) the shared :class:`TokenRedactionFilter`."""
    global _SHARED_FILTER
    if _SHARED_FILTER is None:
        _SHARED_FILTER = TokenRedactionFilter()
    return _SHARED_FILTER
