"""Phase 3 Android Web Push & Notification Inbox for AJA Remote Control.

Provides:
- Persistent EC P-256 VAPID keypair management (`DATA_DIR / "pwa_vapid.json"`)
  with env overrides (`AJA_VAPID_PUBLIC_KEY`, `AJA_VAPID_PRIVATE_KEY`,
  `AJA_VAPID_SUBJECT`). Private keys are NEVER logged or returned by any API.
- Atomic, thread-safe push subscription store (`DATA_DIR / "pwa_push_subscriptions.json"`).
- Bounded FIFO notification inbox store (`DATA_DIR / "pwa_notifications.json"`).
- `WebPushDispatcher` subscribed to AJA's `EventBus`, reusing
  `aja.presence.notifier`'s 10/min rate limit + 5-min dedup logic and sending
  Android-optimized pushes via `pywebpush.webpush_async(...)` over one reused
  `aiohttp.ClientSession` managed in FastAPI `lifespan`.
- Authenticated `/api/v1/push/*` and `/api/v1/notifications*` routes.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Literal, Optional
from urllib.parse import urlparse
import uuid

import aiohttp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from aja.presence.notifier import (
    DEDUP_WINDOW_SECONDS,
    MAX_NOTIFICATIONS_PER_MINUTE,
    NotificationRateLimiter,
)
from aja.runtime.event_bus import EVENTS, EventBus
from aja.runtime.event_bus import bus as default_bus
from aja.utils.redact import redact_secrets

logger = logging.getLogger(__name__)

DEFAULT_VAPID_SUBJECT = "mailto:admin@anixes.in"
MAX_PUSH_SUBSCRIPTIONS = 50
MAX_NOTIFICATIONS = 200
MAX_ENDPOINT_LENGTH = 2048
MAX_KEY_LENGTH = 512
MIN_P256DH_LENGTH = 16
MIN_AUTH_LENGTH = 12
WEB_PUSH_TIMEOUT_SECONDS = 10.0

PUSH_ICON_URL = "/icons/icon-192.png"
PUSH_BADGE_URL = "/icons/badge-96.png"
TTL_APPROVAL_SECONDS = 3600
TTL_DEFAULT_SECONDS = 86400

VAPID_FILE_NAME = "pwa_vapid.json"
SUBSCRIPTIONS_FILE_NAME = "pwa_push_subscriptions.json"
NOTIFICATIONS_FILE_NAME = "pwa_notifications.json"

SUBSCRIBED_EVENTS = (
    EVENTS.get("AWAITING_APPROVAL", "AWAITING_APPROVAL"),
    EVENTS.get("MISSION_COMPLETED", "MISSION_COMPLETED"),
    EVENTS.get("MISSION_RESULT", "MISSION_RESULT"),
    EVENTS.get("NODE_FAILED", "NODE_FAILED"),
    EVENTS.get("SWARM_FAILED", "SWARM_FAILED"),
    EVENTS.get("EXECUTION_ERROR", "EXECUTION_ERROR"),
)

_SAFE_B64_RE = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_NOTIFICATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class VapidConfigError(ValueError):
    """Raised when VAPID key configuration or persisted key file is invalid."""


class PushSubscriptionError(ValueError):
    """Raised when an incoming PushSubscription payload fails validation."""


# ---------------------------------------------------------------------------
# Encoding, validation, and atomic persistence helpers
# ---------------------------------------------------------------------------


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    cleaned = raw.strip()
    if not cleaned or not _SAFE_B64_RE.match(cleaned):
        raise ValueError("Invalid base64url string.")
    # Normalize standard base64 chars if supplied.
    normalized = cleaned.replace("+", "-").replace("/", "_")
    pad = "=" * (-len(normalized) % 4)
    return base64.urlsafe_b64decode(normalized + pad)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _is_push_enabled() -> bool:
    raw = (os.getenv("AJA_PUSH_ENABLED") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _validate_vapid_subject(raw: str) -> str:
    subject = (raw or "").strip() or DEFAULT_VAPID_SUBJECT
    if not (subject.startswith("mailto:") or subject.startswith("https://")):
        raise VapidConfigError("AJA_VAPID_SUBJECT must start with 'mailto:' or 'https://'.")
    if _CONTROL_CHAR_RE.search(subject):
        raise VapidConfigError("AJA_VAPID_SUBJECT contains invalid whitespace or control characters.")
    return subject


def _sanitize_text(raw: Any, *, max_len: int, default: str = "") -> str:
    if raw is None:
        return default
    text = redact_secrets(str(raw)).strip()
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text or default


def _sanitize_url(raw: Any, default: str = "/") -> str:
    url = str(raw or "").strip()
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return default
    if _CONTROL_CHAR_RE.search(url):
        return default
    return url[:256]


def _write_json_atomic(path: Path, payload: Any, *, restricted: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            with suppress(OSError):
                os.fsync(handle.fileno())
        if restricted:
            with suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        if restricted:
            with suppress(OSError):
                os.chmod(path, 0o600)
    except Exception:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path.name}.")
    return raw


def is_pywebpush_available() -> bool:
    """Return True if ``pywebpush`` is installed with async ``webpush_async`` support."""
    try:
        import pywebpush

        return callable(getattr(pywebpush, "webpush_async", None))
    except ImportError:
        return False


def _load_ec_private_key(raw: str) -> ec.EllipticCurvePrivateKey:
    value = raw.strip().replace("\\n", "\n")
    if not value:
        raise VapidConfigError("VAPID private key is empty.")
    if "BEGIN " in value:
        try:
            key = serialization.load_pem_private_key(value.encode("utf-8"), password=None)
        except Exception as exc:
            raise VapidConfigError("Invalid PEM VAPID private key.") from exc
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
            raise VapidConfigError("VAPID private key must be an EC P-256 key.")
        return key
    try:
        raw_bytes = _b64url_decode(value)
    except ValueError as exc:
        raise VapidConfigError("Invalid base64url VAPID private key.") from exc
    if len(raw_bytes) == 32:
        private_int = int.from_bytes(raw_bytes, "big")
        try:
            return ec.derive_private_key(private_int, ec.SECP256R1())
        except Exception as exc:
            raise VapidConfigError("Invalid EC P-256 scalar for VAPID private key.") from exc
    try:
        key = serialization.load_der_private_key(raw_bytes, password=None)
    except Exception as exc:
        raise VapidConfigError("Unsupported VAPID private key encoding.") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise VapidConfigError("VAPID private key must be an EC P-256 key.")
    return key


def _export_vapid_pair_from_private(key: ec.EllipticCurvePrivateKey) -> tuple[str, str]:
    priv_bytes = key.private_numbers().private_value.to_bytes(32, "big")
    pub_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_encode(pub_bytes), _b64url_encode(priv_bytes)


def _normalize_public_key(raw: str) -> str:
    value = raw.strip().replace("\\n", "\n")
    if "BEGIN " in value:
        try:
            pub = serialization.load_pem_public_key(value.encode("utf-8"))
        except Exception as exc:
            raise VapidConfigError("Invalid PEM VAPID public key.") from exc
        if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
            raise VapidConfigError("VAPID public key must be EC P-256.")
        return _b64url_encode(
            pub.public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
        )
    try:
        raw_bytes = _b64url_decode(value)
    except ValueError as exc:
        raise VapidConfigError("Invalid base64url VAPID public key.") from exc
    if len(raw_bytes) != 65 or raw_bytes[0] != 0x04:
        raise VapidConfigError("VAPID public key must be a 65-byte uncompressed EC P-256 point.")
    return _b64url_encode(raw_bytes)


def _generate_ec_vapid_pair() -> tuple[str, str]:
    """Generate an EC P-256 VAPID keypair using ``py_vapid`` if installed, else ``cryptography``."""
    try:
        from py_vapid import Vapid

        vapid = Vapid()
        vapid.generate_keys()
        if isinstance(vapid.private_key, ec.EllipticCurvePrivateKey):
            return _export_vapid_pair_from_private(vapid.private_key)
    except Exception:
        # Fall back cleanly to direct cryptography generation.
        pass
    private_key = ec.generate_private_key(ec.SECP256R1())
    return _export_vapid_pair_from_private(private_key)


# ---------------------------------------------------------------------------
# VAPID keypair store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VapidKeyPair:
    """Immutable VAPID keypair whose ``repr`` never reveals ``private_key``."""

    public_key: str
    private_key: str
    subject: str
    source: Literal["env", "file", "generated"]

    def __repr__(self) -> str:
        return (
            f"VapidKeyPair(public_key={self.public_key[:12]}..., "
            f"private_key='***', subject={self.subject!r}, source={self.source!r})"
        )

    def public_info(self) -> dict[str, str]:
        return {
            "public_key": self.public_key,
            "subject": self.subject,
            "source": self.source,
        }


class VapidKeyStore:
    """Thread-safe persistent VAPID keypair store with env overrides."""

    def __init__(self, data_dir_provider: Callable[[], Path]) -> None:
        self._data_dir_provider = data_dir_provider
        self._lock = threading.RLock()
        self._cached_key: tuple[Any, VapidKeyPair] | None = None

    @property
    def path(self) -> Path:
        return Path(self._data_dir_provider()) / VAPID_FILE_NAME

    def get_keys(self) -> VapidKeyPair:
        env_pub = (os.getenv("AJA_VAPID_PUBLIC_KEY") or "").strip()
        env_priv = (os.getenv("AJA_VAPID_PRIVATE_KEY") or "").strip()
        env_sub = (os.getenv("AJA_VAPID_SUBJECT") or "").strip()
        file_path = self.path

        with self._lock:
            # Env override takes precedence without overwriting disk state.
            if env_priv or env_pub:
                if env_pub and not env_priv:
                    raise VapidConfigError(
                        "AJA_VAPID_PUBLIC_KEY is set without AJA_VAPID_PRIVATE_KEY."
                    )
                subject = _validate_vapid_subject(env_sub or DEFAULT_VAPID_SUBJECT)
                cache_token = ("env", env_pub, env_priv, subject)
                if self._cached_key and self._cached_key[0] == cache_token:
                    return self._cached_key[1]

                priv_obj = _load_ec_private_key(env_priv)
                derived_pub, norm_priv = _export_vapid_pair_from_private(priv_obj)
                if env_pub:
                    norm_pub = _normalize_public_key(env_pub)
                    if norm_pub != derived_pub:
                        raise VapidConfigError(
                            "AJA_VAPID_PUBLIC_KEY does not match AJA_VAPID_PRIVATE_KEY."
                        )
                else:
                    norm_pub = derived_pub
                pair = VapidKeyPair(
                    public_key=norm_pub,
                    private_key=norm_priv,
                    subject=subject,
                    source="env",
                )
                self._cached_key = (cache_token, pair)
                return pair

            # Persisted key file on disk (never auto-rotated on corruption).
            if file_path.is_file():
                try:
                    stat = file_path.stat()
                    cache_token = ("file", str(file_path), stat.st_mtime_ns, stat.st_size, env_sub)
                except OSError:
                    cache_token = None
                if cache_token and self._cached_key and self._cached_key[0] == cache_token:
                    return self._cached_key[1]
                try:
                    raw = _read_json_dict(file_path)
                except Exception as exc:
                    raise VapidConfigError(
                        f"Failed to parse VAPID key file ({file_path.name})."
                    ) from exc
                if not raw or not raw.get("private_key") or not raw.get("public_key"):
                    raise VapidConfigError(
                        f"VAPID key file ({file_path.name}) is missing required key fields."
                    )
                priv_obj = _load_ec_private_key(str(raw["private_key"]))
                derived_pub, norm_priv = _export_vapid_pair_from_private(priv_obj)
                norm_pub = _normalize_public_key(str(raw["public_key"]))
                if norm_pub != derived_pub:
                    raise VapidConfigError(
                        f"VAPID key file ({file_path.name}) contains a mismatched keypair."
                    )
                subject = _validate_vapid_subject(
                    env_sub or str(raw.get("subject") or DEFAULT_VAPID_SUBJECT)
                )
                pair = VapidKeyPair(
                    public_key=norm_pub,
                    private_key=norm_priv,
                    subject=subject,
                    source="file",
                )
                if cache_token:
                    self._cached_key = (cache_token, pair)
                return pair

            # First use: generate and persist atomically with restricted perms.
            subject = _validate_vapid_subject(env_sub or DEFAULT_VAPID_SUBJECT)
            pub_key, priv_key = _generate_ec_vapid_pair()
            record = {
                "version": 1,
                "public_key": pub_key,
                "private_key": priv_key,
                "subject": subject,
                "created_at": _utc_now_iso(),
            }
            _write_json_atomic(file_path, record, restricted=True)
            logger.info("Generated and persisted new VAPID keypair at %s", file_path)
            pair = VapidKeyPair(
                public_key=pub_key,
                private_key=priv_key,
                subject=subject,
                source="generated",
            )
            with suppress(OSError):
                stat = file_path.stat()
                self._cached_key = (
                    ("file", str(file_path), stat.st_mtime_ns, stat.st_size, env_sub),
                    pair,
                )
            return pair


# ---------------------------------------------------------------------------
# Push subscription store
# ---------------------------------------------------------------------------


def validate_push_subscription(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an Android Chrome ``PushSubscription`` JSON object."""
    if not isinstance(raw, dict):
        raise PushSubscriptionError("Subscription payload must be an object.")

    endpoint = str(raw.get("endpoint") or "").strip()
    if not endpoint:
        raise PushSubscriptionError("Subscription endpoint is required.")
    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        raise PushSubscriptionError("Subscription endpoint is too long.")
    if _CONTROL_CHAR_RE.search(endpoint):
        raise PushSubscriptionError("Subscription endpoint contains invalid characters.")

    parsed = urlparse(endpoint)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise PushSubscriptionError("Subscription endpoint must be a valid HTTPS URL.")
    if parsed.username or parsed.password:
        raise PushSubscriptionError("Subscription endpoint must not contain credentials.")

    keys = raw.get("keys")
    if not isinstance(keys, dict):
        raise PushSubscriptionError("Subscription keys object is required.")

    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not (MIN_P256DH_LENGTH <= len(p256dh) <= MAX_KEY_LENGTH) or not _SAFE_B64_RE.match(p256dh):
        raise PushSubscriptionError("Subscription keys.p256dh is missing or invalid.")
    if not (MIN_AUTH_LENGTH <= len(auth) <= 128) or not _SAFE_B64_RE.match(auth):
        raise PushSubscriptionError("Subscription keys.auth is missing or invalid.")

    expiration_raw = raw.get("expirationTime", raw.get("expiration_time"))
    expiration_time: float | None = None
    if expiration_raw is not None:
        if isinstance(expiration_raw, bool) or not isinstance(expiration_raw, (int, float)):
            raise PushSubscriptionError("expirationTime must be a number or null.")
        expiration_time = float(expiration_raw)

    user_agent = _sanitize_text(raw.get("user_agent") or raw.get("userAgent"), max_len=256)
    device_label = _sanitize_text(raw.get("device_label") or raw.get("deviceLabel"), max_len=80)

    return {
        "endpoint": endpoint,
        "expirationTime": expiration_time,
        "keys": {
            "p256dh": p256dh,
            "auth": auth,
        },
        "user_agent": user_agent,
        "device_label": device_label,
    }


