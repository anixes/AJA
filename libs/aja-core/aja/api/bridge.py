import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from aja.api.app_context import (
    AppContext,
    get_app_context as _get_app_context,  # noqa: F401
    set_app_context,  # noqa: F401
)
from aja.api.auth import (
    SESSION_COOKIE_NAME,
    CloudflareAccessVerifier,
    build_session_cookie_kwargs,
    constant_time_eq,
    create_session_token,
    extract_bearer_token,
    extract_cf_access_jwt,
    is_origin_allowed,
    resolve_auth_mode,
    verify_session_token,
)
from aja.api.push import WebPushDispatcher, register_pwa_push_routes
from aja.api.pwa_ops_routes import register_pwa_ops_routes
from aja.api.pwa_routes import register_pwa_routes, register_spa_routes
from aja.api.routes import attach_route_groups
from aja.api.services import approval_service as _approval_service
from aja.api.services.approval_service import (  # noqa: E402,F401
    analyze_shell_command,
    approval_is_expired,
    build_approval_object,
    build_dry_run_summary,
    build_rollback_path,
    format_approval_for_mobile,
    normalize_risk_level,
    run_file_guardian_check,
    run_shell_command,
)


def get_pending_approval_by_id(request_id: str):
    return _approval_service.get_pending_approval_by_id(
        request_id,
        memory_provider=lambda: get_aja_memory(),
    )


async def approve_runtime_approval(request_id: str, user_id: int | None = None):
    return await _approval_service.approve_runtime_approval(
        request_id,
        user_id=user_id,
        memory_provider=lambda: get_aja_memory(),
        guardian_runner=lambda cmd: run_file_guardian_check(cmd),
        shell_runner=lambda cmd: run_shell_command(cmd),
        timeout=TELEGRAM_COMMAND_TIMEOUT,
    )


def reject_runtime_approval(request_id: str, user_id: int | None = None):
    return _approval_service.reject_runtime_approval(
        request_id,
        user_id=user_id,
        memory_provider=lambda: get_aja_memory(),
    )
from aja.api.services.command_policy import (
    analyze_shell_command as analyze_shell_command_policy,
)
from aja.api.services.config_store import (  # noqa: E402,F401
    load_config as _load_config_store,
    mask_api_key,
    save_config as _save_config_store,
)
from aja.api.services.telegram_gateway import (  # noqa: E402,F401
    _escape_mdv2,
    build_aja_chat_context,
    build_aja_help,
    build_supported_command,
    deliver_executive_review,
    execute_aja_command_sync,
    format_status_for_mobile,
    generate_aja_chat_reply,
    generate_definition_of_done,
    get_telegram_message,
    seconds_until_tonight,
    send_communication_if_supported,
    send_telegram_message,
)
from aja.config import DATA_DIR, PROJECT_ROOT
from aja.memory.secretary import (
    AJAMemory,
    format_communication_for_mobile,
    format_tasks_for_mobile,
    get_aja_memory,
    parse_communication_intent,
    parse_task_intent,
)
from aja.gateway.auth import get_allowlist, is_user_authorized
from aja.security.command_guard import (  # noqa: F401
    ASK_BINARIES,
    ASK_PATTERNS,
    DENY_BINARIES,
    DENY_PATTERNS,
)
from aja.utils.maintenance import run_maintenance
from aja.utils.redact import redact_secrets


_core_lock = threading.Lock()


def get_or_create_conversation_core(target_app: FastAPI | None = None):
    """Return the shared ConversationCore singleton on ``app.state.core``.

    Reuses any instance injected by ``serve.py``; otherwise lazily builds one
    backed by ``FileSessionStore`` under a lock.
    """
    resolved_app = target_app if target_app is not None else app
    existing = getattr(resolved_app.state, "core", None)
    if existing is not None:
        return existing
    with _core_lock:
        existing = getattr(resolved_app.state, "core", None)
        if existing is not None:
            return existing
        from aja.config import CONFIG
        from aja.core.conversation import ConversationCore
        from aja.interface.tui_widgets.sessions import FileSessionStore
        from aja.llm import get_gateway_for_model, resolve_active_model_string
        from aja.orchestration.tools.executor import ToolExecutor
        from aja.orchestration.tools.native import NativeToolRegistry

        gw, _ = get_gateway_for_model(resolve_active_model_string())
        core = ConversationCore(
            gateway=gw,
            tools_registry=NativeToolRegistry(),
            executor=ToolExecutor(),
            sessions=FileSessionStore(),
            loop_overrides={"settings": CONFIG.swarm_settings},
        )
        resolved_app.state.core = core
        return core


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure app.state.core attribute exists without eagerly booting an LLM
    # gateway when background services are disabled (e.g., unit tests).
    if not hasattr(app.state, "core"):
        app.state.core = None

    # Startup: Launch Telegram Poller if token is available. Opt-out for
    # tests/headless embeds: a second poller steals Telegram getUpdates
    # from the live gateway (Conflict -> dropped messages).
    background_disabled = bool(os.getenv("AJA_BRIDGE_BACKGROUND_DISABLED"))
    polling_task = None
    if TELEGRAM_BOT_TOKEN and not background_disabled:
        print("[*] AJA Voice Gateway: Initializing Telegram Poller...")
        polling_task = asyncio.create_task(telegram_polling_loop())

    # Launch Maintenance Service in a background thread. Opt out with
    # AJA_BRIDGE_BACKGROUND_DISABLED=1 (tests, aja serve where the scheduler
    # already owns periodic pruning).
    maintenance_stop = threading.Event()
    maintenance_thread: threading.Thread | None = None
    if not background_disabled:
        print("[*] AJA Core: Initializing Maintenance Service...")
        maintenance_thread = threading.Thread(
            target=run_maintenance,
            kwargs={"stop_event": maintenance_stop},
            daemon=True,
        )
        maintenance_thread.start()

    # Start Web Push dispatcher (reuses one aiohttp.ClientSession for all pushes).
    push_dispatcher = getattr(app.state, "push_dispatcher", None)
    if push_dispatcher is not None:
        await push_dispatcher.start(
            subscribe_bus=None if background_disabled else bus
        )

    yield

    # Shutdown
    core = getattr(app.state, "core", None)
    flush_fn = getattr(core, "flush_vector_indexing", None) if core is not None else None
    if callable(flush_fn):
        try:
            await asyncio.wait_for(flush_fn(), timeout=5.0)
        except Exception as exc:
            logger.debug("flush_vector_indexing during bridge shutdown failed: %s", exc)
    if push_dispatcher is not None:
        await push_dispatcher.close()
    maintenance_stop.set()
    if maintenance_thread is not None and maintenance_thread.is_alive():
        maintenance_thread.join(timeout=2.0)
    if polling_task:
        print("[*] AJA Voice Gateway: Stopping Telegram Poller...")
        polling_task.cancel()
        with suppress(asyncio.CancelledError):
            await polling_task


app = FastAPI(lifespan=lifespan)
attach_route_groups(app)

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "media-src 'self' blob:; "
    "manifest-src 'self'; "
    "worker-src 'self'; "
    "connect-src 'self' wss: ws:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), geolocation=(), microphone=(self)"
    )
    response.headers.setdefault("Content-Security-Policy", _CSP_HEADER)
    return response

_DEFAULT_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
    "http://localhost:5176",
    "http://127.0.0.1:5176",
    "http://localhost:5177",
    "http://127.0.0.1:5177",
    "http://localhost:5178",
    "http://127.0.0.1:5178",
]


def _resolve_allowed_origins() -> list[str]:
    """Resolve CORS allow_origins from AJA_ALLOWED_ORIGINS or loopback defaults.

    Wildcard ``*`` is rejected because ``allow_credentials=True`` is enabled.
    """
    raw = (os.getenv("AJA_ALLOWED_ORIGINS") or "").strip()
    if raw:
        origins = [
            origin.strip().rstrip("/")
            for origin in raw.split(",")
            if origin.strip().rstrip("/")
        ]
        if "*" in origins:
            logger.warning(
                "Ignoring wildcard '*' in AJA_ALLOWED_ORIGINS because allow_credentials=True."
            )
            origins = [o for o in origins if o != "*"]
        if origins:
            return origins
    return list(_DEFAULT_ALLOWED_ORIGINS)


app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.exists():
    app.mount("/app", StaticFiles(directory=str(STATIC_DIR), html=True), name="app")


# Bridge constants are aliases of the AppContext snapshot so services and
# routes read one source of truth while preserving import-time env reads.
_ctx = _get_app_context()
RUNTIME_STATE_PATH = _ctx.runtime_state_path  # debug export only
BATON_DIR = _ctx.baton_dir
DEFAULT_API_TOKEN = _ctx.default_api_token
API_TOKEN = _ctx.api_token
TELEGRAM_HISTORY_PATH = _ctx.history_path
TELEGRAM_PENDING_PATH = _ctx.pending_path  # debug export only
APPROVAL_AUDIT_PATH = _ctx.audit_path  # debug export only
TELEGRAM_BOT_TOKEN = _ctx.telegram_bot_token
TELEGRAM_ALLOWED_USER_ID = _ctx.telegram_allowed_user_id
TELEGRAM_WEBHOOK_SECRET = _ctx.telegram_webhook_secret
TELEGRAM_COMMAND_TIMEOUT = _ctx.telegram_command_timeout
AJA_MEMORY_DIR = DATA_DIR / "lancedb"

logger = logging.getLogger(__name__)


