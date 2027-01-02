"""Phase 0 verification tests: PWA backend, security & reliability foundation."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import aja.api.auth as aja_auth
import aja.api.bridge as bridge
from aja.api.services import approval_service
from aja.memory.secretary import AJAMemory
from aja.runtime.lance_stores import LanceRuntimeStore


def _load_invariants_module():
    path = Path(__file__).resolve().parents[1] / "invariants.py"
    spec = importlib.util.spec_from_file_location("aja_test_invariants_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


invariants = _load_invariants_module()


pytestmark = [pytest.mark.timeout(120)]

TEST_TOKEN = "phase0-secret-token-xyz"
AUTH_HEADER = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture()
def memory(tmp_path, monkeypatch):
    monkeypatch.setattr("aja.runtime.mission_journal.DATA_DIR", tmp_path)
    monkeypatch.setattr("aja.runtime.scheduler_journal.DATA_DIR", tmp_path)
    return AJAMemory(db_path=tmp_path / "aja.db")


@pytest.fixture()
def client(memory, monkeypatch):
    monkeypatch.setattr(bridge, "API_TOKEN", TEST_TOKEN)
    monkeypatch.setattr(bridge, "get_aja_memory", lambda: memory)
    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setenv("AJA_COOKIE_SECURE", "0")
    monkeypatch.setenv("AJA_AUTH_MODE", "token")
    monkeypatch.setattr(
        bridge,
        "_cf_verifier",
        aja_auth.CloudflareAccessVerifier(team_domain="", audience=""),
    )
    with TestClient(bridge.app) as tc:
        yield tc


# ---------------------------------------------------------------------------
# 1. Approval packing/unpacking, end-to-end execution, guardian mapping
# ---------------------------------------------------------------------------


def test_approval_metadata_roundtrip_and_runtime_state(memory, monkeypatch):
    monkeypatch.setattr(bridge, "get_aja_memory", lambda: memory)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    aid = memory.create_approval(
        {
            "approval_id": "appr-roundtrip",
            "kind": "shell",
            "description": "restart service",
            "tool": "bash",
            "command": "echo safe",
            "command_preview": "echo safe",
            "action_type": "shell_command",
            "root_binary": "echo",
            "risk_level": "medium",
            "level": "MEDIUM",
            "reasons": ["needs review"],
            "operator_reason": "Operator requested confirmation",
            "rollback_path": "No rollback",
            "dry_run_summary": "Would print safe",
            "requester_source": "PWA",
            "telegram_meta": {"userId": 42, "chatId": 42},
            "user_id": 42,
            "expires_at": expires,
            "metadata": {"risk_level": "high", "status": "evil-override"},
        }
    )
    assert aid == "appr-roundtrip"

    for row in (
        memory.get_approval(aid),
        memory.get_active_approval(),
        memory.list_approvals(statuses=["pending"])[0],
    ):
        assert row is not None
        assert row["status"] == "pending"  # core column must NOT be overwritten
        assert row["command"] == "echo safe"
        assert row["command_preview"] == "echo safe"
        assert row["tool"] == "bash"
        assert row["action_type"] == "shell_command"
        assert row["root_binary"] == "echo"
        assert row["risk_level"] == "high"  # explicit metadata takes precedence
        assert row["level"] == "MEDIUM"
        assert row["reasons"] == ["needs review"]
        assert row["operator_reason"] == "Operator requested confirmation"
        assert row["rollback_path"] == "No rollback"
        assert row["dry_run_summary"] == "Would print safe"
        assert row["requester_source"] == "PWA"
        assert row["telegram_meta"] == {"userId": 42, "chatId": 42}
        assert row["user_id"] == 42
        assert row["expires_at"] == expires
        assert row["approval_expires_at"] == expires  # mirrored for cleanup_old_approvals
        assert row["resolution_note"] == ""

    state = bridge.load_runtime_state()
    pending = state["pendingApproval"]
    assert pending is not None
    assert pending["id"] == aid
    assert pending["command"] == "echo safe"
    assert pending["riskLevel"] == "high"
    assert pending["requesterSource"] == "PWA"
    assert pending["expiresAt"] == expires


@pytest.mark.anyio
async def test_approve_runtime_approval_end_to_end(memory):
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    aid = memory.create_approval(
        {
            "approval_id": "appr-exec",
            "tool": "bash",
            "command": "echo ok",
            "action_type": "shell_command",
            "requester_source": "PWA",
            "expires_at": expires,
        }
    )

    executed = []

    async def fake_guardian(cmd):
        return {"decision": "ASK", "level": "MEDIUM", "reasons": ["review"]}

    async def fake_shell(cmd):
        executed.append(cmd)
        return {"ok": True, "code": 0, "output": "ok"}

    result = await approval_service.approve_runtime_approval(
        aid,
        memory_provider=lambda: memory,
        guardian_runner=fake_guardian,
        shell_runner=fake_shell,
    )
    assert result["ok"] is True
    assert "no executable command" not in result["message"].lower()
    assert executed == ["echo ok"]

    updated = memory.get_approval(aid)
    assert updated["status"] == "resolved"
    audit = memory.list_approval_audit(aid)
    assert len(audit) >= 2
    assert all(entry["target"] == aid for entry in audit)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw_decision", "expected"),
    [
        ("allow", "ALLOW"),
        ("ask", "ASK"),
        ("deny", "DENY"),
        ("unexpected", "DENY"),
    ],
)
async def test_run_file_guardian_check_mapping(raw_decision, expected):
    with patch(
        "aja.security.command_guard.classify_command",
        return_value={"decision": raw_decision, "level": "MEDIUM", "reasons": ["r"]},
    ):
        res = await approval_service.run_file_guardian_check("some-cmd")
    assert res["decision"] == expected


@pytest.mark.anyio
async def test_run_file_guardian_check_exception_fails_closed():
    with patch(
        "aja.security.command_guard.classify_command",
        side_effect=RuntimeError("boom"),
    ):
        res = await approval_service.run_file_guardian_check("some-cmd")
    assert res["decision"] == "DENY"


def test_lance_runtime_store_update_approval_signatures(memory):
    store = LanceRuntimeStore(memory=memory)
    aid = store.create_approval({"approval_id": "appr-store", "command": "ls"})

    res1 = store.update_approval(aid, {"status": "executing", "resolution_note": "claimed"})
    assert res1["status"] == "executing"
    assert res1["resolution_note"] == "claimed"

    res2 = store.update_approval(aid, "resolved", "done")
    assert res2["status"] == "resolved"
    assert res2["resolution_note"] == "done"


def test_valid_approval_statuses_invariant_constants():
    for status in ("expired", "blocked", "executing", "failed"):
        assert status in invariants.VALID_APPROVAL_STATUSES


# ---------------------------------------------------------------------------
# 2. Previously-500 endpoints, missing-ID 404s, malformed JSON 400s
# ---------------------------------------------------------------------------


def test_all_fixed_memory_comm_scheduler_endpoints(client, memory):
    # create_communication sets rejection_reason explicitly
    comm_resp = client.post(
        "/communications",
        json={"recipient": "alice", "content": "hi", "draft_content": "draft 1"},
        headers=AUTH_HEADER,
    )
    assert comm_resp.status_code == 200
    comm = comm_resp.json()["message"]
    mid = comm["message_id"]
    assert comm["rejection_reason"] == ""
    assert comm["approval_status"] == "awaiting"

    # edit_communication
    edit_resp = client.post(
        f"/communications/{mid}/edit",
        json={"draft_content": "draft 2", "note": "updated"},
        headers=AUTH_HEADER,
    )
    assert edit_resp.status_code == 200
    edited = edit_resp.json()["message"]
    assert edited["draft_content"] == "draft 2"
    assert edited["approval_status"] == "awaiting"
    assert invariants.check_invariants(memory.db) == []

    # communication_summary
    sum_resp = client.get("/communications/summary/mobile", headers=AUTH_HEADER)
    assert sum_resp.status_code == 200
    summary = sum_resp.json()["summary"]
    assert summary["total"] == 1
    assert summary["pending_approval"] == 1

    # /memory/review with escalate kwarg
    rev_resp = client.get("/memory/review?escalate=true", headers=AUTH_HEADER)
    assert rev_resp.status_code == 200
    assert "review" in rev_resp.json()

    # /runtime/approvals/audit/{id}
    aid = memory.create_approval({"approval_id": "appr-audit-ep", "command": "pwd"})
    memory.log_approval_audit({"approval_id": aid, "action": "requested"})
    audit_resp = client.get(f"/runtime/approvals/audit/{aid}", headers=AUTH_HEADER)
    assert audit_resp.status_code == 200
    assert len(audit_resp.json()["audit"]) == 1
    assert audit_resp.json()["audit"][0]["metadata"]["action"] == "requested"

    # /scheduler/config GET + PATCH
    cfg_get = client.get("/scheduler/config", headers=AUTH_HEADER)
    assert cfg_get.status_code == 200
    assert cfg_get.json()["config"]["enabled"] is True

    cfg_patch = client.patch(
        "/scheduler/config",
        json={"morning_hour": 7, "timezone": "UTC", "last_delivered": {"morning": "2026-01-01"}},
        headers=AUTH_HEADER,
    )
    assert cfg_patch.status_code == 200
    assert cfg_patch.json()["config"]["morning_hour"] == 7

    # /scheduler/run with empty body (due_review_kinds)
    run_resp = client.post("/scheduler/run", content="", headers=AUTH_HEADER)
    assert run_resp.status_code == 200
    assert "results" in run_resp.json()


def test_due_review_kinds_logic(memory):
    memory.update_scheduler_config(
        {
            "enabled": True,
            "timezone": "UTC",
            "morning_hour": 8,
            "morning_minute": 0,
            "night_hour": 21,
            "night_minute": 0,
            "weekly_day": 6,
            "weekly_hour": 18,
            "weekly_minute": 0,
        }
    )
    # Sunday 22:00 UTC -> morning, night, weekly all due
    sunday_late = datetime(2026, 12, 27, 22, 0, tzinfo=timezone.utc)
    assert memory.due_review_kinds(now=sunday_late) == ["morning", "night", "weekly"]

    # After marking morning delivered for that day & weekly for that ISO week
    iso_year, iso_week, _ = sunday_late.isocalendar()
    memory.update_scheduler_config(
        {
            "last_delivered": {
                "morning": "2026-12-27",
                "weekly": f"{iso_year}-W{iso_week:02d}",
            }
        }
    )
    assert memory.due_review_kinds(now=sunday_late) == ["night"]

    # Naive datetime is treated as UTC without error
    assert memory.due_review_kinds(now=datetime(2026, 12, 28, 7, 30)) == []


def test_missing_id_mutations_return_404(client):
    assert client.patch("/memory/tasks/missing", json={"title": "x"}, headers=AUTH_HEADER).status_code == 404
    assert client.post("/memory/tasks/missing/complete", headers=AUTH_HEADER).status_code == 404
    assert client.post("/memory/tasks/missing/archive", headers=AUTH_HEADER).status_code == 404
    assert client.patch("/communications/missing", json={"content": "x"}, headers=AUTH_HEADER).status_code == 404
    assert (
        client.post("/communications/missing/edit", json={"draft_content": "x"}, headers=AUTH_HEADER).status_code
        == 404
    )
    assert client.post("/communications/missing/approve", headers=AUTH_HEADER).status_code == 404
    assert client.post("/communications/missing/reject", headers=AUTH_HEADER).status_code == 404
    assert client.post("/scheduler/snooze/missing", headers=AUTH_HEADER).status_code == 404


def test_malformed_json_and_non_object_return_400(client):
    for method, path in (
        ("POST", "/workers"),
        ("POST", "/memory/tasks"),
        ("PATCH", "/scheduler/config"),
        ("POST", "/communications"),
        ("POST", "/config"),
        ("POST", "/swarm/run"),
    ):
        resp_bad = client.request(
            method,
            path,
            content="{bad json",
            headers={**AUTH_HEADER, "Content-Type": "application/json"},
        )
        assert resp_bad.status_code == 400, f"{method} {path} returned {resp_bad.status_code}"

        resp_list = client.request(
            method,
            path,
            content='["not-a-dict"]',
            headers={**AUTH_HEADER, "Content-Type": "application/json"},
        )
        assert resp_list.status_code == 400, f"{method} {path} returned {resp_list.status_code}"

        resp_empty = client.request(method, path, content="", headers=AUTH_HEADER)
        assert resp_empty.status_code == 400, f"{method} {path} returned {resp_empty.status_code}"


def test_get_runtime_events_returns_newest_beyond_window(memory):
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = [
        (
            f"ev-{i:03d}",
            "INFO",
            "test",
            "success",
            f"msg-{i}",
            "",
            json.dumps({"seq": i}),
            (base + timedelta(seconds=i)).isoformat(),
        )
        for i in range(230)
    ]
    memory.db.executemany(
        "INSERT INTO aja_runtime_events (event_id, kind, target, status, message, command, metadata_json, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )

    newest = memory.get_runtime_events(limit=5)
    assert len(newest) == 5
    assert [r["event_id"] for r in newest] == [f"ev-{i:03d}" for i in range(229, 224, -1)]
    assert newest[0]["metadata"]["seq"] == 229


# ---------------------------------------------------------------------------
# 3. Security headers, non-ASCII constant_time_eq, cookie exchange, CSWSH
# ---------------------------------------------------------------------------


def test_security_headers_present(client):
    for path in ("/", "/api/v1/auth-ping"):
        headers = AUTH_HEADER if path.startswith("/api/") else {}
        resp = client.get(path, headers=headers)
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        assert "microphone=(self)" in (resp.headers.get("permissions-policy") or "")
        assert "default-src 'self'" in (resp.headers.get("content-security-policy") or "")


def test_non_ascii_token_does_not_raise_type_error(client):
    assert aja_auth.constant_time_eq("abc", "café-🚀") is False
    assert aja_auth.constant_time_eq("café-🚀", "café-🚀") is True

    # Server-side HTTP credential check rejects non-ASCII Authorization cleanly (401, not TypeError).
    fake_req = SimpleNamespace(headers={"authorization": "Bearer café-🚀"}, cookies={})
    with pytest.raises(HTTPException) as http_exc:
        bridge.verify_token(fake_req)
    assert http_exc.value.status_code == 401

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/mobile?token=caf%C3%A9-%F0%9F%9A%80"):
            pass
    assert exc_info.value.code == 4401


def test_session_cookie_exchange_ws_origin_and_logout(client, monkeypatch):
    # Unauthenticated auth-ping fails
    assert client.get("/api/v1/auth-ping").status_code == 401

    # Exchange Bearer token for HttpOnly cookie
    login = client.post("/api/v1/auth/session", headers=AUTH_HEADER)
    assert login.status_code == 200
    set_cookie = login.headers.get("set-cookie", "")
    assert "aja_session=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    # Cookie authenticates /api/v1/auth-ping with no Bearer header
    ping = client.get("/api/v1/auth-ping")
    assert ping.status_code == 200
    assert ping.json()["ok"] is True

    # Cookie WS with valid Origin succeeds
    with client.websocket_connect(
        "/ws/mobile", headers={"Origin": "http://localhost:5173"}
    ) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "state_update"

    # Cookie WS with mismatched Origin is rejected with 1008 (CSWSH protection)
    with pytest.raises(WebSocketDisconnect) as exc_bad_origin:
        with client.websocket_connect(
            "/ws/mobile", headers={"Origin": "https://evil.example"}
        ):
            pass
    assert exc_bad_origin.value.code == 1008

    # Cookie WS with missing Origin is rejected with 1008
    with pytest.raises(WebSocketDisconnect) as exc_no_origin:
        with client.websocket_connect("/ws/mobile"):
            pass
    assert exc_no_origin.value.code == 1008

    # Token rotation immediately invalidates existing signed session cookie
    monkeypatch.setattr(bridge, "API_TOKEN", "rotated-token-999")
    assert client.get("/api/v1/auth-ping").status_code == 401

    # Restore token & verify logout clears cookie
    monkeypatch.setattr(bridge, "API_TOKEN", TEST_TOKEN)
    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 200
    assert client.get("/api/v1/auth-ping").status_code == 401


def test_session_token_expiry():
    tok = aja_auth.create_session_token("secret", ttl_seconds=60, now=1000.0)
    assert aja_auth.verify_session_token(tok, "secret", now=1059.0) is True
    assert aja_auth.verify_session_token(tok, "secret", now=1060.0) is False
    assert aja_auth.verify_session_token(tok, "other", now=1010.0) is False


# ---------------------------------------------------------------------------
# 4. CloudflareAccessVerifier RS256 JWKS verification & key rotation
# ---------------------------------------------------------------------------


def _rsa_keypair_and_jwk(kid: str):
    import jwt

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = private_key.public_key().public_numbers()

    def _b64u(num: int) -> str:
        length = (num.bit_length() + 7) // 8
        return base64.urlsafe_b64encode(num.to_bytes(length, "big")).rstrip(b"=").decode("ascii")

    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64u(pub_numbers.n),
        "e": _b64u(pub_numbers.e),
    }
    return private_key, jwk, jwt


def test_cloudflare_access_verifier_jwks_rotation_and_fail_closed():
    priv1, jwk1, jwt = _rsa_keypair_and_jwk("kid-1")
    priv2, jwk2, _ = _rsa_keypair_and_jwk("kid-2")

    fetches = {"count": 0}
    state = {"keys": [jwk1]}

    def fake_fetcher(url: str):
        fetches["count"] += 1
        assert url == "https://anixes.cloudflareaccess.com/cdn-cgi/access/certs"
        return {"keys": list(state["keys"])}

    verifier = aja_auth.CloudflareAccessVerifier(
        team_domain="https://anixes.cloudflareaccess.com/",
        audience="aud-123",
        jwks_ttl_seconds=3600.0,
        jwks_fetcher=fake_fetcher,
    )
    now = int(time.time())
    tok1 = jwt.encode(
        {"aud": "aud-123", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
        priv1,
        algorithm="RS256",
        headers={"kid": "kid-1"},
    )
    # Valid + cached across repeat call
    assert verifier.verify(tok1) is True
    assert verifier.verify(tok1) is True
    assert fetches["count"] == 1

    # Rotate key -> unknown kid triggers single force-refresh
    state["keys"] = [jwk2]
    tok2 = jwt.encode(
        {"aud": "aud-123", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
        priv2,
        algorithm="RS256",
        headers={"kid": "kid-2"},
    )
    assert verifier.verify(tok2) is True
    assert fetches["count"] == 2

    # Wrong audience / issuer / expired / HS256 / missing kid all fail closed
    for bad_tok in (
        jwt.encode(
            {"aud": "wrong-aud", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
            priv2,
            algorithm="RS256",
            headers={"kid": "kid-2"},
        ),
        jwt.encode(
            {"aud": "aud-123", "iss": "https://evil.cloudflareaccess.com", "exp": now + 300},
            priv2,
            algorithm="RS256",
            headers={"kid": "kid-2"},
        ),
        jwt.encode(
            {"aud": "aud-123", "iss": "https://anixes.cloudflareaccess.com", "exp": now - 10},
            priv2,
            algorithm="RS256",
            headers={"kid": "kid-2"},
        ),
        jwt.encode(
            {"aud": "aud-123", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
            "sym-secret-at-least-32-bytes-long!!",
            algorithm="HS256",
            headers={"kid": "kid-2"},
        ),
        jwt.encode(
            {"aud": "aud-123", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
            priv2,
            algorithm="RS256",
        ),
    ):
        assert verifier.verify(bad_tok) is False


def test_auth_mode_both_requires_cf_and_token(client, monkeypatch):
    priv, jwk, jwt = _rsa_keypair_and_jwk("kid-both")
    verifier = aja_auth.CloudflareAccessVerifier(
        team_domain="anixes.cloudflareaccess.com",
        audience="aud-both",
        jwks_fetcher=lambda _url: {"keys": [jwk]},
    )
    monkeypatch.setattr(bridge, "_cf_verifier", verifier)
    monkeypatch.setenv("AJA_AUTH_MODE", "both")

    now = int(time.time())
    cf_tok = jwt.encode(
        {"aud": "aud-both", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
        priv,
        algorithm="RS256",
        headers={"kid": "kid-both"},
    )
    # Bearer alone denied; CF JWT alone denied; both accepted.
    assert client.get("/api/v1/auth-ping", headers=AUTH_HEADER).status_code == 401
    assert client.get("/api/v1/auth-ping", headers={"Cf-Access-Jwt-Assertion": cf_tok}).status_code == 401
    both = client.get(
        "/api/v1/auth-ping",
        headers={**AUTH_HEADER, "Cf-Access-Jwt-Assertion": cf_tok},
    )
    assert both.status_code == 200
    assert both.json()["auth_mode"] == "both"


# ---------------------------------------------------------------------------
# 5. Thread-safe WS broadcast & diff hash & shared ConversationCore singleton
# ---------------------------------------------------------------------------


def test_ws_broadcast_from_background_thread(client):
    with client.websocket_connect(f"/ws/mobile?token={TEST_TOKEN}") as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state_update"

        t = threading.Thread(
            target=lambda: bridge.ws_manager.broadcast_event("phase0_test", {"ok": True})
        )
        t.start()
        t.join(timeout=2.0)

        received = ws.receive_json()
        assert received == {
            "type": "event_broadcast",
            "event_type": "phase0_test",
            "data": {"ok": True},
        }


def test_ws_manager_bounded_queue_evicts_oldest():
    async def _run():
        mgr = bridge.ConnectionManager(max_queue_size=2)
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        loop = asyncio.get_running_loop()
        mgr.queues.append(q)
        mgr._queue_loops[id(q)] = loop
        try:
            mgr.broadcast_event("e1", 1)
            mgr.broadcast_event("e2", 2)
            mgr.broadcast_event("e3", 3)
            await asyncio.sleep(0)
            items = [q.get_nowait()["data"], q.get_nowait()["data"]]
            assert items == [2, 3]
        finally:
            mgr.queues.remove(q)
            mgr._queue_loops.pop(id(q), None)

    asyncio.run(_run())


def test_json_diff_hash_strips_volatile_keys():
    s1 = {"status": "ok", "timestamp": "t1", "nested": {"last_pulse": 1, "val": 42}}
    s2 = {"status": "ok", "timestamp": "t2", "nested": {"last_pulse": 2, "val": 42}}
    s3 = {"status": "ok", "timestamp": "t2", "nested": {"last_pulse": 2, "val": 99}}
    h1 = bridge._json_diff_hash(s1, strip_keys=bridge._VOLATILE_STREAM_KEYS)
    h2 = bridge._json_diff_hash(s2, strip_keys=bridge._VOLATILE_STREAM_KEYS)
    h3 = bridge._json_diff_hash(s3, strip_keys=bridge._VOLATILE_STREAM_KEYS)
    assert h1 == h2
    assert h1 != h3


def test_get_or_create_conversation_core_singleton(monkeypatch, tmp_path):
    from fastapi import FastAPI

    fake_app = FastAPI()
    sentinel = object()
    fake_app.state.core = sentinel
    assert bridge.get_or_create_conversation_core(fake_app) is sentinel

    fresh_app = FastAPI()
    with (
        patch("aja.llm.get_gateway_for_model", return_value=(object(), "mock-model")),
        patch("aja.llm.resolve_active_model_string", return_value="mock-model"),
        patch("aja.orchestration.tools.native.NativeToolRegistry", return_value=object()),
        patch("aja.orchestration.tools.executor.ToolExecutor", return_value=object()),
    ):
        from aja.interface.tui_widgets.sessions import FileSessionStore

        core1 = bridge.get_or_create_conversation_core(fresh_app)
        core2 = bridge.get_or_create_conversation_core(fresh_app)
        assert core1 is core2
        assert isinstance(core1._sessions, FileSessionStore)


# ---------------------------------------------------------------------------
# 6. Round-2 regression tests (bugs caught during skeptical review)
# ---------------------------------------------------------------------------


def test_is_origin_allowed_enforces_scheme_when_provided():
    assert (
        aja_auth.is_origin_allowed(
            "https://aja.anixes.in",
            [],
            request_host="aja.anixes.in",
            request_scheme="https",
        )
        is True
    )
    # Downgrade http -> https must be rejected on same host
    assert (
        aja_auth.is_origin_allowed(
            "http://aja.anixes.in",
            [],
            request_host="aja.anixes.in",
            request_scheme="https",
        )
        is False
    )
    # ws/wss normalization works too
    assert (
        aja_auth.is_origin_allowed(
            "https://aja.anixes.in",
            [],
            request_host="aja.anixes.in",
            request_scheme="wss",
        )
        is True
    )
    assert (
        aja_auth.is_origin_allowed(
            "http://aja.anixes.in",
            [],
            request_host="aja.anixes.in",
            request_scheme="wss",
        )
        is False
    )


def test_ws_cookie_auth_rejects_proxy_scheme_downgrade(client, monkeypatch):
    monkeypatch.setenv("AJA_ALLOWED_ORIGINS", "https://other.example")
    login = client.post("/api/v1/auth/session", headers=AUTH_HEADER)
    assert login.status_code == 200

    # With X-Forwarded-Proto: https and Host: aja.anixes.in, http://aja.anixes.in -> 1008
    with pytest.raises(WebSocketDisconnect) as exc_downgrade:
        with client.websocket_connect(
            "/ws/mobile",
            headers={
                "Host": "aja.anixes.in",
                "X-Forwarded-Proto": "https",
                "Origin": "http://aja.anixes.in",
            },
        ):
            pass
    assert exc_downgrade.value.code == 1008

    # Exact https://aja.anixes.in origin succeeds
    with client.websocket_connect(
        "/ws/mobile",
        headers={
            "Host": "aja.anixes.in",
            "X-Forwarded-Proto": "https",
            "Origin": "https://aja.anixes.in",
        },
    ) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "state_update"


def test_resolve_allowed_origins_drops_wildcard(monkeypatch):
    monkeypatch.setenv("AJA_ALLOWED_ORIGINS", "*")
    origins = bridge._resolve_allowed_origins()
    assert "*" not in origins
    assert len(origins) >= 1

    monkeypatch.setenv("AJA_ALLOWED_ORIGINS", "https://aja.anixes.in, *")
    assert bridge._resolve_allowed_origins() == ["https://aja.anixes.in"]


def test_cloudflare_access_verifier_throttles_unknown_kid_refreshes():
    priv1, jwk1, jwt = _rsa_keypair_and_jwk("kid-good")
    priv_other, _, _ = _rsa_keypair_and_jwk("kid-unknown")

    fetches = {"count": 0}

    def fake_fetcher(_url: str):
        fetches["count"] += 1
        return {"keys": [jwk1]}

    verifier = aja_auth.CloudflareAccessVerifier(
        team_domain="anixes.cloudflareaccess.com",
        audience="aud-throttle",
        jwks_ttl_seconds=3600.0,
        min_refresh_interval_seconds=60.0,
        jwks_fetcher=fake_fetcher,
    )
    now = int(time.time())
    good_tok = jwt.encode(
        {"aud": "aud-throttle", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
        priv1,
        algorithm="RS256",
        headers={"kid": "kid-good"},
    )
    assert verifier.verify(good_tok) is True
    assert fetches["count"] == 1

    # Multiple unknown kids within cooldown trigger AT MOST 1 force-refresh.
    for i in range(5):
        bad_tok = jwt.encode(
            {"aud": "aud-throttle", "iss": "https://anixes.cloudflareaccess.com", "exp": now + 300},
            priv_other,
            algorithm="RS256",
            headers={"kid": f"kid-unknown-{i}"},
        )
        assert verifier.verify(bad_tok) is False
    assert fetches["count"] == 2


def test_list_approval_audit_returns_newest_beyond_window(memory):
    aid = memory.create_approval({"approval_id": "appr-audit-big", "command": "ls"})
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    memory.db.executemany(
        "INSERT INTO aja_runtime_events (event_id, kind, target, status, message, command, metadata_json, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                f"au-{i:03d}",
                "approval_audit",
                aid,
                "success",
                "",
                "",
                json.dumps({"seq": i}),
                (base + timedelta(seconds=i)).isoformat(),
            )
            for i in range(250)
        ],
    )
    newest = memory.list_approval_audit(aid, limit=5)
    assert [r["metadata"]["seq"] for r in newest] == [249, 248, 247, 246, 245]


@pytest.mark.anyio
async def test_deliver_executive_review_deduplicates_due_review_kinds(memory, monkeypatch):
    import aja.api.services.telegram_gateway as tg

    memory.update_scheduler_config(
        {"enabled": True, "timezone": "UTC", "morning_hour": 0, "morning_minute": 0}
    )

    async def fake_send(_chat_id, _text, bot_token=None):
        return {"ok": True}

    monkeypatch.setattr(tg, "send_telegram_message", fake_send)
    assert "morning" in memory.due_review_kinds()
    res = await tg.deliver_executive_review(
        "morning", chat_id="123", memory_provider=lambda: memory
    )
    assert res["ok"] is True
    assert "morning" not in memory.due_review_kinds()


def test_telegram_gateway_missing_ids_do_not_crash(memory):
    import aja.api.services.telegram_gateway as tg

    for cmd in ("complete missing", "done missing", "archive missing"):
        res = tg.execute_aja_command_sync(cmd, "telegram", memory_provider=lambda: memory)
        assert res == "No AJA task found for missing."
    for cmd in (
        "approve message missing",
        "reject message missing",
        "edit message missing new body",
    ):
        res = tg.execute_aja_command_sync(cmd, "telegram", memory_provider=lambda: memory)
        assert res == "No message found for missing."


@pytest.mark.anyio
async def test_runtime_stream_emits_diff_only_and_25s_keepalive(monkeypatch):
    clock = {"t": 0.0}
    snapshots = [
        {
            "status": {"cpu_percent": 10.0, "memory_mb": 100.0, "territories": [{"load": "10% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 1}],
            "events": [],
        },
        # Volatile-only changes at t=5,10,15,20 -> suppress data events
        {
            "status": {"cpu_percent": 14.5, "memory_mb": 101.2, "territories": [{"load": "15% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 2}],
            "events": [],
        },
        {
            "status": {"cpu_percent": 12.0, "memory_mb": 101.9, "territories": [{"load": "12% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 3}],
            "events": [],
        },
        {
            "status": {"cpu_percent": 11.2, "memory_mb": 102.0, "territories": [{"load": "11% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 4}],
            "events": [],
        },
        {
            "status": {"cpu_percent": 13.0, "memory_mb": 102.3, "territories": [{"load": "13% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 5}],
            "events": [],
        },
        # Unchanged at t=25.0s -> emit : keepalive\n\n
        {
            "status": {"cpu_percent": 13.0, "memory_mb": 102.3, "territories": [{"load": "13% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 6}],
            "events": [],
        },
        # Meaningful state change at t=30.0s -> emit data event immediately
        {
            "status": {"cpu_percent": 13.0, "memory_mb": 102.3, "territories": [{"load": "13% CPU"}]},
            "batons": [{"id": "b1", "last_pulse": 7}],
            "events": [{"id": "ev-new"}],
        },
    ]
    snap_idx = {"i": 0}

    class _FakeRequest:
        async def is_disconnected(self):
            return snap_idx["i"] >= len(snapshots)

    def _next_snapshot():
        val = snapshots[snap_idx["i"]]
        snap_idx["i"] += 1
        return val

    async def _fake_sleep(seconds):
        assert seconds == 5
        clock["t"] += seconds

    # Swap bridge.time with a namespace so asyncio's global time.monotonic is untouched.
    fake_time = SimpleNamespace(monotonic=lambda: clock["t"])
    monkeypatch.setattr(bridge, "build_runtime_snapshot", _next_snapshot)
    monkeypatch.setattr(bridge.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(bridge, "time", fake_time)

    resp = await bridge.runtime_stream(_FakeRequest())
    chunks = [chunk async for chunk in resp.body_iterator]
    assert len(chunks) == 3
    assert chunks[0].startswith("data: ")
    assert json.loads(chunks[0][6:])["events"] == []
    assert chunks[1] == ": keepalive\n\n"
    assert chunks[2].startswith("data: ")
    assert json.loads(chunks[2][6:])["events"] == [{"id": "ev-new"}]
