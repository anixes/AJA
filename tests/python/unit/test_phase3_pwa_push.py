"""Phase 3 tests for Web Push (VAPID, subscriptions, dispatcher), Notification Inbox,
and /api/v1/push/* + /api/v1/notifications* routes.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from aja.api.push import (
    DEFAULT_VAPID_SUBJECT,
    MAX_NOTIFICATIONS,
    PUSH_BADGE_URL,
    PUSH_ICON_URL,
    TTL_APPROVAL_SECONDS,
    NotificationInboxStore,
    PushSubscriptionError,
    PushSubscriptionStore,
    VapidConfigError,
    VapidKeyStore,
    WebPushDispatcher,
    _b64url_encode,
    register_pwa_push_routes,
    validate_push_subscription,
)
from aja.presence.notifier import NotificationRateLimiter
from aja.runtime.event_bus import EVENTS, EventBus


def _sample_sub(endpoint: str = "https://fcm.googleapis.com/fcm/send/abc123", **extra):
    base = {
        "endpoint": endpoint,
        "expirationTime": None,
        "keys": {
            "p256dh": "BOr6kL8sV0Q1w2e3r4t5y6u7i8o9p0a1s2d3f4g5h6j7k8l9z0x1c2v3b4n5m6q7w8e9r0",
            "auth": "k8J3mN9pQ2rS5tU8vW1xYw",
        },
    }
    base.update(extra)
    return base


class _FakeWebPushError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _make_vapid_env_pair() -> tuple[str, str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    priv_b64 = _b64url_encode(key.private_numbers().private_value.to_bytes(32, "big"))
    pub_b64 = _b64url_encode(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
    )
    priv_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pub_b64, priv_b64, priv_pem


# ---------------------------------------------------------------------------
# VAPID keypair generation, persistence, env override & redaction
# ---------------------------------------------------------------------------


def test_vapid_generates_persists_and_reuses_without_rotation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AJA_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AJA_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("AJA_VAPID_SUBJECT", raising=False)

    store = VapidKeyStore(lambda: tmp_path)
    first = store.get_keys()
    assert first.source == "generated"
    assert first.subject == DEFAULT_VAPID_SUBJECT
    assert len(first.public_key) == 87  # 65-byte uncompressed P-256 point, b64url no pad
    assert first.private_key not in repr(first)
    assert "***" in repr(first)
    assert "private_key" not in first.public_info()

    vapid_file = tmp_path / "pwa_vapid.json"
    assert vapid_file.is_file()
    raw = json.loads(vapid_file.read_text(encoding="utf-8"))
    assert raw["public_key"] == first.public_key
    assert raw["private_key"] == first.private_key

    # Fresh store instance must load the exact same keypair (no rotation!).
    store2 = VapidKeyStore(lambda: tmp_path)
    second = store2.get_keys()
    assert second.source == "file"
    assert second.public_key == first.public_key
    assert second.private_key == first.private_key


def test_vapid_env_override_raw_and_pem_without_overwriting_disk(tmp_path: Path, monkeypatch):
    pub_b64, priv_b64, priv_pem = _make_vapid_env_pair()

    monkeypatch.setenv("AJA_VAPID_PUBLIC_KEY", pub_b64)
    monkeypatch.setenv("AJA_VAPID_PRIVATE_KEY", priv_b64)
    monkeypatch.setenv("AJA_VAPID_SUBJECT", "mailto:ops@anixes.in")

    store = VapidKeyStore(lambda: tmp_path)
    pair = store.get_keys()
    assert pair.source == "env"
    assert pair.public_key == pub_b64
    assert pair.private_key == priv_b64
    assert pair.subject == "mailto:ops@anixes.in"
    assert not (tmp_path / "pwa_vapid.json").exists()

    # PEM private-only derives matching public key.
    monkeypatch.delenv("AJA_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("AJA_VAPID_PRIVATE_KEY", priv_pem.replace("\n", "\\n"))
    pair_pem = store.get_keys()
    assert pair_pem.source == "env"
    assert pair_pem.public_key == pub_b64
    assert pair_pem.private_key == priv_b64


def test_vapid_rejects_mismatched_env_or_corrupt_file(tmp_path: Path, monkeypatch):
    pub1, _, _ = _make_vapid_env_pair()
    _, priv2, _ = _make_vapid_env_pair()
    monkeypatch.setenv("AJA_VAPID_PUBLIC_KEY", pub1)
    monkeypatch.setenv("AJA_VAPID_PRIVATE_KEY", priv2)

    store = VapidKeyStore(lambda: tmp_path)
    with pytest.raises(VapidConfigError, match="does not match"):
        store.get_keys()

    # Public key without private key rejected.
    monkeypatch.delenv("AJA_VAPID_PRIVATE_KEY", raising=False)
    with pytest.raises(VapidConfigError, match="without AJA_VAPID_PRIVATE_KEY"):
        store.get_keys()

    # Invalid subject rejected.
    monkeypatch.delenv("AJA_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("AJA_VAPID_SUBJECT", "ftp://bad.example.com")
    with pytest.raises(VapidConfigError, match="AJA_VAPID_SUBJECT"):
        store.get_keys()

    # Corrupt file raises rather than silently rotating keys.
    monkeypatch.delenv("AJA_VAPID_SUBJECT", raising=False)
    (tmp_path / "pwa_vapid.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(VapidConfigError, match="Failed to parse"):
        store.get_keys()


# ---------------------------------------------------------------------------
# Push subscription validation, dedupe, cap & delete
# ---------------------------------------------------------------------------


def test_subscription_validation_rejects_insecure_or_invalid_inputs():
    with pytest.raises(PushSubscriptionError, match="HTTPS"):
        validate_push_subscription(_sample_sub("http://fcm.googleapis.com/send/1"))
    with pytest.raises(PushSubscriptionError, match="credentials"):
        validate_push_subscription(_sample_sub("https://user:pass@push.example.com/send/1"))
    with pytest.raises(PushSubscriptionError, match="p256dh"):
        validate_push_subscription({"endpoint": "https://push.example.com/1", "keys": {"p256dh": "bad", "auth": "k8J3mN9pQ2rS5tU8vW1xYw"}})
    with pytest.raises(PushSubscriptionError, match="auth"):
        validate_push_subscription({"endpoint": "https://push.example.com/1", "keys": {"p256dh": "BOr6kL8sV0Q1w2e3r4t5y6u7i8o9p0", "auth": "x"}})


def test_subscription_store_dedupe_cap_and_delete(tmp_path: Path):
    store = PushSubscriptionStore(lambda: tmp_path, max_subscriptions=3)
    rec1, created1 = store.upsert(_sample_sub("https://push.example.com/1", device_label="Pixel"))
    rec2, created2 = store.upsert(_sample_sub("https://push.example.com/1", device_label="Pixel 9"))
    assert created1 is True
    assert created2 is False
    assert rec1["id"] == rec2["id"]
    assert store.count() == 1
    assert store.list()[0]["device_label"] == "Pixel 9"

    store.upsert(_sample_sub("https://push.example.com/2"))
    store.upsert(_sample_sub("https://push.example.com/3"))
    store.upsert(_sample_sub("https://push.example.com/4"))
    assert store.count() == 3
    endpoints = {s["endpoint"] for s in store.list()}
    assert "https://push.example.com/4" in endpoints

    assert store.delete("https://push.example.com/4") is True
    assert store.delete("https://push.example.com/missing") is False
    assert store.count() == 2


# ---------------------------------------------------------------------------
# Notification inbox FIFO, read, read-all
# ---------------------------------------------------------------------------


def test_notification_inbox_fifo_and_read_state(tmp_path: Path):
    inbox = NotificationInboxStore(lambda: tmp_path, max_items=200)
    for i in range(MAX_NOTIFICATIONS + 10):
        inbox.add(title=f"Alert {i}", body=f"Body {i}", kind="info", url="/approvals")

    listing = inbox.list(limit=200)
    assert listing["total"] == MAX_NOTIFICATIONS
    assert listing["unread_count"] == MAX_NOTIFICATIONS
    assert listing["notifications"][0]["title"] == f"Alert {MAX_NOTIFICATIONS + 9}"

    newest_id = listing["notifications"][0]["id"]
    marked = inbox.mark_read(newest_id)
    assert marked is not None and marked["read"] is True
    assert inbox.unread_count() == MAX_NOTIFICATIONS - 1
    assert inbox.mark_read("missing-id") is None
    assert inbox.mark_read("../escape") is None

    updated_count = inbox.mark_all_read()
    assert updated_count == MAX_NOTIFICATIONS - 1
    assert inbox.unread_count() == 0
    assert inbox.list(unread_only=True)["notifications"] == []


# ---------------------------------------------------------------------------
# WebPushDispatcher: rate-limit, dedup, webpush_async mock, 410/404 prune, degrade
# ---------------------------------------------------------------------------


def test_dispatcher_sends_android_headers_and_prunes_410_404(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AJA_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AJA_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("AJA_PUSH_ENABLED", "1")

    seen_calls: list[dict] = []

    async def fake_webpush_async(**kwargs):
        seen_calls.append(kwargs)
        ep = kwargs["subscription_info"]["endpoint"]
        if ep.endswith("/gone"):
            raise _FakeWebPushError("Subscription expired", status_code=410)
        if ep.endswith("/notfound"):
            raise _FakeWebPushError("Not found", status_code=404)
        return SimpleNamespace(status=201, release=lambda: None)

    async def _run():
        dispatcher = WebPushDispatcher(
            lambda: tmp_path,
            webpush_sender=fake_webpush_async,
        )
        dispatcher.subscriptions.upsert(_sample_sub("https://fcm.googleapis.com/send/ok"))
        dispatcher.subscriptions.upsert(_sample_sub("https://fcm.googleapis.com/send/gone"))
        dispatcher.subscriptions.upsert(_sample_sub("https://fcm.googleapis.com/send/notfound"))

        await dispatcher.start()
        try:
            session_ref = dispatcher._session
            assert session_ref is not None
            result = await dispatcher.dispatch_notification(
                event_type=EVENTS["AWAITING_APPROVAL"],
                title="Approval required",
                body="Run rm -rf build/",
                kind="approval",
                url="/approvals",
                tag="aja-approval-m1",
                ttl=TTL_APPROVAL_SECONDS,
                urgency="high",
                actions=[{"action": "review", "title": "Review"}],
            )
            assert result["push_available"] is True
            assert result["attempted"] == 3
            assert result["sent"] == 1
            assert result["failed"] == 2
            assert result["pruned"] == 2
            assert dispatcher.subscriptions.count() == 1
            assert dispatcher.subscriptions.list()[0]["endpoint"].endswith("/ok")

            # Verify reused aiohttp session + Android headers + badge/icon payload.
            assert len(seen_calls) == 3
            for call in seen_calls:
                assert call["aiohttp_session"] is session_ref
                assert call["ttl"] == TTL_APPROVAL_SECONDS
                assert call["headers"]["Urgency"] == "high"
                assert call["vapid_claims"]["sub"] == DEFAULT_VAPID_SUBJECT
                payload = json.loads(call["data"])
                assert payload["icon"] == PUSH_ICON_URL
                assert payload["badge"] == PUSH_BADGE_URL
                assert payload["url"] == "/approvals"
                assert payload["tag"] == "aja-approval-m1"
                assert payload["renotify"] is True
        finally:
            await dispatcher.close()

    asyncio.run(_run())


def test_dispatcher_rate_limit_and_5min_dedup(tmp_path: Path):
    now = [datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)]
    limiter = NotificationRateLimiter(
        max_per_minute=10,
        dedup_window_seconds=300,
        clock=lambda: now[0],
    )
    sender = AsyncMock(return_value=SimpleNamespace(status=201))

    async def _run():
        dispatcher = WebPushDispatcher(
            lambda: tmp_path,
            rate_limiter=limiter,
            webpush_sender=sender,
        )
        dispatcher.subscriptions.upsert(_sample_sub("https://fcm.googleapis.com/send/ok"))
        await dispatcher.start()
        try:
            # First call succeeds.
            r1 = await dispatcher.dispatch_notification(
                event_type="AWAITING_APPROVAL",
                title="Approval required",
                body="Same message",
                kind="approval",
                url="/approvals",
            )
            assert r1["sent"] == 1

            # Duplicate within 5 minutes is suppressed.
            now[0] += timedelta(minutes=2)
            r2 = await dispatcher.dispatch_notification(
                event_type="AWAITING_APPROVAL",
                title="Approval required",
                body="Same message",
                kind="approval",
                url="/approvals",
            )
            assert r2["skipped_reason"] == "rate_limited_or_duplicate"
            assert r2["sent"] == 0

            # After 5 minutes, same message is allowed again.
            now[0] += timedelta(minutes=4)
            r3 = await dispatcher.dispatch_notification(
                event_type="AWAITING_APPROVAL",
                title="Approval required",
                body="Same message",
                kind="approval",
                url="/approvals",
            )
            assert r3["sent"] == 1

            # Rate limit caps at 10 per minute (1 already sent at this timestamp).
            sent_count = 1
            for i in range(15):
                res = await dispatcher.dispatch_notification(
                    event_type="MISSION_COMPLETED",
                    title=f"Done {i}",
                    body=f"Unique body {i}",
                    kind="mission",
                    url="/approvals",
                )
                if res["sent"] == 1:
                    sent_count += 1
            assert sent_count == 10
        finally:
            await dispatcher.close()

    asyncio.run(_run())


def test_dispatcher_gracefully_degrades_when_pywebpush_missing(tmp_path: Path):
    async def _run():
        dispatcher = WebPushDispatcher(
            lambda: tmp_path,
            push_available_fn=lambda: False,
        )
        dispatcher._resolve_sender = lambda: (None, ())  # type: ignore[method-assign]
        res = await dispatcher.dispatch_notification(
            event_type="MISSION_COMPLETED",
            title="Reminder",
            body="Check VPS backup",
            kind="reminder",
            url="/schedule",
        )
        assert res["push_available"] is False
        assert res["skipped_reason"] == "pywebpush_not_installed"
        assert res["sent"] == 0
        # Inbox MUST still record notification when pywebpush is absent.
        assert res["notification"] is not None
        assert dispatcher.inbox.unread_count() == 1

    asyncio.run(_run())


def test_event_bus_subscription_dispatches_approval_and_reminder(tmp_path: Path):
    bus = EventBus()
    dispatcher = WebPushDispatcher(
        lambda: tmp_path,
        push_available_fn=lambda: False,
    )
    dispatcher._resolve_sender = lambda: (None, ())  # type: ignore[method-assign]
    dispatcher.subscribe_to_bus(bus)
    try:
        bus.publish(EVENTS["AWAITING_APPROVAL"], {"mission_id": "m42", "message": "Approve deploy"})
        bus.publish(EVENTS["MISSION_COMPLETED"], {"job_id": "j9", "message": "⏰ Reminder: Rotate logs"})
        items = dispatcher.inbox.list(limit=10)["notifications"]
        assert len(items) == 2
        kinds = {item["kind"] for item in items}
        urls = {item["url"] for item in items}
        assert kinds == {"approval", "reminder"}
        assert urls == {"/approvals", "/schedule"}
    finally:
        dispatcher.unsubscribe_from_bus()


# ---------------------------------------------------------------------------
# Authenticated HTTP routes (/api/v1/push/* & /api/v1/notifications*)
# ---------------------------------------------------------------------------


def _build_test_app(tmp_path: Path, sender=None):
    app = FastAPI()
    token = "secret-phase3-token"

    def verify_dep(request: Request):
        auth = request.headers.get("authorization") or ""
        if auth != f"Bearer {token}":
            raise HTTPException(status_code=401, detail="Unauthorized")

    dispatcher = WebPushDispatcher(
        lambda: tmp_path,
        webpush_sender=sender,
        push_available_fn=(lambda: True) if sender is not None else (lambda: False),
    )
    if sender is None:
        dispatcher._resolve_sender = lambda: (None, ())  # type: ignore[method-assign]
    register_pwa_push_routes(app, verify_token_dep=verify_dep, dispatcher=dispatcher)
    return app, dispatcher, {"Authorization": f"Bearer {token}"}


def test_push_and_notification_routes_auth_and_lifecycle(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AJA_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AJA_VAPID_PRIVATE_KEY", raising=False)

    sent_payloads: list[dict] = []

    async def fake_sender(**kwargs):
        sent_payloads.append(kwargs)
        return SimpleNamespace(status=201)

    app, dispatcher, headers = _build_test_app(tmp_path, sender=fake_sender)
    client = TestClient(app)

    # All routes require auth.
    assert client.get("/api/v1/push/vapid-key").status_code == 401
    assert client.post("/api/v1/push/subscriptions", json=_sample_sub()).status_code == 401
    assert client.delete("/api/v1/push/subscriptions?endpoint=https://push.example.com/1").status_code == 401
    assert client.post("/api/v1/push/test").status_code == 401
    assert client.get("/api/v1/notifications").status_code == 401
    assert client.post("/api/v1/notifications/read-all").status_code == 401

    # VAPID key endpoint never leaks private_key.
    vk = client.get("/api/v1/push/vapid-key", headers=headers)
    assert vk.status_code == 200
    vk_data = vk.json()
    assert vk_data["enabled"] is True
    assert vk_data["push_available"] is True
    assert isinstance(vk_data["public_key"], str) and len(vk_data["public_key"]) == 87
    assert "private_key" not in vk_data
    assert dispatcher.vapid_store.get_keys().private_key not in vk.text

    # Subscribe + dedupe.
    sub = _sample_sub("https://fcm.googleapis.com/fcm/send/device-1")
    r_sub1 = client.post("/api/v1/push/subscriptions", headers=headers, json=sub)
    assert r_sub1.status_code == 200
    assert r_sub1.json()["created"] is True
    assert r_sub1.json()["subscription_count"] == 1

    r_sub2 = client.post("/api/v1/push/subscriptions", headers=headers, json=sub)
    assert r_sub2.status_code == 200
    assert r_sub2.json()["created"] is False
    assert r_sub2.json()["subscription_count"] == 1

    # Reject non-HTTPS endpoint.
    bad = _sample_sub("http://insecure.example.com/sub")
    assert client.post("/api/v1/push/subscriptions", headers=headers, json=bad).status_code == 400

    # Test push delivers and records inbox entry.
    r_test = client.post(
        "/api/v1/push/test",
        headers=headers,
        json={"title": "Ping", "body": "Android check", "url": "/schedule"},
    )
    assert r_test.status_code == 200
    t_data = r_test.json()
    assert t_data["ok"] is True
    assert t_data["delivery"]["sent"] == 1
    assert len(sent_payloads) == 1
    notif_id = t_data["notification"]["id"]

    # List & mark read & read-all.
    listed = client.get("/api/v1/notifications", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["unread_count"] == 1

    read_res = client.post(f"/api/v1/notifications/{notif_id}/read", headers=headers)
    assert read_res.status_code == 200
    assert read_res.json()["unread_count"] == 0

    # Unsubscribe via JSON body.
    del_res = client.request(
        "DELETE",
        "/api/v1/push/subscriptions",
        headers=headers,
        json={"endpoint": sub["endpoint"]},
    )
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True
    assert del_res.json()["subscription_count"] == 0

    # Test push with empty body and unsafe external URL sanitizes URL to "/".
    r_empty = client.post("/api/v1/push/test", headers=headers)
    assert r_empty.status_code == 200
    assert r_empty.json()["notification"]["url"] == "/approvals"

    r_unsafe = client.post(
        "/api/v1/push/test",
        headers=headers,
        json={"title": "Safe", "body": "URL check", "url": "https://evil.example/phish"},
    )
    assert r_unsafe.status_code == 200
    assert r_unsafe.json()["notification"]["url"] == "/"

    # Clean up dispatcher session created during TestClient run.
    asyncio.run(dispatcher.close())


def test_event_bus_node_failed_object_payload_extracts_id_and_error(tmp_path: Path):
    bus = EventBus()
    dispatcher = WebPushDispatcher(
        lambda: tmp_path,
        push_available_fn=lambda: False,
    )
    dispatcher._resolve_sender = lambda: (None, ())  # type: ignore[method-assign]
    dispatcher.subscribe_to_bus(bus)
    try:
        node = SimpleNamespace(id="node-build-7", status="FAILED", error="RuntimeError: exit 1")
        bus.publish(EVENTS["NODE_FAILED"], node)
        items = dispatcher.inbox.list(limit=10)["notifications"]
        assert len(items) == 1
        assert items[0]["kind"] == "error"
        assert items[0]["tag"] == "aja-error-node-build-7"
        assert items[0]["body"] == "node-build-7: RuntimeError: exit 1"
        assert "namespace(" not in items[0]["body"]
    finally:
        dispatcher.unsubscribe_from_bus()


def test_bridge_mounts_phase3_push_and_notification_routes():
    from aja.api.bridge import app as bridge_app

    paths = {route.path for route in bridge_app.routes}
    expected = {
        "/api/v1/push/vapid-key",
        "/api/v1/push/subscriptions",
        "/api/v1/push/test",
        "/api/v1/notifications",
        "/api/v1/notifications/read-all",
        "/api/v1/notifications/{notification_id}/read",
    }
    assert expected.issubset(paths)
    assert getattr(bridge_app.state, "push_dispatcher", None) is not None
    # Verify unauthenticated requests fail closed on the real bridge app.
    client = TestClient(bridge_app)
    assert client.get("/api/v1/push/vapid-key").status_code == 401
    assert client.get("/api/v1/notifications").status_code == 401
    assert client.post("/api/v1/push/test").status_code == 401