_cf_verifier = CloudflareAccessVerifier(
    team_domain=_ctx.cf_access_team_domain,
    audience=_ctx.cf_access_aud,
)


def _get_auth_mode() -> str:
    raw = os.getenv("AJA_AUTH_MODE")
    effective_raw = raw if raw is not None else _ctx.auth_mode
    return resolve_auth_mode(effective_raw, _cf_verifier.enabled)


def _cookie_secure() -> bool:
    raw = os.getenv("AJA_COOKIE_SECURE")
    if raw is not None and raw.strip():
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(_ctx.cookie_secure)


async def _read_json_dict(
    request: Request, *, allow_empty: bool = False
) -> Dict[str, Any]:
    """Parse a JSON object request body, raising HTTP 400 on invalid payloads."""
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return {}
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")
    return body


def _verify_http_credentials(
    request: Request,
    *,
    allow_session_cookie: bool = True,
) -> str:
    """Verify request credentials under the active auth mode; returns mode."""
    mode = _get_auth_mode()
    bearer = extract_bearer_token(request.headers)
    bearer_ok = bool(API_TOKEN and bearer and constant_time_eq(bearer, API_TOKEN))
    cookie_ok = False
    if allow_session_cookie and API_TOKEN:
        session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        cookie_ok = verify_session_token(session_cookie, API_TOKEN)
    token_ok = bearer_ok or cookie_ok

    if mode == "token":
        if not token_ok:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return mode

    cf_jwt = extract_cf_access_jwt(request.headers, request.cookies)
    cf_ok = _cf_verifier.enabled and _cf_verifier.verify(cf_jwt)
    if mode == "cf_only":
        if not cf_ok:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return mode

    # "both" — defense-in-depth: require valid CF Access JWT AND app token/session.
    if not (cf_ok and token_ok):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return mode


def verify_token(request: Request):
    _verify_http_credentials(request, allow_session_cookie=True)


@app.post("/api/v1/auth/session")
def create_auth_session(request: Request, response: Response):
    """Exchange a valid Bearer token (or CF JWT in cf_only mode) for an HttpOnly cookie."""
    mode = _verify_http_credentials(request, allow_session_cookie=False)
    if not API_TOKEN:
        raise HTTPException(status_code=503, detail="API token is not configured.")
    session_token = create_session_token(API_TOKEN)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        session_token,
        **build_session_cookie_kwargs(secure=_cookie_secure()),
    )
    return {"ok": True, "auth_mode": mode}


@app.get("/api/v1/auth-ping", dependencies=[Depends(verify_token)])
def auth_ping():
    """Lightweight authenticated probe for PWA reconnect circuit breakers."""
    return {"ok": True, "auth_mode": _get_auth_mode()}


@app.post("/api/v1/auth/logout")
def logout_auth_session(response: Response):
    """Clear the HttpOnly PWA session cookie."""
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
    )
    return {"ok": True}


def is_loopback_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_bridge_bind():
    """Resolve the bridge bind address, refusing insecure default-token exposure.

    Binds loopback by default (AJA_BRIDGE_HOST opt-out). Refuses to start on a
    non-loopback host while the API token is still the well-known default.
    """
    host = os.getenv("AJA_BRIDGE_HOST", "127.0.0.1")
    port = int(os.getenv("AJA_BRIDGE_PORT", "8000"))
    if not is_loopback_host(host) and API_TOKEN == DEFAULT_API_TOKEN:
        raise SystemExit(
            "Refusing to bind the AJA bridge to a non-loopback address with the "
            "default API token. Set AJA_API_TOKEN explicitly (or drop "
            "AJA_BRIDGE_HOST to bind 127.0.0.1 for local development)."
        )
    return host, port



from aja.presence.state import get_system_state
from aja.runtime.event_bus import bus, EVENTS


class ConnectionManager:
    def __init__(self, max_queue_size: int = 128):
        self.active_connections: list[WebSocket] = []
        self.queues: list[asyncio.Queue] = []
        self._queue_loops: dict[int, asyncio.AbstractEventLoop] = {}
        self._lock = threading.Lock()
        self.max_queue_size = max_queue_size

    async def connect(self, websocket: WebSocket) -> asyncio.Queue:
        await websocket.accept()
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=self.max_queue_size)
        with self._lock:
            self.active_connections.append(websocket)
            self.queues.append(q)
            self._queue_loops[id(q)] = loop
        return q

    def disconnect(self, websocket: WebSocket, q: asyncio.Queue | None = None):
        with self._lock:
            if websocket in self.active_connections:
                self.active_connections.remove(websocket)
            if q is not None:
                if q in self.queues:
                    self.queues.remove(q)
                self._queue_loops.pop(id(q), None)

    async def broadcast(self, message: str):
        with self._lock:
            connections = list(self.active_connections)
        dead_connections = []
        for connection in connections:
            try:
                await connection.send_text(message)
            except Exception:
                dead_connections.append(connection)
        for dead in dead_connections:
            self.disconnect(dead)

    @staticmethod
    def _safe_put(q: asyncio.Queue, msg: Any, event_type: str) -> None:
        if q.full():
            with suppress(asyncio.QueueEmpty):
                q.get_nowait()
            logger.warning(
                "WS broadcast evicted oldest queued message for slow consumer (event=%s)",
                event_type,
            )
        with suppress(asyncio.QueueFull):
            q.put_nowait(msg)

    def broadcast_event(self, event_type: str, data: Any):
        msg = {"type": "event_broadcast", "event_type": event_type, "data": data}
        with self._lock:
            targets = [(q, self._queue_loops.get(id(q))) for q in self.queues]
        stale: list[asyncio.Queue] = []
        for q, loop in targets:
            if loop is None or loop.is_closed():
                stale.append(q)
                continue
            try:
                loop.call_soon_threadsafe(self._safe_put, q, msg, event_type)
            except RuntimeError:
                stale.append(q)
            except Exception as e:
                logger.warning(
                    "WS broadcast dropped event %s to a full/closed queue: %s",
                    event_type,
                    e,
                )
        if stale:
            with self._lock:
                for q in stale:
                    if q in self.queues:
                        self.queues.remove(q)
                    self._queue_loops.pop(id(q), None)


ws_manager = ConnectionManager()


def _setup_event_bus_subscriptions():
    for _event_name, event_type in EVENTS.items():
        def make_handler(etype):
            def handler(payload):
                ws_manager.broadcast_event(etype, payload)
            return handler
        bus.subscribe_once(event_type, make_handler(event_type), key=f"ws_manager:{event_type}")


_setup_event_bus_subscriptions()


def _ws_auth_status(websocket: WebSocket) -> int:
    """Validate WebSocket auth + CSWSH origin check.

    Returns ``0`` when authorized, ``1008`` on cookie Origin mismatch, or
    ``4401`` when missing/invalid credentials.
    """
    mode = _get_auth_mode()
    provided = websocket.query_params.get("token") or ""
    bearer = extract_bearer_token(websocket.headers)
    cookies = getattr(websocket, "cookies", None) or {}
    session_cookie = cookies.get(SESSION_COOKIE_NAME) or ""

    query_or_bearer_ok = bool(
        API_TOKEN
        and (
            (provided and constant_time_eq(API_TOKEN, provided))
            or (bearer and constant_time_eq(API_TOKEN, bearer))
        )
    )
    session_cookie_ok = bool(
        API_TOKEN and session_cookie and verify_session_token(session_cookie, API_TOKEN)
    )

    cf_header_jwt = (websocket.headers.get("cf-access-jwt-assertion") or "").strip()
    cf_cookie_jwt = (cookies.get("CF_Authorization") or "").strip()
    cf_used_cookie = bool(not cf_header_jwt and cf_cookie_jwt)

    token_ok = query_or_bearer_ok or session_cookie_ok
    used_cookie = (not query_or_bearer_ok and session_cookie_ok)

    if mode == "token":
        if not token_ok:
            return 4401
    else:
        cf_jwt = cf_header_jwt or cf_cookie_jwt
        cf_ok = _cf_verifier.enabled and _cf_verifier.verify(cf_jwt)
        if mode == "cf_only":
            if not cf_ok:
                return 4401
            used_cookie = cf_used_cookie
        else:
            if not (cf_ok and token_ok):
                return 4401
            used_cookie = used_cookie or cf_used_cookie

    if used_cookie:
        origin = websocket.headers.get("origin")
        req_host = websocket.headers.get("host")
        ws_url = getattr(websocket, "url", None)
        req_scheme = websocket.headers.get("x-forwarded-proto") or getattr(
            ws_url, "scheme", None
        )
        if not is_origin_allowed(
            origin,
            _resolve_allowed_origins(),
            req_host,
            request_scheme=req_scheme,
        ):
            return 1008

    return 0


def _ws_token_ok(websocket: WebSocket) -> bool:
    """Authenticate a websocket via ?token=, Bearer header, session cookie, or CF JWT."""
    return _ws_auth_status(websocket) == 0


