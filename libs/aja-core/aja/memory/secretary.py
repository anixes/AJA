import contextlib
import json
import logging
import os
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from zoneinfo import ZoneInfo

from aja.config import DATA_DIR
from aja.memory.manager import list_tables_defensive
from aja.memory.sqlite_store import (
    DEFAULT_VECTOR_DIM,
    SQLiteStore,
    encode_vector,
    get_sqlite_store,
    resolve_db_path,
    row_to_dict,
    vector_length,
)

logger = logging.getLogger("aja.memory.secretary")

CHAT_TTL_DAYS = int(os.getenv("AJA_CHAT_TTL_DAYS", "30"))
CHAT_PRUNE_EVERY_N_WRITES = 25

_APPROVAL_CORE_COLUMNS = frozenset(
    {
        "approval_id",
        "kind",
        "description",
        "status",
        "resolution_note",
        "created_at",
        "updated_at",
        "metadata_json",
        "vector",
        "vector_dim",
    }
)
_APPROVAL_PROMOTED_FIELDS = (
    "command",
    "command_preview",
    "tool",
    "action_type",
    "root_binary",
    "risk_level",
    "level",
    "reasons",
    "operator_reason",
    "rollback_path",
    "dry_run_summary",
    "requester_source",
    "telegram_meta",
    "user_id",
    "expires_at",
    "approval_expires_at",
)
_WORKER_BOOL_COLS = ("supports_tests", "supports_git_operations", "supports_deployment")
_DEFAULT_SCHEDULER_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "timezone": "UTC",
    "morning_hour": 8,
    "morning_minute": 0,
    "night_hour": 21,
    "night_minute": 0,
    "weekly_day": 6,  # Sunday (Monday=0 .. Sunday=6)
    "weekly_hour": 18,
    "weekly_minute": 0,
    "last_delivered": {},
}

SECRETARY_TABLES = (
    "aja_tasks",
    "aja_communications",
    "aja_approvals",
    "aja_workers",
    "aja_worker_executions",
    "aja_runtime_events",
    "aja_territory_knowledge",
    "aja_missions",
    "aja_chat_history",
)

COMMUNICATIONS_ALLOWED_UPDATE_COLS = frozenset(
    {
        "recipient",
        "content",
        "draft_content",
        "channel",
        "delivery_status",
        "approval_status",
        "rejection_reason",
        "updated_at",
    }
)

TASK_ALLOWED_UPDATE_COLS = frozenset(
    {
        "title",
        "context",
        "owner",
        "due_date",
        "priority",
        "status",
        "updated_at",
        "completion_note",
        "metadata_json",
        "vector",
        "vector_dim",
    }
)

MISSION_ALLOWED_UPDATE_COLS = frozenset(
    {
        "goal",
        "status",
        "priority",
        "assigned_worker",
        "result_summary",
        "metadata_json",
        "updated_at",
    }
)

APPROVAL_ALLOWED_UPDATE_COLS = frozenset(
    {
        "status",
        "resolution_note",
        "updated_at",
        "metadata_json",
    }
)


def _unpack_approval_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Promote known fields from ``metadata_json`` without overwriting core columns."""
    out = dict(row)
    raw_meta = out.get("metadata_json")
    meta: Dict[str, Any] = {}
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = parsed
        except (TypeError, ValueError):
            meta = {}
    elif isinstance(raw_meta, dict):
        meta = raw_meta

    for field in _APPROVAL_PROMOTED_FIELDS:
        if field in _APPROVAL_CORE_COLUMNS:
            continue
        if field in meta and meta[field] is not None:
            out[field] = meta[field]

    if out.get("expires_at") and not out.get("approval_expires_at"):
        out["approval_expires_at"] = out["expires_at"]
    elif out.get("approval_expires_at") and not out.get("expires_at"):
        out["expires_at"] = out["approval_expires_at"]
    return out


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    """Atomically write JSON via temp file + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _embedded_vector(text: str, metadata: Dict[str, Any]) -> List[float]:
    """Compute a real embedding for ``text``, stamping provenance into ``metadata``.

    Never raises: falls back to a tagged zero vector when embeddings are unavailable.
    """
    if not (text or "").strip():
        metadata["embedding_model"] = "none"
        return [0.0] * DEFAULT_VECTOR_DIM
    try:
        from aja.embeddings.service import get_embedding_service

        service = get_embedding_service()
        vector = service.embed(text)
        metadata["embedding_model"] = service.get_model_name()
        return vector
    except Exception as exc:
        logger.warning(
            "Embedding backend unavailable; storing tagged zero vector (text=%r): %s",
            text[:80],
            exc,
        )
        metadata["embedding_model"] = "none"
        return [0.0] * DEFAULT_VECTOR_DIM