class PushSubscriptionStore:
    """Thread-safe atomic store for Web Push subscriptions."""

    def __init__(
        self,
        data_dir_provider: Callable[[], Path],
        *,
        max_subscriptions: int = MAX_PUSH_SUBSCRIPTIONS,
    ) -> None:
        self._data_dir_provider = data_dir_provider
        self._max_subscriptions = max(1, int(max_subscriptions))
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return Path(self._data_dir_provider()) / SUBSCRIPTIONS_FILE_NAME

    def _load_unlocked(self) -> list[dict[str, Any]]:
        try:
            data = _read_json_dict(self.path)
        except Exception as exc:
            logger.warning("Failed to load %s (%s); starting empty.", self.path.name, exc.__class__.__name__)
            return []
        if not data:
            return []
        subs = data.get("subscriptions")
        if not isinstance(subs, list):
            return []
        out: list[dict[str, Any]] = []
        for item in subs:
            if isinstance(item, dict) and item.get("endpoint") and isinstance(item.get("keys"), dict):
                out.append(dict(item))
        return out

    def _save_unlocked(self, subs: list[dict[str, Any]]) -> None:
        _write_json_atomic(
            self.path,
            {"version": 1, "subscriptions": subs},
            restricted=True,
        )

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item, keys=dict(item["keys"])) for item in self._load_unlocked()]

    def count(self) -> int:
        with self._lock:
            return len(self._load_unlocked())

    def upsert(self, raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        normalized = validate_push_subscription(raw)
        now = _utc_now_iso()
        with self._lock:
            subs = self._load_unlocked()
            existing_idx = next(
                (i for i, item in enumerate(subs) if item.get("endpoint") == normalized["endpoint"]),
                None,
            )
            if existing_idx is not None:
                prev = subs[existing_idx]
                record = {
                    **normalized,
                    "id": str(prev.get("id") or f"sub-{uuid.uuid4().hex[:12]}"),
                    "created_at": str(prev.get("created_at") or now),
                    "updated_at": now,
                }
                subs[existing_idx] = record
                created = False
            else:
                record = {
                    **normalized,
                    "id": f"sub-{uuid.uuid4().hex[:12]}",
                    "created_at": now,
                    "updated_at": now,
                }
                subs.append(record)
                created = True
                if len(subs) > self._max_subscriptions:
                    # Evict oldest updated entries first.
                    subs.sort(key=lambda s: str(s.get("updated_at") or s.get("created_at") or ""))
                    subs = subs[-self._max_subscriptions :]
            self._save_unlocked(subs)
            return dict(record, keys=dict(record["keys"])), created

    def delete(self, endpoint: str) -> bool:
        target = str(endpoint or "").strip()
        if not target:
            return False
        with self._lock:
            subs = self._load_unlocked()
            remaining = [item for item in subs if item.get("endpoint") != target]
            if len(remaining) == len(subs):
                return False
            self._save_unlocked(remaining)
            return True

    def delete_many(self, endpoints: Iterable[str]) -> int:
        targets = {str(ep).strip() for ep in endpoints if str(ep).strip()}
        if not targets:
            return 0
        with self._lock:
            subs = self._load_unlocked()
            remaining = [item for item in subs if item.get("endpoint") not in targets]
            removed = len(subs) - len(remaining)
            if removed > 0:
                self._save_unlocked(remaining)
            return removed


# ---------------------------------------------------------------------------
# Notification inbox store
# ---------------------------------------------------------------------------


class NotificationInboxStore:
    """Thread-safe bounded FIFO store for operator notification inbox items."""

    def __init__(
        self,
        data_dir_provider: Callable[[], Path],
        *,
        max_items: int = MAX_NOTIFICATIONS,
    ) -> None:
        self._data_dir_provider = data_dir_provider
        self._max_items = max(1, int(max_items))
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return Path(self._data_dir_provider()) / NOTIFICATIONS_FILE_NAME

    def _load_unlocked(self) -> list[dict[str, Any]]:
        try:
            data = _read_json_dict(self.path)
        except Exception as exc:
            logger.warning("Failed to load %s (%s); starting empty.", self.path.name, exc.__class__.__name__)
            return []
        if not data:
            return []
        items = data.get("items")
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, dict) and item.get("id")]

    def _save_unlocked(self, items: list[dict[str, Any]]) -> None:
        bounded = items[-self._max_items :]
        _write_json_atomic(self.path, {"version": 1, "items": bounded}, restricted=False)

    def add(
        self,
        *,
        title: str,
        body: str,
        kind: str = "info",
        url: str = "/",
        tag: str = "",
        read: bool = False,
    ) -> dict[str, Any]:
        clean_kind = _sanitize_text(kind, max_len=32, default="info").lower()
        clean_title = _sanitize_text(title, max_len=160, default="AJA Notification")
        clean_body = _sanitize_text(body, max_len=600, default="")
        clean_url = _sanitize_url(url, default="/")
        clean_tag = _sanitize_text(tag, max_len=120, default=f"aja-{clean_kind}")
        item = {
            "id": f"notif-{uuid.uuid4().hex[:12]}",
            "title": clean_title,
            "body": clean_body,
            "kind": clean_kind,
            "url": clean_url,
            "created_at": _utc_now_iso(),
            "read": bool(read),
            "tag": clean_tag,
        }
        with self._lock:
            items = self._load_unlocked()
            items.append(item)
            self._save_unlocked(items)
        return dict(item)

    def list(self, *, limit: int = 50, unread_only: bool = False) -> dict[str, Any]:
        bounded_limit = max(1, min(int(limit), self._max_items))
        with self._lock:
            items = self._load_unlocked()
            unread_count = sum(1 for item in items if not item.get("read"))
            filtered = [item for item in reversed(items) if (not unread_only or not item.get("read"))]
            return {
                "notifications": [dict(item) for item in filtered[:bounded_limit]],
                "unread_count": unread_count,
                "total": len(items),
            }

    def unread_count(self) -> int:
        with self._lock:
            return sum(1 for item in self._load_unlocked() if not item.get("read"))

    def mark_read(self, notification_id: str) -> dict[str, Any] | None:
        clean_id = str(notification_id or "").strip()
        if not clean_id or not _NOTIFICATION_ID_RE.match(clean_id):
            return None
        with self._lock:
            items = self._load_unlocked()
            for item in items:
                if item.get("id") == clean_id:
                    if not item.get("read"):
                        item["read"] = True
                        self._save_unlocked(items)
                    return dict(item)
            return None

    def mark_all_read(self) -> int:
        with self._lock:
            items = self._load_unlocked()
            updated = 0
            for item in items:
                if not item.get("read"):
                    item["read"] = True
                    updated += 1
            if updated > 0:
                self._save_unlocked(items)
            return updated