def _json_diff_hash(payload: Any, *, strip_keys: frozenset[str] = frozenset()) -> str:
    """Stable SHA-256 hash of a JSON-serializable payload excluding volatile keys."""
    def _strip(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: _strip(v) for k, v in obj.items() if k not in strip_keys}
        if isinstance(obj, list):
            return [_strip(item) for item in obj]
        return obj

    canonical = json.dumps(_strip(payload), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_VOLATILE_STREAM_KEYS = frozenset({"timestamp", "last_pulse"})
_RUNTIME_STREAM_VOLATILE_KEYS = _VOLATILE_STREAM_KEYS | frozenset(
    {"cpu_percent", "memory_mb", "load"}
)


@app.get("/health")
def health_probe():
    """Minimal unauthenticated liveness probe (no system details)."""
    return {"ok": True}


@app.websocket("/ws/mobile")
async def websocket_endpoint(websocket: WebSocket):
    status_code = await asyncio.to_thread(_ws_auth_status, websocket)
    if status_code != 0:
        await websocket.close(code=status_code)
        return
    q = await ws_manager.connect(websocket)
    try:
        initial_state = await asyncio.to_thread(get_system_state)
        last_state_hash = _json_diff_hash(initial_state, strip_keys=_VOLATILE_STREAM_KEYS)
        await websocket.send_json({"type": "state_update", "data": initial_state})
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=30.0)
                await websocket.send_json(msg)
            except asyncio.TimeoutError:
                state = await asyncio.to_thread(get_system_state)
                state_hash = _json_diff_hash(state, strip_keys=_VOLATILE_STREAM_KEYS)
                if state_hash != last_state_hash:
                    last_state_hash = state_hash
                    await websocket.send_json({"type": "state_update", "data": state})
                else:
                    await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, q)
    except Exception:
        ws_manager.disconnect(websocket, q)


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def append_telegram_history(event: dict):
    TELEGRAM_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {"created_at": now_iso(), **event}
    with TELEGRAM_HISTORY_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=True) + "\n")


def append_approval_audit(event: dict):
    """Persist an approval audit entry to LanceDB (authoritative) and JSONL (debug export)."""
    get_aja_memory().log_approval_audit(
        {
            "approval_id": event.get("id", "unknown"),
            "action": event.get("action", "unknown"),
            "requester_source": event.get("requester_source"),
            "command": event.get("command"),
            "risk_level": event.get("risk_level"),
            "reasons": event.get("reasons"),
            "exit_code": event.get("exit_code"),
            "note": event.get("note"),
        }
    )
    # Debug export to JSONL (optional, non-authoritative)
    try:
        APPROVAL_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {"created_at": now_iso(), **event}
        with APPROVAL_AUDIT_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=True) + "\n")
    except Exception as e:
        logger.warning("Failed to append approval audit entry: %s", e)


def save_runtime_state(state: dict):
    """Write a debug snapshot of runtime state to JSON. Not authoritative — LanceDB is."""
    try:
        RUNTIME_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        RUNTIME_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("Failed to write runtime state snapshot: %s", e)


def add_runtime_event(event: dict):
    """Append a runtime event to LanceDB (authoritative source of truth)."""
    get_aja_memory().add_runtime_event(
        {
            "event_type": event.get("type", "INFO"),
            "tool": event.get("tool"),
            "message": event.get("message", ""),
            "command": event.get("command"),
            "root_binary": event.get("rootBinary"),
            "level": event.get("level"),
            "metadata": {
                k: v
                for k, v in event.items()
                if k
                not in {"type", "tool", "message", "command", "rootBinary", "level"}
            },
        }
    )


def set_runtime_pending_approval(approval: dict | None):
    """Mark pending approval resolved (None) or write a new approval row to LanceDB."""
    if approval is None:
        # Expire any remaining 'pending' rows (belt-and-suspenders)
        mem = get_aja_memory()
        active = mem.get_active_approval()
        if active:
            mem.update_approval(active["approval_id"], "resolved", "Cleared by system.")
    else:
        # The canonical write happens in create_approval_in_db; this is a no-op guard.
        pass


def create_approval_in_db(approval: dict) -> str:
    """Persist a new approval object to LanceDB and return the approval_id."""
    return get_aja_memory().create_approval(
        {
            "approval_id": approval.get("id"),
            "tool": approval.get("tool", "bash"),
            "command": approval.get("command"),
            "command_preview": approval.get("commandPreview")
            or approval.get("command"),
            "action_type": approval.get("actionType"),
            "root_binary": approval.get("rootBinary"),
            "risk_level": approval.get("riskLevel", "medium"),
            "level": approval.get("level"),
            "reasons": approval.get("reasons", []),
            "operator_reason": approval.get("operatorReason"),
            "rollback_path": approval.get("rollbackPath"),
            "dry_run_summary": approval.get("dryRunSummary"),
            "requester_source": approval.get("requesterSource", "CLI"),
            "telegram_meta": approval.get("telegram") or {},
            "expires_at": approval.get("expiresAt"),
        }
    )


def load_telegram_pending():
    """Returns active pending approvals keyed by approval_id (read from LanceDB)."""
    active = get_aja_memory().get_active_approval()
    if not active:
        return {}
    return {active["approval_id"]: active}


def save_telegram_pending(data: dict):
    """No-op: Telegram approvals now live in aja_approvals table."""
    # Debug export only
    try:
        TELEGRAM_PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
        TELEGRAM_PENDING_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("Failed to write telegram pending debug export: %s", e)


def compact_text(value: str, limit: int = 1800):
    text = (value or "").strip()
    if not text:
        return "(no output)"
    text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    if len(text) <= limit:
        return text
    return text[: limit - 80].rstrip() + "\n\n... output trimmed for Telegram."


# get_secretary_memory is now imported from aja.memory.secretary





def ensure_telegram_secret(secret_header: str | None):
    if TELEGRAM_WEBHOOK_SECRET and secret_header != TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid Telegram webhook secret.")





async def execute_telegram_command(text: str, user_id: int, chat_id: int | str):
    normalized = " ".join((text or "").strip().split())
    lower = normalized.lower()

    if lower.startswith("/handover "):
        otc = normalized.split(maxsplit=1)[1].strip()
        try:
            from aja.orchestration.handover import HandoverManager

            manager = HandoverManager()
            session_data = manager.resolve_otc(otc)
            if session_data:
                # Update whitelist if this was an anonymous handover
                global TELEGRAM_ALLOWED_USER_ID
                import aja.config as _aja_cfg
                existing_raw = (get_allowlist("telegram") or "").strip()
                existing_ids = [u.strip() for u in existing_raw.split(",") if u.strip()]
                uid_str = str(user_id)
                if uid_str not in existing_ids and "*" not in existing_ids:
                    existing_ids.append(uid_str)
                updated_allow = ",".join(existing_ids)
                TELEGRAM_ALLOWED_USER_ID = updated_allow
                os.environ["TELEGRAM_ALLOWED_USER_ID"] = updated_allow
                if "TELEGRAM_ALLOWED_USER_IDS" in os.environ:
                    os.environ["TELEGRAM_ALLOWED_USER_IDS"] = updated_allow
                _aja_cfg.TELEGRAM_ALLOWED_USER_ID = updated_allow
                append_telegram_history(
                    {
                        "user_id": user_id,
                        "chat_id": chat_id,
                        "command": text,
                        "decision": "handover_success",
                        "session_id": session_data.get("session_id"),
                    }
                )
                return f"🚀 Handover Successful!\nAJA is now linked to terminal session: {session_data.get('session_id')}\nYou are now authorized to command this instance."
            else:
                return "❌ Invalid or expired OTC. Please generate a new one from your terminal using 'aja-handover'."
        except Exception as e:
            return f"❌ Handover failed: {e}"

    if lower.startswith("approve message ") or lower.startswith("reject message "):
        aja_reply = await asyncio.to_thread(
            execute_aja_command_sync, text, "Telegram", f"telegram:{user_id}"
        )
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "communication_approval",
            }
        )
        return aja_reply or "Unable to update message approval."

    if lower.startswith("reject ") or lower.startswith("deny "):
        request_id = normalized.split(maxsplit=1)[1].strip()
        result = await asyncio.to_thread(reject_runtime_approval, request_id, user_id)
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "approval_rejected",
                "approval_id": request_id,
            }
        )
        return result["message"]

    if lower.startswith("approve ") or lower.startswith("confirm "):
        request_id = normalized.split(maxsplit=1)[1].strip()
        result = await approve_runtime_approval(request_id, user_id)
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "approval_approved" if result["ok"] else "approval_failed",
                "approval_id": request_id,
            }
        )
        return result["message"]

    if lower.startswith("send message "):
        message_id = normalized.split(maxsplit=2)[2].strip()
        message = await asyncio.to_thread(
            get_aja_memory().get_communication, message_id
        )
        if not message:
            return f"No message found for {message_id}."
        result = await send_communication_if_supported(message)
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "communication_send"
                if result["ok"]
                else "communication_send_failed",
                "message_id": message_id,
            }
        )
        return result["message"]

    spec = build_supported_command(text)
    if spec["kind"] == "help":
        return spec["message"]
    if spec["kind"] == "status":
        payload = await asyncio.to_thread(build_status_payload)
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "status",
            }
        )
        return format_status_for_mobile(payload)

    # Only if it's not a hardcoded command or status/help, try AJA
    if spec["kind"] == "chat":
        aja_reply = await asyncio.to_thread(
            execute_aja_command_sync, text, "Telegram", f"telegram:{user_id}"
        )
        if aja_reply:
            append_telegram_history(
                {
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "command": text,
                    "decision": "aja_memory",
                }
            )
            return aja_reply

        # Fallback to general AI chat
        reply = await asyncio.to_thread(generate_aja_chat_reply, text, user_id, chat_id)
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "aja_chat",
            }
        )
        return reply

    # If we are here, it's an 'execute' kind from build_supported_command
    command = spec["command"]
    file_guardian = await run_file_guardian_check(command)
    if file_guardian["decision"] == "DENY":
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "mapped_command": command,
                "decision": "blocked_by_file_guardian",
                "error": file_guardian.get("error"),
            }
        )
        detail = f": {file_guardian['error']}" if file_guardian.get("error") else "."
        return f"Command denied by FileGuardian{detail}"

    classification = analyze_shell_command(command)
    if classification["decision"] == "deny":
        reason_text = "\n".join(f"- {reason}" for reason in classification["reasons"])
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "mapped_command": command,
                "decision": "blocked",
                "reasons": classification["reasons"],
            }
        )
        return f"Command denied by AJA Safety Gate.\n{reason_text}"

    if (
        spec.get("requires_confirmation")
        or classification["decision"] == "ask"
        or file_guardian["decision"] == "ASK"
    ):
        if file_guardian["decision"] == "ASK":
            classification["reasons"].append(
                "FileGuardian requested review before execution."
            )
        approval = build_approval_object(
            text, command, spec, classification, user_id, chat_id
        )
        # --- AJA Brain: persist approval to LanceDB (single source of truth) ---
        create_approval_in_db(approval)
        mem = get_aja_memory()
        mem.add_runtime_event(
            {
                "event_type": "ASK",
                "tool": "bash",
                "message": approval["operatorReason"],
                "command": command,
                "root_binary": approval.get("rootBinary"),
                "level": approval.get("level"),
            }
        )
        mem.log_approval_audit(
            {
                "approval_id": approval["id"],
                "action": "requested",
                "requester_source": "Telegram",
                "command": command,
                "risk_level": approval["riskLevel"],
            }
        )
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "mapped_command": command,
                "decision": "approval_requested",
                "approval_id": approval["id"],
                "reasons": approval["reasons"],
            }
        )
        return format_approval_for_mobile(approval)

    result = await run_shell_command(command)
    append_telegram_history(
        {
            "user_id": user_id,
            "chat_id": chat_id,
            "command": text,
            "mapped_command": command,
            "decision": "executed",
            "exit_code": result["code"],
        }
    )
    prefix = "OK" if result["ok"] else f"Failed ({result['code']})"
    return f"{prefix}: {text}\n{result['output']}"


