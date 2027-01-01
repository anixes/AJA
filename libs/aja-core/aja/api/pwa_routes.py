"""Phase 1 PWA API routes and SPA static serving for AJA Remote Control.

Provides clean, typed ``/api/v1/`` endpoints mounted onto ``aja.api.bridge``:
- ``WS   /api/v1/chat/ws``              (bidirectional streaming over ConversationCore)
- ``GET  /api/v1/sessions``             (list persisted sessions)
- ``POST /api/v1/sessions``             (create a new session)
- ``GET  /api/v1/sessions/{id}``        (read session transcript & metadata)
- ``PATCH /api/v1/sessions/{id}``       (rename session)
- ``DELETE /api/v1/sessions/{id}``      (delete session)
- ``POST /api/v1/sessions/{id}/clear``  (clear session history)
- ``POST /api/v1/media/transcribe``     (platform-neutral STT upload)
- ``POST /api/v1/media/upload``         (safe size-limited image/file upload)
- ``GET  /api/v1/media/uploads/{id}``   (authenticated download of uploaded media)
- ``GET  /api/v1/meta``                 (models, agents, workspaces, server status)
- ``POST /api/v1/context``              (switch active model, agent, mode, workspace)
- SPA static serving for ``/assets``, ``/icons``, ``/manifest.webmanifest``,
  ``/sw.js``, ``/favicon.ico``, ``/theme-init.js``, and explicit client routes
  ``/``, ``/chat``, ``/approvals``, ``/vault``, ``/schedule``.

Security invariants:
- No ``?token=`` query-string auth on ``/api/v1/chat/ws`` (cookie / Bearer / CF JWT only).
- Strict CSWSH ``Origin`` verification on cookie-authenticated WebSocket upgrades.
- Path-traversal protection on session IDs, media uploads, and workspace switches.
- Safe handling of image attachments routed through ``ConversationCore`` vision support.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from aja.api.auth import (
    SESSION_COOKIE_NAME,
    constant_time_eq,
    extract_bearer_token,
    is_origin_allowed,
    verify_session_token,
)
from aja.config import PROJECT_ROOT
from aja.core.events import (
    ApprovalRequested,
    CoreEvent,
    Delta,
    Error,
    Final,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
)
from aja.messaging.envelope import Attachment, InboundMessage, Kind

logger = logging.getLogger(__name__)

# Keepalive interval chosen well below Cloudflare's 100s idle timeout.
WS_KEEPALIVE_INTERVAL_SECONDS = 30.0

MAX_TRANSCRIBE_BYTES = 15 * 1024 * 1024  # 15 MiB
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_INLINE_TEXT_ATTACHMENT_BYTES = 32 * 1024  # 32 KiB per attached text file

_ALLOWED_MODES = frozenset({"BUILD", "PLAN"})
_PLAN_MODE_PREFIX = (
    "[MODE: PLAN - Strictly Read-Only Architecture Planning]\n"
    "Do not edit files or execute destructive commands. "
    "Produce a structured plan, checklist, and risk assessment.\n\n"
)

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_IMAGE_EXT_MIME: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_TEXT_FILE_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".json",
        ".csv",
        ".log",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".css",
        ".yaml",
        ".yml",
        ".toml",
        ".diff",
        ".patch",
        ".sql",
        ".sh",
    }
)
_ALLOWED_UPLOAD_EXTENSIONS = _IMAGE_EXTENSIONS | _TEXT_FILE_EXTENSIONS

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_SAFE_UPLOAD_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_UPLOAD_META_SUFFIX = ".meta.json"


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class CreateSessionRequest(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = Field(default=None, max_length=120)
    model: Optional[str] = Field(default=None, max_length=160)
    active_agent: Optional[str] = Field(default=None, max_length=80)
    workspace: Optional[str] = Field(default=None, max_length=512)


class RenameSessionRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=80)


class ContextUpdateRequest(BaseModel):
    model: Optional[str] = Field(default=None, max_length=160)
    agent: Optional[str] = Field(default=None, max_length=80)
    mode: Optional[str] = Field(default=None, max_length=16)
    workspace: Optional[str] = Field(default=None, max_length=512)
    session_id: Optional[str] = Field(default=None, max_length=96)
    persist: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_session_id(session_id: str) -> str:
    clean = (session_id or "").strip()
    if (
        not clean
        or ".." in clean
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or not _SAFE_SESSION_ID_RE.match(clean)
    ):
        raise HTTPException(status_code=400, detail="Invalid session id.")
    return clean


def _sanitize_display_name(filename: Optional[str], fallback: str = "upload") -> str:
    raw = Path(filename or fallback).name
    cleaned = _SAFE_FILENAME_RE.sub("_", raw).strip("._-")
    return (cleaned or fallback)[:96]


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _json_safe(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "model_dump"):
        try:
            return _json_safe(value.model_dump())
        except Exception:
            pass
    return str(value)


def _serialize_core_event(
    ev: CoreEvent,
    *,
    turn_id: str,
    session_id: str,
) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "turn_id": turn_id,
        "session_id": session_id,
    }
    if isinstance(ev, Delta):
        base.update({"type": "Delta", "text": ev.text})
    elif isinstance(ev, ThinkingDelta):
        base.update({"type": "ThinkingDelta", "text": ev.text, "title": ev.title})
    elif isinstance(ev, ToolStarted):
        base.update(
            {
                "type": "ToolStarted",
                "name": ev.name,
                "args_summary": ev.args_summary,
                "call_id": ev.call_id,
            }
        )
    elif isinstance(ev, ToolFinished):
        base.update(
            {
                "type": "ToolFinished",
                "name": ev.name,
                "success": bool(ev.success),
                "duration_ms": float(ev.duration_ms or 0),
                "diff_output": ev.diff_output,
                "output_path": ev.output_path,
                "call_id": ev.call_id,
                "output": ev.output,
            }
        )
    elif isinstance(ev, ApprovalRequested):
        base.update(
            {
                "type": "ApprovalRequested",
                "approval_id": ev.approval_id,
                "reason": ev.reason,
            }
        )
    elif isinstance(ev, Error):
        base.update(
            {
                "type": "Error",
                "code": ev.code,
                "message": ev.message,
                "recoverable": bool(ev.recoverable),
            }
        )
    elif isinstance(ev, Final):
        base.update(
            {
                "type": "Final",
                "text": ev.text,
                "artifacts": _json_safe(ev.artifacts or {}),
                "usage": _json_safe(ev.usage) if ev.usage is not None else None,
            }
        )
    else:
        base.update({"type": type(ev).__name__, "payload": _json_safe(ev)})
    return base


def _session_summary(raw: Dict[str, Any]) -> Dict[str, Any]:
    history = raw.get("history") or []
    return {
        "id": str(raw.get("id") or ""),
        "title": str(raw.get("title") or "New session"),
        "model": str(raw.get("model") or ""),
        "active_agent": str(raw.get("active_agent") or "generalist"),
        "workspace": str(raw.get("workspace") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "message_count": len(history) if isinstance(history, list) else 0,
    }


def _normalize_history(history: Any) -> List[Dict[str, Any]]:
    if not isinstance(history, list):
        return []
    out: List[Dict[str, Any]] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        role = str(entry.get("role") or "")
        if role not in ("user", "assistant", "system", "tool"):
            continue
        content = entry.get("content")
        text = content if isinstance(content, str) else _json_safe(content)
        item: Dict[str, Any] = {"role": role, "content": text if isinstance(text, str) else str(text)}
        for extra_key in ("timestamp", "thinking", "tools", "name", "tool_call_id"):
            if extra_key in entry and entry[extra_key] is not None:
                item[extra_key] = _json_safe(entry[extra_key])
        out.append(item)
    return out


def _get_allowed_workspaces(default_workspace: Path) -> List[str]:
    roots: List[Path] = [default_workspace.resolve()]
    raw_extra = (os.getenv("AJA_ALLOWED_WORKSPACES") or "").strip()
    if raw_extra:
        for part in raw_extra.split(os.pathsep):
            cleaned = part.strip()
            if not cleaned:
                continue
            try:
                resolved = Path(cleaned).expanduser().resolve()
                if resolved.is_dir() and resolved not in roots:
                    roots.append(resolved)
            except OSError:
                continue
    return [str(p) for p in roots]


def _resolve_workspace_choice(candidate: str, allowed_roots: List[str]) -> str:
    raw = (candidate or "").strip()
    if not raw or "\x00" in raw:
        raise HTTPException(status_code=400, detail="Invalid workspace path.")
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail="Invalid workspace path.") from exc
    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail="Workspace directory does not exist.")
    for root in allowed_roots:
        try:
            root_path = Path(root).resolve()
            if resolved == root_path or resolved.is_relative_to(root_path):
                return str(resolved)
        except OSError:
            continue
    raise HTTPException(
        status_code=403,
        detail="Workspace path is outside allowed workspace roots.",
    )


def _stt_configured() -> bool:
    return bool(
        os.getenv("GOOGLE_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("AI_KEY")
        or os.getenv("OPENAI_API_KEY")
        or (os.getenv("AJA_STT_PREFER_LOCAL") or "").strip().lower() in ("1", "true", "yes")
    )


async def _read_upload_limited(upload: UploadFile, max_bytes: int) -> bytes:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum size of {max_bytes // (1024 * 1024)} MiB.",
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    return data


def _resolve_upload_file(uploads_dir: Path, upload_id: str) -> tuple[Path, Dict[str, Any]]:
    if not _SAFE_UPLOAD_ID_RE.match(upload_id or ""):
        raise HTTPException(status_code=400, detail="Invalid upload id.")
    base = uploads_dir.resolve()
    meta_path = (base / f"{upload_id}{_UPLOAD_META_SUFFIX}").resolve()
    if not meta_path.is_relative_to(base) or not meta_path.is_file():
        raise HTTPException(status_code=404, detail="Upload not found.")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=404, detail="Upload metadata unavailable.") from exc
    stored_name = str(meta.get("stored_name") or "")
    if not stored_name or "/" in stored_name or "\\" in stored_name or ".." in stored_name:
        raise HTTPException(status_code=404, detail="Upload not found.")
    file_path = (base / stored_name).resolve()
    if not file_path.is_relative_to(base) or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Upload file not found.")
    return file_path, meta


def _ws_pwa_auth_status(
    websocket: WebSocket,
    *,
    api_token_provider: Callable[[], str],
    auth_mode_provider: Callable[[], str],
    cf_verifier_provider: Callable[[], Any],
    allowed_origins_provider: Callable[[], List[str]],
) -> int:
    """Strict PWA WebSocket auth: NO ``?token=`` query param allowed.

    Returns ``0`` when authorized, ``1008`` on Origin mismatch, or ``4401`` on
    missing/invalid credentials (or forbidden ``?token=`` query parameter).
    """
    if "token" in websocket.query_params:
        return 4401

    api_token = api_token_provider() or ""
    mode = auth_mode_provider()
    cf_verifier = cf_verifier_provider()

    bearer = extract_bearer_token(websocket.headers)
    cookies = getattr(websocket, "cookies", None) or {}
    session_cookie = cookies.get(SESSION_COOKIE_NAME) or ""

    bearer_ok = bool(api_token and bearer and constant_time_eq(api_token, bearer))
    session_cookie_ok = bool(
        api_token and session_cookie and verify_session_token(session_cookie, api_token)
    )

    cf_header_jwt = (websocket.headers.get("cf-access-jwt-assertion") or "").strip()
    cf_cookie_jwt = (cookies.get("CF_Authorization") or "").strip()
    cf_used_cookie = bool(not cf_header_jwt and cf_cookie_jwt)

    token_ok = bearer_ok or session_cookie_ok
    used_cookie = bool(not bearer_ok and session_cookie_ok)

    if mode == "token":
        if not token_ok:
            return 4401
    else:
        cf_jwt = cf_header_jwt or cf_cookie_jwt
        cf_ok = bool(getattr(cf_verifier, "enabled", False) and cf_verifier.verify(cf_jwt))
        if mode == "cf_only":
            if not cf_ok:
                return 4401
            used_cookie = cf_used_cookie
        else:
            if not (cf_ok and token_ok):
                return 4401
            used_cookie = used_cookie or cf_used_cookie

    origin = websocket.headers.get("origin")
    if used_cookie or origin is not None:
        req_host = websocket.headers.get("host")
        ws_url = getattr(websocket, "url", None)
        req_scheme = websocket.headers.get("x-forwarded-proto") or getattr(
            ws_url, "scheme", None
        )
        if not is_origin_allowed(
            origin,
            allowed_origins_provider(),
            req_host,
            request_scheme=req_scheme,
        ):
            return 1008

    return 0


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def register_pwa_routes(
    app: FastAPI,
    *,
    verify_token_dep: Callable[..., Any],
    api_token_provider: Callable[[], str],
    auth_mode_provider: Callable[[], str],
    cf_verifier_provider: Callable[[], Any],
    allowed_origins_provider: Callable[[], List[str]],
    core_provider: Callable[[], Any],
    data_dir_provider: Callable[[], Path],
    push_supported_provider: Optional[Callable[[], bool]] = None,
) -> None:
    """Register Phase 1 ``/api/v1/`` PWA endpoints onto ``app``."""

    def _uploads_dir() -> Path:
        override = getattr(app.state, "pwa_uploads_dir", None)
        base = Path(override) if override is not None else (Path(data_dir_provider()) / "pwa_uploads")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _get_mode() -> str:
        mode = str(getattr(app.state, "pwa_mode", "BUILD") or "BUILD").upper()
        return mode if mode in _ALLOWED_MODES else "BUILD"

    def _get_workspace() -> str:
        ws = getattr(app.state, "pwa_workspace", None)
        if ws and Path(ws).is_dir():
            return str(Path(ws).resolve())
        return str(PROJECT_ROOT.resolve())

    def _resolve_active_model(core: Any) -> str:
        model = (getattr(core, "active_model", None) or "").strip()
        if model:
            return model
        try:
            from aja.llm import resolve_active_model_string

            return (resolve_active_model_string() or "").strip()
        except Exception:
            return ""

    def _model_supports_vision(model: str) -> bool:
        clean = (model or "").strip()
        if not clean:
            return False
        try:
            from aja.models.model_spec import parse_model_spec

            return bool(parse_model_spec(clean).has_vision)
        except Exception:
            return False

    def _safe_list_sessions(core: Any) -> List[Dict[str, Any]]:
        sessions = []
        if hasattr(core, "list_sessions"):
            try:
                sessions = list(core.list_sessions() or [])
            except Exception as exc:
                logger.warning("list_sessions failed: %s", exc)
        return sessions

    async def _safe_load_session(core: Any, session_id: str) -> Optional[Dict[str, Any]]:
        store = getattr(core, "_sessions", None)
        if store is None:
            return None
        getter = getattr(store, "get_session", None)
        if callable(getter):
            raw = await asyncio.to_thread(getter, session_id)
            return raw if isinstance(raw, dict) else None
        # Fallback for stores implementing only async load()
        loader = getattr(store, "load", None)
        if callable(loader):
            loaded = await loader(session_id)
            if isinstance(loaded, dict) and loaded.get("history"):
                return dict(loaded)
        return None

    # ------------------------------------------------------------------ #
    # Sessions
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/sessions", dependencies=[Depends(verify_token_dep)])
    async def list_pwa_sessions():
        core = await asyncio.to_thread(core_provider)
        raw_sessions = await asyncio.to_thread(_safe_list_sessions, core)
        summaries = [_session_summary(s) for s in raw_sessions if isinstance(s, dict) and s.get("id")]
        return {
            "sessions": summaries,
            "active_session_id": getattr(app.state, "pwa_active_session_id", None),
        }

    @app.post("/api/v1/sessions", dependencies=[Depends(verify_token_dep)], status_code=201)
    async def create_pwa_session(payload: CreateSessionRequest):
        core = await asyncio.to_thread(core_provider)
        session_id = (
            _validate_session_id(payload.id)
            if payload.id
            else f"pwa-{uuid.uuid4().hex[:12]}"
        )
        title = (payload.title or "New session").strip()[:120] or "New session"
        model = (payload.model or _resolve_active_model(core)).strip()
        agent = (payload.active_agent or getattr(core, "active_agent", "generalist") or "generalist").strip()
        workspace = _get_workspace()
        if payload.workspace:
            workspace = _resolve_workspace_choice(
                payload.workspace,
                _get_allowed_workspaces(PROJECT_ROOT),
            )

        store = getattr(core, "_sessions", None)
        record: Dict[str, Any]
        if store is not None and callable(getattr(store, "ensure_session_metadata", None)):
            record = await asyncio.to_thread(
                store.ensure_session_metadata,
                session_id,
                model=model,
                active_agent=agent,
                workspace=workspace,
                title=title,
            )
        elif store is not None and callable(getattr(store, "save", None)):
            state = {
                "id": session_id,
                "title": title,
                "model": model,
                "active_agent": agent,
                "workspace": workspace,
                "surface": "pwa",
                "history": [],
                "tasks": [],
            }
            await store.save(session_id, state)
            record = state
        else:
            raise HTTPException(status_code=503, detail="Session store is unavailable.")

        app.state.pwa_active_session_id = session_id
        return _session_summary(record)

    @app.get("/api/v1/sessions/{session_id}", dependencies=[Depends(verify_token_dep)])
    async def get_pwa_session(session_id: str):
        clean_id = _validate_session_id(session_id)
        core = await asyncio.to_thread(core_provider)
        raw = await _safe_load_session(core, clean_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        summary = _session_summary(raw)
        summary["history"] = _normalize_history(raw.get("history"))
        app.state.pwa_active_session_id = clean_id
        return summary

    @app.patch("/api/v1/sessions/{session_id}", dependencies=[Depends(verify_token_dep)])
    async def rename_pwa_session(session_id: str, payload: RenameSessionRequest):
        clean_id = _validate_session_id(session_id)
        core = await asyncio.to_thread(core_provider)
        store = getattr(core, "_sessions", None)
        renamer = getattr(store, "rename_session", None)
        if not callable(renamer):
            raise HTTPException(status_code=501, detail="Session rename is not supported by store.")
        existing = await _safe_load_session(core, clean_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        ok = await asyncio.to_thread(renamer, clean_id, payload.title)
        if not ok:
            raise HTTPException(status_code=400, detail="Invalid session title.")
        updated = await _safe_load_session(core, clean_id)
        return _session_summary(updated or existing)

    @app.delete("/api/v1/sessions/{session_id}", dependencies=[Depends(verify_token_dep)])
    async def delete_pwa_session(session_id: str):
        clean_id = _validate_session_id(session_id)
        core = await asyncio.to_thread(core_provider)
        deleted = False
        if hasattr(core, "delete_session"):
            deleted = bool(await asyncio.to_thread(core.delete_session, clean_id))
        if not deleted:
            raise HTTPException(status_code=404, detail="Session not found.")
        if getattr(app.state, "pwa_active_session_id", None) == clean_id:
            app.state.pwa_active_session_id = None
        return {"ok": True, "deleted": clean_id}

    @app.post("/api/v1/sessions/{session_id}/clear", dependencies=[Depends(verify_token_dep)])
    async def clear_pwa_session(session_id: str):
        clean_id = _validate_session_id(session_id)
        core = await asyncio.to_thread(core_provider)
        await core.clear_session(clean_id)
        return {"ok": True, "cleared": clean_id}

    # ------------------------------------------------------------------ #
    # Media (STT + Safe Upload)
    # ------------------------------------------------------------------ #

    @app.post("/api/v1/media/transcribe", dependencies=[Depends(verify_token_dep)])
    async def transcribe_media(file: UploadFile = File(...)):
        audio_bytes = await _read_upload_limited(file, MAX_TRANSCRIBE_BYTES)
        safe_name = _sanitize_display_name(file.filename, fallback="voice.webm")
        mime_type = (file.content_type or "audio/webm").split(";", 1)[0].strip().lower()
        if not mime_type.startswith("audio/") and mime_type not in ("video/webm", "application/octet-stream"):
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported audio MIME type: {mime_type}",
            )

        from aja.gateway.audio_transcriber import transcribe_audio

        transcript = await transcribe_audio(
            audio_bytes,
            mime_type=mime_type,
            filename=safe_name,
        )
        if not transcript:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Speech transcription is unavailable. Configure GEMINI_API_KEY, "
                    "OPENAI_API_KEY, or AJA_STT_PREFER_LOCAL=1."
                ),
            )
        return {
            "ok": True,
            "text": transcript.strip(),
            "filename": safe_name,
            "mime_type": mime_type,
        }

    @app.post("/api/v1/media/upload", dependencies=[Depends(verify_token_dep)], status_code=201)
    async def upload_media(file: UploadFile = File(...)):
        data = await _read_upload_limited(file, MAX_UPLOAD_BYTES)
        safe_name = _sanitize_display_name(file.filename, fallback="attachment.txt")
        ext = Path(safe_name).suffix.lower()
        if ext not in _ALLOWED_UPLOAD_EXTENSIONS:
            raise HTTPException(
                status_code=415,
                detail=f"File type '{ext or 'unknown'}' is not allowed.",
            )

        kind = "image" if ext in _IMAGE_EXTENSIONS else "file"
        guessed_mime = (
            _IMAGE_EXT_MIME.get(ext)
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        upload_id = uuid.uuid4().hex
        stored_name = f"{upload_id}{ext}"

        uploads_dir = _uploads_dir().resolve()
        dest_path = (uploads_dir / stored_name).resolve()
        meta_path = (uploads_dir / f"{upload_id}{_UPLOAD_META_SUFFIX}").resolve()
        if not dest_path.is_relative_to(uploads_dir) or not meta_path.is_relative_to(uploads_dir):
            raise HTTPException(status_code=400, detail="Invalid upload path.")

        active_model = ""
        vision_ok = True
        if kind == "image":
            try:
                core = await asyncio.to_thread(core_provider)
                active_model = _resolve_active_model(core)
                vision_ok = _model_supports_vision(active_model)
            except Exception:
                vision_ok = False

        meta: Dict[str, Any] = {
            "id": upload_id,
            "name": safe_name,
            "stored_name": stored_name,
            "kind": kind,
            "mime": guessed_mime,
            "size": len(data),
            "url": f"/api/v1/media/uploads/{upload_id}",
            "supported_by_chat": (kind != "image") or vision_ok,
            "note": (
                "Image uploaded and ready for vision chat."
                if (kind == "image" and vision_ok)
                else (
                    f"Image uploaded, but active model ({active_model or 'unknown'}) does not advertise vision support."
                    if kind == "image"
                    else "File uploaded safely."
                )
            ),
            "created_at": time.time(),
        }

        def _write_files() -> None:
            dest_path.write_bytes(data)
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

        await asyncio.to_thread(_write_files)
        return meta

    @app.get("/api/v1/media/uploads/{upload_id}", dependencies=[Depends(verify_token_dep)])
    async def download_media_upload(upload_id: str):
        file_path, meta = await asyncio.to_thread(_resolve_upload_file, _uploads_dir(), upload_id)
        is_image = meta.get("kind") == "image"
        headers = {"X-Content-Type-Options": "nosniff"}
        if not is_image:
            dl_name = _sanitize_display_name(meta.get("name"), "file")
            headers["Content-Disposition"] = f'attachment; filename="{dl_name}"'
        return FileResponse(
            file_path,
            media_type=str(meta.get("mime") or "application/octet-stream"),
            headers=headers,
        )

    # ------------------------------------------------------------------ #
    # Meta & Context
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/meta", dependencies=[Depends(verify_token_dep)])
    async def get_pwa_meta():
        from aja.interface.tui_widgets.model_catalog import list_model_entries

        core = await asyncio.to_thread(core_provider)
        active_model = _resolve_active_model(core)
        active_agent = getattr(core, "active_agent", "generalist")
        models = [
            {
                "id": entry.id,
                "provider": entry.provider,
                "label": entry.label,
                "context_window": entry.context_window,
                "configured": entry.configured,
                "active": entry.active,
                "local": entry.local,
            }
            for entry in list_model_entries(active_model=active_model)
        ]
        agents = []
        if hasattr(core, "list_available_agents"):
            try:
                agents = list(core.list_available_agents() or [])
            except Exception as exc:
                logger.warning("list_available_agents failed: %s", exc)

        workspaces = _get_allowed_workspaces(PROJECT_ROOT)
        active_workspace = _get_workspace()
        if active_workspace not in workspaces:
            workspaces.insert(0, active_workspace)

        return {
            "active_model": active_model,
            "active_agent": active_agent,
            "active_mode": _get_mode(),
            "active_workspace": active_workspace,
            "modes": ["BUILD", "PLAN"],
            "models": models,
            "agents": agents,
            "workspaces": workspaces,
            "server_status": {
                "ok": True,
                "auth_mode": auth_mode_provider(),
                "vision_supported": _model_supports_vision(active_model),
                "stt_configured": _stt_configured(),
                "push_supported": bool(push_supported_provider()) if push_supported_provider else False,
                "ws_keepalive_seconds": int(WS_KEEPALIVE_INTERVAL_SECONDS),
            },
        }

    @app.post("/api/v1/context", dependencies=[Depends(verify_token_dep)])
    async def update_pwa_context(payload: ContextUpdateRequest):
        core = await asyncio.to_thread(core_provider)
        updated: Dict[str, Any] = {}

        if payload.model is not None:
            model = payload.model.strip()
            if not model:
                raise HTTPException(status_code=400, detail="Model cannot be empty.")
            core.set_active_model(model)
            updated["active_model"] = model
            if payload.persist:
                from aja.interface.tui_widgets.model_catalog import persist_active_model

                await asyncio.to_thread(
                    persist_active_model,
                    model,
                    data_dir=Path(data_dir_provider()),
                )

        if payload.agent is not None:
            agent = payload.agent.strip()
            if not agent:
                raise HTTPException(status_code=400, detail="Agent cannot be empty.")
            try:
                specialist = core.set_active_agent(agent)
                updated["active_agent"] = getattr(specialist, "name", None) or getattr(
                    core, "active_agent", agent
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Unknown agent '{agent}': {exc}") from exc

        if payload.mode is not None:
            mode = payload.mode.strip().upper()
            if mode not in _ALLOWED_MODES:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid mode. Expected 'BUILD' or 'PLAN'.",
                )
            app.state.pwa_mode = mode
            updated["active_mode"] = mode

        if payload.workspace is not None:
            resolved_ws = _resolve_workspace_choice(
                payload.workspace,
                _get_allowed_workspaces(PROJECT_ROOT),
            )
            app.state.pwa_workspace = resolved_ws
            updated["active_workspace"] = resolved_ws

        if payload.session_id:
            clean_sid = _validate_session_id(payload.session_id)
            store = getattr(core, "_sessions", None)
            if (
                store is not None
                and callable(getattr(store, "ensure_session_metadata", None))
                and await _safe_load_session(core, clean_sid) is not None
            ):
                await asyncio.to_thread(
                    store.ensure_session_metadata,
                    clean_sid,
                    model=updated.get("active_model", ""),
                    active_agent=updated.get("active_agent", getattr(core, "active_agent", "generalist")),
                    workspace=updated.get("active_workspace", ""),
                )

        resolved_model = _resolve_active_model(core)
        return {
            "ok": True,
            "active_model": resolved_model,
            "active_agent": getattr(core, "active_agent", "generalist"),
            "active_mode": _get_mode(),
            "active_workspace": _get_workspace(),
            "vision_supported": _model_supports_vision(resolved_model),
        }

    # ------------------------------------------------------------------ #
    # Bidirectional Streaming Chat WebSocket
    # ------------------------------------------------------------------ #

    @app.websocket("/api/v1/chat/ws")
    async def pwa_chat_ws(websocket: WebSocket):
        status_code = await asyncio.to_thread(
            _ws_pwa_auth_status,
            websocket,
            api_token_provider=api_token_provider,
            auth_mode_provider=auth_mode_provider,
            cf_verifier_provider=cf_verifier_provider,
            allowed_origins_provider=allowed_origins_provider,
        )
        if status_code != 0:
            await websocket.close(code=status_code)
            return

        await websocket.accept()

        core = await asyncio.to_thread(core_provider)
        current_session_id = getattr(app.state, "pwa_active_session_id", None) or f"pwa-{uuid.uuid4().hex[:12]}"
        requested_sid = websocket.query_params.get("session_id")
        if requested_sid:
            try:
                current_session_id = _validate_session_id(requested_sid)
            except HTTPException:
                await websocket.send_json(
                    {"type": "error", "code": "INVALID_SESSION_ID", "message": "Invalid session_id."}
                )

        app.state.pwa_active_session_id = current_session_id
        send_lock = asyncio.Lock()
        active_turn_task: Optional[asyncio.Task[Any]] = None
        active_turn_id: Optional[str] = None

        async def _send_json(payload: Dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(payload)

        async def _keepalive_loop() -> None:
            while True:
                await asyncio.sleep(WS_KEEPALIVE_INTERVAL_SECONDS)
                try:
                    await _send_json({"type": "ping", "ts": time.time()})
                except (WebSocketDisconnect, RuntimeError):
                    logger.debug("PWA chat keepalive stopped: client disconnected.")
                    break

        def _build_attachments(raw_attachments: Any) -> List[Attachment]:
            if not isinstance(raw_attachments, list):
                return []
            built: List[Attachment] = []
            uploads_dir = _uploads_dir()
            for item in raw_attachments[:10]:
                if not isinstance(item, dict):
                    continue
                upload_id = str(item.get("id") or "").strip()
                if upload_id:
                    try:
                        file_path, meta = _resolve_upload_file(uploads_dir, upload_id)
                        att_kind = str(meta.get("kind") or "file")
                        att_size = file_path.stat().st_size if file_path.is_file() else 0
                        att_mime = str(meta.get("mime") or "")
                        if att_kind == "image" and not att_mime.lower().startswith("image/"):
                            att_mime = _IMAGE_EXT_MIME.get(file_path.suffix.lower(), att_mime)
                        file_data = (
                            file_path.read_bytes()
                            if (att_kind == "file" and att_size <= 256_000)
                            or (att_kind == "image" and 0 < att_size <= MAX_UPLOAD_BYTES)
                            else None
                        )
                        built.append(
                            Attachment(
                                kind=att_kind,
                                url=str(meta.get("url") or ""),
                                data=file_data,
                                mime=att_mime,
                                name=str(meta.get("name") or file_path.name),
                            )
                        )
                        continue
                    except HTTPException:
                        continue
                kind = str(item.get("kind") or "file").lower()
                if kind not in ("image", "file", "audio"):
                    kind = "file"
                built.append(
                    Attachment(
                        kind=kind,
                        url=str(item.get("url") or "") or None,
                        mime=str(item.get("mime") or ""),
                        name=_sanitize_display_name(item.get("name"), fallback="attachment"),
                    )
                )
            return built

        async def _run_turn(
            *,
            turn_id: str,
            session_id: str,
            user_text: str,
            mode: str,
            attachments: List[Attachment],
        ) -> None:
            nonlocal active_turn_task, active_turn_id
            attachment_blocks: List[str] = []
            for att in attachments:
                if att.kind == "file" and att.data:
                    raw_slice = att.data[:MAX_INLINE_TEXT_ATTACHMENT_BYTES]
                    decoded = raw_slice.decode("utf-8", errors="replace")
                    truncated = len(att.data) > MAX_INLINE_TEXT_ATTACHMENT_BYTES
                    suffix = "\n... [truncated]" if truncated else ""
                    label = _sanitize_display_name(att.name, fallback="attachment.txt")
                    attachment_blocks.append(
                        f"[Attached file: {label}]\n```\n{decoded}{suffix}\n```"
                    )
            prompt_text = user_text
            if attachment_blocks:
                joined_blocks = "\n\n".join(attachment_blocks)
                prompt_text = (
                    f"{user_text}\n\n{joined_blocks}" if user_text else joined_blocks
                )
            effective_text = (
                f"{_PLAN_MODE_PREFIX}{prompt_text}"
                if mode == "PLAN" and prompt_text
                else prompt_text
            )
            msg = InboundMessage(
                surface="pwa",
                chat_id=session_id,
                user_id="operator",
                text=effective_text,
                attachments=attachments,
                kind=Kind.IMAGE if any(a.kind == "image" for a in attachments) else Kind.TEXT,
            )
            await _send_json(
                {
                    "type": "turn_started",
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "user_text": user_text,
                    "mode": mode,
                }
            )
            try:
                async for event in core.handle(msg):
                    serialized = _serialize_core_event(event, turn_id=turn_id, session_id=session_id)
                    await _send_json(serialized)
            except asyncio.CancelledError:
                with suppress(Exception):
                    await _send_json(
                        {
                            "type": "turn_cancelled",
                            "turn_id": turn_id,
                            "session_id": session_id,
                        }
                    )
                raise
            except WebSocketDisconnect:
                logger.debug("PWA chat client disconnected during turn %s", turn_id)
            except Exception as exc:
                logger.exception("PWA chat turn %s failed", turn_id)
                with suppress(Exception):
                    await _send_json(
                        {
                            "type": "Error",
                            "code": "TURN_FAILED",
                            "message": str(exc),
                            "recoverable": True,
                            "turn_id": turn_id,
                            "session_id": session_id,
                        }
                    )
                    await _send_json(
                        {
                            "type": "Final",
                            "text": f"Error: {exc}",
                            "artifacts": {"error": True},
                            "usage": None,
                            "turn_id": turn_id,
                            "session_id": session_id,
                        }
                    )
            finally:
                if active_turn_id == turn_id:
                    active_turn_task = None
                    active_turn_id = None

        await _send_json(
            {
                "type": "ready",
                "session_id": current_session_id,
                "active_model": _resolve_active_model(core),
                "active_agent": getattr(core, "active_agent", "generalist"),
                "mode": _get_mode(),
                "keepalive_seconds": int(WS_KEEPALIVE_INTERVAL_SECONDS),
            }
        )

        keepalive_task = asyncio.create_task(_keepalive_loop())
        try:
            while True:
                raw_msg = await websocket.receive_text()
                try:
                    data = json.loads(raw_msg)
                except (json.JSONDecodeError, ValueError):
                    await _send_json(
                        {"type": "error", "code": "INVALID_JSON", "message": "Expected valid JSON."}
                    )
                    continue
                if not isinstance(data, dict):
                    await _send_json(
                        {"type": "error", "code": "INVALID_PAYLOAD", "message": "Expected JSON object."}
                    )
                    continue

                msg_type = str(data.get("type") or "").strip().lower()
                if msg_type == "ping":
                    await _send_json({"type": "pong", "ts": time.time()})
                    continue
                if msg_type == "pong":
                    continue

                if msg_type == "cancel":
                    if active_turn_task is not None and not active_turn_task.done():
                        active_turn_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await active_turn_task
                    else:
                        await _send_json(
                            {
                                "type": "turn_cancelled",
                                "turn_id": active_turn_id,
                                "session_id": current_session_id,
                            }
                        )
                    continue

                if msg_type == "switch_session":
                    try:
                        new_sid = _validate_session_id(str(data.get("session_id") or ""))
                    except HTTPException:
                        await _send_json(
                            {
                                "type": "error",
                                "code": "INVALID_SESSION_ID",
                                "message": "Invalid session_id.",
                            }
                        )
                        continue
                    if active_turn_task is not None and not active_turn_task.done():
                        active_turn_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await active_turn_task
                    current_session_id = new_sid
                    app.state.pwa_active_session_id = new_sid
                    await _send_json(
                        {"type": "session_switched", "session_id": current_session_id}
                    )
                    continue

                if msg_type == "message":
                    if active_turn_task is not None and not active_turn_task.done():
                        await _send_json(
                            {
                                "type": "error",
                                "code": "TURN_BUSY",
                                "message": "A turn is already running. Cancel it first.",
                            }
                        )
                        continue
                    req_sid = data.get("session_id")
                    if req_sid:
                        try:
                            current_session_id = _validate_session_id(str(req_sid))
                            app.state.pwa_active_session_id = current_session_id
                        except HTTPException:
                            await _send_json(
                                {
                                    "type": "error",
                                    "code": "INVALID_SESSION_ID",
                                    "message": "Invalid session_id.",
                                }
                            )
                            continue

                    user_text = str(data.get("text") or "").strip()
                    attachments = await asyncio.to_thread(
                        _build_attachments, data.get("attachments")
                    )
                    if not user_text and not attachments:
                        await _send_json(
                            {
                                "type": "error",
                                "code": "EMPTY_MESSAGE",
                                "message": "Message text or attachment is required.",
                            }
                        )
                        continue

                    mode = str(data.get("mode") or _get_mode()).strip().upper()
                    if mode not in _ALLOWED_MODES:
                        mode = _get_mode()

                    turn_id = f"turn-{uuid.uuid4().hex[:10]}"
                    active_turn_id = turn_id
                    active_turn_task = asyncio.create_task(
                        _run_turn(
                            turn_id=turn_id,
                            session_id=current_session_id,
                            user_text=user_text,
                            mode=mode,
                            attachments=attachments,
                        )
                    )
                    continue

                await _send_json(
                    {
                        "type": "error",
                        "code": "UNKNOWN_MESSAGE_TYPE",
                        "message": f"Unknown message type: {msg_type or '(empty)'}",
                    }
                )
        except WebSocketDisconnect:
            logger.debug("PWA chat websocket disconnected cleanly (session=%s)", current_session_id)
        finally:
            keepalive_task.cancel()
            with suppress(asyncio.CancelledError):
                await keepalive_task
            if active_turn_task is not None and not active_turn_task.done():
                active_turn_task.cancel()
                with suppress(asyncio.CancelledError):
                    await active_turn_task


# ---------------------------------------------------------------------------
# SPA static serving (registered AFTER all API / WS routes)
# ---------------------------------------------------------------------------


def register_spa_routes(app: FastAPI, static_dir: Path) -> None:
    """Mount built PWA static assets and explicit SPA navigation fallbacks.

    Must be invoked AFTER all ``/api/*``, ``/ws/*``, and legacy routes so
    unknown ``/api/*`` paths and missing ``/assets/*`` files return real 404s.
    """
    assets_dir = static_dir / "assets"
    icons_dir = static_dir / "icons"

    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="pwa_assets")
    if icons_dir.is_dir():
        app.mount("/icons", StaticFiles(directory=str(icons_dir)), name="pwa_icons")

    def _serve_file(filename: str, *, media_type: str, headers: Optional[Dict[str, str]] = None):
        target = (static_dir / filename).resolve()
        if not target.is_relative_to(static_dir.resolve()) or not target.is_file():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(target, media_type=media_type, headers=headers or {})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def pwa_manifest():
        return _serve_file(
            "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js", include_in_schema=False)
    def pwa_service_worker():
        return _serve_file(
            "sw.js",
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/",
            },
        )

    @app.get("/theme-init.js", include_in_schema=False)
    def pwa_theme_init():
        return _serve_file(
            "theme-init.js",
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/registerSW.js", include_in_schema=False)
    def pwa_register_sw():
        return _serve_file(
            "registerSW.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def pwa_favicon():
        ico_path = static_dir / "favicon.ico"
        if ico_path.is_file():
            return FileResponse(ico_path, media_type="image/x-icon")
        png_path = static_dir / "icons" / "icon-192.png"
        if png_path.is_file():
            return FileResponse(png_path, media_type="image/png")
        raise HTTPException(status_code=404, detail="Favicon not found")

    def _spa_index():
        index_file = static_dir / "index.html"
        if index_file.is_file():
            return FileResponse(
                index_file,
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache"},
            )
        return JSONResponse({"status": "ok", "app": "/app"})

    for route_path in ("/", "/chat", "/approvals", "/vault", "/schedule"):
        app.add_api_route(
            route_path,
            _spa_index,
            methods=["GET"],
            include_in_schema=False,
        )
