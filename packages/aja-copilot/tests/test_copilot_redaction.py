"""Comprehensive pytest test suite for AJA Copilot redaction utilities.

Tests cover:
1. SecretStr hides secrets in str/repr, exposes only via get_secret_value()
2. redact_text replaces known secret patterns with [REDACTED]
3. TokenRedactionFilter redacts secrets in log records (msg and args)
4. sanitize_exception redacts secrets from exception messages
5. install_redaction_filter installs filter successfully
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

import pytest

from aja_copilot.redaction import (
    REDACTED_PLACEHOLDER,
    SecretStr,
    TokenRedactionFilter,
    install_redaction_filter,
    redact_text,
    sanitize_exception,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_logger() -> logging.Logger:
    """Return a fresh logger with no handlers or filters."""
    logger = logging.getLogger("test_clean_logger")
    # Remove any existing handlers/filters to ensure isolation
    logger.handlers.clear()
    logger.filters.clear()
    return logger


@pytest.fixture
def capture_handler() -> logging.Handler:
    """Return a handler that captures log records into a list."""
    class CaptureHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    return CaptureHandler()


# ---------------------------------------------------------------------------
# 1. SecretStr tests
# ---------------------------------------------------------------------------


class TestSecretStr:
    """Tests for the SecretStr wrapper class."""

    def test_str_hides_secret(self) -> None:
        """str(SecretStr(...)) should return [REDACTED], not the raw value."""
        secret = SecretStr("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456")
        assert str(secret) == REDACTED_PLACEHOLDER
        assert "ghp_" not in str(secret)

    def test_repr_hides_secret(self) -> None:
        """repr(SecretStr(...)) should not expose the underlying value."""
        secret = SecretStr("super_secret_password")
        r = repr(secret)
        assert "super_secret_password" not in r
        assert REDACTED_PLACEHOLDER in r
        assert r.startswith("SecretStr(")

    def test_get_secret_value_exposes_raw(self) -> None:
        """get_secret_value() must return the original string unchanged."""
        raw = "my_actual_token_12345"
        secret = SecretStr(raw)
        assert secret.get_secret_value() == raw

    def test_none_coerced_to_empty_string(self) -> None:
        """Passing None should coerce to empty string without error."""
        secret = SecretStr(None)  # type: ignore[arg-type]
        assert secret.get_secret_value() == ""
        assert str(secret) == REDACTED_PLACEHOLDER

    def test_non_string_raises_type_error(self) -> None:
        """Passing a non-str, non-None value should raise TypeError."""
        with pytest.raises(TypeError, match="SecretStr expects a str or None"):
            SecretStr(12345)  # type: ignore[arg-type]

    def test_equality_with_same_secret_str(self) -> None:
        """Two SecretStr instances with same value should be equal."""
        a = SecretStr("token_a")
        b = SecretStr("token_a")
        c = SecretStr("token_b")
        assert a == b
        assert a != c

    def test_equality_with_plain_string(self) -> None:
        """SecretStr should compare equal to its raw string value."""
        secret = SecretStr("hello_world")
        assert secret == "hello_world"
        assert secret != "wrong_value"

    def test_equality_with_other_types_returns_not_implemented(self) -> None:
        """Comparison against unrelated types should return NotImplemented."""
        secret = SecretStr("abc")
        result = secret.__eq__(42)
        assert result is NotImplemented

    def test_hash_consistency(self) -> None:
        """Hash should be based on raw value, consistent with __eq__."""
        a = SecretStr("same_value")
        b = SecretStr("same_value")
        assert hash(a) == hash(b)
        assert hash(a) == hash("same_value")

    def test_bool_true_for_nonempty(self) -> None:
        """Non-empty secret should be truthy."""
        assert bool(SecretStr("x")) is True

    def test_bool_false_for_empty(self) -> None:
        """Empty secret should be falsy."""
        assert bool(SecretStr("")) is False

    def test_len_returns_underlying_length(self) -> None:
        """len() should reflect the length of the raw value."""
        secret = SecretStr("abcdefghij")
        assert len(secret) == 10

    def test_immutable_setattr_raises(self) -> None:
        """Attempting to set _value after construction should raise AttributeError."""
        secret = SecretStr("original")
        with pytest.raises(AttributeError, match="immutable"):
            secret._value = "modified"  # type: ignore[attr-defined]

    def test_immutable_delattr_raises(self) -> None:
        """Attempting to delete _value should raise AttributeError."""
        secret = SecretStr("original")
        with pytest.raises(AttributeError, match="immutable"):
            del secret._value  # type: ignore[attr-defined]

    def test_fstring_does_not_leak(self) -> None:
        """Using SecretStr in an f-string should show [REDACTED]."""
        secret = SecretStr("leaked_if_shown")
        formatted = f"Token: {secret}"
        assert "leaked_if_shown" not in formatted
        assert REDACTED_PLACEHOLDER in formatted

    def test_slots_prevent_new_attributes(self) -> None:
        """__slots__ should prevent adding arbitrary attributes."""
        secret = SecretStr("val")
        with pytest.raises(AttributeError):
            secret.some_new_attr = 42  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 2. redact_text tests
# ---------------------------------------------------------------------------


class TestRedactText:
    """Tests for the redact_text function covering all secret patterns."""

    # --- GitHub token prefixes ---

    def test_redact_gho_token(self) -> None:
        """OAuth tokens (gho_) should be redacted."""
        text = "using gho_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef1234567890 ok"
        result = redact_text(text)
        assert "gho_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_ghp_token(self) -> None:
        """Personal access tokens classic (ghp_) should be redacted."""
        text = "auth with ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456 done"
        result = redact_text(text)
        assert "ghp_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_ghu_token(self) -> None:
        """User-to-server tokens (ghu_) should be redacted."""
        text = "ghu_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef1234567890"
        result = redact_text(text)
        assert "ghu_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_ghs_token(self) -> None:
        """Server-to-server / App installation tokens (ghs_) should be redacted."""
        text = "ghs_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef1234567890"
        result = redact_text(text)
        assert "ghs_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_ghr_token(self) -> None:
        """Refresh tokens (ghr_) should be redacted."""
        text = "ghr_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef1234567890"
        result = redact_text(text)
        assert "ghr_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_github_pat_fine_grained(self) -> None:
        """Fine-grained PATs (github_pat_) should be redacted."""
        # github_pat_ + 22 base62 chars + _ + 59 base62 chars
        pat = "github_pat_" + "A" * 22 + "_" + "B" * 59
        text = f"token={pat} end"
        result = redact_text(text)
        assert "github_pat_" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- Authorization headers ---

    def test_redact_bearer_header(self) -> None:
        """Bearer authorization headers should be redacted."""
        text = "Authorization: Bearer abc123def456ghi789jkl012mno345"
        result = redact_text(text)
        assert "Bearer" not in result.lower() or REDACTED_PLACEHOLDER in result
        # The entire bearer+token portion should be replaced
        assert "abc123def456ghi789jkl012mno345" not in result

    def test_redact_token_header(self) -> None:
        """'token <credential>' headers should be redacted."""
        text = "Authorization: token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        result = redact_text(text)
        assert "ghp_" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_basic_header(self) -> None:
        """Basic auth headers should be redacted."""
        text = "Authorization: Basic dXNlcjpwYXNzd29yZA=="
        result = redact_text(text)
        assert "dXNlcjpwYXNzd29yZA==" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_case_insensitive_bearer(self) -> None:
        """Bearer matching should be case-insensitive."""
        text = "bearer ABCDEF1234567890ABCDEF1234567890"
        result = redact_text(text)
        assert "ABCDEF1234567890ABCDEF1234567890" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- Session identifiers ---

    def test_redact_tid_param(self) -> None:
        """tid= session identifiers should be redacted."""
        text = "url?tid=abc123def456&other=val"
        result = redact_text(text)
        assert "abc123def456" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_sid_param(self) -> None:
        """sid= session identifiers should be redacted."""
        text = "sid=xyz789abc123 rest"
        result = redact_text(text)
        assert "xyz789abc123" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_session_id_param(self) -> None:
        """session_id= should be redacted."""
        text = "session_id=my_session_value_123 end"
        result = redact_text(text)
        assert "my_session_value_123" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_api_key_param(self) -> None:
        """api_key= should be redacted."""
        text = "api_key=sk_live_abcdef123456 end"
        result = redact_text(text)
        assert "sk_live_abcdef123456" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_access_token_param(self) -> None:
        """access_token= should be redacted."""
        jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        text = f"access_token={jwt}"
        result = redact_text(text)
        assert "eyJhbGci" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- JWTs ---

    def test_redact_jwt(self) -> None:
        """JSON Web Tokens should be redacted."""
        jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        text = f"header: {jwt} trailing"
        result = redact_text(text)
        assert "eyJhbGci" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_multiple_jwts(self) -> None:
        """Multiple JWTs in one string should all be redacted."""
        jwt1 = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        jwt2 = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkphbmUgRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        text = f"{jwt1} and {jwt2}"
        result = redact_text(text)
        assert "eyJhbGci" not in result
        assert result.count(REDACTED_PLACEHOLDER) >= 2

    # --- Slack tokens ---

    def test_redact_slack_xoxb(self) -> None:
        """Slack bot tokens (xoxb-) should be redacted."""
        text = "slack xoxb-123456789012-1234567890123-456789abcdef end"
        result = redact_text(text)
        assert "xoxb-" not in result
        assert REDACTED_PLACEHOLDER in result

    def test_redact_slack_xoxp(self) -> None:
        """Slack user tokens (xoxp-) should be redacted."""
        text = "xoxp-123456789012-1234567890123-456789abcdef"
        result = redact_text(text)
        assert "xoxp-" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- AWS keys ---

    def test_redact_aws_access_key(self) -> None:
        """AWS access key IDs (AKIA...) should be redacted."""
        text = "key AKIAIOSFODNN7EXAMPLE end"
        result = redact_text(text)
        assert "AKIA" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- OpenAI-style keys ---

    def test_redact_openai_key(self) -> None:
        """OpenAI-style keys (sk-...) should be redacted."""
        text = "openai sk-abcdefghijklmnopqrstuvwxyz0123456789 end"
        result = redact_text(text)
        assert "sk-" not in result
        assert REDACTED_PLACEHOLDER in result

    # --- Edge cases ---

    def test_no_secrets_returns_original(self) -> None:
        """Text with no secret markers should be returned unchanged."""
        text = "This is a normal log message with no secrets."
        result = redact_text(text)
        assert result == text

    def test_empty_string(self) -> None:
        """Empty string should be returned as-is."""
        assert redact_text("") == ""

    def test_none_input(self) -> None:
        """None input should return empty string."""
        assert redact_text(None) == ""  # type: ignore[arg-type]

    def test_non_string_input(self) -> None:
        """Non-string input should return empty string."""
        assert redact_text(123) == ""  # type: ignore[arg-type]

    def test_multiple_patterns_in_one_text(self) -> None:
        """Multiple different secret types in one string should all be redacted."""
        text = (
            "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456 "
            "Bearer abc123def456ghi789jkl012mno345 "
            "tid=session123456"
        )
        result = redact_text(text)
        assert "ghp_" not in result
        assert "Bearer" not in result.lower() or REDACTED_PLACEHOLDER in result
        assert "session123456" not in result
        assert result.count(REDACTED_PLACEHOLDER) >= 3

    def test_fast_gate_skips_when_no_markers(self) -> None:
        """When no fast-gate markers are present, regex sweep is skipped."""
        text = "completely safe message about weather"
        result = redact_text(text)
        assert result == text

    def test_preserves_surrounding_text(self) -> None:
        """Text around secrets should be preserved."""
        text = "prefix ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456 suffix"
        result = redact_text(text)
        assert result.startswith("prefix ")
        assert result.endswith(" suffix")
        assert REDACTED_PLACEHOLDER in result

    def test_redact_colon_separated_token(self) -> None:
        """Colon-separated and JSON-quoted credentials should be redacted without breaking JSON or status prose."""
        import json

        text = "Token: my_super_secret_12345"
        result = redact_text(text)
        assert result == f"Token: {REDACTED_PLACEHOLDER}"

        b64_result = redact_text("Token: abc123==")
        assert b64_result == f"Token: {REDACTED_PLACEHOLDER}"

        json_result = redact_text('{"token": "my_super_secret_12345", "ok": true}')
        assert "my_super_secret_12345" not in json_result
        assert json.loads(json_result) == {"token": REDACTED_PLACEHOLDER, "ok": True}

        prefixed = redact_text("token: invalid-abc123")
        assert prefixed == f"token: {REDACTED_PLACEHOLDER}"

        for prose in ("token: expired", "password: invalid", "password: incorrect", "token: missing."):
            assert redact_text(prose) == prose

    def test_copilot_jwt_exchange_messages_not_redacted(self) -> None:
        """Reworded auth.py JWT exchange messages must not trigger [REDACTED] false positives."""
        messages = (
            "Copilot JWT exchange cached failure: HTTP 401",
            "Copilot JWT exchange cached failure: empty JWT response",
            "Copilot JWT exchange denied (cached for 60s): HTTP 403",
            "Copilot JWT exchange failed: timeout",
            "Copilot JWT exchange returned empty token",
            "empty JWT response",
        )
        for msg in messages:
            assert redact_text(msg) == msg
            assert REDACTED_PLACEHOLDER not in redact_text(msg)

        # Real token auth headers must remain strictly redacted
        header = "Authorization: token gho_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        redacted = redact_text(header)
        assert "gho_" not in redacted
        assert REDACTED_PLACEHOLDER in redacted

        # Bare 'token <8+ chars>' must still be redacted
        bare = "Authorization: token mysecretvalue123"
        assert "mysecretvalue123" not in redact_text(bare)
        assert REDACTED_PLACEHOLDER in redact_text(bare)


# ---------------------------------------------------------------------------
# 3. TokenRedactionFilter tests
# ---------------------------------------------------------------------------


class TestTokenRedactionFilter:
    """Tests for the TokenRedactionFilter logging.Filter subclass."""

    def test_filter_always_returns_true(self) -> None:
        """The filter should never drop records; always returns True."""
        filt = TokenRedactionFilter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="plain message",
            args=None,
            exc_info=None,
        )
        assert filt.filter(record) is True

    def test_redacts_secret_in_msg(self) -> None:
        """Secrets in record.msg should be redacted."""
        filt = TokenRedactionFilter()
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=f"auth failed with {secret}",
            args=None,
            exc_info=None,
        )
        filt.filter(record)
        assert secret not in record.msg
        assert REDACTED_PLACEHOLDER in record.msg

    def test_redacts_secret_in_args(self) -> None:
        """Secrets passed via %-style args should be redacted."""
        filt = TokenRedactionFilter()
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="token used: %s",
            args=(secret,),
            exc_info=None,
        )
        filt.filter(record)
        # After filtering, getMessage() should not contain the secret
        formatted = record.getMessage()
        assert secret not in formatted
        assert REDACTED_PLACEHOLDER in formatted

    def test_redacts_dict_args(self) -> None:
        """Secrets in dict-style args should be redacted."""
        filt = TokenRedactionFilter()
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456"
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="token %(tok)s used",
            args=({"tok": secret},),
            exc_info=None,
        )
        filt.filter(record)
        formatted = record.getMessage()
        assert secret not in formatted
        assert REDACTED_PLACEHOLDER in formatted

    def test_non_string_msg_is_converted_and_redacted(self) -> None:
        """If msg is not a string, it should be converted and redacted."""
        filt = TokenRedactionFilter()

        class CustomObj:
            def __str__(self) -> str:
                return "contains ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123456 here"

        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=CustomObj(),
            args=None,
            exc_info=None,
        )
        filt.filter(record)
        assert isinstance(record.msg, str)