# ---------------------------------------------------------------------------
# Event mapping + Web Push dispatcher
# ---------------------------------------------------------------------------


def _get_field(payload: Any, *names: str) -> Any:
    if isinstance(payload, dict):
        for name in names:
            val = payload.get(name)
            if val is not None and str(val).strip():
                return val
        return None
    if payload is None or isinstance(payload, (str, bytes, int, float, bool)):
        return None
    for name in names:
        val = getattr(payload, name, None)
        if val is not None and str(val).strip():
            return val
    return None


def _extract_event_message(payload: Any) -> str:
    if isinstance(payload, dict):
        val = _get_field(payload, "message", "error", "reason", "report", "goal", "summary")
        return str(val).strip() if val is not None else ""
    if payload is None:
        return ""
    if isinstance(payload, (str, bytes, int, float, bool)):
        return str(payload).strip()
    val = _get_field(payload, "message", "error", "reason", "report", "goal", "summary")
    if val is not None:
        return str(val).strip()
    return str(payload).strip()


def map_event_to_notification(event_type: str, payload: Any) -> dict[str, Any] | None:
    """Map an AJA ``EventBus`` event into a Web Push / inbox descriptor."""
    data = payload if isinstance(payload, dict) else {}
    message = _extract_event_message(payload)

    if event_type == EVENTS.get("AWAITING_APPROVAL", "AWAITING_APPROVAL"):
        mission_id = str(_get_field(payload, "mission_id", "approval_id") or "pending").strip()
        return {
            "title": "Approval required",
            "body": message or f"Action awaiting operator approval ({mission_id}).",
            "kind": "approval",
            "url": "/approvals",
            "tag": f"aja-approval-{mission_id}",
            "ttl": TTL_APPROVAL_SECONDS,
            "urgency": "high",
            "actions": [
                {"action": "review", "title": "Review"},
                {"action": "dismiss", "title": "Dismiss"},
            ],
        }

    if event_type in (
        EVENTS.get("MISSION_COMPLETED", "MISSION_COMPLETED"),
        EVENTS.get("MISSION_RESULT", "MISSION_RESULT"),
    ):
        job_id = str(_get_field(payload, "job_id", "mission_id") or "").strip()
        lowered = message.lower()
        if "reminder:" in lowered or data.get("reminder"):
            clean_body = re.sub(r"^[^\w]*reminder:\s*", "", message, flags=re.IGNORECASE).strip()
            return {
                "title": "Reminder",
                "body": clean_body or message or "Scheduled reminder.",
                "kind": "reminder",
                "url": "/schedule",
                "tag": f"aja-reminder-{job_id or 'due'}",
                "ttl": TTL_DEFAULT_SECONDS,
                "urgency": "high",
                "actions": [{"action": "open", "title": "Open Schedule"}],
            }
        if "briefing" in lowered or data.get("briefing"):
            return {
                "title": "Daily briefing",
                "body": message or "Your briefing is ready.",
                "kind": "briefing",
                "url": "/schedule",
                "tag": f"aja-briefing-{job_id or 'latest'}",
                "ttl": TTL_DEFAULT_SECONDS,
                "urgency": "high",
                "actions": [{"action": "open", "title": "Read"}],
            }
        if not message:
            return None
        return {
            "title": "Mission completed",
            "body": message,
            "kind": "mission",
            "url": "/approvals",
            "tag": f"aja-mission-{job_id or 'done'}",
            "ttl": TTL_DEFAULT_SECONDS,
            "urgency": "normal",
            "actions": [{"action": "open", "title": "View Run"}],
        }

    if event_type in (
        EVENTS.get("NODE_FAILED", "NODE_FAILED"),
        EVENTS.get("SWARM_FAILED", "SWARM_FAILED"),
        EVENTS.get("EXECUTION_ERROR", "EXECUTION_ERROR"),
    ):
        ref = str(
            _get_field(payload, "node_id", "id", "mission_id", "execution_id") or "run"
        ).strip()
        node_body = message or f"Failure reported for {ref}."
        if ref != "run" and not isinstance(payload, dict) and message and ref not in message:
            node_body = f"{ref}: {message}"
        return {
            "title": "Execution failed",
            "body": node_body,
            "kind": "error",
            "url": "/approvals",
            "tag": f"aja-error-{ref}",
            "ttl": TTL_APPROVAL_SECONDS,
            "urgency": "high",
            "actions": [{"action": "open", "title": "Inspect"}],
        }

    return None