def load_runtime_state():
    """Build a legacy-compatible runtime state dict from LanceDB (AJA Brain)."""
    mem = get_aja_memory()
    pending_row = mem.get_active_approval()
    events = mem.get_runtime_events(50)
    # Convert DB rows to the legacy shape the dashboard and snapshot builder expect
    pending = None
    if pending_row:
        pending = {
            "id": pending_row.get("approval_id"),
            "tool": pending_row.get("tool"),
            "command": pending_row.get("command"),
            "commandPreview": pending_row.get("command_preview")
            or pending_row.get("command"),
            "actionType": pending_row.get("action_type"),
            "rootBinary": pending_row.get("root_binary"),
            "riskLevel": pending_row.get("risk_level"),
            "level": pending_row.get("level"),
            "reasons": pending_row.get("reasons", []),
            "operatorReason": pending_row.get("operator_reason"),
            "rollbackPath": pending_row.get("rollback_path"),
            "dryRunSummary": pending_row.get("dry_run_summary"),
            "requesterSource": pending_row.get("requester_source"),
            "expiresAt": pending_row.get("expires_at"),
            "createdAt": pending_row.get("created_at"),
            "telegram": pending_row.get("telegram_meta") or {},
        }
    formatted_events = [
        {
            "id": e.get("event_id"),
            "type": e.get("event_type") or e.get("kind"),
            "tool": e.get("tool") or e.get("target"),
            "message": e.get("message"),
            "command": e.get("command"),
            "rootBinary": e.get("root_binary"),
            "level": e.get("level") or e.get("status"),
            "createdAt": e.get("created_at") or e.get("timestamp"),
        }
        for e in events
    ]
    return {"pendingApproval": pending, "events": formatted_events, "tokenStats": None}


def _status_monitored_paths() -> List[Path]:
    """Return configured territory paths, falling back to real repo/data directories."""
    try:
        from aja.config import CONFIG

        configured = getattr(CONFIG, "territories", None) or []
        paths: List[Path] = []
        for item in configured:
            raw = item.get("path") if isinstance(item, dict) else getattr(item, "path", None)
            if raw:
                p = Path(raw)
                paths.append(p if p.is_absolute() else PROJECT_ROOT / p)
        if paths:
            return paths
    except Exception:
        pass
    defaults = [PROJECT_ROOT / "libs" / "aja-core" / "aja", Path(DATA_DIR)]
    return [p for p in defaults if p.exists()] or defaults


def _count_lancedb_fragments() -> Optional[int]:
    """Sum fragment counts defensively across existing LanceDB tables."""
    if not AJA_MEMORY_DIR.exists():
        return None
    try:
        from aja.memory.manager import get_lancedb_connection, list_tables_defensive

        db = get_lancedb_connection(AJA_MEMORY_DIR)
        table_names = list_tables_defensive(db)
        total = 0
        saw_stats = False
        for name in table_names:
            try:
                table = db.open_table(name)
                stats = table.stats()
                frag_stats = (
                    stats.get("fragment_stats")
                    if isinstance(stats, dict)
                    else getattr(stats, "fragment_stats", None)
                )
                num_frags = (
                    frag_stats.get("num_fragments")
                    if isinstance(frag_stats, dict)
                    else getattr(frag_stats, "num_fragments", None)
                )
                if num_frags is not None:
                    total += int(num_frags)
                    saw_stats = True
            except Exception:
                continue
        return total if saw_stats else None
    except Exception:
        return None


def build_status_payload(runtime_state=None):
    import platform

    territories = []
    monitored_paths = _status_monitored_paths()
    runtime_state = runtime_state or load_runtime_state()

    cpu_percent: Optional[float] = None
    memory_mb: Optional[float] = None
    try:
        import psutil

        cpu_percent = round(float(psutil.cpu_percent(interval=None)), 1)
        memory_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        pass

    skip_dirs = {"__pycache__", ".git", "node_modules"}
    root_file_counts: dict[Path, int] = {}
    total_files = 0

    for path in monitored_paths:
        baton = path / ".baton"
        status = "healing" if baton.exists() else ("stable" if path.exists() else "missing")
        file_count = 0
        if path.exists():
            resolved = path.resolve()
            if resolved not in root_file_counts:
                walked_files = 0
                try:
                    for _root, dirs, files in os.walk(path):
                        dirs[:] = [d for d in dirs if d not in skip_dirs]
                        walked_files += len(files)
                except OSError:
                    walked_files = 0
                root_file_counts[resolved] = walked_files
                total_files += walked_files
            file_count = root_file_counts[resolved]

        try:
            display_name = str(path.relative_to(PROJECT_ROOT))
        except ValueError:
            display_name = str(path)

        territories.append(
            {
                "name": display_name,
                "status": status,
                "load": f"{cpu_percent:.0f}% CPU" if cpu_percent is not None else "N/A",
                "file_count": file_count,
            }
        )

    pending = runtime_state.get("pendingApproval")
    os_label = f"{platform.system()} {platform.release()}".strip() or None
    return {
        "territories": territories,
        "total_files": total_files,
        "active_agents": len(territories),
        "safety_alerts": 1 if pending else 0,
        "pending_approval": pending,
        "baton_count": len(load_baton_state()),
        "token_stats": runtime_state.get("tokenStats"),
        "os": os_label,
        "python": platform.python_version(),
        "cores": os.cpu_count(),
        "cpu_percent": cpu_percent,
        "memory_mb": memory_mb,
        "lancedb_fragments": _count_lancedb_fragments(),
    }


def load_baton_state():
    if not BATON_DIR.exists():
        return []

    batons = []
    for baton_file in sorted(BATON_DIR.glob("*.json")):
        try:
            baton = json.loads(baton_file.read_text(encoding="utf-8"))
            baton["file"] = baton_file.name
            baton["history_count"] = len(baton.get("history", []))

            # Extract live telemetry
            baton["progress"] = baton.get("progress", 0)
            baton["last_pulse"] = baton.get("updated_at", time.time())

            batons.append(baton)
        except Exception:
            batons.append(
                {
                    "file": baton_file.name,
                    "status": "invalid",
                    "task": baton_file.stem,
                    "error": "Unable to parse baton file.",
                }
            )

    return batons


def build_runtime_snapshot():
    runtime_state = load_runtime_state()
    return {
        "status": build_status_payload(runtime_state),
        "events": runtime_state.get("events", [])[:10],
        "diff": get_diff().get("diff"),
        "history": get_git_history().get("commits", []),
        "batons": load_baton_state(),
    }


@app.get("/status", dependencies=[Depends(verify_token)])
def get_status():
    """Returns dynamic engineering and safety status."""
    return build_status_payload()


@app.get("/telegram/status", dependencies=[Depends(verify_token)])
async def get_telegram_status():
    """Return Telegram bridge configuration without exposing secrets."""
    return {
        "enabled": bool(TELEGRAM_BOT_TOKEN and get_allowlist("telegram")),
        "bot_token_set": bool(TELEGRAM_BOT_TOKEN),
        "allowed_user_id_set": get_allowlist("telegram") is not None,
        "webhook_secret_set": bool(TELEGRAM_WEBHOOK_SECRET),
        "pending_count": len(load_telegram_pending()),
        "history_path": str(TELEGRAM_HISTORY_PATH),
    }