def _escape_like_prefix(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class AJAMemory:
    """AJA Memory backed by SQLite (WAL + FTS5 + numpy float32 cosine)."""

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[SQLiteStore] = None,
    ):
        if db is not None:
            self.db: SQLiteStore = db
            if db_path is not None:
                _, resolved = resolve_db_path(db_path)
                self.db_path: Union[str, Path] = resolved
            else:
                self.db_path = db.db_path
        else:
            _, target = resolve_db_path(db_path)
            self.db_path = target
            self.db = get_sqlite_store(self.db_path)
        self._chat_write_counter = 0
        self._init_tables()

    def _init_tables(self) -> None:
        missions_existed = self.db.table_exists("aja_missions")
        for table_name in SECRETARY_TABLES:
            self.db.ensure_table(table_name)

        if not missions_existed:
            try:
                from aja.runtime.mission_journal import rebuild_all_mission_projections

                rebuild_all_mission_projections(memory=self)
            except Exception as exc:
                logger.warning(
                    "Failed to rebuild all mission projections on table creation: %s",
                    exc,
                )

    # --- Worker Management (Heartbeats) ---

    def publish_heartbeat(
        self, worker_id: str, status: str = "ONLINE", name: str = "unknown"
    ) -> None:
        """Atomically upsert a worker heartbeat without clobbering profile fields."""
        now = datetime.now(timezone.utc).isoformat()
        try:
            self.db.execute(
                """
                INSERT INTO aja_workers (
                    worker_id, hostname, pid, last_heartbeat, status, name,
                    availability_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    pid = excluded.pid,
                    last_heartbeat = excluded.last_heartbeat,
                    status = excluded.status,
                    name = excluded.name
                """,
                (
                    worker_id,
                    socket.gethostname(),
                    int(os.getpid()),
                    now,
                    status,
                    name,
                    now,
                    now,
                ),
            )
        except Exception as exc:
            logger.error("Heartbeat publish failed for %s: %s", worker_id, exc)

    @staticmethod
    def _default_worker_fields(now: str) -> Dict[str, Any]:
        """Full-column defaults for a brand-new worker row."""
        return {
            "availability_status": "active",
            "created_at": now,
            "updated_at": now,
            "worker_name": "",
            "worker_type": "",
            "description": "",
            "model": "",
            "preferred_task_types_json": "[]",
            "blocked_task_types_json": "[]",
            "supports_tests": False,
            "supports_git_operations": False,
            "supports_deployment": False,
            "reliability_score": 0.5,
            "execution_speed": "medium",
            "cost_profile": "subscription",
            "approval_risk_level": "medium",
            "historical_success_rate": 0.0,
            "total_tasks_executed": 0,
            "success_count": 0,
            "fail_count": 0,
            "primary_strengths_json": "[]",
            "recent_failures_json": "[]",
        }

    def get_active_workers(self, timeout_seconds: int = 30) -> List[Dict[str, Any]]:
        rows = self.db.fetchall("SELECT * FROM aja_workers")
        active: List[Dict[str, Any]] = []
        now = datetime.now(timezone.utc)
        for raw in rows:
            w = row_to_dict(raw, vector_cols=(), bool_cols=_WORKER_BOOL_COLS)
            try:
                hb_str = w.get("last_heartbeat")
                if not hb_str:
                    continue
                hb = datetime.fromisoformat(str(hb_str))
                if hb.tzinfo is None:
                    hb = hb.replace(tzinfo=timezone.utc)
                if (now - hb).total_seconds() < timeout_seconds:
                    active.append(w)
            except Exception:
                pass
        return active

    # --- Task Management ---

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if data.get("owner") == "scheduler":
            tid = data.get("task_id") or f"JOB-{uuid.uuid4().hex[:6].upper()}"
            metadata = dict(data.get("metadata") or {})
            schedule_expr = metadata.get("schedule_expr", "")

            from aja.runtime.scheduler_journal import SchedulerJournal

            journal = SchedulerJournal()
            journal.emit(
                "SCHEDULER_JOB_REGISTERED",
                {
                    "job_id": tid,
                    "goal": data.get("context", ""),
                    "schedule_expr": schedule_expr,
                    "metadata": metadata,
                },
                memory=self,
            )
            if metadata.get("paused", False):
                journal.emit("SCHEDULER_JOB_PAUSED", {"job_id": tid}, memory=self)

            return self.get_task(tid) or {"task_id": tid}

        tid = data.get("task_id") or uuid.uuid4().hex[:8]
        metadata = dict(data.get("metadata") or {})
        text = " ".join(
            part for part in (data.get("title", ""), data.get("context", "")) if part
        )
        vector = _embedded_vector(text, metadata)
        now = utc_now()
        row = {
            "task_id": tid,
            "title": data.get("title", "Untitled Task"),
            "context": data.get("context", ""),
            "owner": data.get("owner", "unknown"),
            "priority": data.get("priority", "medium"),
            "status": data.get("status", "pending"),
            "due_date": data.get("due_date"),
            "created_at": now,
            "updated_at": now,
            "completion_note": "",
            "metadata_json": json.dumps(metadata),
            "vector": vector,
        }
        self.db.execute(
            """
            INSERT INTO aja_tasks (
                task_id, title, context, owner, due_date, priority, status,
                created_at, updated_at, completion_note, metadata_json,
                vector, vector_dim
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["task_id"],
                row["title"],
                row["context"],
                row["owner"],
                row["due_date"],
                row["priority"],
                row["status"],
                row["created_at"],
                row["updated_at"],
                row["completion_note"],
                row["metadata_json"],
                encode_vector(vector),
                vector_length(vector),
            ),
        )
        return row

    # --- Mission Management (AJA Mission Executive) ---

    def create_mission(self, goal: str, priority: int = 1) -> Dict[str, Any]:
        mid = f"M-{uuid.uuid4().hex[:6].upper()}"
        from aja.runtime.mission_journal import MissionJournal

        journal = MissionJournal(mid)
        journal.emit(
            "MISSION_CREATED",
            {
                "goal": goal,
                "priority": priority,
                "metadata": {},
            },
            memory=self,
        )
        return self.get_mission(mid) or {"mission_id": mid, "goal": goal, "status": "PENDING"}

    def list_missions(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if status:
            rows = self.db.fetchall(
                "SELECT * FROM aja_missions WHERE status = ?",
                (status,),
            )
        else:
            rows = self.db.fetchall("SELECT * FROM aja_missions")
        return [row_to_dict(r, vector_cols=()) for r in rows]

    def update_mission(self, mission_id: str, updates: Dict[str, Any]) -> None:
        from aja.runtime.mission_journal import MissionJournal

        journal = MissionJournal(mission_id)

        if "status" in updates:
            prev = self.get_mission(mission_id)
            journal.emit(
                "MISSION_STATUS_CHANGED",
                {
                    "from": prev.get("status", "PENDING") if prev else "PENDING",
                    "to": updates["status"],
                },
                memory=self,
            )

        if updates.get("status") in ("DONE", "FAILED"):
            journal.emit(
                "MISSION_COMPLETED",
                {
                    "success": updates.get("status") == "DONE",
                    "result_summary": updates.get("result_summary", ""),
                },
                memory=self,
            )

        if "active_run_id" in updates or "run_id" in updates:
            journal.emit(
                "MISSION_RUN_STARTED",
                {
                    "run_id": updates.get("active_run_id") or updates.get("run_id"),
                    "trace_id": updates.get("active_trace_id") or updates.get("trace_id"),
                },
                memory=self,
            )

        if "plan_id" in updates:
            journal.emit(
                "MISSION_PLAN_GENERATED",
                {"plan_id": updates.get("plan_id")},
                memory=self,
            )

        row_updates = {
            k: v
            for k, v in updates.items()
            if k in MISSION_ALLOWED_UPDATE_COLS
            and k in ("status", "priority", "result_summary", "metadata_json")
        }
        if row_updates:
            try:
                row_updates["updated_at"] = utc_now()
                set_sql = ", ".join(f"{col} = ?" for col in row_updates)
                params = list(row_updates.values()) + [mission_id]
                self.db.execute(
                    f"UPDATE aja_missions SET {set_sql} WHERE mission_id = ?",
                    params,
                )
            except Exception as exc:
                logger.debug(
                    "Direct aja_missions projection update skipped for %s: %s",
                    mission_id,
                    exc,
                )

    def get_mission(self, mission_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_missions WHERE mission_id = ? LIMIT 1",
            (mission_id,),
        )
        return row_to_dict(row, vector_cols=()) if row else None

    def list_tasks(
        self,
        status: Optional[str] = None,
        statuses: Optional[List[str]] = None,
        limit: int = 50,
        exclude_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        elif statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if exclude_archived:
            clauses.append("lower(coalesce(status, '')) != 'archived'")
        sql = "SELECT * FROM aja_tasks"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " LIMIT ?"
        params.append(int(limit))
        rows = self.db.fetchall(sql, params)
        return [row_to_dict(r, vector_cols=("vector",)) for r in rows]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_tasks WHERE task_id = ? LIMIT 1",
            (task_id,),
        )
        return row_to_dict(row, vector_cols=("vector",)) if row else None

    def update_task(self, task_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.get_task(task_id)
        if existing and existing.get("owner") == "scheduler":
            from aja.runtime.scheduler_journal import SchedulerJournal

            journal = SchedulerJournal()

            exist_meta: Dict[str, Any] = {}
            if existing.get("metadata_json"):
                try:
                    loaded = json.loads(existing["metadata_json"])
                    if isinstance(loaded, dict):
                        exist_meta = loaded
                except (ValueError, TypeError):
                    exist_meta = {}

            meta: Optional[Dict[str, Any]] = None
            if "metadata_json" in updates:
                raw_meta = updates["metadata_json"]
                parsed_meta = (
                    json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
                )
                if isinstance(parsed_meta, dict):
                    meta = parsed_meta

            new_status = updates.get("status")

            pause_state: Optional[bool] = None
            if new_status == "scheduled_paused":
                pause_state = True
            elif new_status == "scheduled":
                pause_state = False
            elif (
                meta is not None
                and isinstance(meta.get("paused"), bool)
                and meta["paused"] != exist_meta.get("paused")
            ):
                pause_state = meta["paused"]

            if pause_state is True:
                journal.emit("SCHEDULER_JOB_PAUSED", {"job_id": task_id}, memory=self)
            elif pause_state is False:
                journal.emit("SCHEDULER_JOB_RESUMED", {"job_id": task_id}, memory=self)

            if new_status == "archived":
                journal.emit("SCHEDULER_JOB_DELETED", {"job_id": task_id}, memory=self)
            elif new_status == "disabled":
                journal.emit("SCHEDULER_JOB_DISABLED", {"job_id": task_id}, memory=self)

            if meta is not None:
                active_run = meta.get("active_run_id")
                prev_active_run = exist_meta.get("active_run_id")
                fired_new = bool(active_run) and active_run != prev_active_run
                cleared_run = bool(prev_active_run) and not active_run
                if fired_new:
                    journal.emit(
                        "SCHEDULER_JOB_FIRED",
                        {
                            "job_id": task_id,
                            "run_id": active_run,
                            "trace_id": meta.get("active_trace_id"),
                            "tick": meta.get("last_run_tick", 0),
                            "timestamp_ts": meta.get("last_run", time.time()),
                        },
                        memory=self,
                    )
                elif cleared_run:
                    completed_payload: Dict[str, Any] = {
                        "job_id": task_id,
                        "run_id": prev_active_run,
                    }
                    if "last_success" in meta:
                        completed_payload["success"] = bool(meta["last_success"])
                    elif "success" in meta:
                        completed_payload["success"] = bool(meta["success"])
                    elif meta.get("last_status") in (
                        "error",
                        "failed",
                        "timeout",
                        "cancelled",
                    ) or new_status in ("failed", "error"):
                        completed_payload["success"] = False
                    elif meta.get("last_status") in ("success", "ok", "completed"):
                        completed_payload["success"] = True
                    journal.emit("SCHEDULER_JOB_COMPLETED", completed_payload, memory=self)

                patch = {
                    k: v
                    for k, v in meta.items()
                    if k not in exist_meta or exist_meta[k] != v
                }
                unset_keys = [k for k in exist_meta if k not in meta]
                if fired_new:
                    patch.pop("active_run_id", None)
                    patch.pop("active_trace_id", None)
                elif cleared_run:
                    patch.pop("active_run_id", None)
                    patch.pop("active_trace_id", None)
                    for k in ("active_run_id", "active_trace_id"):
                        if k not in unset_keys:
                            unset_keys.append(k)
                if patch or unset_keys:
                    upd_payload: Dict[str, Any] = {"job_id": task_id}
                    if patch:
                        upd_payload["metadata"] = patch
                    if unset_keys:
                        upd_payload["unset_keys"] = unset_keys
                    if "schedule_expr" in patch:
                        upd_payload["schedule_expr"] = patch["schedule_expr"]
                    if "run_at" in patch:
                        upd_payload["run_at"] = patch["run_at"]
                    if new_status is not None:
                        upd_payload["status"] = new_status
                    journal.emit("SCHEDULER_JOB_UPDATED", upd_payload, memory=self)
            return self.get_task(task_id) or {}

        db_updates: Dict[str, Any] = {}
        for k, v in updates.items():
            if k not in TASK_ALLOWED_UPDATE_COLS:
                continue
            if k == "vector":
                db_updates["vector"] = encode_vector(v)
                db_updates["vector_dim"] = vector_length(v)
            else:
                db_updates[k] = v
        db_updates["updated_at"] = utc_now()
        set_sql = ", ".join(f"{col} = ?" for col in db_updates)
        params = list(db_updates.values()) + [task_id]
        self.db.execute(
            f"UPDATE aja_tasks SET {set_sql} WHERE task_id = ?",
            params,
        )
        return self.get_task(task_id) or {}

    def complete_task(self, task_id: str, note: str = "") -> Dict[str, Any]:
        return self.update_task(
            task_id, {"status": "completed", "completion_note": note}
        )

    def archive_task(self, task_id: str, note: str = "") -> Dict[str, Any]:
        return self.update_task(
            task_id, {"status": "archived", "completion_note": note}
        )

    def snooze_task(self, task_id: str, until: str, reason: str = "") -> Dict[str, Any]:
        return self.update_task(
            task_id, {"status": "snoozed", "due_date": until, "completion_note": reason}
        )

    # --- Worker/Swarm Management ---

    _WORKER_LIST_FIELDS = {
        "preferred_task_types": "preferred_task_types_json",
        "blocked_task_types": "blocked_task_types_json",
        "primary_strengths": "primary_strengths_json",
        "recent_failures": "recent_failures_json",
    }
    _WORKER_SCALAR_FIELDS = {
        "worker_id",
        "name",
        "worker_name",
        "worker_type",
        "description",
        "model",
        "availability_status",
        "created_at",
        "updated_at",
        "supports_tests",
        "supports_git_operations",
        "supports_deployment",
        "reliability_score",
        "execution_speed",
        "cost_profile",
        "approval_risk_level",
        "historical_success_rate",
        "total_tasks_executed",
        "success_count",
        "fail_count",
    }

    @staticmethod
    def _normalize_worker_row(row: Dict[str, Any]) -> Dict[str, Any]:
        """Decode ``*_json`` columns back into lists and expose ``worker_name``."""
        out = dict(row)
        for col in _WORKER_BOOL_COLS:
            if col in out and out[col] is not None:
                out[col] = bool(out[col])
        for field, col in AJAMemory._WORKER_LIST_FIELDS.items():
            raw = out.pop(col, None) if col in out else out.pop(field, None)
            if isinstance(raw, str):
                try:
                    out[field] = json.loads(raw)
                except (TypeError, ValueError):
                    out[field] = []
            elif raw is None:
                out[field] = []
            else:
                out[field] = raw
        if not out.get("worker_name"):
            out["worker_name"] = out.get("name") or out.get("worker_id")
        return out

    def list_workers(
        self, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        if status:
            rows = self.db.fetchall(
                "SELECT * FROM aja_workers WHERE availability_status = ? LIMIT ?",
                (status, int(limit)),
            )
        else:
            rows = self.db.fetchall(
                "SELECT * FROM aja_workers LIMIT ?",
                (int(limit),),
            )
        return [
            self._normalize_worker_row(
                row_to_dict(r, vector_cols=(), bool_cols=_WORKER_BOOL_COLS)
            )
            for r in rows
        ]

    def get_worker(self, worker_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_workers WHERE worker_id = ? LIMIT 1",
            (worker_id,),
        )
        if not row:
            return None
        return self._normalize_worker_row(
            row_to_dict(row, vector_cols=(), bool_cols=_WORKER_BOOL_COLS)
        )

    def create_worker(self, data: Dict[str, Any]) -> Dict[str, Any]:
        wid = data.get("worker_id") or uuid.uuid4().hex[:8]
        if self.get_worker(wid):
            raise ValueError(f"Worker already exists: {wid}")
        now = utc_now()
        row: Dict[str, Any] = {
            "worker_id": wid,
            "hostname": "",
            "pid": 0,
            "last_heartbeat": "",
            "status": "OFFLINE",
            "name": data.get("worker_name") or data.get("name") or wid,
            "availability_status": data.get("availability_status", "active"),
            "created_at": now,
            "updated_at": now,
            "worker_name": data.get("worker_name") or "",
            "reliability_score": float(data.get("reliability_score", 0.5)),
            "historical_success_rate": float(data.get("historical_success_rate", 0.0)),
            "total_tasks_executed": int(data.get("total_tasks_executed", 0)),
            "success_count": int(data.get("success_count") or 0),
            "fail_count": int(data.get("fail_count") or 0),
            "execution_speed": data.get("execution_speed", "medium"),
            "cost_profile": data.get("cost_profile", "subscription"),
            "approval_risk_level": data.get("approval_risk_level", "medium"),
            "supports_tests": int(bool(data.get("supports_tests", False))),
            "supports_git_operations": int(
                bool(data.get("supports_git_operations", False))
            ),
            "supports_deployment": int(bool(data.get("supports_deployment", False))),
        }
        for field, col in self._WORKER_LIST_FIELDS.items():
            row[col] = json.dumps(data.get(field) or [])
        for scalar in ("worker_type", "description", "model"):
            row[scalar] = data.get(scalar) or ""

        cols = list(row.keys())
        placeholders = ", ".join("?" for _ in cols)
        try:
            self.db.execute(
                f"INSERT INTO aja_workers ({', '.join(cols)}) VALUES ({placeholders})",
                [row[c] for c in cols],
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Worker already exists: {wid}") from exc
        return self.get_worker(wid) or self._normalize_worker_row(row)

    def update_worker(self, worker_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        if not self.get_worker(worker_id):
            raise KeyError(f"Worker not found: {worker_id}")
        values: Dict[str, Any] = {"updated_at": utc_now()}
        for key, val in updates.items():
            if key in self._WORKER_LIST_FIELDS:
                values[self._WORKER_LIST_FIELDS[key]] = json.dumps(val or [])
            elif key in self._WORKER_SCALAR_FIELDS and key != "worker_id":
                values[key] = int(bool(val)) if key in _WORKER_BOOL_COLS else val
        set_sql = ", ".join(f"{col} = ?" for col in values)
        params = list(values.values()) + [worker_id]
        self.db.execute(
            f"UPDATE aja_workers SET {set_sql} WHERE worker_id = ?",
            params,
        )
        return self.get_worker(worker_id) or {}

    def delete_worker(self, worker_id: str) -> bool:
        cursor = self.db.execute(
            "DELETE FROM aja_workers WHERE worker_id = ?",
            (worker_id,),
        )
        return cursor.rowcount > 0

    def seed_default_workers(self) -> List[Dict[str, Any]]:
        """Seed the registry with default worker profiles (idempotent)."""
        defaults = [
            {
                "worker_id": "local-default",
                "worker_name": "Local Default Worker",
                "worker_type": "local",
                "description": "On-host execution worker for direct tasks.",
                "model": "",
                "execution_speed": "medium",
                "cost_profile": "free",
                "primary_strengths": ["shell", "filesystem"],
                "preferred_task_types": ["code", "fix", "test", "maintenance"],
            },
            {
                "worker_id": "cloud-researcher",
                "worker_name": "Cloud Researcher",
                "worker_type": "research",
                "description": "Web research and summarization specialist.",
                "model": "",
                "execution_speed": "fast",
                "cost_profile": "subscription",
                "primary_strengths": ["web", "summarization"],
                "preferred_task_types": ["research", "documentation", "analysis"],
            },
        ]
        seeded: List[Dict[str, Any]] = []
        for profile in defaults:
            with contextlib.suppress(ValueError):
                seeded.append(self.create_worker(profile))
        return seeded

    # --- Worker Execution History ---

    def log_worker_execution(self, data: Dict[str, Any]) -> Dict[str, Any]:
        log_id = data.get("log_id") or uuid.uuid4().hex[:12]
        row = {
            "log_id": log_id,
            "worker_id": data.get("worker_id", ""),
            "task_id": data.get("task_id", ""),
            "objective": data.get("objective", ""),
            "success": bool(data.get("success", False)),
            "duration_ms": float(data.get("duration_ms") or 0.0),
            "error": data.get("error", ""),
            "metadata_json": json.dumps(data.get("metadata") or {}),
            "created_at": utc_now(),
        }
        self.db.execute(
            """
            INSERT INTO aja_worker_executions (
                log_id, worker_id, task_id, objective, success,
                duration_ms, error, metadata_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["log_id"],
                row["worker_id"],
                row["task_id"],
                row["objective"],
                int(row["success"]),
                row["duration_ms"],
                row["error"],
                row["metadata_json"],
                row["created_at"],
            ),
        )
        worker = self.get_worker(row["worker_id"])
        if worker:
            success_count = int(worker.get("success_count") or 0)
            fail_count = int(worker.get("fail_count") or 0)
            if row["success"]:
                success_count += 1
            else:
                fail_count += 1
            total = success_count + fail_count
            updates: Dict[str, Any] = {
                "total_tasks_executed": total,
                "success_count": success_count,
                "fail_count": fail_count,
                "historical_success_rate": (
                    round(100.0 * success_count / total, 2) if total else 0.0
                ),
            }
            if not row["success"]:
                failures = list(worker.get("recent_failures") or [])
                failures.insert(
                    0,
                    {"log_id": log_id, "error": row["error"], "at": row["created_at"]},
                )
                updates.update(
                    reliability_score=max(
                        0.0, float(worker.get("reliability_score") or 0.5) - 0.05
                    ),
                    recent_failures=failures[:5],
                )
            self.update_worker(row["worker_id"], updates)
        return row

    def get_worker_execution_history(
        self, worker_id: str, limit: int = 20
    ) -> List[Dict[str, Any]]:
        raw_rows = self.db.fetchall(
            "SELECT * FROM aja_worker_executions "
            "WHERE worker_id = ? ORDER BY created_at DESC LIMIT ?",
            (worker_id, int(limit)),
        )
        rows: List[Dict[str, Any]] = []
        for raw in raw_rows:
            r = row_to_dict(raw, vector_cols=(), bool_cols=("success",))
            meta_raw = r.pop("metadata_json", None)
            if isinstance(meta_raw, str):
                try:
                    r["metadata"] = json.loads(meta_raw)
                except (TypeError, ValueError):
                    r["metadata"] = {}
            rows.append(r)
        return rows

    # --- Communication Management ---

    def create_communication(self, data: Dict[str, Any]) -> Dict[str, Any]:
        mid = uuid.uuid4().hex[:8]
        now = utc_now()
        row = {
            "message_id": mid,
            "recipient": data.get("recipient", "unknown"),
            "content": data.get("content", ""),
            "draft_content": data.get("draft_content", ""),
            "channel": data.get("channel", "telegram"),
            "delivery_status": "pending",
            "approval_status": "awaiting",
            "rejection_reason": "",
            "created_at": now,
            "updated_at": now,
        }
        self.db.execute(
            """
            INSERT INTO aja_communications (
                message_id, recipient, content, draft_content, channel,
                delivery_status, approval_status, rejection_reason,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["message_id"],
                row["recipient"],
                row["content"],
                row["draft_content"],
                row["channel"],
                row["delivery_status"],
                row["approval_status"],
                row["rejection_reason"],
                row["created_at"],
                row["updated_at"],
            ),
        )
        return row

    def list_communications(
        self,
        delivery_status: Optional[str] = None,
        approval_status: Optional[str] = None,
        pending_follow_up: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if delivery_status:
            clauses.append("delivery_status = ?")
            params.append(delivery_status)
        if approval_status:
            clauses.append("approval_status = ?")
            params.append(approval_status)
        sql = "SELECT * FROM aja_communications"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " LIMIT ?"
        params.append(int(limit))
        rows = self.db.fetchall(sql, params)
        return [row_to_dict(r, vector_cols=()) for r in rows]

    def get_communication(self, message_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_communications WHERE message_id = ? LIMIT 1",
            (message_id,),
        )
        return row_to_dict(row, vector_cols=()) if row else None

    def get_communication_history(
        self, recipient: str, limit: int = 5
    ) -> List[Dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM aja_communications WHERE recipient = ? LIMIT ?",
            (recipient, int(limit)),
        )
        return [row_to_dict(r, vector_cols=()) for r in rows]

    def approve_communication(self, message_id: str) -> Dict[str, Any]:
        return self.update_communication(message_id, {"approval_status": "approved"}) or {}

    def reject_communication(
        self, message_id: str, reason: str = ""
    ) -> Optional[Dict[str, Any]]:
        return self.update_communication(
            message_id, {"approval_status": "rejected", "rejection_reason": reason}
        )

    def edit_communication(
        self,
        message_id: str,
        draft_content: str,
        note: str = "",
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        if not self.get_communication(message_id):
            return None
        updates: Dict[str, Any] = {
            "draft_content": draft_content,
            "approval_status": "awaiting",
        }
        for key, value in kwargs.items():
            if key in COMMUNICATIONS_ALLOWED_UPDATE_COLS:
                updates[key] = value
        return self.update_communication(message_id, updates)

    def communication_summary(self) -> Dict[str, Any]:
        """Aggregate communication counts and recent pending previews via SQL."""
        agg = self.db.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN lower(coalesce(approval_status, '')) IN ('awaiting', 'pending') THEN 1 ELSE 0 END) AS pending_approval,
                SUM(CASE WHEN lower(coalesce(approval_status, '')) = 'approved' THEN 1 ELSE 0 END) AS approved,
                SUM(CASE WHEN lower(coalesce(approval_status, '')) = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                SUM(CASE WHEN lower(coalesce(delivery_status, '')) = 'sent' THEN 1 ELSE 0 END) AS sent
            FROM aja_communications
            """
        )
        pending_rows = self.db.fetchall(
            """
            SELECT message_id, recipient, channel, approval_status, delivery_status,
                   draft_content, content
            FROM aja_communications
            WHERE lower(coalesce(approval_status, '')) IN ('awaiting', 'pending')
            ORDER BY coalesce(updated_at, created_at, '') DESC
            LIMIT 5
            """
        )
        previews = [
            {
                "message_id": r["message_id"],
                "recipient": r["recipient"],
                "channel": r["channel"],
                "approval_status": r["approval_status"],
                "delivery_status": r["delivery_status"],
                "preview": str(r["draft_content"] or r["content"] or "")[:120],
            }
            for r in pending_rows
        ]
        return {
            "total": int(agg["total"] or 0) if agg else 0,
            "pending_approval": int(agg["pending_approval"] or 0) if agg else 0,
            "approved": int(agg["approved"] or 0) if agg else 0,
            "sent": int(agg["sent"] or 0) if agg else 0,
            "rejected": int(agg["rejected"] or 0) if agg else 0,
            "pending_previews": previews,
        }

    def update_communication(
        self, message_id: str, updates: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        db_updates = {
            k: v for k, v in updates.items() if k in COMMUNICATIONS_ALLOWED_UPDATE_COLS
        }
        db_updates["updated_at"] = utc_now()
        set_sql = ", ".join(f"{col} = ?" for col in db_updates)
        params = list(db_updates.values()) + [message_id]
        self.db.execute(
            f"UPDATE aja_communications SET {set_sql} WHERE message_id = ?",
            params,
        )
        return self.get_communication(message_id)

    def mark_communication_sent(
        self, message_id: str, note: str = ""
    ) -> Dict[str, Any]:
        updates: Dict[str, Any] = {"delivery_status": "sent"}
        if note:
            existing = self.get_communication(message_id)
            body = (existing or {}).get("content") or ""
            updates["content"] = f"{note}\n\n{body}" if body else note
        return self.update_communication(message_id, updates) or {}

    # --- Approval Management ---

    def create_approval(self, data: Dict[str, Any]) -> str:
        aid = data.get("approval_id") or uuid.uuid4().hex[:8]
        metadata: Dict[str, Any] = {
            k: v
            for k, v in data.items()
            if k not in _APPROVAL_CORE_COLUMNS and k != "metadata"
        }
        explicit_meta = data.get("metadata")
        if isinstance(explicit_meta, dict):
            metadata.update(explicit_meta)
        if metadata.get("expires_at") and not metadata.get("approval_expires_at"):
            metadata["approval_expires_at"] = metadata["expires_at"]
        elif metadata.get("approval_expires_at") and not metadata.get("expires_at"):
            metadata["expires_at"] = metadata["approval_expires_at"]
        text = " ".join(
            part for part in (data.get("kind", ""), data.get("description", "")) if part
        )
        vector = _embedded_vector(text, metadata)
        now = utc_now()
        self.db.execute(
            """
            INSERT INTO aja_approvals (
                approval_id, kind, description, status, resolution_note,
                created_at, updated_at, metadata_json, vector, vector_dim
            )
            VALUES (?, ?, ?, 'pending', '', ?, ?, ?, ?, ?)
            """,
            (
                aid,
                data.get("kind", "manual"),
                data.get("description", ""),
                now,
                now,
                json.dumps(metadata),
                encode_vector(vector),
                vector_length(vector),
            ),
        )
        return aid

    def get_approval(self, approval_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_approvals WHERE approval_id = ? LIMIT 1",
            (approval_id,),
        )
        return (
            _unpack_approval_row(row_to_dict(row, vector_cols=("vector",)))
            if row
            else None
        )

    def get_active_approval(self) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_approvals WHERE status = 'pending' LIMIT 1"
        )
        return (
            _unpack_approval_row(row_to_dict(row, vector_cols=("vector",)))
            if row
            else None
        )

    def update_approval(
        self, approval_id: str, status: str, note: str = ""
    ) -> Optional[Dict[str, Any]]:
        self.db.execute(
            "UPDATE aja_approvals SET status = ?, resolution_note = ?, updated_at = ? "
            "WHERE approval_id = ?",
            (status, note, utc_now(), approval_id),
        )
        return self.get_approval(approval_id)

    def list_approvals(
        self, statuses: Optional[List[str]] = None, limit: int = 10
    ) -> List[Dict[str, Any]]:
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            rows = self.db.fetchall(
                f"SELECT * FROM aja_approvals WHERE status IN ({placeholders}) LIMIT ?",
                list(statuses) + [int(limit)],
            )
        else:
            rows = self.db.fetchall(
                "SELECT * FROM aja_approvals LIMIT ?",
                (int(limit),),
            )
        return [
            _unpack_approval_row(row_to_dict(r, vector_cols=("vector",))) for r in rows
        ]

    def log_approval_audit(self, entry: Dict[str, Any]) -> None:
        self.record_scheduler_event(
            "approval_audit", entry.get("approval_id", "none"), entry
        )

    def list_approval_audit(
        self, approval_id: str, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Return audit trail entries for an approval, newest-first."""
        eff_limit = max(1, int(limit))
        window = max(eff_limit * 10, 200)
        raw_rows = self.db.fetchall(
            """
            SELECT * FROM aja_runtime_events
            WHERE kind = 'approval_audit' AND target = ?
            ORDER BY rowid DESC LIMIT ?
            """,
            (approval_id, window),
        )
        rows = [row_to_dict(r, vector_cols=()) for r in raw_rows]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        rows = rows[:eff_limit]
        for r in rows:
            raw = r.get("metadata_json")
            if raw:
                try:
                    parsed = json.loads(raw)
                    r["metadata"] = parsed if isinstance(parsed, dict) else {}
                except (TypeError, ValueError):
                    r["metadata"] = {}
            else:
                r["metadata"] = {}
        return rows

    # --- Conversational working-set mirroring ---

    def mirror_chat_message(
        self, role: str, content: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """Persist a conversational chat turn to ``aja_chat_history``."""
        self.db.execute(
            """
            INSERT INTO aja_chat_history (message_id, role, content, timestamp, metadata_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex[:8],
                role,
                content,
                float(time.time()),
                json.dumps(metadata or {}),
            ),
        )

        self._chat_write_counter += 1
        if self._chat_write_counter % CHAT_PRUNE_EVERY_N_WRITES == 0:
            try:
                self._prune_chat_history()
            except Exception as exc:
                logger.warning("chat history prune failed: %s", exc)

    def _prune_chat_history(self, ttl_days: Optional[int] = None) -> int:
        days = ttl_days if ttl_days is not None else CHAT_TTL_DAYS
        cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
        try:
            cursor = self.db.execute(
                "DELETE FROM aja_chat_history WHERE timestamp < ?",
                (float(cutoff_ts),),
            )
            removed = int(cursor.rowcount or 0)
            if removed:
                logger.info(
                    "chat history prune: removed %d stale messages (ttl=%dd)",
                    removed,
                    days,
                )
            return removed
        except Exception as exc:
            logger.warning("chat history prune failed: %s", exc)
            return 0

    def get_chat_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Retrieve the newest ``limit`` chat turns, ordered oldest-first."""
        raw_rows = self.db.fetchall(
            "SELECT * FROM aja_chat_history ORDER BY timestamp DESC, rowid DESC LIMIT ?",
            (int(limit),),
        )
        rows = list(reversed(raw_rows))
        history: List[Dict[str, Any]] = []
        for row in rows:
            metadata_json = row["metadata_json"]
            history.append(
                {
                    "message_id": row["message_id"],
                    "role": row["role"],
                    "content": row["content"],
                    "timestamp": row["timestamp"],
                    "metadata": json.loads(metadata_json) if metadata_json else {},
                }
            )
        return history

    # --- Runtime Events ---

    def add_runtime_event(self, event: Dict[str, Any]) -> str:
        raw_status = event.get("status", True)
        if isinstance(raw_status, bool):
            status_bool = raw_status
        else:
            status_bool = str(raw_status).strip().lower() not in (
                "failed",
                "error",
                "denied",
                "rejected",
                "expired",
                "false",
                "0",
            )
        return self.record_scheduler_event(
            kind=event.get("event_type") or event.get("kind") or "INFO",
            target=event.get("tool") or event.get("target") or "system",
            metadata=event,
            status=status_bool,
        )

    def record_scheduler_event(
        self, kind: str, target: str, metadata: Dict[str, Any], status: bool = True
    ) -> str:
        eid = uuid.uuid4().hex[:8]
        self.db.execute(
            """
            INSERT INTO aja_runtime_events (
                event_id, kind, target, status, message, command, metadata_json, timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                kind,
                target,
                "success" if status else "failed",
                str(metadata.get("message", "")),
                str(metadata.get("command", "")),
                json.dumps(metadata),
                utc_now(),
            ),
        )
        return eid

    def get_runtime_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Return the newest runtime events, newest-first."""
        eff_limit = max(1, int(limit))
        window = max(eff_limit * 10, 200)
        raw_rows = self.db.fetchall(
            "SELECT * FROM aja_runtime_events ORDER BY rowid DESC LIMIT ?",
            (window,),
        )
        rows = [row_to_dict(r, vector_cols=()) for r in raw_rows]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        rows = rows[:eff_limit]
        for r in rows:
            raw = r.get("metadata_json")
            if raw:
                try:
                    parsed = json.loads(raw)
                    r["metadata"] = parsed if isinstance(parsed, dict) else {}
                except (TypeError, ValueError):
                    r["metadata"] = {}
            else:
                r["metadata"] = {}
        return rows

    # --- Scheduler Config & Executive Reviews ---

    def _scheduler_config_path(self) -> Path:
        base = Path(DATA_DIR) if self.db_path == ":memory:" else Path(self.db_path).parent
        return base / "scheduler_config.json"

    def get_scheduler_config(self) -> Dict[str, Any]:
        cfg = dict(_DEFAULT_SCHEDULER_CONFIG)
        cfg["last_delivered"] = {}
        path = self._scheduler_config_path()
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key, val in loaded.items():
                        if key == "last_delivered" and isinstance(val, dict):
                            cfg["last_delivered"] = dict(val)
                        else:
                            cfg[key] = val
            except Exception as exc:
                logger.warning("Failed to read scheduler_config.json: %s", exc)
        return cfg

    def update_scheduler_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.get_scheduler_config()
        if isinstance(updates, dict):
            for key, val in updates.items():
                if key == "last_delivered" and isinstance(val, dict):
                    merged = dict(cfg.get("last_delivered") or {})
                    merged.update(val)
                    cfg["last_delivered"] = merged
                else:
                    cfg[key] = val
        _atomic_write_json(self._scheduler_config_path(), cfg)
        return cfg

    @staticmethod
    def _resolve_review_clock(
        cfg: Dict[str, Any], now: Optional[datetime] = None
    ) -> tuple[datetime, str, str]:
        tz_name = str(cfg.get("timezone") or "UTC").strip()
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        raw_now = now or datetime.now(timezone.utc)
        if raw_now.tzinfo is None:
            raw_now = raw_now.replace(tzinfo=tz)
        current = raw_now.astimezone(tz)
        today_key = current.strftime("%Y-%m-%d")
        iso_year, iso_week, _ = current.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        return current, today_key, week_key

    def mark_review_delivered(
        self, kind: str, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        cfg = self.get_scheduler_config()
        _current, today_key, week_key = self._resolve_review_clock(cfg, now=now)
        stamp = week_key if kind == "weekly" else today_key
        return self.update_scheduler_config({"last_delivered": {kind: stamp}})

    def due_review_kinds(self, now: Optional[datetime] = None) -> List[str]:
        cfg = self.get_scheduler_config()
        if not cfg.get("enabled", True):
            return []
        current, today_key, week_key = self._resolve_review_clock(cfg, now=now)
        last_delivered = (
            cfg.get("last_delivered")
            if isinstance(cfg.get("last_delivered"), dict)
            else {}
        )
        cur_minutes = current.hour * 60 + current.minute

        due: List[str] = []
        morning_minutes = int(cfg.get("morning_hour", 8)) * 60 + int(
            cfg.get("morning_minute", 0)
        )
        if cur_minutes >= morning_minutes and last_delivered.get("morning") != today_key:
            due.append("morning")

        night_minutes = int(cfg.get("night_hour", 21)) * 60 + int(
            cfg.get("night_minute", 0)
        )
        if cur_minutes >= night_minutes and last_delivered.get("night") != today_key:
            due.append("night")

        weekly_day = int(cfg.get("weekly_day", 6))
        weekly_minutes = int(cfg.get("weekly_hour", 18)) * 60 + int(
            cfg.get("weekly_minute", 0)
        )
        if (
            current.weekday() == weekly_day
            and cur_minutes >= weekly_minutes
            and last_delivered.get("weekly") != week_key
        ):
            due.append("weekly")

        return due

    # --- Maintenance ---

    def cleanup_old_tasks(self, ttl_days: int = 30) -> int:
        """Delete terminal tasks older than ``ttl_days``."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
        try:
            cursor = self.db.execute(
                """
                DELETE FROM aja_tasks
                WHERE lower(coalesce(status, '')) IN ('done', 'failed', 'cancelled', 'archived')
                  AND updated_at IS NOT NULL AND updated_at != '' AND updated_at < ?
                """,
                (cutoff,),
            )
            removed = int(cursor.rowcount or 0)
            if removed:
                logger.info(
                    "cleanup_old_tasks: removed %d stale tasks (ttl=%dd)",
                    removed,
                    ttl_days,
                )
            return removed
        except Exception as exc:
            logger.warning("cleanup_old_tasks failed: %s", exc)
            return 0

    @staticmethod
    def _parse_iso_ts(value: Any) -> Optional[datetime]:
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            return None
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            try:
                dt = datetime.fromtimestamp(float(s), tz=timezone.utc)
            except (TypeError, ValueError):
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def cleanup_old_approvals(self, ttl_days: int = 30) -> int:
        """Delete resolved/expired/rejected approvals older than ``ttl_days``."""
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=ttl_days)
        terminal = {"resolved", "expired", "rejected"}
        try:
            rows = self.db.fetchall(
                "SELECT approval_id, status, updated_at, created_at, metadata_json "
                "FROM aja_approvals"
            )
            victims: List[str] = []
            seen: set[str] = set()
            for r in rows:
                rid = r["approval_id"]
                status = str(r["status"] or "").lower()
                ts = self._parse_iso_ts(r["updated_at"] or r["created_at"])
                stale = status in terminal and ts is not None and ts < cutoff_dt
                if not stale:
                    try:
                        meta = json.loads(r["metadata_json"] or "{}")
                        if not isinstance(meta, dict):
                            meta = {}
                    except (TypeError, ValueError):
                        meta = {}
                    exp = self._parse_iso_ts(meta.get("approval_expires_at"))
                    if exp is not None and exp < cutoff_dt:
                        stale = True
                if stale and rid and rid not in seen:
                    victims.append(rid)
                    seen.add(rid)
            if not victims:
                return 0
            with self.db.transaction() as conn:
                for start in range(0, len(victims), 500):
                    chunk = victims[start : start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM aja_approvals WHERE approval_id IN ({placeholders})",
                        chunk,
                    )
            logger.info(
                "cleanup_old_approvals: removed %d stale approvals (ttl=%dd)",
                len(victims),
                ttl_days,
            )
            return len(victims)
        except Exception as exc:
            logger.warning("cleanup_old_approvals failed: %s", exc)
            return 0

    @staticmethod
    def _is_stale_row(
        row: Dict[str, Any], ts_col: str, cutoff_iso: str, terminal_statuses: set
    ) -> bool:
        status = str(row.get("status", "")).lower()
        if status not in terminal_statuses:
            return False
        ts = row.get(ts_col) or ""
        return bool(ts) and ts < cutoff_iso

    def prune_events(self, max_rows: int = 10000) -> int:
        """Cap ``aja_runtime_events`` at ``max_rows`` by deleting oldest rows."""
        try:
            total = self.db.count_rows("aja_runtime_events")
            if total <= max_rows:
                return 0
            excess = total - int(max_rows)
            cursor = self.db.execute(
                """
                DELETE FROM aja_runtime_events
                WHERE rowid IN (
                    SELECT rowid FROM aja_runtime_events
                    ORDER BY coalesce(timestamp, '') ASC, rowid ASC
                    LIMIT ?
                )
                """,
                (excess,),
            )
            removed = int(cursor.rowcount or 0)
            if not removed:
                return 0
            logger.info(
                "prune_events: removed %d old events (cap=%d)",
                removed,
                max_rows,
            )
            return removed
        except Exception as exc:
            logger.warning("prune_events failed: %s", exc)
            return 0

    # --- RAG & Territory Knowledge ---

    def add_knowledge_chunk(
        self, path: str, content: str, metadata: Dict[str, Any], vector: List[float]
    ) -> None:
        norm_path = str(path).replace("\\", "/")
        meta = dict(metadata or {})
        if "rel_path" in meta and isinstance(meta["rel_path"], str):
            meta["rel_path"] = meta["rel_path"].replace("\\", "/")
        self.db.execute(
            """
            INSERT INTO aja_territory_knowledge (
                id, path, content, metadata_json, updated_at, vector, vector_dim
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex[:8],
                norm_path,
                content,
                json.dumps(meta),
                utc_now(),
                encode_vector(vector),
                vector_length(vector),
            ),
        )

    def query_territory(
        self, query_vector: List[float], limit: int = 5
    ) -> List[Dict[str, Any]]:
        return self.db.vector_search(
            "aja_territory_knowledge",
            query_vector,
            vector_col="vector",
            limit=limit,
        )

    def search_territory_fts(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Keyword BM25 search over ``aja_territory_knowledge_fts``."""
        return self.db.fts_search(
            "aja_territory_knowledge_fts",
            query,
            base_table="aja_territory_knowledge",
            limit=limit,
        )

    def clear_territory_knowledge(self, path_prefix: str = "") -> None:
        if path_prefix:
            norm_prefix = path_prefix.replace("\\", "/").strip("/")
            if not norm_prefix:
                return
            like_prefix = _escape_like_prefix(norm_prefix + "/") + "%"
            self.db.execute(
                """
                DELETE FROM aja_territory_knowledge
                WHERE replace(path, '\\', '/') = ?
                   OR replace(path, '\\', '/') LIKE ? ESCAPE '\\'
                """,
                (norm_prefix, like_prefix),
            )
        else:
            self.db.execute("DELETE FROM aja_territory_knowledge")

    # --- Summaries ---

    def summary(self) -> Dict[str, Any]:
        existing = set(list_tables_defensive(self.db))
        target_tables = (
            "aja_tasks",
            "aja_approvals",
            "aja_workers",
            "aja_communications",
            "aja_territory_knowledge",
            "aja_skills",
        )
        counts: Dict[str, int] = {}
        for tbl in target_tables:
            if tbl in existing:
                try:
                    counts[tbl] = self.db.count_rows(tbl)
                except Exception:
                    counts[tbl] = 0
            else:
                counts[tbl] = 0
        return counts

    def review(self, escalate: bool = False) -> str:
        stats = self.summary()
        return (
            f"AJA System Review: {stats.get('aja_tasks', 0)} tasks, "
            f"{stats.get('aja_workers', 0)} workers active."
        )

    def generate_executive_review(
        self, kind: str = "morning", escalate: bool = False
    ) -> Dict[str, Any]:
        tasks = self.list_tasks(statuses=["pending", "active"], limit=5)
        return {
            "kind": kind,
            "timestamp": utc_now(),
            "active_tasks": len(tasks),
            "summary": (
                f"AJA {kind.capitalize()} Review: {len(tasks)} tasks requiring attention."
            ),
        }


# ── Standalone Helpers ────────────────────────────────────────────────────────


def format_tasks_for_mobile(tasks: List[Dict], review: str = "") -> str:
    lines = []
    if review:
        lines.append(f"💡 {review}")
        lines.append("")
    if not tasks:
        lines.append("No active tasks.")
    else:
        for t in tasks:
            status_icon = (
                "🟢"
                if t["status"] == "completed"
                else "⏳"
                if t["status"] == "active"
                else "⚪"
            )
            lines.append(f"{status_icon} [{t['task_id'][:4]}] {t['title']}")
            if t.get("due_date"):
                lines.append(f"   Due: {t['due_date']}")
            lines.append("")
    return "\n".join(lines).strip()


def format_communication_for_mobile(comm: Dict) -> str:
    status = comm.get("approval_status", "pending")
    icon = "✅" if status == "approved" else "❌" if status == "rejected" else "❓"
    return (
        f"{icon} Message for: {comm['recipient']}\n---\n"
        f"{comm.get('content') or comm.get('draft_content')}\n---\nStatus: {status}"
    )


def parse_communication_intent(text: str, source: str = "unknown") -> Optional[Dict]:
    lowered = text.lower()
    if any(k in lowered for k in ["tell ", "message ", "ask ", "send message to "]):
        return {"recipient": "TBD", "content": text, "source": source}
    return None


def parse_task_intent(
    text: str, source: str = "unknown", owner: str = "unknown"
) -> Optional[Dict]:
    lowered = text.lower()
    task_triggers = [
        "todo:",
        "task:",
        "remind me to",
        "don't forget to",
        "remind me:",
        "need to",
        "i should",
    ]
    if any(lowered.startswith(t) for t in task_triggers) or (
        len(text.split()) > 3 and any(k in lowered for k in ["todo", "task", "remind"])
    ):
        return {"title": text, "priority": "medium", "source": source, "owner": owner}
    return None


# ── Singleton ────────────────────────────────────────────────────────────────

_AJAMEMORY_CACHE: Dict[str, AJAMemory] = {}
_AJAMEMORY_LOCK = threading.RLock()
_instance: Optional[AJAMemory] = None


def get_aja_memory(db_path: Optional[Union[str, Path]] = None) -> AJAMemory:
    global _instance
    if db_path is None and _instance is not None and not _instance.db._closed:
        return _instance

    key, target = resolve_db_path(db_path)
    if key == ":memory:":
        return AJAMemory(target)

    mgr = _AJAMEMORY_CACHE.get(key)
    if mgr is not None and not mgr.db._closed:
        return mgr

    with _AJAMEMORY_LOCK:
        if db_path is None and _instance is not None and not _instance.db._closed:
            return _instance
        mgr = _AJAMEMORY_CACHE.get(key)
        if mgr is None or mgr.db._closed:
            mgr = AJAMemory(target)
            _AJAMEMORY_CACHE[key] = mgr
            if db_path is None:
                _instance = mgr
        return mgr


def reset_aja_memory() -> None:
    """Reset ``AJAMemory`` cache for test fixtures."""
    global _instance
    with _AJAMEMORY_LOCK:
        _AJAMEMORY_CACHE.clear()
        _instance = None