def _extract_status_code(exc: BaseException) -> int | None:
    direct = getattr(exc, "status_code", None)
    if isinstance(direct, int):
        return direct
    resp = getattr(exc, "response", None)
    if resp is not None:
        for attr in ("status", "status_code"):
            val = getattr(resp, attr, None)
            if isinstance(val, int):
                return val
    return None


class WebPushDispatcher:
    """Async Web Push dispatcher + notification inbox writer subscribed to ``EventBus``."""

    def __init__(
        self,
        data_dir_provider: Callable[[], Path],
        *,
        rate_limiter: NotificationRateLimiter | None = None,
        webpush_sender: Callable[..., Awaitable[Any]] | None = None,
        push_available_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.vapid_store = VapidKeyStore(data_dir_provider)
        self.subscriptions = PushSubscriptionStore(data_dir_provider)
        self.inbox = NotificationInboxStore(data_dir_provider)
        self.rate_limiter = rate_limiter or NotificationRateLimiter(
            max_per_minute=MAX_NOTIFICATIONS_PER_MINUTE,
            dedup_window_seconds=DEDUP_WINDOW_SECONDS,
        )
        self._webpush_sender = webpush_sender
        self._push_available_fn = push_available_fn
        self._session: aiohttp.ClientSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._subscribed_bus: EventBus | None = None
        self._handlers: list[tuple[str, Callable[[Any], None]]] = []

    def is_enabled(self) -> bool:
        return _is_push_enabled()

    def is_push_available(self) -> bool:
        if self._webpush_sender is not None:
            return True
        if self._push_available_fn is not None:
            return bool(self._push_available_fn())
        return is_pywebpush_available()

    def get_public_status(self) -> dict[str, Any]:
        enabled = self.is_enabled()
        push_available = self.is_push_available()
        sub_count = self.subscriptions.count()
        status: dict[str, Any] = {
            "enabled": enabled,
            "push_available": push_available,
            "public_key": None,
            "subject": DEFAULT_VAPID_SUBJECT,
            "subscription_count": sub_count,
        }
        if not enabled:
            status["reason"] = "disabled_by_env"
            return status
        try:
            keys = self.vapid_store.get_keys()
            status["public_key"] = keys.public_key
            status["subject"] = keys.subject
        except VapidConfigError as exc:
            logger.error("VAPID configuration error: %s", exc)
            status["error"] = str(exc)
            status["push_available"] = False
        return status

    async def start(self, *, subscribe_bus: EventBus | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        if self.is_push_available() and (self._session is None or self._session.closed):
            timeout = aiohttp.ClientTimeout(total=WEB_PUSH_TIMEOUT_SECONDS)
            self._session = aiohttp.ClientSession(timeout=timeout)
        if subscribe_bus is not None:
            self.subscribe_to_bus(subscribe_bus)

    async def close(self) -> None:
        self.unsubscribe_from_bus()
        pending = list(self._tasks)
        self._tasks.clear()
        for task in pending:
            task.cancel()
        for task in pending:
            with suppress(asyncio.CancelledError, Exception):
                await task
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._loop = None

    def subscribe_to_bus(self, target_bus: EventBus | None = None) -> None:
        bus = target_bus if target_bus is not None else default_bus
        if self._subscribed_bus is bus and self._handlers:
            return
        self.unsubscribe_from_bus()
        self._subscribed_bus = bus
        for event_type in SUBSCRIBED_EVENTS:
            def _make_handler(etype: str) -> Callable[[Any], None]:
                def _handler(payload: Any) -> None:
                    self.handle_event(etype, payload)
                return _handler

            handler = _make_handler(event_type)
            bus.subscribe_once(event_type, handler, key=f"web_push:{event_type}:{id(handler)}")
            self._handlers.append((event_type, handler))

    def unsubscribe_from_bus(self) -> None:
        if self._subscribed_bus is not None:
            for event_type, handler in self._handlers:
                self._subscribed_bus.unsubscribe(event_type, handler)
        self._handlers.clear()
        self._subscribed_bus = None

    def _resolve_sender(self) -> tuple[Callable[..., Awaitable[Any]] | None, tuple[type[BaseException], ...]]:
        if self._webpush_sender is not None:
            try:
                from pywebpush import WebPushException

                return self._webpush_sender, (WebPushException,)
            except ImportError:
                return self._webpush_sender, ()
        try:
            from pywebpush import WebPushException, webpush_async

            if callable(webpush_async):
                return webpush_async, (WebPushException,)
        except ImportError:
            return None, ()
        return None, ()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=WEB_PUSH_TIMEOUT_SECONDS)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def dispatch_notification(
        self,
        *,
        event_type: str,
        title: str,
        body: str,
        kind: str = "info",
        url: str = "/",
        tag: str = "",
        ttl: int = TTL_DEFAULT_SECONDS,
        urgency: str = "high",
        actions: list[dict[str, str]] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Record inbox item and asynchronously send Web Push to all subscriptions."""
        if not force and not self.rate_limiter.allow(event_type, f"{title}\n{body}"):
            return {
                "notification": None,
                "push_available": self.is_push_available(),
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "pruned": 0,
                "skipped_reason": "rate_limited_or_duplicate",
            }

        item = await asyncio.to_thread(
            self.inbox.add,
            title=title,
            body=body,
            kind=kind,
            url=url,
            tag=tag,
        )

        if not self.is_enabled():
            return {
                "notification": item,
                "push_available": self.is_push_available(),
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "pruned": 0,
                "skipped_reason": "disabled",
            }

        sender, wp_exc_types = self._resolve_sender()
        if sender is None:
            return {
                "notification": item,
                "push_available": False,
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "pruned": 0,
                "skipped_reason": "pywebpush_not_installed",
            }

        try:
            vapid = await asyncio.to_thread(self.vapid_store.get_keys)
        except VapidConfigError as exc:
            logger.error("Cannot dispatch Web Push: %s", exc)
            return {
                "notification": item,
                "push_available": False,
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "pruned": 0,
                "skipped_reason": "vapid_config_error",
            }

        subs = await asyncio.to_thread(self.subscriptions.list)
        if not subs:
            return {
                "notification": item,
                "push_available": True,
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "pruned": 0,
                "skipped_reason": "no_subscriptions",
            }

        payload_dict: dict[str, Any] = {
            "title": item["title"],
            "body": item["body"],
            "icon": PUSH_ICON_URL,
            "badge": PUSH_BADGE_URL,
            "tag": item["tag"],
            "url": item["url"],
            "kind": item["kind"],
            "notification_id": item["id"],
            "renotify": True,
        }
        if actions:
            payload_dict["actions"] = actions
        payload_json = json.dumps(payload_dict, ensure_ascii=False)

        safe_ttl = max(0, min(int(ttl), 604800))
        safe_urgency = urgency if urgency in ("very-low", "low", "normal", "high") else "high"
        headers = {"Urgency": safe_urgency}
        session = await self._ensure_session()

        sent = 0
        failed = 0
        stale_endpoints: list[str] = []

        for sub in subs:
            endpoint = str(sub.get("endpoint") or "")
            sub_info = {
                "endpoint": endpoint,
                "keys": {
                    "p256dh": sub["keys"]["p256dh"],
                    "auth": sub["keys"]["auth"],
                },
            }
            try:
                response = await sender(
                    subscription_info=sub_info,
                    data=payload_json,
                    vapid_private_key=vapid.private_key,
                    # Fresh dict per call because pywebpush mutates vapid_claims in place.
                    vapid_claims={"sub": vapid.subject},
                    ttl=safe_ttl,
                    headers=headers,
                    timeout=WEB_PUSH_TIMEOUT_SECONDS,
                    aiohttp_session=session,
                )
                release = getattr(response, "release", None)
                if callable(release):
                    with suppress(Exception):
                        res_out = release()
                        if asyncio.iscoroutine(res_out):
                            await res_out
                sent += 1
            except Exception as exc:
                status_code = _extract_status_code(exc)
                is_wp_exc = bool(wp_exc_types and isinstance(exc, wp_exc_types))
                if status_code in (404, 410):
                    stale_endpoints.append(endpoint)
                    logger.info(
                        "Pruning stale Web Push subscription (HTTP %s, host=%s)",
                        status_code,
                        urlparse(endpoint).hostname or "unknown",
                    )
                else:
                    logger.warning(
                        "Web Push send failed (status=%s, wp=%s, err=%s)",
                        status_code,
                        is_wp_exc,
                        exc.__class__.__name__,
                    )
                failed += 1

        pruned = 0
        if stale_endpoints:
            pruned = await asyncio.to_thread(self.subscriptions.delete_many, stale_endpoints)

        return {
            "notification": item,
            "push_available": True,
            "attempted": len(subs),
            "sent": sent,
            "failed": failed,
            "pruned": pruned,
        }

    def handle_event(self, event_type: str, payload: Any) -> None:
        """Synchronous EventBus entry point; never blocks caller threads."""
        spec = map_event_to_notification(event_type, payload)
        if spec is None:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            def _schedule() -> None:
                task = loop.create_task(
                    self.dispatch_notification(
                        event_type=event_type,
                        title=spec["title"],
                        body=spec["body"],
                        kind=spec["kind"],
                        url=spec["url"],
                        tag=spec["tag"],
                        ttl=spec["ttl"],
                        urgency=spec["urgency"],
                        actions=spec.get("actions"),
                    ),
                    name=f"aja-webpush-{event_type}",
                )
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

            try:
                loop.call_soon_threadsafe(_schedule)
                return
            except RuntimeError:
                pass

        # Fallback when no event loop is attached: keep inbox updated honestly.
        if self.rate_limiter.allow(event_type, f"{spec['title']}\n{spec['body']}"):
            self.inbox.add(
                title=spec["title"],
                body=spec["body"],
                kind=spec["kind"],
                url=spec["url"],
                tag=spec["tag"],
            )


# ---------------------------------------------------------------------------
# FastAPI request schemas & route registration
# ---------------------------------------------------------------------------


class PushSubscriptionKeys(BaseModel):
    p256dh: str = Field(..., min_length=MIN_P256DH_LENGTH, max_length=MAX_KEY_LENGTH)
    auth: str = Field(..., min_length=MIN_AUTH_LENGTH, max_length=128)


class PushSubscriptionPayload(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=MAX_ENDPOINT_LENGTH)
    expirationTime: float | None = None
    keys: PushSubscriptionKeys
    user_agent: str | None = Field(default=None, max_length=256)
    device_label: str | None = Field(default=None, max_length=80)


class DeletePushSubscriptionPayload(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=MAX_ENDPOINT_LENGTH)


class TestPushPayload(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=320)
    url: str | None = Field(default="/approvals", max_length=200)


def register_pwa_push_routes(
    app: FastAPI,
    *,
    verify_token_dep: Callable[..., Any],
    dispatcher: WebPushDispatcher,
) -> None:
    """Register authenticated Phase 3 Web Push & Notification Inbox routes."""
    app.state.push_dispatcher = dispatcher

    def _get_dispatcher() -> WebPushDispatcher:
        return getattr(app.state, "push_dispatcher", dispatcher)

    @app.get("/api/v1/push/vapid-key", dependencies=[Depends(verify_token_dep)])
    async def get_vapid_key():
        disp = _get_dispatcher()
        return await asyncio.to_thread(disp.get_public_status)

    @app.post("/api/v1/push/subscriptions", dependencies=[Depends(verify_token_dep)])
    async def register_push_subscription(payload: PushSubscriptionPayload, request: Request):
        disp = _get_dispatcher()
        raw = payload.model_dump()
        if not raw.get("user_agent"):
            raw["user_agent"] = request.headers.get("user-agent", "")[:256]
        try:
            record, created = await asyncio.to_thread(disp.subscriptions.upsert, raw)
        except PushSubscriptionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sub_count = await asyncio.to_thread(disp.subscriptions.count)
        return {
            "ok": True,
            "id": record["id"],
            "created": created,
            "endpoint_host": urlparse(record["endpoint"]).hostname or "",
            "subscription_count": sub_count,
        }

    @app.delete("/api/v1/push/subscriptions", dependencies=[Depends(verify_token_dep)])
    async def delete_push_subscription(
        request: Request,
        endpoint: str | None = Query(default=None, max_length=MAX_ENDPOINT_LENGTH),
    ):
        target = (endpoint or "").strip()
        if not target:
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                try:
                    parsed = json.loads(raw_body)
                except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
                    raise HTTPException(status_code=400, detail="Invalid JSON body.") from exc
                if not isinstance(parsed, dict):
                    raise HTTPException(status_code=400, detail="JSON body must be an object.")
                target = str(parsed.get("endpoint") or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="endpoint is required.")
        disp = _get_dispatcher()
        deleted = await asyncio.to_thread(disp.subscriptions.delete, target)
        sub_count = await asyncio.to_thread(disp.subscriptions.count)
        return {"ok": True, "deleted": deleted, "subscription_count": sub_count}

    @app.post("/api/v1/push/test", dependencies=[Depends(verify_token_dep)])
    async def send_test_push(payload: TestPushPayload | None = None):
        disp = _get_dispatcher()
        body_payload = payload or TestPushPayload()
        result = await disp.dispatch_notification(
            event_type="TEST_PUSH",
            title=body_payload.title or "AJA test notification",
            body=body_payload.body or "Web Push is connected on this device.",
            kind="test",
            url=body_payload.url or "/approvals",
            tag="aja-push-test",
            ttl=TTL_APPROVAL_SECONDS,
            urgency="high",
            actions=[{"action": "open", "title": "Open AJA"}],
            force=True,
        )
        return {
            "ok": True,
            "notification": result["notification"],
            "delivery": {
                "push_available": result["push_available"],
                "attempted": result["attempted"],
                "sent": result["sent"],
                "failed": result["failed"],
                "pruned": result["pruned"],
                **({"skipped_reason": result["skipped_reason"]} if "skipped_reason" in result else {}),
            },
        }

    @app.get("/api/v1/notifications", dependencies=[Depends(verify_token_dep)])
    async def list_notifications(
        limit: int = Query(default=50, ge=1, le=MAX_NOTIFICATIONS),
        unread_only: bool = Query(default=False),
    ):
        disp = _get_dispatcher()
        return await asyncio.to_thread(disp.inbox.list, limit=limit, unread_only=unread_only)

    @app.post("/api/v1/notifications/read-all", dependencies=[Depends(verify_token_dep)])
    async def mark_all_notifications_read():
        disp = _get_dispatcher()
        updated = await asyncio.to_thread(disp.inbox.mark_all_read)
        unread_count = await asyncio.to_thread(disp.inbox.unread_count)
        return {"ok": True, "updated_count": updated, "unread_count": unread_count}

    @app.post("/api/v1/notifications/{notification_id}/read", dependencies=[Depends(verify_token_dep)])
    async def mark_notification_read(notification_id: str):
        disp = _get_dispatcher()
        updated = await asyncio.to_thread(disp.inbox.mark_read, notification_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="Notification not found.")
        unread_count = await asyncio.to_thread(disp.inbox.unread_count)
        return {"ok": True, "notification": updated, "unread_count": unread_count}