@app.get("/telegram/history", dependencies=[Depends(verify_token)])
async def get_telegram_history(limit: int = 25):
    """Return recent Telegram command history."""
    if not TELEGRAM_HISTORY_PATH.exists():
        return {"history": []}
    lines = await asyncio.to_thread(TELEGRAM_HISTORY_PATH.read_text, "utf-8")
    records = []
    for line in lines.splitlines()[-max(1, min(limit, 100)) :]:
        try:
            records.append(json.loads(line))
        except Exception as e:
            logger.warning("Skipping malformed telegram history line: %s", e)
    return {"history": records}


# ──────────────────────────────────────────────────────────────────────────────
# Priority Engine & Worker Matcher (extracted to aja/api/services/)
# ──────────────────────────────────────────────────────────────────────────────
# Compatibility re-exports: the scoring logic now lives in dedicated service
# modules; these imports keep the bridge namespace stable for route handlers.

from aja.api.services.priority_engine import (  # noqa: E402,F401
    CONSEQUENCE_MAP,
    DELEGATION_RULES,
    STAKEHOLDER_WEIGHTS,
    _days_until,
    _delegation_recommendation,
    _stakeholder_weight,
    _urgency_challenge,
    run_priority_engine,
)
from aja.api.services.worker_matcher import (  # noqa: E402,F401
    _extract_risk_level,
    _extract_speed_need,
    _infer_task_type,
    recommend_workers_for_task,
)



# ═══════════════════════════════════════════════════════════════════════════════
# Remote Baton Intake
# ═══════════════════════════════════════════════════════════════════════════════


