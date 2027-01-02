"""Phase 2 PWA Operations API routes for AJA Remote Control.

Provides clean, typed, authenticated ``/api/v1/`` endpoints mounted onto
``aja.api.bridge``:
- **Approvals & Runs:**
  - ``GET  /api/v1/approvals``
  - ``POST /api/v1/approvals/{approval_id}/resolve``
  - ``GET  /api/v1/runs``
  - ``GET  /api/v1/runs/{run_id}``
  - ``POST /api/v1/runs/{run_id}/cancel``
  - ``POST /api/v1/runs/{run_id}/retry``
- **Vault (Obsidian):**
  - ``GET    /api/v1/vault/notes``
  - ``GET    /api/v1/vault/search``
  - ``GET    /api/v1/vault/health``
  - ``POST   /api/v1/vault/notes``
  - ``GET    /api/v1/vault/notes/{note_id}``
  - ``PUT    /api/v1/vault/notes/{note_id}``
  - ``DELETE /api/v1/vault/notes/{note_id}``
- **Schedule (Reminders, Briefings & Cron):**
  - ``GET    /api/v1/schedule``
  - ``POST   /api/v1/schedule``
  - ``PATCH  /api/v1/schedule/{item_id}``
  - ``DELETE /api/v1/schedule/{item_id}``
  - ``POST   /api/v1/schedule/{item_id}/pause``
  - ``POST   /api/v1/schedule/{item_id}/resume``
  - ``POST   /api/v1/schedule/{item_id}/snooze``
  - ``POST   /api/v1/schedule/{item_id}/run``

All synchronous storage/filesystem I/O is offloaded with ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from aja.api.services import approval_service
from aja.config import PROJECT_ROOT
from aja.gateway.approvals import _parse_expiry as parse_mission_expiry
from aja.gateway.approvals import resolve_approval as resolve_mission_approval
from aja.memory.obsidian_store import MemoryNote, ObsidianVaultStore, _redact_value
from aja.scheduler.cron_scheduler import (
    CronScheduler,
    _resolve_run_at,
    parse_duration_to_seconds,
)
from aja.utils.redact import redact_secrets

logger = logging.getLogger(__name__)

_TERMINAL_OR_ACTIVE_MISSION_STATUSES = frozenset({"ACTIVE", "DONE", "FAILED", "REJECTED"})
_CANCELLABLE_MISSION_STATUSES = frozenset({"PENDING", "ACTIVE", "AWAITING_APPROVAL", "RUNNING"})
_RETRYABLE_MISSION_STATUSES = frozenset({"FAILED", "REJECTED", "CANCELLED"})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_CATEGORY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KNOWN_VAULT_SUBCATS = frozenset({"episodes", "facts", "skills", "missions", "reflections"})


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class ResolveApprovalRequest(BaseModel):
    action: Literal["approve", "deny"]
    source: Optional[Literal["shell", "mission"]] = None
    note: Optional[str] = Field(default=None, max_length=500)


class CreateVaultNoteRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=500_000)
    title: Optional[str] = Field(default=None, max_length=180)
    category: str = Field(default="facts", max_length=128)
    tags: List[str] = Field(default_factory=list, max_length=64)
    note_id: Optional[str] = Field(default=None, max_length=128)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class UpdateVaultNoteRequest(BaseModel):
    content: Optional[str] = Field(default=None, max_length=500_000)
    title: Optional[str] = Field(default=None, max_length=180)
    tags: Optional[List[str]] = Field(default=None, max_length=64)
    metadata: Optional[Dict[str, Any]] = None
    expected_etag: Optional[str] = Field(default=None, max_length=128)


class CreateScheduleRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=500)
    kind: Literal["reminder", "cron", "interval"] = "reminder"
    when: Optional[str] = Field(default=None, max_length=120)
    schedule_expr: Optional[str] = Field(default=None, max_length=120)
    research: bool = False


class UpdateScheduleRequest(BaseModel):
    goal: Optional[str] = Field(default=None, min_length=1, max_length=500)
    when: Optional[str] = Field(default=None, max_length=120)
    schedule_expr: Optional[str] = Field(default=None, max_length=120)
    paused: Optional[bool] = None
    research: Optional[bool] = None


class SnoozeScheduleRequest(BaseModel):
    minutes: Optional[int] = Field(default=None, ge=1, le=60 * 24 * 365)
    until: Optional[str] = Field(default=None, max_length=120)
    reason: Optional[str] = Field(default=None, max_length=300)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    return value


def _safe_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return _sanitize_json_value(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return _sanitize_json_value(parsed) if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _validate_resource_id(raw_id: str, label: str = "id") -> str:
    clean = (raw_id or "").strip()
    if (
        not clean
        or ".." in clean
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or clean.startswith(".")
        or not _SAFE_ID_RE.match(clean)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")
    return clean


def _validate_vault_note_id(raw_id: str) -> str:
    """Validate an Obsidian note ID or filename stem.

    Allows spaces and Unicode characters common in human-authored Obsidian
    vaults while strictly rejecting path traversal, separators, leading dots,
    and control characters.
    """
    clean = (raw_id or "").strip()
    if (
        not clean
        or len(clean) > 180
        or ".." in clean
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or clean.startswith(".")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)
    ):
        raise HTTPException(status_code=400, detail="Invalid note id.")
    return clean


def _parse_if_match_etag(raw_header: Optional[str]) -> Optional[str]:
    if not raw_header:
        return None
    val = raw_header.strip()
    if val.startswith("W/") or val.startswith("w/"):
        val = val[2:].strip()
    val = val.strip('"').strip()
    return val or None


def _validate_vault_category(raw_category: str) -> str:
    cleaned = (raw_category or "facts").strip().replace("\\", "/").strip("/")
    if not cleaned or "\x00" in cleaned:
        raise HTTPException(status_code=400, detail="Invalid vault category.")
    from aja.memory.vault_indexer import _EXCLUDED_DIRS_LOWER

    parts = [p for p in cleaned.split("/") if p]
    if not parts or len(parts) > 4:
        raise HTTPException(status_code=400, detail="Invalid vault category path.")
    for part in parts:
        if (
            part in (".", "..")
            or part.startswith(".")
            or part.lower() in _EXCLUDED_DIRS_LOWER
            or not _SAFE_CATEGORY_SEGMENT_RE.match(part)
        ):
            raise HTTPException(status_code=400, detail=f"Disallowed vault category segment: {part!r}")
    return "/".join(parts)


def _compute_etag(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()[:16]


def _is_mission_expired(metadata: Dict[str, Any]) -> bool:
    expires_at = metadata.get("approval_expires_at") or metadata.get("expires_at")
    if not expires_at:
        return False
    parsed = parse_mission_expiry(expires_at)
    if parsed is None:
        return True
    return datetime.now(timezone.utc) > parsed


def _normalize_shell_approval(row: Dict[str, Any]) -> Dict[str, Any]:
    approval_id = str(row.get("approval_id") or row.get("id") or "")
    command = str(row.get("command") or row.get("commandPreview") or row.get("description") or "")
    meta = _safe_json_dict(row.get("metadata_json"))
    reasons = row.get("reasons")
    if not isinstance(reasons, list):
        reasons = meta.get("reasons") if isinstance(meta.get("reasons"), list) else []
    expires_at = row.get("expires_at") or row.get("approval_expires_at") or meta.get("expires_at")
    expired = approval_service.approval_is_expired({"expires_at": expires_at}) if expires_at else False
    workspace = str(row.get("workspace") or meta.get("workspace") or PROJECT_ROOT)
    risk = str(row.get("risk_level") or meta.get("risk_level") or row.get("level") or "medium").lower()
    return {
        "id": approval_id,
        "source": "shell",
        "kind": str(row.get("kind") or row.get("action_type") or "shell_command"),
        "status": str(row.get("status") or "pending").lower(),
        "command": command,
        "target": command,
        "title": str(row.get("operator_reason") or row.get("description") or command[:120] or approval_id),
        "workspace": workspace,
        "risk_level": risk,
        "level": str(row.get("level") or risk.upper()),
        "reasons": [str(r) for r in reasons if r],
        "operator_reason": str(row.get("operator_reason") or ""),
        "dry_run_summary": str(row.get("dry_run_summary") or ""),
        "rollback_path": str(row.get("rollback_path") or ""),
        "requester_source": str(row.get("requester_source") or "runtime"),
        "expires_at": str(expires_at) if expires_at else None,
        "expired": bool(expired),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "resolution_note": str(row.get("resolution_note") or ""),
    }


def _normalize_mission_approval(row: Dict[str, Any]) -> Dict[str, Any]:
    mission_id = str(row.get("mission_id") or "")
    meta = _safe_json_dict(row.get("metadata_json"))
    goal = str(row.get("goal") or "")
    expires_at = meta.get("approval_expires_at") or meta.get("expires_at")
    reasons = meta.get("reasons") if isinstance(meta.get("reasons"), list) else []
    if not reasons and meta.get("approval_reason"):
        reasons = [str(meta["approval_reason"])]
    return {
        "id": mission_id,
        "source": "mission",
        "kind": "mission_plan",
        "status": str(row.get("status") or "AWAITING_APPROVAL").lower(),
        "command": goal,
        "target": goal,
        "title": goal[:160] or mission_id,
        "workspace": str(meta.get("workspace") or PROJECT_ROOT),
        "risk_level": str(meta.get("risk_level") or "medium").lower(),
        "level": str(meta.get("level") or "MEDIUM"),
        "reasons": [str(r) for r in reasons if r],
        "operator_reason": str(meta.get("approval_reason") or "Mission plan awaits operator approval."),
        "dry_run_summary": str(meta.get("plan_summary") or row.get("result_summary") or ""),
        "rollback_path": str(meta.get("rollback_path") or ""),
        "requester_source": str(meta.get("requester_source") or "goal_engine"),
        "expires_at": str(expires_at) if expires_at else None,
        "expired": _is_mission_expired(meta),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "resolution_note": str(row.get("result_summary") or ""),
    }


def _normalize_mission_run(row: Dict[str, Any]) -> Dict[str, Any]:
    mission_id = str(row.get("mission_id") or "")
    status = str(row.get("status") or "PENDING").upper()
    meta = _safe_json_dict(row.get("metadata_json"))
    return {
        "id": mission_id,
        "kind": "mission",
        "title": str(row.get("goal") or mission_id),
        "goal": str(row.get("goal") or ""),
        "status": status,
        "priority": int(row.get("priority") or 0),
        "assigned_worker": str(row.get("assigned_worker") or ""),
        "workspace": str(meta.get("workspace") or PROJECT_ROOT),
        "result_summary": str(row.get("result_summary") or ""),
        "active_run_id": meta.get("active_run_id") or meta.get("run_id") or None,
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "cancellable": status in _CANCELLABLE_MISSION_STATUSES,
        "retryable": status in _RETRYABLE_MISSION_STATUSES,
        "metadata": meta,
    }


def _normalize_event_row(row: Dict[str, Any]) -> Dict[str, Any]:
    meta = _safe_json_dict(row.get("metadata") or row.get("metadata_json"))
    return {
        "event_id": str(row.get("event_id") or ""),
        "kind": str(row.get("kind") or row.get("event_type") or ""),
        "target": str(row.get("target") or ""),
        "status": str(row.get("status") or "").upper(),
        "message": redact_secrets(str(row.get("message") or "")),
        "command": redact_secrets(str(row.get("command") or "")),
        "metadata": meta,
        "timestamp": str(row.get("timestamp") or ""),
    }


def _note_category_from_path(store: ObsidianVaultStore, md_file: Path) -> str:
    vault_root = store.get_vault_path()
    try:
        rel = md_file.resolve().relative_to(vault_root)
    except (OSError, ValueError):
        return "root"
    parts = rel.parts[:-1]
    if not parts:
        return "root"
    ns = getattr(store, "_namespace", None)
    if ns and parts[0] == ns:
        parts = parts[1:]
    return "/".join(parts) if parts else "root"


def _serialize_vault_note(
    store: ObsidianVaultStore,
    md_file: Path,
    note: MemoryNote,
    *,
    include_content: bool = False,
) -> Dict[str, Any]:
    vault_root = store.get_vault_path()
    try:
        rel_path = str(md_file.resolve().relative_to(vault_root)).replace("\\", "/")
    except (OSError, ValueError):
        rel_path = md_file.name
    try:
        raw_bytes = md_file.read_bytes()
        stat = md_file.stat()
        etag = _compute_etag(raw_bytes)
        size_bytes = stat.st_size
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        has_frontmatter = raw_bytes.startswith(b"---\n") or raw_bytes.startswith(b"---\r\n")
    except OSError:
        etag = ""
        size_bytes = 0
        mtime_iso = note.updated_at.isoformat()
        has_frontmatter = False

    from aja.memory.obsidian_store import _redact_value
    from aja.utils.redact import redact_secrets

    safe_content = redact_secrets(note.content or "")
    category = _note_category_from_path(store, md_file)
    title = str(note.metadata.get("title") or "").strip()
    if not title:
        for line in safe_content.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                title = stripped.lstrip("#").strip()[:120]
                break
        if not title:
            title = note.id or md_file.stem

    preview_lines = []
    for raw_line in safe_content.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s.startswith("#") and s.lstrip("#").strip() == title:
            continue
        cleaned = re.sub(
            r"\*{3}REDACTED\*{3}|[#*_`]+",
            lambda m: m.group(0) if m.group(0) == "***REDACTED***" else "",
            s,
        ).strip()
        if cleaned:
            preview_lines.append(cleaned)
        if sum(len(x) for x in preview_lines) >= 220:
            break

    safe_preview = " ".join(preview_lines)[:220]
    safe_title = redact_secrets(title)
    safe_tags = [str(_redact_value(t)) for t in (note.tags or [])]
    safe_metadata = _redact_value(dict(note.metadata or {}))
    payload: Dict[str, Any] = {
        "id": note.id or md_file.stem,
        "file_stem": md_file.stem,
        "title": safe_title,
        "category": category,
        "relative_path": rel_path,
        "tags": safe_tags,
        "preview": safe_preview,
        "metadata": safe_metadata,
        "has_frontmatter": has_frontmatter,
        "etag": etag,
        "mtime": mtime_iso,
        "size_bytes": size_bytes,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat(),
    }
    if include_content:
        payload["content"] = safe_content
    return payload


def _find_vault_note_file(store: ObsidianVaultStore, note_id: str) -> Optional[Path]:
    """Resolve a note ID to a safe, non-excluded Path inside the vault."""
    vault_root = store.get_vault_path()
    try:
        candidate = store._get_note_path(note_id)
        resolved = candidate.resolve()
    except (ValueError, OSError):
        return None
    if not resolved.is_relative_to(vault_root):
        return None
    if store._is_excluded_path(resolved):
        return None
    if not resolved.is_file():
        return None
    return resolved


def _read_vault_note_tolerant(md_file: Path, store: ObsidianVaultStore) -> Optional[MemoryNote]:
    try:
        rel_parts = md_file.resolve().relative_to(store.get_vault_path()).parts
    except (OSError, ValueError):
        rel_parts = md_file.parts
    is_cat = any(part in _KNOWN_VAULT_SUBCATS for part in rel_parts)
    try:
        return MemoryNote.from_file(md_file, strict=is_cat)
    except (FileNotFoundError, ValueError, OSError):
        return None


def _is_embedding_model_loaded() -> bool:
    """Return True only if BGE-M3 is already resident in memory (no cold load)."""
    try:
        from aja.embeddings import service as emb_service

        loaded = getattr(emb_service, "_LOADED_BACKENDS", {})
        if isinstance(loaded, dict) and any(v == "bge-m3" for v in loaded.values()):
            return True
    except Exception:
        return False
    return False


def _job_kind(meta: Dict[str, Any]) -> str:
    if meta.get("reminder"):
        return "reminder"
    if meta.get("briefing"):
        return "briefing"
    if meta.get("workflow_name"):
        return "workflow"
    return "cron"


def _normalize_schedule_task(row: Dict[str, Any], running_jobs: set[str]) -> Dict[str, Any]:
    task_id = str(row.get("task_id") or "")
    meta = _safe_json_dict(row.get("metadata_json"))
    status = str(row.get("status") or "scheduled").lower()
    paused = bool(meta.get("paused", False)) or status == "scheduled_paused"
    kind = _job_kind(meta)
    goal = str(row.get("context") or row.get("title") or task_id)
    last_run_raw = meta.get("last_run")
    last_run: Optional[float] = None
    if isinstance(last_run_raw, (int, float)) and last_run_raw > 0:
        last_run = float(last_run_raw)
    return {
        "id": task_id,
        "goal": goal,
        "title": str(row.get("title") or goal),
        "kind": kind,
        "schedule_expr": str(meta.get("schedule_expr") or ""),
        "run_at": meta.get("run_at") or None,
        "last_run": last_run,
        "last_report": meta.get("last_report") or None,
        "one_shot": bool(meta.get("one_shot", False)),
        "paused": paused,
        "running": task_id in running_jobs,
        "status": status,
        "research": bool(meta.get("research", False)),
        "runnable": status not in ("archived", "disabled"),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "metadata": meta,
    }


def _emit_runtime_event(
    mem: Any,
    *,
    kind: str,
    target: str,
    status: str,
    message: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        mem.db.execute(
            """
            INSERT INTO aja_runtime_events (
                event_id, kind, target, status, message, command,
                metadata_json, timestamp
            )
            VALUES (?, ?, ?, ?, ?, '', ?, ?)
            """,
            (
                uuid.uuid4().hex[:8],
                kind,
                target,
                status,
                message,
                json.dumps(metadata or {}),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except Exception as exc:
        logger.debug("Runtime event emit skipped (%s/%s): %s", kind, target, exc)


def _format_schedule_error(exc: Exception) -> str:
    return str(exc) or "Invalid schedule configuration."


_CRON_FIELD_BOUNDS = (
    (0, 59),  # minute
    (0, 23),  # hour
    (1, 31),  # day of month
    (1, 12),  # month
    (0, 7),   # day of week (0 or 7 = Sunday)
)


def _is_valid_cron_part(part: str, lo: int, hi: int) -> bool:
    if not part:
        return False
    if part == "*":
        return True
    if "/" in part:
        pieces = part.split("/")
        if len(pieces) != 2:
            return False
        base, step_str = pieces
        if not step_str.isdigit():
            return False
        step = int(step_str)
        if step < 1:
            return False
        if base == "*":
            return True
        if "-" in base:
            return _is_valid_cron_part(base, lo, hi)
        return base.isdigit() and lo <= int(base) <= hi
    if "-" in part:
        pieces = part.split("-")
        if len(pieces) != 2 or not pieces[0].isdigit() or not pieces[1].isdigit():
            return False
        start, end = int(pieces[0]), int(pieces[1])
        return lo <= start <= end <= hi
    return part.isdigit() and lo <= int(part) <= hi


def _is_valid_schedule_expr(expr: str) -> bool:
    clean = (expr or "").strip()
    if not clean:
        return False
    fields = clean.split()
    if len(fields) == 5:
        for field_val, (lo, hi) in zip(fields, _CRON_FIELD_BOUNDS, strict=True):
            sub_parts = field_val.split(",")
            if not sub_parts or not all(_is_valid_cron_part(p, lo, hi) for p in sub_parts):
                return False
        return True
    dur = parse_duration_to_seconds(clean)
    return dur is not None and dur >= 1.0


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def register_pwa_ops_routes(
    app: FastAPI,
    *,
    verify_token_dep: Callable[..., Any],
    memory_provider: Callable[[], Any],
    vault_provider: Optional[Callable[[], ObsidianVaultStore]] = None,
    scheduler_provider: Optional[Callable[[], CronScheduler]] = None,
    guardian_runner: Optional[Callable[[str], Any]] = None,
    shell_runner: Optional[Callable[[str], Any]] = None,
) -> None:
    """Register Phase 2 Approvals/Runs, Vault, and Schedule routes onto ``app``."""

    def _get_vault() -> ObsidianVaultStore:
        override = getattr(app.state, "vault_store", None)
        if override is not None:
            return override
        if vault_provider is not None:
            return vault_provider()
        from aja.memory.obsidian_store import get_vault_store

        return get_vault_store()

    def _get_scheduler() -> CronScheduler:
        override = getattr(app.state, "scheduler", None)
        if override is not None:
            return override
        if scheduler_provider is not None:
            return scheduler_provider()
        cached = getattr(app.state, "pwa_scheduler", None)
        if cached is None:
            cached = CronScheduler()
            app.state.pwa_scheduler = cached
        return cached

    # ------------------------------------------------------------------ #
    # Approvals
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/approvals", dependencies=[Depends(verify_token_dep)])
    async def list_pwa_approvals(
        status: str = Query(default="pending", max_length=32),
        limit: int = Query(default=100, ge=1, le=250),
    ):
        status_norm = status.strip().lower()

        def _load() -> Dict[str, Any]:
            mem = memory_provider()
            shell_statuses = (
                None
                if status_norm == "all"
                else [status_norm]
            )
            shell_rows = mem.list_approvals(statuses=shell_statuses, limit=limit) or []
            if status_norm == "all":
                mission_rows = mem.list_missions(status=None) or []
            elif status_norm == "pending":
                mission_rows = mem.list_missions(status="AWAITING_APPROVAL") or []
            elif status_norm == "expired":
                awaiting = mem.list_missions(status="AWAITING_APPROVAL") or []
                mission_rows = [
                    m for m in awaiting
                    if isinstance(m, dict) and _is_mission_expired(_safe_json_dict(m.get("metadata_json")))
                ]
            else:
                mission_rows = mem.list_missions(status=status_norm.upper()) or []

            items: List[Dict[str, Any]] = [
                _normalize_shell_approval(r) for r in shell_rows if isinstance(r, dict)
            ]
            items.extend(
                _normalize_mission_approval(m)
                for m in mission_rows
                if isinstance(m, dict)
            )
            items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
            items = items[:limit]

            # Always compute live pending count for the navigation badge.
            if status_norm == "pending":
                pending_shell = len(shell_rows)
                pending_mission = len(mission_rows)
            else:
                pending_shell = len(mem.list_approvals(statuses=["pending"], limit=200) or [])
                pending_mission = len(mem.list_missions(status="AWAITING_APPROVAL") or [])

            return {
                "approvals": items,
                "pending_count": pending_shell + pending_mission,
                "counts": {
                    "shell": pending_shell,
                    "mission": pending_mission,
                    "total": pending_shell + pending_mission,
                },
            }

        return await asyncio.to_thread(_load)

    @app.post("/api/v1/approvals/{approval_id}/resolve", dependencies=[Depends(verify_token_dep)])
    async def resolve_pwa_approval(approval_id: str, payload: ResolveApprovalRequest):
        clean_id = _validate_resource_id(approval_id, "approval id")
        mem = await asyncio.to_thread(memory_provider)

        source = payload.source
        shell_row = None
        mission_row = None
        if source in (None, "shell"):
            shell_row = await asyncio.to_thread(mem.get_approval, clean_id)
            if shell_row is not None and source is None:
                source = "shell"
        if source in (None, "mission"):
            mission_row = await asyncio.to_thread(mem.get_mission, clean_id)
            if mission_row is not None and source is None:
                source = "mission"

        if source == "shell":
            if shell_row is None:
                raise HTTPException(status_code=404, detail="Shell approval not found.")
            current_status = str(shell_row.get("status") or "").lower()
            if current_status != "pending":
                raise HTTPException(
                    status_code=409,
                    detail=f"Approval '{clean_id}' is not pending (status: {current_status}).",
                )
            if payload.action == "approve":
                if approval_service.approval_is_expired(shell_row):
                    await asyncio.to_thread(
                        mem.update_approval, clean_id, "expired", "Expired without action."
                    )
                    await asyncio.to_thread(
                        mem.log_approval_audit,
                        {
                            "approval_id": clean_id,
                            "action": "expired",
                            "requester_source": shell_row.get("requester_source"),
                            "command": shell_row.get("command"),
                        },
                    )
                    raise HTTPException(status_code=409, detail="Approval has expired.")
                result = await approval_service.approve_runtime_approval(
                    clean_id,
                    memory_provider=lambda: mem,
                    guardian_runner=guardian_runner,
                    shell_runner=shell_runner,
                )
                updated = await asyncio.to_thread(mem.get_approval, clean_id)
                updated_status = str((updated or {}).get("status") or "").lower()
                msg = str(result.get("message") or "")
                if not result.get("ok") and updated_status in ("expired", "blocked"):
                    raise HTTPException(status_code=409, detail=msg)
                if not result.get("ok") and "No pending approval" in msg:
                    raise HTTPException(status_code=409, detail=msg)
                return {
                    "ok": bool(result.get("ok")),
                    "source": "shell",
                    "action": "approve",
                    "message": msg,
                    "approval": _normalize_shell_approval(updated) if updated else None,
                }

            # Deny shell approval
            result = await asyncio.to_thread(
                approval_service.reject_runtime_approval,
                clean_id,
                memory_provider=lambda: mem,
            )
            if not result.get("ok"):
                raise HTTPException(status_code=409, detail=str(result.get("message") or "Unable to deny approval."))
            if payload.note:
                await asyncio.to_thread(
                    mem.update_approval, clean_id, "rejected", payload.note.strip()[:500]
                )
            updated = await asyncio.to_thread(mem.get_approval, clean_id)
            return {
                "ok": True,
                "source": "shell",
                "action": "deny",
                "message": str(result.get("message") or f"Denied approval {clean_id}."),
                "approval": _normalize_shell_approval(updated) if updated else None,
            }

        if source == "mission":
            if mission_row is None:
                raise HTTPException(status_code=404, detail="Mission approval not found.")
            status_upper = str(mission_row.get("status") or "").upper()
            meta = _safe_json_dict(mission_row.get("metadata_json"))
            if _is_mission_expired(meta):
                raise HTTPException(status_code=409, detail=f"Mission '{clean_id}' approval has expired.")
            if status_upper in _TERMINAL_OR_ACTIVE_MISSION_STATUSES:
                raise HTTPException(
                    status_code=409,
                    detail=f"Mission '{clean_id}' already handled (status: {status_upper}).",
                )
            gateway_action = "approve" if payload.action == "approve" else "reject"
            handled, message = await resolve_mission_approval(
                platform="pwa",
                user_id="operator",
                mission_id=clean_id,
                action=gateway_action,
            )
            if not handled:
                raise HTTPException(status_code=409, detail=message)
            if payload.action == "deny" and payload.note and payload.note.strip():
                clean_note = payload.note.strip()[:500]
                await asyncio.to_thread(
                    mem.update_mission,
                    clean_id,
                    {"result_summary": f"Denied by operator: {clean_note}"},
                )
            updated = await asyncio.to_thread(mem.get_mission, clean_id)
            return {
                "ok": True,
                "source": "mission",
                "action": payload.action,
                "message": message,
                "approval": _normalize_mission_approval(updated) if updated else None,
            }

        raise HTTPException(status_code=404, detail=f"Approval '{clean_id}' not found.")

    # ------------------------------------------------------------------ #
    # Runs
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/runs", dependencies=[Depends(verify_token_dep)])
    async def list_pwa_runs(
        status: Optional[str] = Query(default=None, max_length=32),
        limit: int = Query(default=60, ge=1, le=200),
    ):
        status_filter = (status or "").strip().upper()
        if status_filter == "ALL":
            status_filter = ""

        def _load() -> Dict[str, Any]:
            mem = memory_provider()
            missions = mem.list_missions(status=status_filter or None) or []
            runs = [
                _normalize_mission_run(m)
                for m in missions
                if isinstance(m, dict)
            ]
            runs.sort(key=lambda r: r.get("updated_at") or r.get("created_at") or "", reverse=True)
            runs = runs[:limit]

            raw_events = mem.get_runtime_events(limit=min(limit * 2, 120)) or []
            events = [_normalize_event_row(ev) for ev in raw_events if isinstance(ev, dict)]
            if status_filter:
                events = [ev for ev in events if ev["status"] == status_filter]
            return {
                "runs": runs,
                "events": events[:limit],
                "total": len(runs),
            }

        return await asyncio.to_thread(_load)

    @app.get("/api/v1/runs/{run_id}", dependencies=[Depends(verify_token_dep)])
    async def get_pwa_run_detail(run_id: str):
        clean_id = _validate_resource_id(run_id, "run id")

        def _load() -> Optional[Dict[str, Any]]:
            mem = memory_provider()
            mission = mem.get_mission(clean_id)
            raw_events = mem.get_runtime_events(limit=200) or []
            matching_events = [
                _normalize_event_row(ev)
                for ev in raw_events
                if isinstance(ev, dict)
                and (
                    str(ev.get("target") or "") == clean_id
                    or str(ev.get("event_id") or "") == clean_id
                    or str(_safe_json_dict(ev.get("metadata") or ev.get("metadata_json")).get("run_id") or "") == clean_id
                )
            ]

            if mission is not None:
                detail = _normalize_mission_run(mission)
                journal_events: List[Dict[str, Any]] = []
                try:
                    from aja.runtime.mission_journal import MissionJournal

                    j_rows = MissionJournal(clean_id).read_events() or []
                    for jr in j_rows:
                        if isinstance(jr, dict):
                            journal_events.append(
                                {
                                    "event_id": str(jr.get("seq", "")),
                                    "kind": str(jr.get("event_type") or ""),
                                    "target": clean_id,
                                    "status": str(jr.get("event_type") or ""),
                                    "message": redact_secrets(json.dumps(jr.get("payload") or {})),
                                    "command": "",
                                    "metadata": _safe_json_dict(jr.get("payload")),
                                    "timestamp": str(jr.get("timestamp") or ""),
                                }
                            )
                except Exception:
                    pass

                timeline = sorted(
                    [*matching_events, *journal_events],
                    key=lambda x: x.get("timestamp") or "",
                )[-100:]
                meta = detail["metadata"]
                _err_markers = (
                    "ERROR",
                    "FAILED",
                    "DENY",
                    "DENIED",
                    "REJECTED",
                    "BLOCKED",
                    "NODE_FAILED",
                    "NODE_REJECTED",
                    "MISSION_FAILED",
                    "SCHEDULER_JOB_ERROR",
                    "SCHEDULER_JOB_TIMEOUT",
                )
                stdout_lines = [
                    str(ev.get("message") or "")
                    for ev in timeline
                    if ev.get("message") and str(ev.get("status") or "").upper() not in _err_markers
                ]
                stderr_lines = [
                    str(ev.get("message") or "")
                    for ev in timeline
                    if ev.get("message") and str(ev.get("status") or "").upper() in _err_markers
                ]
                detail["timeline"] = timeline
                detail["stdout_tail"] = str(meta.get("stdout") or meta.get("stdout_tail") or "\n".join(stdout_lines[-30:]))
                detail["stderr_tail"] = str(meta.get("stderr") or meta.get("stderr_tail") or "\n".join(stderr_lines[-30:]))
                diff = meta.get("diff") or meta.get("diff_output")
                detail["diff"] = str(diff) if diff else None
                return detail

            if matching_events:
                primary = matching_events[0]
                meta = primary["metadata"]
                return {
                    "id": clean_id,
                    "kind": "event",
                    "title": primary["message"][:160] or primary["kind"] or clean_id,
                    "goal": primary["command"] or primary["message"],
                    "status": primary["status"] or "INFO",
                    "priority": 0,
                    "assigned_worker": "",
                    "workspace": str(meta.get("workspace") or PROJECT_ROOT),
                    "result_summary": primary["message"],
                    "active_run_id": None,
                    "created_at": primary["timestamp"],
                    "updated_at": primary["timestamp"],
                    "cancellable": False,
                    "retryable": False,
                    "metadata": meta,
                    "timeline": matching_events,
                    "stdout_tail": primary["message"],
                    "stderr_tail": primary["message"] if primary["status"] in ("ERROR", "FAILED", "DENY") else "",
                    "diff": str(meta.get("diff") or meta.get("diff_output")) if (meta.get("diff") or meta.get("diff_output")) else None,
                }
            return None

        detail = await asyncio.to_thread(_load)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Run '{clean_id}' not found.")
        return detail

    @app.post("/api/v1/runs/{run_id}/cancel", dependencies=[Depends(verify_token_dep)])
    async def cancel_pwa_run(run_id: str):
        clean_id = _validate_resource_id(run_id, "run id")
        mem = await asyncio.to_thread(memory_provider)
        mission = await asyncio.to_thread(mem.get_mission, clean_id)
        if mission is None:
            raise HTTPException(status_code=404, detail=f"Run '{clean_id}' not found or not cancellable.")

        status_upper = str(mission.get("status") or "").upper()
        if status_upper not in _CANCELLABLE_MISSION_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Run '{clean_id}' in status {status_upper} cannot be cancelled.",
            )

        live_cancelled = False
        sched = getattr(app.state, "scheduler", None)
        if sched is not None and hasattr(sched, "_execution_tasks"):
            task = sched._execution_tasks.get(clean_id)
            if task is not None and not task.done():
                task.cancel()
                live_cancelled = True

        def _apply() -> Dict[str, Any]:
            mem.update_mission(
                clean_id,
                {
                    "status": "CANCELLED",
                    "result_summary": "Cancelled by operator via PWA.",
                },
            )
            _emit_runtime_event(
                mem,
                kind="NODE_CANCELLED",
                target=clean_id,
                status="CANCELLED",
                message=f"Operator cancelled mission {clean_id}",
                metadata={"live_task_cancelled": live_cancelled},
            )
            updated = mem.get_mission(clean_id)
            return _normalize_mission_run(updated or {**mission, "status": "CANCELLED"})

        run = await asyncio.to_thread(_apply)
        return {"ok": True, "live_task_cancelled": live_cancelled, "run": run}

    @app.post("/api/v1/runs/{run_id}/retry", dependencies=[Depends(verify_token_dep)])
    async def retry_pwa_run(run_id: str):
        clean_id = _validate_resource_id(run_id, "run id")
        mem = await asyncio.to_thread(memory_provider)
        mission = await asyncio.to_thread(mem.get_mission, clean_id)
        if mission is None:
            raise HTTPException(status_code=404, detail=f"Run '{clean_id}' not found or not retryable.")

        status_upper = str(mission.get("status") or "").upper()
        if status_upper not in _RETRYABLE_MISSION_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Run '{clean_id}' in status {status_upper} cannot be retried.",
            )

        def _apply() -> Dict[str, Any]:
            mem.update_mission(
                clean_id,
                {
                    "status": "PENDING",
                    "result_summary": "",
                },
            )
            _emit_runtime_event(
                mem,
                kind="NODE_RETRY_QUEUED",
                target=clean_id,
                status="PENDING",
                message=f"Operator re-queued mission {clean_id} for retry",
            )
            updated = mem.get_mission(clean_id)
            return _normalize_mission_run(updated or {**mission, "status": "PENDING"})

        run = await asyncio.to_thread(_apply)
        return {"ok": True, "run": run}

    # ------------------------------------------------------------------ #
    # Vault (Obsidian)
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/vault/notes", dependencies=[Depends(verify_token_dep)])
    async def list_vault_notes(
        category: Optional[str] = Query(default=None, max_length=128),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        cat_filter = _validate_vault_category(category) if category and category.strip() and category.strip().lower() != "all" else None

        def _load() -> Dict[str, Any]:
            store = _get_vault()
            vault_root = store.get_vault_path()
            items: List[Dict[str, Any]] = []
            categories: Dict[str, int] = {}
            for md_file in vault_root.rglob("*.md"):
                if store._is_excluded_path(md_file):
                    continue
                note = _read_vault_note_tolerant(md_file, store)
                if note is None:
                    continue
                cat = _note_category_from_path(store, md_file)
                categories[cat] = categories.get(cat, 0) + 1
                if cat_filter and cat != cat_filter and not cat.startswith(f"{cat_filter}/"):
                    continue
                items.append(_serialize_vault_note(store, md_file, note, include_content=False))

            items.sort(key=lambda n: n.get("updated_at") or n.get("mtime") or "", reverse=True)
            return {
                "notes": items[:limit],
                "total": len(items),
                "categories": categories,
                "vault_path": str(vault_root),
            }

        return await asyncio.to_thread(_load)

    @app.get("/api/v1/vault/search", dependencies=[Depends(verify_token_dep)])
    async def search_vault_notes(
        q: str = Query(default="", max_length=256),
        tags: Optional[str] = Query(default=None, max_length=256),
        category: Optional[str] = Query(default=None, max_length=128),
        limit: int = Query(default=50, ge=1, le=200),
        semantic: bool = Query(default=False),
    ):
        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
        cat_filter = _validate_vault_category(category) if category and category.strip() and category.strip().lower() != "all" else None
        use_semantic = bool(semantic and q.strip() and _is_embedding_model_loaded())

        def _search() -> Dict[str, Any]:
            store = _get_vault()
            if not q.strip() and not tag_list:
                return {"query": q, "mode": "lexical", "results": [], "total": 0}
            notes = store.search_vault(
                query=q,
                tags=tag_list or None,
                limit=limit * 2 if cat_filter else limit,
                semantic=use_semantic,
            )
            results: List[Dict[str, Any]] = []
            for note in notes:
                md_file = _find_vault_note_file(store, note.id)
                if md_file is None:
                    continue
                if cat_filter:
                    cat = _note_category_from_path(store, md_file)
                    if cat != cat_filter and not cat.startswith(f"{cat_filter}/"):
                        continue
                results.append(_serialize_vault_note(store, md_file, note, include_content=False))
                if len(results) >= limit:
                    break
            return {
                "query": q,
                "mode": "hybrid" if use_semantic else "lexical",
                "results": results,
                "total": len(results),
            }

        return await asyncio.to_thread(_search)

    @app.get("/api/v1/vault/health", dependencies=[Depends(verify_token_dep)])
    async def get_vault_health():
        def _load() -> Dict[str, Any]:
            return _get_vault().vault_health()

        return await asyncio.to_thread(_load)

    @app.post("/api/v1/vault/notes", dependencies=[Depends(verify_token_dep)], status_code=201)
    async def create_vault_note(payload: CreateVaultNoteRequest):
        clean_category = _validate_vault_category(payload.category)
        clean_note_id = _validate_vault_note_id(payload.note_id) if payload.note_id else None

        def _create() -> Dict[str, Any]:
            store = _get_vault()
            if clean_note_id and _find_vault_note_file(store, clean_note_id) is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Note '{clean_note_id}' already exists.",
                )
            metadata = dict(payload.metadata or {})
            if payload.title and payload.title.strip():
                metadata["title"] = payload.title.strip()
            created_id = store.record_memory(
                content=payload.content,
                tags=payload.tags,
                note_id=clean_note_id,
                metadata=metadata,
                category=clean_category,
                author="human",
                status=str(metadata.get("status") or "draft"),
            )
            md_file = _find_vault_note_file(store, created_id)
            if md_file is None:
                raise HTTPException(status_code=500, detail="Created note could not be read back.")
            note = _read_vault_note_tolerant(md_file, store)
            if note is None:
                raise HTTPException(status_code=500, detail="Created note could not be parsed.")
            return _serialize_vault_note(store, md_file, note, include_content=True)

        return await asyncio.to_thread(_create)

    @app.get("/api/v1/vault/notes/{note_id}", dependencies=[Depends(verify_token_dep)])
    async def get_vault_note(note_id: str):
        clean_id = _validate_vault_note_id(note_id)

        def _load() -> Optional[Dict[str, Any]]:
            store = _get_vault()
            md_file = _find_vault_note_file(store, clean_id)
            if md_file is None:
                return None
            note = _read_vault_note_tolerant(md_file, store)
            if note is None:
                return None
            return _serialize_vault_note(store, md_file, note, include_content=True)

        result = await asyncio.to_thread(_load)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Note '{clean_id}' not found.")
        return result

    @app.put("/api/v1/vault/notes/{note_id}", dependencies=[Depends(verify_token_dep)])
    async def update_vault_note(
        note_id: str,
        payload: UpdateVaultNoteRequest,
        if_match: Optional[str] = Header(default=None, alias="If-Match"),
    ):
        clean_id = _validate_vault_note_id(note_id)
        expected_etag = _parse_if_match_etag(payload.expected_etag) or _parse_if_match_etag(if_match)

        def _update() -> Dict[str, Any]:
            store = _get_vault()
            md_file = _find_vault_note_file(store, clean_id)
            if md_file is None:
                raise HTTPException(status_code=404, detail=f"Note '{clean_id}' not found.")

            merged_meta = dict(payload.metadata) if payload.metadata is not None else None
            if payload.title is not None:
                merged_meta = merged_meta if merged_meta is not None else {}
                merged_meta["title"] = payload.title.strip()

            # Acquire the per-file lock across BOTH ETag validation and write
            # so concurrent updates cannot clobber each other (TOCTOU fix).
            lock = store._acquire_lock(md_file)
            try:
                if not md_file.is_file():
                    raise HTTPException(status_code=404, detail=f"Note '{clean_id}' not found.")
                current_bytes = md_file.read_bytes()
                current_etag = _compute_etag(current_bytes)
                if expected_etag and expected_etag != current_etag:
                    raise HTTPException(
                        status_code=409,
                        detail="Note was modified since it was loaded. Refresh before saving.",
                        headers={"ETag": f'"{current_etag}"'},
                    )

                existing_note = _read_vault_note_tolerant(md_file, store)
                if existing_note is None:
                    raise HTTPException(status_code=404, detail=f"Note '{clean_id}' not found.")
                had_frontmatter = current_bytes.startswith(b"---\n") or current_bytes.startswith(b"---\r\n")
                if payload.content is not None:
                    existing_note.content = redact_secrets(payload.content)
                if payload.tags is not None:
                    existing_note.tags = [str(_redact_value(t)) for t in payload.tags]
                if merged_meta is not None:
                    existing_note.metadata.update(_redact_value(merged_meta))
                existing_note.updated_at = datetime.now()

                if had_frontmatter or existing_note.tags or (merged_meta is not None):
                    fm = existing_note.to_yaml_frontmatter()
                    store._atomic_write_text(md_file, f"---\n{fm}---\n\n{existing_note.content}\n")
                else:
                    store._atomic_write_text(md_file, existing_note.content)
            finally:
                store._release_lock(lock)

            refreshed_note = _read_vault_note_tolerant(md_file, store)
            if refreshed_note is None:
                raise HTTPException(status_code=500, detail="Updated note could not be read back.")
            return _serialize_vault_note(store, md_file, refreshed_note, include_content=True)

        return await asyncio.to_thread(_update)

    @app.delete("/api/v1/vault/notes/{note_id}", dependencies=[Depends(verify_token_dep)])
    async def delete_vault_note(note_id: str):
        clean_id = _validate_vault_note_id(note_id)

        def _delete() -> bool:
            store = _get_vault()
            md_file = _find_vault_note_file(store, clean_id)
            if md_file is None:
                return False
            return store.delete_memory_note(clean_id)

        deleted = await asyncio.to_thread(_delete)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Note '{clean_id}' not found.")
        return {"ok": True, "deleted": clean_id}

    # ------------------------------------------------------------------ #
    # Schedule (Reminders, Briefings & Cron)
    # ------------------------------------------------------------------ #

    @app.get("/api/v1/schedule", dependencies=[Depends(verify_token_dep)])
    async def get_pwa_schedule(limit: int = Query(default=100, ge=1, le=250)):
        def _load() -> Dict[str, Any]:
            mem = memory_provider()
            sched = _get_scheduler()
            running_jobs = set(getattr(sched, "_running_jobs", set()) or ())
            raw_tasks = sched.store.list_tasks(
                statuses=["scheduled", "scheduled_paused", "disabled"],
                limit=limit,
            ) or []
            items = [
                _normalize_schedule_task(t, running_jobs)
                for t in raw_tasks
                if isinstance(t, dict) and t.get("owner") == "scheduler"
            ]
            items.sort(key=lambda x: (x["kind"] != "reminder", x.get("run_at") or x.get("updated_at") or ""))

            reminders = [i for i in items if i["kind"] == "reminder"]
            briefing_jobs = [i for i in items if i["kind"] == "briefing"]
            jobs = [i for i in items if i["kind"] in ("cron", "workflow")]

            config = mem.get_scheduler_config()
            due_kinds = mem.due_review_kinds()

            raw_events = mem.get_runtime_events(limit=80) or []
            delivery_events = [
                _normalize_event_row(ev)
                for ev in raw_events
                if isinstance(ev, dict)
                and (
                    str(ev.get("kind") or "").upper().startswith("SCHEDULER_")
                    or "REMINDER" in str(ev.get("kind") or "").upper()
                    or "BRIEFING" in str(ev.get("kind") or "").upper()
                )
            ][:30]

            snoozed_tasks = mem.list_tasks(statuses=["snoozed"], limit=30) or []

            return {
                "items": items,
                "reminders": reminders,
                "jobs": jobs,
                "briefings": {
                    "config": config,
                    "due_kinds": due_kinds,
                    "jobs": briefing_jobs,
                },
                "snoozed_tasks": [
                    {
                        "id": str(t.get("task_id") or ""),
                        "title": str(t.get("title") or ""),
                        "due_date": str(t.get("due_date") or ""),
                        "status": str(t.get("status") or ""),
                    }
                    for t in snoozed_tasks
                    if isinstance(t, dict)
                ],
                "delivery_events": delivery_events,
            }

        return await asyncio.to_thread(_load)

    @app.post("/api/v1/schedule", dependencies=[Depends(verify_token_dep)], status_code=201)
    async def create_pwa_schedule(payload: CreateScheduleRequest):
        def _create() -> Dict[str, Any]:
            sched = _get_scheduler()
            goal = payload.goal.strip()
            if not goal:
                raise HTTPException(status_code=400, detail="Goal cannot be empty.")

            if payload.kind == "reminder":
                when_raw = (payload.when or payload.schedule_expr or "").strip()
                if not when_raw:
                    raise HTTPException(
                        status_code=400,
                        detail="Reminder requires a 'when' time (e.g. 'in 30m' or 'tomorrow 9am').",
                    )
                try:
                    run_dt = _resolve_run_at(when_raw)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=_format_schedule_error(exc)) from exc
                created = sched.add_job(
                    goal,
                    at=run_dt.isoformat(),
                    reminder=True,
                    cleanup_after_fire=True,
                    platform="pwa",
                    chat_id="pwa",
                )
            else:
                expr = (payload.schedule_expr or payload.when or "").strip()
                if not _is_valid_schedule_expr(expr):
                    raise HTTPException(
                        status_code=400,
                        detail="Provide a valid 5-field cron expression or interval like 'every 30m'.",
                    )
                created = sched.add_job(
                    goal,
                    schedule_expr=expr,
                    research=bool(payload.research),
                )

            return _normalize_schedule_task(
                created, set(getattr(sched, "_running_jobs", set()) or ())
            )

        return await asyncio.to_thread(_create)

    @app.patch("/api/v1/schedule/{item_id}", dependencies=[Depends(verify_token_dep)])
    async def update_pwa_schedule(item_id: str, payload: UpdateScheduleRequest):
        clean_id = _validate_resource_id(item_id, "schedule id")

        def _update() -> Dict[str, Any]:
            sched = _get_scheduler()
            job = sched.store.get_task(clean_id)
            if not job or job.get("owner") != "scheduler" or str(job.get("status") or "").lower() == "archived":
                raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
            meta = _safe_json_dict(job.get("metadata_json"))
            updates: Dict[str, Any] = {}

            if payload.goal is not None:
                clean_goal = payload.goal.strip()
                if not clean_goal:
                    raise HTTPException(status_code=400, detail="Goal cannot be empty.")
                updates["context"] = clean_goal
                updates["title"] = f"Scheduled Job: {clean_goal}"

            if payload.when is not None:
                try:
                    run_dt = _resolve_run_at(payload.when)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=_format_schedule_error(exc)) from exc
                meta["one_shot"] = True
                meta["run_at"] = run_dt.isoformat()
                meta["schedule_expr"] = f"at:{meta['run_at']}"

            if payload.schedule_expr is not None:
                expr = payload.schedule_expr.strip()
                if not _is_valid_schedule_expr(expr):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid schedule expression. Expected 5-field cron or 'every <N><unit>'.",
                    )
                meta["one_shot"] = False
                meta.pop("run_at", None)
                meta["schedule_expr"] = expr

            if payload.research is not None:
                meta["research"] = bool(payload.research)

            if payload.paused is not None:
                meta["paused"] = bool(payload.paused)
                updates["status"] = "scheduled_paused" if payload.paused else "scheduled"

            updates["metadata_json"] = json.dumps(meta)
            updated = sched.store.update_task(clean_id, updates)
            return _normalize_schedule_task(
                updated or {**job, **updates},
                set(getattr(sched, "_running_jobs", set()) or ()),
            )

        return await asyncio.to_thread(_update)

    @app.delete("/api/v1/schedule/{item_id}", dependencies=[Depends(verify_token_dep)])
    async def delete_pwa_schedule(item_id: str):
        clean_id = _validate_resource_id(item_id, "schedule id")

        def _delete() -> bool:
            sched = _get_scheduler()
            job = sched.store.get_task(clean_id)
            if not job or job.get("owner") != "scheduler" or str(job.get("status") or "").lower() == "archived":
                return False
            return sched.delete_job(clean_id)

        ok = await asyncio.to_thread(_delete)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
        return {"ok": True, "deleted": clean_id}

    @app.post("/api/v1/schedule/{item_id}/pause", dependencies=[Depends(verify_token_dep)])
    async def pause_pwa_schedule(item_id: str):
        clean_id = _validate_resource_id(item_id, "schedule id")

        def _pause() -> Optional[Dict[str, Any]]:
            sched = _get_scheduler()
            existing = sched.store.get_task(clean_id)
            if not existing or existing.get("owner") != "scheduler" or str(existing.get("status") or "").lower() == "archived":
                return None
            if not sched.pause_job(clean_id):
                return None
            job = sched.store.get_task(clean_id)
            return _normalize_schedule_task(job, set(getattr(sched, "_running_jobs", set()) or ())) if job else {"id": clean_id, "paused": True}

        res = await asyncio.to_thread(_pause)
        if res is None:
            raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
        return {"ok": True, "item": res}

    @app.post("/api/v1/schedule/{item_id}/resume", dependencies=[Depends(verify_token_dep)])
    async def resume_pwa_schedule(item_id: str):
        clean_id = _validate_resource_id(item_id, "schedule id")

        def _resume() -> Optional[Dict[str, Any]]:
            sched = _get_scheduler()
            existing = sched.store.get_task(clean_id)
            if not existing or existing.get("owner") != "scheduler" or str(existing.get("status") or "").lower() == "archived":
                return None
            if not sched.resume_job(clean_id):
                return None
            job = sched.store.get_task(clean_id)
            return _normalize_schedule_task(job, set(getattr(sched, "_running_jobs", set()) or ())) if job else {"id": clean_id, "paused": False}

        res = await asyncio.to_thread(_resume)
        if res is None:
            raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
        return {"ok": True, "item": res}

    @app.post("/api/v1/schedule/{item_id}/snooze", dependencies=[Depends(verify_token_dep)])
    async def snooze_pwa_schedule(item_id: str, payload: SnoozeScheduleRequest):
        clean_id = _validate_resource_id(item_id, "schedule id")

        def _snooze() -> Dict[str, Any]:
            sched = _get_scheduler()
            mem = memory_provider()
            job = sched.store.get_task(clean_id)
            if job and job.get("owner") == "scheduler":
                if str(job.get("status") or "").lower() == "archived":
                    raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
                minutes = payload.minutes
                if minutes is None and payload.until:
                    try:
                        target_dt = _resolve_run_at(payload.until)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=_format_schedule_error(exc)) from exc
                    delta_s = (target_dt - datetime.now()).total_seconds()
                    if delta_s <= 0:
                        raise HTTPException(status_code=400, detail="Snooze time must be in the future.")
                    minutes = max(1, int(round(delta_s / 60)))
                if minutes is None:
                    minutes = 60
                if not sched.snooze_reminder(clean_id, minutes):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Schedule item '{clean_id}' cannot be snoozed (only active one-shot reminders can be snoozed).",
                    )
                updated = sched.store.get_task(clean_id)
                return {
                    "ok": True,
                    "kind": "scheduler_job",
                    "item": _normalize_schedule_task(
                        updated or job,
                        set(getattr(sched, "_running_jobs", set()) or ()),
                    ),
                }

            task = mem.get_task(clean_id)
            if task:
                task_status = str(task.get("status") or "").lower()
                if task_status in ("archived", "completed", "done"):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Task '{clean_id}' is {task_status} and cannot be snoozed.",
                    )
                if payload.until:
                    try:
                        target_dt = _resolve_run_at(payload.until)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=_format_schedule_error(exc)) from exc
                    if (target_dt - datetime.now()).total_seconds() <= 0:
                        raise HTTPException(status_code=400, detail="Snooze time must be in the future.")
                    until_str = target_dt.isoformat()
                else:
                    mins = payload.minutes or 60
                    until_str = (datetime.now() + timedelta(minutes=mins)).replace(microsecond=0).isoformat()
                updated_task = mem.snooze_task(
                    clean_id,
                    until_str,
                    payload.reason or "Snoozed via PWA.",
                )
                sanitized_task = (
                    {k: v for k, v in updated_task.items() if k != "vector"}
                    if isinstance(updated_task, dict)
                    else updated_task
                )
                return {"ok": True, "kind": "task", "task": sanitized_task}

            raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")

        return await asyncio.to_thread(_snooze)

    @app.post("/api/v1/schedule/{item_id}/run", dependencies=[Depends(verify_token_dep)])
    async def run_pwa_schedule_now(item_id: str):
        clean_id = _validate_resource_id(item_id, "schedule id")
        sched = await asyncio.to_thread(_get_scheduler)
        job = await asyncio.to_thread(sched.store.get_task, clean_id)
        if not job or job.get("owner") != "scheduler":
            raise HTTPException(status_code=404, detail=f"Schedule item '{clean_id}' not found.")
        status_lower = str(job.get("status") or "").lower()
        if status_lower in ("archived", "disabled"):
            raise HTTPException(
                status_code=409,
                detail=f"Schedule item '{clean_id}' is {status_lower} and cannot be run.",
            )
        if clean_id in getattr(sched, "_running_jobs", set()):
            raise HTTPException(status_code=409, detail=f"Job '{clean_id}' is already running.")

        meta = _safe_json_dict(job.get("metadata_json"))
        goal = str(job.get("context") or job.get("title") or clean_id)

        if meta.get("reminder"):
            meta["last_run"] = time.time()
            await asyncio.to_thread(
                sched.store.update_task,
                clean_id,
                {"metadata_json": json.dumps(meta)},
            )
            await asyncio.to_thread(sched._fire_reminder, clean_id, goal, meta)
            return {
                "ok": True,
                "status": "fired",
                "job_id": clean_id,
                "kind": "reminder",
                "message": f"Reminder fired: {goal}",
            }

        run_id = f"manual-{uuid.uuid4().hex[:8]}"
        trace_id = f"trace-{run_id}"
        now_ts = time.time()
        meta["last_run"] = now_ts
        meta["active_run_id"] = run_id
        meta["active_trace_id"] = trace_id
        await asyncio.to_thread(
            sched.store.update_task,
            clean_id,
            {"metadata_json": json.dumps(meta)},
        )
        sched._running_jobs.add(clean_id)
        task = asyncio.create_task(
            sched._execute_job(clean_id, goal, run_id, trace_id),
            name=f"aja-pwa-run-{clean_id}-{run_id}",
        )
        sched._execution_tasks[clean_id] = task

        def _clear_owned_task(done_task: asyncio.Task[Any], completed_job_id: str = clean_id) -> None:
            sched._execution_tasks.pop(completed_job_id, None)
            if done_task.cancelled() or done_task.exception() is not None:
                sched._running_jobs.discard(completed_job_id)

        task.add_done_callback(_clear_owned_task)
        return {
            "ok": True,
            "status": "started",
            "job_id": clean_id,
            "run_id": run_id,
            "kind": _job_kind(meta),
            "message": f"Started job: {goal}",
        }
