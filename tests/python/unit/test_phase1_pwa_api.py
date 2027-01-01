"""Phase 1 verification tests: PWA /api/v1/ routes, WS streaming, media, meta, and SPA serving."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import aja.api.auth as aja_auth
import aja.api.bridge as bridge
from aja.api.pwa_routes import MAX_UPLOAD_BYTES
from aja.core.events import (
    ApprovalRequested,
    Delta,
    Error as CoreError,
    Final,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
)
from aja.interface.tui_widgets.sessions import FileSessionStore

pytestmark = [pytest.mark.timeout(60)]

TEST_TOKEN = "phase1-pwa-token-abc"
AUTH_HEADER = {"Authorization": f"Bearer {TEST_TOKEN}"}
ALLOWED_ORIGIN = "http://localhost:3000"


class FakeConversationCore:
    """Minimal stand-in for ConversationCore backed by a real FileSessionStore."""

    def __init__(self, sessions_dir: Path) -> None:
        self._sessions = FileSessionStore(base_dir=sessions_dir)
        self.active_model = "copilot:gpt-4.1"
        self.active_agent = "generalist"
        self.received_messages = []

    def set_active_model(self, model: str, provider=None) -> None:
        self.active_model = model

    def set_active_agent(self, agent_name: str):
        if agent_name not in ("generalist", "code_engineer", "sysadmin", "web_research"):
            raise ValueError(f"Unknown agent {agent_name}")
        self.active_agent = agent_name
        return SimpleNamespace(name=agent_name, description=f"{agent_name} role")

    def list_available_agents(self):
        return [
            {
                "role": "generalist",
                "name": "generalist_specialist",
                "description": "Generalist",
                "active": self.active_agent == "generalist",
            },
            {
                "role": "code_engineer",
                "name": "code_engineer_specialist",
                "description": "Code Engineer",
                "active": self.active_agent == "code_engineer",
            },
        ]

    def list_sessions(self):
        return self._sessions.list_sessions()

    def delete_session(self, chat_id: str) -> bool:
        return self._sessions.delete_session(chat_id)

    async def clear_session(self, chat_id: str) -> None:
        await self._sessions.save(chat_id, {"history": [], "tasks": []})

    async def handle(self, msg):
        self.received_messages.append(msg)
        if any(a.kind == "image" for a in (msg.attachments or [])):
            yield Final(text="Images aren't processed on this surface yet.")
            return
        if "SLOW_CANCEL_TEST" in (msg.text or ""):
            yield ThinkingDelta(text="planning...", title="Plan")
            await asyncio.sleep(10)
            yield Final(text="should not arrive")
            return
        if "ERROR_TURN_TEST" in (msg.text or ""):
            yield CoreError(code="TEST_ERR", message="boom", recoverable=True)
            yield Final(text="recovered")
            return

        yield ThinkingDelta(text="inspecting repo", title="Inspect")
        yield ToolStarted(name="edit_file", args_summary="a.py", call_id="c1")
        yield ToolFinished(
            name="edit_file",
            success=True,
            duration_ms=42.5,
            diff_output="--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n",
            output_path="a.py",
            call_id="c1",
            output="updated 1 line",
        )
        yield ApprovalRequested(approval_id="appr-1", reason="run pytest")
        yield Delta(text="Hello ")
        yield Delta(text="operator")
        yield Final(text="Hello operator", artifacts={"ok": True})


@pytest.fixture()
def fake_core(tmp_path):
    return FakeConversationCore(tmp_path / "sessions")


@pytest.fixture()
def client(fake_core, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "API_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setenv("AJA_COOKIE_SECURE", "0")
    monkeypatch.setenv("AJA_AUTH_MODE", "token")
    monkeypatch.setattr(
        bridge,
        "_cf_verifier",
        aja_auth.CloudflareAccessVerifier(team_domain="", audience=""),
    )
    bridge.app.state.core = fake_core
    bridge.app.state.pwa_uploads_dir = tmp_path / "pwa_uploads"
    bridge.app.state.pwa_mode = "BUILD"
    bridge.app.state.pwa_workspace = None
    bridge.app.state.pwa_active_session_id = None
    try:
        with TestClient(bridge.app) as tc:
            yield tc
    finally:
        bridge.app.state.core = None
        bridge.app.state.pwa_uploads_dir = None
        bridge.app.state.pwa_mode = "BUILD"
        bridge.app.state.pwa_workspace = None
        bridge.app.state.pwa_active_session_id = None


# ---------------------------------------------------------------------------
# Auth & WebSocket security + streaming
# ---------------------------------------------------------------------------


def test_chat_ws_rejects_query_token(client):
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/api/v1/chat/ws?token={TEST_TOKEN}"):
            pass
    assert exc_info.value.code == 4401


def test_chat_ws_rejects_unauthenticated(client):
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/v1/chat/ws"):
            pass
    assert exc_info.value.code == 4401


def test_chat_ws_rejects_cookie_without_origin_or_bad_origin(client):
    login = client.post("/api/v1/auth/session", headers=AUTH_HEADER)
    assert login.status_code == 200

    # Missing Origin header must fail closed (CSWSH protection).
    with pytest.raises(WebSocketDisconnect) as exc_no_origin:
        with client.websocket_connect("/api/v1/chat/ws"):
            pass
    assert exc_no_origin.value.code == 1008

    # Cross-origin must be rejected.
    with pytest.raises(WebSocketDisconnect) as exc_bad_origin:
        with client.websocket_connect(
            "/api/v1/chat/ws",
            headers={"Origin": "https://evil.example"},
        ):
            pass
    assert exc_bad_origin.value.code == 1008


def test_chat_ws_streams_core_events_and_handles_ping_and_plan_mode(client, fake_core):
    login = client.post("/api/v1/auth/session", headers=AUTH_HEADER)
    assert login.status_code == 200

    with client.websocket_connect(
        "/api/v1/chat/ws?session_id=sess-stream-1",
        headers={"Origin": ALLOWED_ORIGIN},
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["session_id"] == "sess-stream-1"
        assert ready["keepalive_seconds"] == 30

        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"

        ws.send_json({"type": "message", "text": "fix a.py", "mode": "PLAN"})

        events = []
        while True:
            ev = ws.receive_json()
            events.append(ev)
            if ev["type"] == "Final":
                break

        types = [e["type"] for e in events]
        assert types == [
            "turn_started",
            "ThinkingDelta",
            "ToolStarted",
            "ToolFinished",
            "ApprovalRequested",
            "Delta",
            "Delta",
            "Final",
        ]
        tool_done = next(e for e in events if e["type"] == "ToolFinished")
        assert tool_done["diff_output"] and "-old" in tool_done["diff_output"]
        assert tool_done["output_path"] == "a.py"
        assert tool_done["success"] is True

        final = events[-1]
        assert final["text"] == "Hello operator"
        assert fake_core.received_messages[-1].text.startswith("[MODE: PLAN")


def test_chat_ws_cancel_active_turn(client):
    with client.websocket_connect(
        "/api/v1/chat/ws",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "message", "text": "SLOW_CANCEL_TEST"})
        assert ws.receive_json()["type"] == "turn_started"
        assert ws.receive_json()["type"] == "ThinkingDelta"

        # Sending another message while busy returns TURN_BUSY.
        ws.send_json({"type": "message", "text": "second"})
        busy = ws.receive_json()
        assert busy["type"] == "error"
        assert busy["code"] == "TURN_BUSY"

        ws.send_json({"type": "cancel"})
        cancelled = ws.receive_json()
        assert cancelled["type"] == "turn_cancelled"


def test_chat_ws_switch_session_cancels_active_turn(client):
    with client.websocket_connect(
        "/api/v1/chat/ws?session_id=sess-a",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "message", "text": "SLOW_CANCEL_TEST"})
        assert ws.receive_json()["type"] == "turn_started"
        assert ws.receive_json()["type"] == "ThinkingDelta"

        ws.send_json({"type": "switch_session", "session_id": "sess-b"})
        ev1 = ws.receive_json()
        ev2 = ws.receive_json()
        assert {ev1["type"], ev2["type"]} == {"turn_cancelled", "session_switched"}
        switched = ev1 if ev1["type"] == "session_switched" else ev2
        assert switched["session_id"] == "sess-b"

        # Immediately sending a message in sess-b must succeed without TURN_BUSY.
        ws.send_json({"type": "message", "text": "fresh turn in b"})
        seen = []
        while True:
            ev = ws.receive_json()
            seen.append(ev)
            assert ev.get("code") != "TURN_BUSY"
            if ev["type"] == "Final":
                break
        assert seen[0]["type"] == "turn_started"
        assert seen[0]["session_id"] == "sess-b"


def test_chat_ws_inlines_text_file_attachment(client, fake_core):
    up = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("error.log", b"boom: connection refused\n", "text/plain")},
    )
    assert up.status_code == 201
    meta = up.json()

    with client.websocket_connect(
        "/api/v1/chat/ws?session_id=sess-att",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json(
            {
                "type": "message",
                "text": "summarize this log",
                "attachments": [
                    {
                        "id": meta["id"],
                        "kind": meta["kind"],
                        "name": meta["name"],
                        "mime": meta["mime"],
                        "url": meta["url"],
                    }
                ],
            }
        )
        while ws.receive_json()["type"] != "Final":
            pass

    sent_text = fake_core.received_messages[-1].text
    assert "summarize this log" in sent_text
    assert "[Attached file: error.log]" in sent_text
    assert "boom: connection refused" in sent_text


# ---------------------------------------------------------------------------
# Sessions CRUD
# ---------------------------------------------------------------------------


def test_sessions_crud_and_traversal_guard(client, fake_core):
    assert client.get("/api/v1/sessions").status_code == 401

    created = client.post(
        "/api/v1/sessions",
        headers=AUTH_HEADER,
        json={"title": "First thread"},
    )
    assert created.status_code == 201
    sid = created.json()["id"]
    assert created.json()["title"] == "First thread"

    listed = client.get("/api/v1/sessions", headers=AUTH_HEADER)
    assert listed.status_code == 200
    assert any(s["id"] == sid for s in listed.json()["sessions"])

    renamed = client.patch(
        f"/api/v1/sessions/{sid}",
        headers=AUTH_HEADER,
        json={"title": "Renamed thread"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Renamed thread"

    too_long = client.patch(
        f"/api/v1/sessions/{sid}",
        headers=AUTH_HEADER,
        json={"title": "x" * 81},
    )
    assert too_long.status_code == 422

    detail = client.get(f"/api/v1/sessions/{sid}", headers=AUTH_HEADER)
    assert detail.status_code == 200
    assert detail.json()["history"] == []

    # Invalid / traversal session ids rejected
    assert client.get("/api/v1/sessions/..%2Fetc", headers=AUTH_HEADER).status_code in (400, 404)
    assert client.post(
        "/api/v1/sessions",
        headers=AUTH_HEADER,
        json={"id": "../escape"},
    ).status_code == 400

    cleared = client.post(f"/api/v1/sessions/{sid}/clear", headers=AUTH_HEADER)
    assert cleared.status_code == 200

    deleted = client.delete(f"/api/v1/sessions/{sid}", headers=AUTH_HEADER)
    assert deleted.status_code == 200
    assert client.delete(f"/api/v1/sessions/{sid}", headers=AUTH_HEADER).status_code == 404


# ---------------------------------------------------------------------------
# Media transcribe & upload
# ---------------------------------------------------------------------------


def test_media_transcribe_success_and_errors(client):
    assert client.post("/api/v1/media/transcribe").status_code == 401

    with patch(
        "aja.gateway.audio_transcriber.transcribe_audio",
        new=AsyncMock(return_value="deploy staging build"),
    ):
        res = client.post(
            "/api/v1/media/transcribe",
            headers=AUTH_HEADER,
            files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        )
    assert res.status_code == 200
    assert res.json()["text"] == "deploy staging build"

    with patch(
        "aja.gateway.audio_transcriber.transcribe_audio",
        new=AsyncMock(return_value=None),
    ):
        res_503 = client.post(
            "/api/v1/media/transcribe",
            headers=AUTH_HEADER,
            files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        )
    assert res_503.status_code == 503

    res_bad_mime = client.post(
        "/api/v1/media/transcribe",
        headers=AUTH_HEADER,
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert res_bad_mime.status_code == 415

    res_empty = client.post(
        "/api/v1/media/transcribe",
        headers=AUTH_HEADER,
        files={"file": ("voice.webm", b"", "audio/webm")},
    )
    assert res_empty.status_code == 400


def test_audio_transcriber_preserves_webm_mime_and_suffix():
    from aja.gateway import audio_transcriber

    assert audio_transcriber._audio_suffix("audio/webm;codecs=opus", "voice.webm") == ".webm"
    assert audio_transcriber._audio_suffix("audio/mp4", "voice.m4a") == ".m4a"
    assert audio_transcriber._audio_suffix("application/octet-stream", "clip.wav") == ".wav"

    captured = {}

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "hello webm"}]}}]}

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["json"] = json
            return FakeResp()

    with patch.object(audio_transcriber.aiohttp, "ClientSession", FakeSession):
        result = asyncio.run(
            audio_transcriber._transcribe_with_gemini(
                b"fake-webm-bytes", "audio/webm;codecs=opus", "fake-key"
            )
        )

    assert result == "hello webm"
    inline = captured["json"]["contents"][0]["parts"][0]["inline_data"]
    assert inline["mime_type"] == "audio/webm"


def test_media_upload_honest_image_and_safety_guards(client):
    # Image uploads succeed safely and report supported_by_chat=True now that vision is wired
    img_res = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("../../screen.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
    )
    assert img_res.status_code == 201
    img_meta = img_res.json()
    assert img_meta["kind"] == "image"
    assert img_meta["name"] == "screen.png"
    assert img_meta["supported_by_chat"] is True
    assert "vision" in img_meta["note"].lower()

    dl = client.get(img_meta["url"], headers=AUTH_HEADER)
    assert dl.status_code == 200
    assert dl.headers["x-content-type-options"] == "nosniff"

    # Text file upload + attachment header on download
    txt_res = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("log.txt", b"line1\nline2\n", "text/plain")},
    )
    assert txt_res.status_code == 201
    txt_dl = client.get(txt_res.json()["url"], headers=AUTH_HEADER)
    assert txt_dl.status_code == 200
    assert "attachment" in txt_dl.headers.get("content-disposition", "")

    # Disallowed active/XSS file types rejected
    for bad_name, bad_mime in (("xss.svg", "image/svg+xml"), ("evil.html", "text/html")):
        r = client.post(
            "/api/v1/media/upload",
            headers=AUTH_HEADER,
            files={"file": (bad_name, b"<script>alert(1)</script>", bad_mime)},
        )
        assert r.status_code == 415

    # Oversized upload rejected
    big_res = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("big.txt", b"x" * (MAX_UPLOAD_BYTES + 1), "text/plain")},
    )
    assert big_res.status_code == 413

    # Upload ID traversal rejected
    assert client.get("/api/v1/media/uploads/not-a-hex-id", headers=AUTH_HEADER).status_code == 400


# ---------------------------------------------------------------------------
# Meta & Context
# ---------------------------------------------------------------------------


def test_meta_and_context_switching(client, fake_core):
    meta_res = client.get("/api/v1/meta", headers=AUTH_HEADER)
    assert meta_res.status_code == 200
    meta = meta_res.json()
    assert meta["active_model"] == "copilot:gpt-4.1"
    assert meta["active_mode"] == "BUILD"
    assert meta["server_status"]["vision_supported"] is True
    assert isinstance(meta["models"], list) and len(meta["models"]) > 0

    ctx_res = client.post(
        "/api/v1/context",
        headers=AUTH_HEADER,
        json={"model": "copilot:gpt-4o", "agent": "code_engineer", "mode": "PLAN"},
    )
    assert ctx_res.status_code == 200
    ctx = ctx_res.json()
    assert ctx["active_model"] == "copilot:gpt-4o"
    assert ctx["active_agent"] == "code_engineer"
    assert ctx["active_mode"] == "PLAN"
    assert fake_core.active_model == "copilot:gpt-4o"

    # Unknown session_id passed to /context must not create a ghost session file.
    ghost_ctx = client.post(
        "/api/v1/context",
        headers=AUTH_HEADER,
        json={"model": "copilot:gpt-4o", "session_id": "ghost-session-999"},
    )
    assert ghost_ctx.status_code == 200
    assert client.get("/api/v1/sessions/ghost-session-999", headers=AUTH_HEADER).status_code == 404

    # Invalid mode and escaping workspace rejected
    assert (
        client.post("/api/v1/context", headers=AUTH_HEADER, json={"mode": "YOLO"}).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/context",
            headers=AUTH_HEADER,
            json={"workspace": str(Path(__file__).resolve().parents[4])},
        ).status_code
        in (400, 403)
    )


# ---------------------------------------------------------------------------
# SPA Fallback, CSP, and 404 isolation
# ---------------------------------------------------------------------------


def test_spa_routes_csp_and_api_404s(client):
    for route in ("/", "/chat", "/approvals", "/vault", "/schedule"):
        res = client.get(route)
        assert res.status_code == 200
        assert "text/html" in res.headers["content-type"]
        csp = res.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "telegram.org" not in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp.split("script-src", 1)[1].split(";", 1)[0]

    assert client.get("/registerSW.js").status_code == 200
    assert client.get("/api/v1/does-not-exist").status_code == 404
    assert client.get("/assets/missing-bundle.js").status_code == 404


def test_active_model_falls_back_to_resolver_on_context_ws_and_sessions(client, fake_core):
    """When core.active_model is None/empty, /context, WS ready, and /sessions must fall back."""
    fake_core.active_model = None
    with patch("aja.llm.resolve_active_model_string", return_value="copilot:gpt-4.1"):
        ctx_res = client.post(
            "/api/v1/context",
            headers=AUTH_HEADER,
            json={"mode": "PLAN"},
        )
        assert ctx_res.status_code == 200
        assert ctx_res.json()["active_model"] == "copilot:gpt-4.1"
        assert ctx_res.json()["active_mode"] == "PLAN"

        sess_res = client.post(
            "/api/v1/sessions",
            headers=AUTH_HEADER,
            json={"title": "Fallback test"},
        )
        assert sess_res.status_code == 201
        assert sess_res.json()["model"] == "copilot:gpt-4.1"

        with client.websocket_connect(
            "/api/v1/chat/ws?session_id=sess-fallback",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        ) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["active_model"] == "copilot:gpt-4.1"

    # Also verify empty string triggers fallback
    fake_core.active_model = ""
    with patch("aja.llm.resolve_active_model_string", return_value="copilot:gpt-4o"):
        ctx_res2 = client.post(
            "/api/v1/context",
            headers=AUTH_HEADER,
            json={"mode": "BUILD"},
        )
        assert ctx_res2.status_code == 200
        assert ctx_res2.json()["active_model"] == "copilot:gpt-4o"


def test_chat_ws_loads_uploaded_image_bytes_for_core(client, fake_core):
    png_bytes = b"\x89PNG\r\n\x1a\nfake-image-payload"
    up = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("shot.png", png_bytes, "image/png")},
    )
    assert up.status_code == 201
    meta = up.json()
    assert meta["supported_by_chat"] is True

    with client.websocket_connect(
        "/api/v1/chat/ws?session_id=sess-img",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json(
            {
                "type": "message",
                "text": "describe screenshot",
                "attachments": [
                    {
                        "id": meta["id"],
                        "kind": meta["kind"],
                        "name": meta["name"],
                        "mime": meta["mime"],
                        "url": meta["url"],
                    }
                ],
            }
        )
        while ws.receive_json()["type"] != "Final":
            pass

    sent_msg = fake_core.received_messages[-1]
    assert len(sent_msg.attachments) == 1
    att = sent_msg.attachments[0]
    assert att.kind == "image"
    assert att.mime == "image/png"
    assert att.data == png_bytes


def test_webp_upload_mime_and_honest_vision_flag_for_text_only_model(client, fake_core):
    webp_bytes = b"RIFF\x10\x00\x00\x00WEBPVP8 "
    up = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("shot.webp", webp_bytes, "application/octet-stream")},
    )
    assert up.status_code == 201
    meta = up.json()
    assert meta["mime"] == "image/webp"
    assert meta["supported_by_chat"] is True

    # Switching to a text-only model makes meta, context, and upload report honestly
    ctx_text = client.post(
        "/api/v1/context",
        headers=AUTH_HEADER,
        json={"model": "ollama:llama3"},
    )
    assert ctx_text.status_code == 200
    assert ctx_text.json()["vision_supported"] is False

    meta_text = client.get("/api/v1/meta", headers=AUTH_HEADER).json()
    assert meta_text["server_status"]["vision_supported"] is False

    up_text = client.post(
        "/api/v1/media/upload",
        headers=AUTH_HEADER,
        files={"file": ("shot2.webp", webp_bytes, "image/webp")},
    )
    assert up_text.status_code == 201
    assert up_text.json()["supported_by_chat"] is False
    assert "ollama:llama3" in up_text.json()["note"]

    # Switching back to copilot:gpt-4.1 flips vision_supported back to True
    ctx_vis = client.post(
        "/api/v1/context",
        headers=AUTH_HEADER,
        json={"model": "copilot:gpt-4.1"},
    )
    assert ctx_vis.status_code == 200
    assert ctx_vis.json()["vision_supported"] is True