@app.post("/baton/receive")
async def receive_baton_api(request: Request):
    """
    Receives a remote baton payload (Arrow-encoded mission state).

    Security: when AJA_BATON_SECRET is configured, the request MUST carry a
    valid HMAC-SHA256 signature of the raw body in the X-AJA-Signature header.
    When AJA_BATON_SECRET is unset, fails closed unless bearer verify_token
    succeeds. Baton codes are strictly validated; payloads are size-capped.
    """
    from aja.runtime.handover import BatonManager, _baton_secret

    allow_unsigned = False
    if not _baton_secret():
        verify_token(request)
        allow_unsigned = True

    raw = await request.body()
    if len(raw) > 16 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Baton payload too large")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from e
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid baton payload: expected JSON object")

    signature = request.headers.get("X-AJA-Signature")
    try:
        code = await asyncio.to_thread(
            BatonManager().receive_baton,
            payload,
            signature,
            raw,
            allow_unsigned=allow_unsigned,
        )
    except ValueError as e:
        logger.warning("Rejected incoming baton: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e

    return {"ok": True, "code": code}


# ═══════════════════════════════════════════════════════════════════════════════
# Capabilities / Tools API
# ═══════════════════════════════════════════════════════════════════════════════


@app.get("/tools", dependencies=[Depends(verify_token)])
async def list_tools_api():
    """List all registered capabilities in the swarm."""
    from aja.capabilities import registry

    tools = []
    for name, cap in registry.capabilities.items():
        tools.append(
            {
                "name": name,
                "description": cap.__doc__ or "No description provided.",
                "parameters": getattr(cap, "schema", {}),
                "type": cap.__class__.__name__,
            }
        )
    return {"tools": tools, "total": len(tools)}


# ═══════════════════════════════════════════════════════════════════════════════
# MCP Servers & Tools API
# ═══════════════════════════════════════════════════════════════════════════════


class MCPReloadRequest(BaseModel):
    server_id: Optional[str] = None


@app.get("/mcp/servers", dependencies=[Depends(verify_token)])
async def list_mcp_servers_api():
    """List configured/connected MCP servers without exposing secret values."""
    from aja.api.mcp_client import get_default_mcp_manager

    servers = get_default_mcp_manager().get_status()
    return {"servers": servers, "total": len(servers)}


@app.get("/mcp/tools", dependencies=[Depends(verify_token)])
async def list_mcp_tools_api(server_id: str | None = None):
    """List discovered MCP tools, optionally filtered by server_id."""
    from aja.api.mcp_client import get_default_mcp_manager

    manager = get_default_mcp_manager()
    tools = [
        {
            "server_id": t.server_id,
            "name": t.name,
            "registry_name": t.registry_name,
            "description": t.description,
            "permission_scope": t.permission_scope,
            "input_schema": t.input_schema,
        }
        for t in manager.tools.values()
        if server_id is None or t.server_id == server_id
    ]
    return {"tools": tools, "total": len(tools)}


@app.post("/mcp/reload", dependencies=[Depends(verify_token)])
async def reload_mcp_server_api(payload: MCPReloadRequest | None = None):
    """Reload one or all MCP servers from disk config and refresh tool schemas."""
    from pydantic import ValidationError

    from aja.api.mcp_client import get_default_mcp_manager

    server_id = payload.server_id if payload is not None else None
    manager = get_default_mcp_manager()
    try:
        tools = await manager.reload(server_id=server_id)
    except (ValidationError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid MCP configuration: {redact_secrets(str(exc))}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=redact_secrets(str(exc)) or exc.__class__.__name__,
        ) from exc

    return {
        "ok": True,
        "server_id": server_id,
        "tool_count": len(tools),
        "servers": manager.get_status(),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Worker Registry API Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


@app.get("/workers", dependencies=[Depends(verify_token)])
async def list_workers_api(status: str | None = None, limit: int = 50):
    """List all registered workers, optionally filtered by availability status."""
    workers = await asyncio.to_thread(
        get_aja_memory().list_workers, status, min(limit, 100)
    )
    return {"workers": workers, "total": len(workers)}


@app.get("/workers/{worker_id}", dependencies=[Depends(verify_token)])
async def get_worker_api(worker_id: str):
    """Get a specific worker's profile."""
    worker = await asyncio.to_thread(get_aja_memory().get_worker, worker_id)
    if not worker:
        raise HTTPException(status_code=404, detail=f"Worker not found: {worker_id}")
    return worker


@app.post("/workers", dependencies=[Depends(verify_token)])
async def create_worker_api(request: Request):
    """Register a new worker in the capability registry."""
    body = await _read_json_dict(request)
    try:
        worker = await asyncio.to_thread(get_aja_memory().create_worker, body)
        return {"ok": True, "worker": worker}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/workers/{worker_id}", dependencies=[Depends(verify_token)])
async def update_worker_api(worker_id: str, request: Request):
    """Update an existing worker's profile."""
    body = await _read_json_dict(request)
    try:
        worker = await asyncio.to_thread(
            get_aja_memory().update_worker, worker_id, body
        )
        return {"ok": True, "worker": worker}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.delete("/workers/{worker_id}", dependencies=[Depends(verify_token)])
async def delete_worker_api(worker_id: str):
    """Remove a worker from the registry."""
    deleted = await asyncio.to_thread(get_aja_memory().delete_worker, worker_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Worker not found: {worker_id}")
    return {"ok": True, "message": f"Worker {worker_id} deleted."}


@app.post("/workers/seed", dependencies=[Depends(verify_token)])
async def seed_workers_api():
    """Seed the worker registry with default profiles (idempotent)."""
    seeded = await asyncio.to_thread(get_aja_memory().seed_default_workers)
    return {"ok": True, "seeded": len(seeded), "workers": seeded}


@app.post("/workers/recommend", dependencies=[Depends(verify_token)])
async def recommend_workers_api(request: Request):
    """
    Get worker recommendations for a given task objective.
    AJA recommends — operator confirms.
    """
    body = await _read_json_dict(request)
    objective = body.get("objective", "").strip()
    if not objective:
        raise HTTPException(status_code=400, detail="Missing 'objective' field.")

    # Optional: fetch task context if task_id is provided
    task = None
    task_id = body.get("task_id")
    if task_id:
        task = await asyncio.to_thread(get_aja_memory().get_task, task_id)

    result = await asyncio.to_thread(
        recommend_workers_for_task,
        get_aja_memory(),
        objective,
        task,
        body.get("require_tests", False),
        body.get("require_git", False),
        body.get("require_deploy", False),
    )
    return result


@app.get("/workers/{worker_id}/history", dependencies=[Depends(verify_token)])
async def get_worker_history_api(worker_id: str, limit: int = 20):
    """Get execution history for a worker."""
    history = await asyncio.to_thread(
        get_aja_memory().get_worker_execution_history, worker_id, min(limit, 100)
    )
    return {"worker_id": worker_id, "history": history, "total": len(history)}


@app.post("/workers/{worker_id}/log", dependencies=[Depends(verify_token)])
async def log_worker_execution_api(worker_id: str, request: Request):
    """Log a worker execution outcome."""
    body = await _read_json_dict(request)
    body["worker_id"] = worker_id
    result = await asyncio.to_thread(get_aja_memory().log_worker_execution, body)
    return {"ok": True, "log": result}


@app.get("/priority/engine", dependencies=[Depends(verify_token)])
async def get_priority_engine():
    """
    Run the AJA Priority Engine across all active tasks.
    Returns top3, all_scored (descending priority_score), and ignore_candidates.
    """
    result = await asyncio.to_thread(run_priority_engine, get_aja_memory())
    return result


@app.get("/memory/tasks", dependencies=[Depends(verify_token)])
async def list_memory_tasks(
    status: str | None = None,
    include_archived: bool = False,
    limit: int = 50,
):
    statuses = [item.strip().lower() for item in status.split(",")] if status else None
    tasks = await asyncio.to_thread(
        get_aja_memory().list_tasks,
        None,
        statuses,
        limit,
        exclude_archived=not include_archived,
    )
    return {"tasks": tasks}


@app.post("/memory/tasks", dependencies=[Depends(verify_token)])
async def create_memory_task(request: Request):
    body = await _read_json_dict(request)
    body["source"] = body.get("source") or "dashboard"
    try:
        task = await asyncio.to_thread(get_aja_memory().create_task, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


@app.get("/memory/tasks/{task_id}", dependencies=[Depends(verify_token)])
async def get_memory_task(task_id: str):
    task = await asyncio.to_thread(get_aja_memory().get_task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return {"task": task}


@app.patch("/memory/tasks/{task_id}", dependencies=[Depends(verify_token)])
async def update_memory_task(task_id: str, request: Request):
    body = await _read_json_dict(request)
    try:
        task = await asyncio.to_thread(get_aja_memory().update_task, task_id, body)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return {"ok": True, "task": task}


@app.post("/memory/tasks/{task_id}/complete", dependencies=[Depends(verify_token)])
async def complete_memory_task(task_id: str, request: Request):
    body = await _read_json_dict(request, allow_empty=True)
    try:
        task = await asyncio.to_thread(
            get_aja_memory().complete_task, task_id, str(body.get("note") or "")
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return {"ok": True, "task": task}


@app.post("/memory/tasks/{task_id}/archive", dependencies=[Depends(verify_token)])
async def archive_memory_task(task_id: str):
    try:
        task = await asyncio.to_thread(get_aja_memory().archive_task, task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return {"ok": True, "task": task}


@app.get("/memory/review", dependencies=[Depends(verify_token)])
async def review_memory_tasks(escalate: bool = True):
    review = await asyncio.to_thread(lambda: get_aja_memory().review(escalate=escalate))
    return {"review": review}


@app.get("/memory/summary", dependencies=[Depends(verify_token)])
async def memory_summary():
    summary = await asyncio.to_thread(get_aja_memory().summary)
    return {"summary": summary}


@app.get("/communications", dependencies=[Depends(verify_token)])
async def list_communications(
    delivery_status: str | None = None,
    approval_status: str | None = None,
    pending_follow_up: bool = False,
    limit: int = 50,
):
    messages = await asyncio.to_thread(
        get_aja_memory().list_communications,
        delivery_status,
        approval_status,
        pending_follow_up,
        limit,
    )
    return {"messages": messages}


@app.post("/communications", dependencies=[Depends(verify_token)])
async def create_communication(request: Request):
    body = await _read_json_dict(request)
    try:
        message = await asyncio.to_thread(get_aja_memory().create_communication, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "message": message}


@app.get("/communications/{message_id}", dependencies=[Depends(verify_token)])
async def get_communication(message_id: str):
    message = await asyncio.to_thread(get_aja_memory().get_communication, message_id)
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    return {"message": message}


@app.patch("/communications/{message_id}", dependencies=[Depends(verify_token)])
async def update_communication(message_id: str, request: Request):
    body = await _read_json_dict(request)
    try:
        message = await asyncio.to_thread(
            get_aja_memory().update_communication, message_id, body
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    return {"ok": True, "message": message}


@app.post("/communications/{message_id}/edit", dependencies=[Depends(verify_token)])
async def edit_communication(message_id: str, request: Request):
    body = await _read_json_dict(request)
    try:
        message = await asyncio.to_thread(
            get_aja_memory().edit_communication,
            message_id,
            str(body.get("draft_content") or ""),
            str(body.get("note") or "Edited from API."),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    return {"ok": True, "message": message}


@app.post("/communications/{message_id}/approve", dependencies=[Depends(verify_token)])
async def approve_communication(message_id: str):
    try:
        message = await asyncio.to_thread(
            get_aja_memory().approve_communication, message_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    return {"ok": True, "message": message}


@app.post("/communications/{message_id}/reject", dependencies=[Depends(verify_token)])
async def reject_communication(message_id: str, request: Request):
    body = await _read_json_dict(request, allow_empty=True)
    try:
        message = await asyncio.to_thread(
            get_aja_memory().reject_communication,
            message_id,
            str(body.get("reason") or ""),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    return {"ok": True, "message": message}


@app.post("/communications/{message_id}/send", dependencies=[Depends(verify_token)])
async def send_communication(message_id: str):
    message = await asyncio.to_thread(get_aja_memory().get_communication, message_id)
    if not message:
        raise HTTPException(status_code=404, detail="Message not found.")
    result = await send_communication_if_supported(message)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@app.get("/communications/summary/mobile", dependencies=[Depends(verify_token)])
async def communication_summary():
    summary = await asyncio.to_thread(get_aja_memory().communication_summary)
    return {"summary": summary}


@app.get("/scheduler/config", dependencies=[Depends(verify_token)])
async def get_scheduler_config():
    config = await asyncio.to_thread(get_aja_memory().get_scheduler_config)
    return {"config": config}


@app.patch("/scheduler/config", dependencies=[Depends(verify_token)])
async def update_scheduler_config(request: Request):
    body = await _read_json_dict(request)
    config = await asyncio.to_thread(get_aja_memory().update_scheduler_config, body)
    return {"ok": True, "config": config}


@app.get("/scheduler/review/{kind}", dependencies=[Depends(verify_token)])
async def get_scheduler_review(kind: str, escalate: bool = True):
    if kind not in {"morning", "night", "weekly"}:
        raise HTTPException(
            status_code=400, detail="Review kind must be morning, night, or weekly."
        )
    review = await asyncio.to_thread(
        get_aja_memory().generate_executive_review, kind, escalate
    )
    return {"review": review}


@app.post("/scheduler/review/{kind}/deliver", dependencies=[Depends(verify_token)])
async def deliver_scheduler_review(kind: str, request: Request):
    if kind not in {"morning", "night", "weekly"}:
        raise HTTPException(
            status_code=400, detail="Review kind must be morning, night, or weekly."
        )
    body = await _read_json_dict(request, allow_empty=True)
    result = await deliver_executive_review(
        kind, body.get("chat_id"), bool(body.get("force", False))
    )
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@app.post("/scheduler/run", dependencies=[Depends(verify_token)])
async def run_scheduler_due_reviews(request: Request):
    body = await _read_json_dict(request, allow_empty=True)
    force = bool(body.get("force", False))
    chat_id = body.get("chat_id")
    kinds = (
        ["morning", "night", "weekly"]
        if force
        else await asyncio.to_thread(get_aja_memory().due_review_kinds)
    )
    results = []
    for kind in kinds:
        results.append(await deliver_executive_review(kind, chat_id, force=force))
    return {"ok": True, "results": results}


@app.post("/scheduler/snooze/{task_id}", dependencies=[Depends(verify_token)])
async def snooze_task(task_id: str, request: Request):
    body = await _read_json_dict(request, allow_empty=True)
    try:
        task = await asyncio.to_thread(
            get_aja_memory().snooze_task,
            task_id,
            body.get("until") or "tomorrow",
            body.get("reason") or "Snoozed from API.",
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    return {"ok": True, "task": task}


@app.post("/telegram/command", dependencies=[Depends(verify_token)])
async def post_telegram_command(request: Request):
    """Local test endpoint for the Telegram command router."""
    body = await _read_json_dict(request)
    raw_user_id = body.get("user_id")
    if raw_user_id in (None, ""):
        allowlist_raw = get_allowlist("telegram") or ""
        raw_user_id = "0"
        for part in allowlist_raw.split(","):
            candidate = part.strip()
            if not candidate or candidate == "*":
                continue
            try:
                int(candidate)
            except ValueError:
                continue
            raw_user_id = candidate
            break
    if isinstance(raw_user_id, bool) or not isinstance(raw_user_id, (int, str)):
        raise HTTPException(status_code=400, detail="Invalid user_id.")
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid user_id.") from exc
    chat_id = body.get("chat_id") or user_id
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Missing text.")
    is_handover = text.lower().startswith("/handover ")
    if not is_handover and not is_user_authorized("telegram", user_id):
        append_telegram_history(
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "command": text,
                "decision": "unauthorized",
            }
        )
        raise HTTPException(status_code=403, detail="Telegram user is not whitelisted.")
    reply = await execute_telegram_command(text, user_id, chat_id)
    return {"ok": True, "reply": reply}


@app.post("/telegram/webhook")
async def telegram_webhook():
    """Deprecated legacy Telegram webhook entrypoint (use Telegram polling)."""
    raise HTTPException(
        status_code=410,
        detail=(
            "Deprecated: /telegram/webhook has been retired. "
            "Use the Telegram polling adapter (`aja serve`) or /telegram/command."
        ),
    )


@app.get("/diff", dependencies=[Depends(verify_token)])
def get_diff():
    try:
        diff = subprocess.check_output(
            ["git", "diff", "HEAD"],
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            timeout=15,
        ).decode()
        if not diff.strip():
            return {
                "diff": "// All systems synchronized. No pending structural changes."
            }
        return {"diff": diff}
    except Exception:
        return {"diff": "// Unable to access structural history."}


@app.get("/git/history", dependencies=[Depends(verify_token)])
def get_git_history():
    try:
        output = subprocess.check_output(
            ["git", "log", "-n", "5", "--pretty=format:%h|%an|%ar|%s"],
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            timeout=15,
        ).decode()

        commits = []
        for line in output.split("\n"):
            if not line:
                continue
            parts = line.split("|", 3)
            if len(parts) < 4:
                continue
            h, an, ar, s = parts
            commits.append({"hash": h, "author": an, "time": ar, "subject": s})
        return {"commits": commits}
    except Exception:
        return {"commits": []}


def _format_approval_row(row: dict) -> dict:
    """Serialize an approval row into snake_case fields expected by app.js."""
    meta = {}
    raw_meta = row.get("metadata_json")
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = parsed
        except (json.JSONDecodeError, ValueError):
            meta = {}
    elif isinstance(raw_meta, dict):
        meta = raw_meta

    def _pick(*keys, default=None):
        for k in keys:
            val = row.get(k)
            if val is not None:
                return val
            val = meta.get(k)
            if val is not None:
                return val
        return default

    approval_id = _pick("approval_id", "id", default="")
    command = _pick(
        "command", "command_preview", "commandPreview", "description", "action", default=""
    )
    action = _pick("action", "command", "description", default=command)
    reasons = _pick("reasons", default=None)
    reason = _pick(
        "reason", "operator_reason", "operatorReason", "description", default=""
    )
    if not reason and isinstance(reasons, list) and reasons:
        reason = ", ".join(str(r) for r in reasons)

    return {
        "id": approval_id,
        "approval_id": approval_id,
        "status": _pick("status", default="pending"),
        "risk_level": _pick("risk_level", "riskLevel", "level", default="HIGH"),
        "action": action,
        "command": command,
        "command_preview": _pick(
            "command_preview", "commandPreview", "command", default=command
        ),
        "reason": reason,
        "reasons": reasons if isinstance(reasons, list) else ([reason] if reason else []),
        "requester_source": _pick("requester_source", "requesterSource", default=""),
        "expires_at": _pick("expires_at", "expiresAt", default=None),
        "created_at": _pick("created_at", "createdAt", default=None),
    }


async def _read_optional_approval_id(request: Request) -> Optional[str]:
    """Extract optional approval id/approval_id from a POST JSON body.

    Empty/whitespace bodies and JSON objects without id/approval_id return None
    (preserving the zero-body fallback to the active pendingApproval). Malformed
    JSON, non-object payloads, or explicit invalid/empty id values raise 400 so
    a broken request can never silently approve/deny a different command.
    """
    raw = await request.body()
    if not raw or not raw.strip():
        return None
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")
    has_id = "id" in body or "approval_id" in body
    if not has_id:
        return None
    val = body.get("id") if "id" in body else body.get("approval_id")
    if not isinstance(val, str) or not val.strip():
        raise HTTPException(
            status_code=400, detail="Approval 'id'/'approval_id' must be a non-empty string."
        )
    return val.strip()


@app.get("/runtime/approvals", dependencies=[Depends(verify_token)])
def get_pending_approval():
    state = load_runtime_state()
    approvals: list[dict] = []
    try:
        mem = get_aja_memory()
        if hasattr(mem, "list_approvals"):
            rows = mem.list_approvals(statuses=["pending"], limit=100)
            approvals = [_format_approval_row(r) for r in rows if isinstance(r, dict)]
    except Exception as exc:
        logger.debug("Failed to list pending approvals from memory: %s", exc)
    pending = state.get("pendingApproval")
    if not approvals and isinstance(pending, dict):
        approvals = [_format_approval_row(pending)]
    return {"approvals": approvals, "pending": pending}


@app.get("/runtime/events", dependencies=[Depends(verify_token)])
def get_runtime_events():
    state = load_runtime_state()
    return {"events": state.get("events", [])[:10]}


@app.get("/runtime/batons", dependencies=[Depends(verify_token)])
def get_runtime_batons():
    return {"batons": load_baton_state()}


@app.get("/runtime/stream", dependencies=[Depends(verify_token)])
async def runtime_stream(request: Request):
    async def event_generator():
        last_hash = None
        last_keepalive = 0.0

        while True:
            if await request.is_disconnected():
                break

            snapshot = await asyncio.to_thread(build_runtime_snapshot)
            diff_hash = _json_diff_hash(snapshot, strip_keys=_RUNTIME_STREAM_VOLATILE_KEYS)
            now = time.monotonic()

            if diff_hash != last_hash:
                yield f"data: {json.dumps(snapshot)}\n\n"
                last_hash = diff_hash
                last_keepalive = now
            elif (now - last_keepalive) >= 25.0:
                yield ": keepalive\n\n"
                last_keepalive = now

            await asyncio.sleep(5)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/runtime/approve", dependencies=[Depends(verify_token)])
async def approve_pending(request: Request):
    requested_id = await _read_optional_approval_id(request)
    state = await asyncio.to_thread(load_runtime_state)
    pending = state.get("pendingApproval")
    target_id = requested_id or (pending.get("id") if pending else None)
    if not target_id:
        raise HTTPException(status_code=404, detail="There is no pending approval.")
    result = await approve_runtime_approval(target_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    if (
        pending
        and pending.get("id") == target_id
        and pending.get("requesterSource") == "Telegram"
    ):
        chat_id = (pending.get("telegram") or {}).get("chatId")
        if chat_id:
            await send_telegram_message(
                chat_id, f"Dashboard approved {target_id}.\n{result['message']}"
            )
    return result


@app.post("/runtime/deny", dependencies=[Depends(verify_token)])
async def deny_pending(request: Request):
    requested_id = await _read_optional_approval_id(request)
    state = await asyncio.to_thread(load_runtime_state)
    pending = state.get("pendingApproval")
    target_id = requested_id or (pending.get("id") if pending else None)
    if not target_id:
        raise HTTPException(status_code=404, detail="There is no pending approval.")
    result = await asyncio.to_thread(reject_runtime_approval, target_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    if (
        pending
        and pending.get("id") == target_id
        and pending.get("requesterSource") == "Telegram"
    ):
        chat_id = (pending.get("telegram") or {}).get("chatId")
        if chat_id:
            await send_telegram_message(
                chat_id, f"Dashboard rejected {target_id}."
            )
    return result


@app.get("/runtime/approvals/audit/{approval_id}", dependencies=[Depends(verify_token)])
async def get_approval_audit_trail(approval_id: str):
    """Return the append-only audit trail for a specific approval from aja_approval_audit."""
    trail = await asyncio.to_thread(get_aja_memory().list_approval_audit, approval_id)
    return {"approval_id": approval_id, "audit": trail}


@app.get("/runtime/events/db", dependencies=[Depends(verify_token)])
async def get_runtime_events_from_db(limit: int = 50):
    """Return recent runtime events from aja_runtime_events (authoritative LanceDB source)."""
    events = await asyncio.to_thread(
        get_aja_memory().get_runtime_events, min(limit, 200)
    )
    return {"events": events}


@app.post("/swarm/run", dependencies=[Depends(verify_token)])
async def swarm_run(request: Request):
    """Trigger a SwarmEngine mission from the dashboard."""
    body = await _read_json_dict(request)
    objective = body.get("objective", "").strip()
    if not objective:
        raise HTTPException(status_code=400, detail="Missing 'objective' field.")

    worker_id = body.get("worker_id", "swarm-maintenance")

    # Definition of Done — use provided list or auto-generate
    raw_dod = body.get("definition_of_done") or []
    if isinstance(raw_dod, str):
        raw_dod = [line.strip() for line in raw_dod.splitlines() if line.strip()]
    definition_of_done: list[str] = (
        raw_dod if raw_dod else generate_definition_of_done(objective)
    )

    # Write a delegation brief so BatonBoard can display DoD immediately
    brief_slug = re.sub(r"[^a-z0-9-]+", "-", objective[:40].lower()).strip("-") or "mission"
    brief_ts = int(time.time())
    brief_file = (BATON_DIR / f"brief-{brief_ts}-{brief_slug}.json").resolve()
    if not brief_file.is_relative_to(BATON_DIR.resolve()):
        raise HTTPException(status_code=400, detail="Invalid objective path.")
    brief_data = {
        "file": brief_file.name,
        "task": objective,
        "context": f"Delegated from Executive Desk at {now_iso()}",
        "status": "briefed",
        "stage": "pending_dispatch",
        "progress": 0,
        "definition_of_done": definition_of_done,
        "delegated_worker": worker_id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    try:
        BATON_DIR.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(
            brief_file.write_text, json.dumps(brief_data, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to write delegation brief: {exc}"
        ) from exc

    try:
        proc = await asyncio.to_thread(
            subprocess.Popen,
            [
                sys.executable,
                "-m",
                "aja.orchestration.swarm",
                "--mode",
                "baton",
                "--objective",
                objective,
                "--worker",
                worker_id,
            ],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=(os.name != "nt"),
        )
        threading.Thread(target=proc.wait, daemon=True).start()
        return {
            "ok": True,
            "message": f"Mission delegated to {worker_id}: {objective}",
            "pid": proc.pid,
            "definition_of_done": definition_of_done,
            "worker_id": worker_id,
            "brief_file": brief_file.name,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to launch SwarmEngine: {exc}"
        ) from exc


@app.get("/safety/pending", dependencies=[Depends(verify_token)])
def get_pending_legacy():
    state = load_runtime_state()
    pending = state.get("pendingApproval")
    return {"pending": [pending] if pending else []}


@app.get("/safety/history", dependencies=[Depends(verify_token)])
def get_safety_history():
    state = load_runtime_state()
    return {"events": state.get("events", [])[:10]}


CONFIG_PATH = _get_app_context().config_path


def load_config():
    return _load_config_store(CONFIG_PATH)


def save_config(data: dict):
    _save_config_store(data, CONFIG_PATH)


@app.get("/config", dependencies=[Depends(verify_token)])
def get_config():
    cfg = load_config()
    key = cfg.get("api_key", "")
    masked = mask_api_key(key)
    return {
        "provider": cfg.get("provider", "openrouter"),
        "api_key_masked": masked,
        "api_key_set": bool(key),
        "model": cfg.get("model", ""),
    }


@app.post("/config", dependencies=[Depends(verify_token)])
async def update_config(request: Request):
    body = await _read_json_dict(request)
    cfg = load_config()

    if "provider" in body:
        cfg["provider"] = body["provider"]
    if "api_key" in body and body["api_key"]:
        cfg["api_key"] = body["api_key"]
    if "model" in body:
        cfg["model"] = body["model"]

    save_config(cfg)
    return {"ok": True, "message": "Configuration saved."}


TRIGGER_RATE_LIMIT = 10
TRIGGER_WINDOW_S = 60.0
_trigger_counters: dict[str, list[float]] = {}


def check_trigger_rate_limit(source: str, now: float | None = None) -> bool:
    """Sliding-window rate limiter: max 10 triggers/minute per source."""
    now = time.time() if now is None else now
    if len(_trigger_counters) > 1000:
        stale_keys = [
            k for k, v in _trigger_counters.items()
            if not v or (now - v[-1] >= TRIGGER_WINDOW_S)
        ]
        for k in stale_keys:
            _trigger_counters.pop(k, None)
    window = _trigger_counters.setdefault(source, [])
    window[:] = [ts for ts in window if now - ts < TRIGGER_WINDOW_S]
    if len(window) >= TRIGGER_RATE_LIMIT:
        return False
    window.append(now)
    return True


@app.post("/api/v1/trigger", dependencies=[Depends(verify_token)])
async def trigger_mission(request: Request):
    """
    Accepts POST with JSON body {"goal": "...", "source": "..."}.
    Creates a mission immediately. Auth via existing Bearer token.
    Rate limited per source tag (max 10/minute).
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON body.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Body must be a JSON object.")

    goal = str(body.get("goal") or "").strip()
    if not goal:
        raise HTTPException(status_code=422, detail="Missing or empty 'goal' field.")

    client_host = request.client.host if request.client else "unknown"
    source = str(body.get("source") or client_host)
    if not check_trigger_rate_limit(source):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded: max 10 triggers per minute per source.",
        )

    try:
        result = await asyncio.to_thread(get_aja_memory().create_mission, goal)
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to create mission: {exc}"
        ) from exc

    return JSONResponse(
        status_code=202,
        content={"mission_id": result.get("mission_id"), "status": "dispatched"},
    )


async def telegram_polling_loop():
    """Poll Telegram for updates with robust retry and error handling."""
    offset = 0
    consecutive_errors = 0
    print(
        "[Telegram Poller] Loop active (bot token configured)."
        if TELEGRAM_BOT_TOKEN
        else "[Telegram Poller] Waiting for TELEGRAM_BOT_TOKEN..."
    )
    while True:
        if not TELEGRAM_BOT_TOKEN:
            await asyncio.sleep(30)
            continue
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset={offset}&timeout=30"

            def _fetch(target_url: str = url):
                try:
                    with urllib.request.urlopen(target_url, timeout=35) as response:
                        return json.loads(response.read().decode("utf-8"))
                except Exception as e:
                    return {"ok": False, "error": redact_secrets(str(e))}

            res = await asyncio.to_thread(_fetch)
            if res.get("ok"):
                consecutive_errors = 0
                updates = res.get("result", [])
                for update in updates:
                    offset = update["update_id"] + 1
                    message = get_telegram_message(update)
                    chat_id = (message.get("chat") or {}).get("id")
                    user_id = (message.get("from") or {}).get("id")
                    text = message.get("text")
                    if not chat_id or not user_id or not text:
                        continue
                    print(f"[Telegram Poller] Ingress: {user_id} > {text[:50]}...")
                    if not is_user_authorized("telegram", user_id):
                        print(f"[Telegram Poller] Blocked unauthorized user: {user_id}")
                        await send_telegram_message(
                            chat_id, "🔒 Access Denied: User is not whitelisted."
                        )
                        continue
                    try:
                        reply = await execute_telegram_command(
                            text, int(user_id), chat_id
                        )
                        await send_telegram_message(chat_id, reply)
                    except Exception as exec_err:
                        safe_err = redact_secrets(str(exec_err))
                        print(f"[Telegram Poller] Execution error: {safe_err}")
                        await send_telegram_message(
                            chat_id, f"❌ Internal Error: {safe_err}"
                        )
            else:
                error_msg = str(res.get("error", "Unknown"))
                if "409" in error_msg:
                    print(
                        "[Telegram Poller] Conflict (409): Another instance or webhook is active. Waiting 20s..."
                    )
                    await asyncio.sleep(20)
                elif "401" in error_msg:
                    print(
                        "[Telegram Poller] Unauthorized (401): Bot token is invalid. Hibernating..."
                    )
                    await asyncio.sleep(300)
                elif "timeout" in error_msg.lower():
                    pass
                else:
                    consecutive_errors += 1
                    wait_time = min(60, 2**consecutive_errors)
                    print(
                        f"[Telegram Poller] Fetch failed: {error_msg}. Retrying in {wait_time}s..."
                    )
                    await asyncio.sleep(wait_time)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[Telegram Poller] Critical Loop Error: {redact_secrets(str(e))}")
            await asyncio.sleep(10)
        await asyncio.sleep(0.5)


# ==============================================================================
# OpenAI-Compatible Embeddings Endpoint (Smart Connections / Obsidian Link)
# ==============================================================================

class EmbeddingsRequest(BaseModel):
    input: Union[str, List[str]]
    model: Optional[str] = "bge-m3"
    encoding_format: Optional[str] = "float"


_embedding_lock = threading.Lock()


@app.get("/v1/models", dependencies=[Depends(verify_token)])
async def list_models():
    """Returns OpenAI-compatible model listing for embeddings & reasoning."""
    return {
        "object": "list",
        "data": [
            {
                "id": "bge-m3",
                "object": "model",
                "created": 1700000000,
                "owned_by": "aja-local",
                "permission": [],
                "root": "bge-m3",
                "parent": None,
            },
            {
                "id": "embeddinggemma-2",
                "object": "model",
                "created": 1700000000,
                "owned_by": "aja-local",
                "permission": [],
                "root": "embeddinggemma-2",
                "parent": None,
            },
        ],
    }


@app.post("/v1/embeddings", dependencies=[Depends(verify_token)])
async def create_embeddings(req: EmbeddingsRequest):
    """
    OpenAI-compatible embedding endpoint.
    Accepts text or list of texts and returns vectors (1024D for BGE-M3, 768D for Gemma).
    Enables Obsidian Smart Connections, Copilot for Obsidian, and external clients
    to use AJA's local models directly.
    """
    from aja.embeddings.service import get_embedding_service

    raw_input = req.input
    if isinstance(raw_input, str):
        texts = [raw_input]
    else:
        texts = list(raw_input)

    if not texts:
        return {"object": "list", "data": [], "model": req.model, "usage": {"prompt_tokens": 0, "total_tokens": 0}}

    model_key = req.model or "bge-m3"

    def _compute():
        with _embedding_lock:
            service = get_embedding_service(model_name=model_key)
            return service.embed_many(texts)

    vectors = await asyncio.to_thread(_compute)

    # Estimate tokens
    approx_tokens = sum(max(1, len(t) // 4) for t in texts)

    data_items = [
        {
            "object": "embedding",
            "index": i,
            "embedding": vec,
        }
        for i, vec in enumerate(vectors)
    ]

    return {
        "object": "list",
        "data": data_items,
        "model": model_key,
        "usage": {
            "prompt_tokens": approx_tokens,
            "total_tokens": approx_tokens,
        },
    }


push_dispatcher = WebPushDispatcher(data_dir_provider=lambda: DATA_DIR)

register_pwa_routes(
    app,
    verify_token_dep=verify_token,
    api_token_provider=lambda: API_TOKEN,
    auth_mode_provider=_get_auth_mode,
    cf_verifier_provider=lambda: _cf_verifier,
    allowed_origins_provider=_resolve_allowed_origins,
    core_provider=lambda: get_or_create_conversation_core(app),
    data_dir_provider=lambda: DATA_DIR,
    push_supported_provider=lambda: push_dispatcher.is_enabled() and push_dispatcher.is_push_available(),
)

register_pwa_ops_routes(
    app,
    verify_token_dep=verify_token,
    memory_provider=lambda: get_aja_memory(),
    guardian_runner=lambda cmd: run_file_guardian_check(cmd),
    shell_runner=lambda cmd: run_shell_command(cmd),
)

register_pwa_push_routes(
    app,
    verify_token_dep=verify_token,
    dispatcher=push_dispatcher,
)

register_spa_routes(app, STATIC_DIR)


def start_dashboard():
    """Compatibility shim for the deprecated dashboard launcher."""
    payload = {
        "ok": False,
        "status": "deprecated",
        "message": "Dashboard web UI is deprecated; use the local CLI/TUI surfaces.",
        "path": str(PROJECT_ROOT / "apps" / "dashboard"),
    }
    print(f"[!] {payload['message']} ({payload['path']})")
    return payload


if __name__ == "__main__":
    import uvicorn

    host, port = resolve_bridge_bind()
    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips=_ctx.proxy_forwarded_allow_ips,
    )
