import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone
from aja.config import PROJECT_ROOT, DATA_DIR

logger = logging.getLogger(__name__)

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _embedded_vector(text: str, metadata: dict[str, Any]) -> list[float]:
    """Computes a real embedding for `text`, stamping provenance into
    ``metadata["embedding_model"]``.

    Never raises: when the embedding backend is unavailable the row keeps an
    all-zero vector tagged "none", so vector consumers can distinguish
    "never embedded" from a real semantic vector.
    """
    if not (text or "").strip():
        metadata["embedding_model"] = "none"
        return [0.0] * 384
    try:
        from aja.embeddings.service import get_embedding_service

        service = get_embedding_service()
        vector = service.embed(text)
        metadata["embedding_model"] = service.get_model_name()
        return vector
    except Exception as e:  # last resort: write-path must stay non-fatal
        logger.warning(
            "Embedding backend unavailable; storing tagged zero vector "
            "for job goal '%s': %s",
            text[:80],
            e,
        )
        metadata["embedding_model"] = "none"
        return [0.0] * 384

class JobState:
    def __init__(self, job_id: str):
        self.job_id = job_id
        self.goal = ""
        self.schedule_expr = ""
        self.last_run = 0.0
        self.last_run_tick = 0
        self.paused = False
        self.disabled = False
        self.deleted = False
        self.active_run_id = None
        self.active_trace_id = None
        self.metadata: Dict[str, Any] = {}
        self.unset_keys: set[str] = set()

class SchedulerReducer:
    def reduce(self, events: List[Dict[str, Any]]) -> Dict[str, JobState]:
        jobs: Dict[str, JobState] = {}
        for event in events:
            self.apply(jobs, event)
        return jobs

    def apply(self, jobs: Dict[str, JobState], event: Dict[str, Any]) -> None:
        event_type = event.get("event_type")
        job_id = event.get("job_id")
        if not job_id:
            return
            
        if job_id not in jobs:
            jobs[job_id] = JobState(job_id)
            
        job = jobs[job_id]
        
        if event_type == "SCHEDULER_JOB_REGISTERED":
            job.goal = event.get("goal", "")
            reg_meta = event.get("metadata")
            if isinstance(reg_meta, dict):
                job.metadata.update(reg_meta)
                for key in reg_meta:
                    job.unset_keys.discard(key)
                if reg_meta.get("last_run") is not None:
                    job.last_run = reg_meta["last_run"]
                if reg_meta.get("last_run_tick") is not None:
                    job.last_run_tick = reg_meta["last_run_tick"]
            job.schedule_expr = event.get("schedule_expr") or job.metadata.get("schedule_expr", "")
            if "paused" in job.metadata:
                job.paused = bool(job.metadata["paused"])

        elif event_type == "SCHEDULER_JOB_UPDATED":
            patch = event.get("metadata")
            if isinstance(patch, dict):
                job.metadata.update(patch)
                for key in patch:
                    job.unset_keys.discard(key)
                if "paused" in patch and isinstance(patch["paused"], bool):
                    job.paused = patch["paused"]
                if "last_run" in patch and patch["last_run"] is not None:
                    job.last_run = patch["last_run"]
                if "last_run_tick" in patch and patch["last_run_tick"] is not None:
                    job.last_run_tick = patch["last_run_tick"]
            unset_keys = event.get("unset_keys")
            if isinstance(unset_keys, list):
                for key in unset_keys:
                    job.metadata.pop(key, None)
                    job.unset_keys.add(key)
                    if key == "active_run_id":
                        job.active_run_id = None
                    elif key == "active_trace_id":
                        job.active_trace_id = None
            if "schedule_expr" in event and event["schedule_expr"] is not None:
                job.schedule_expr = event["schedule_expr"]
                job.metadata["schedule_expr"] = event["schedule_expr"]
                job.unset_keys.discard("schedule_expr")
            elif isinstance(patch, dict) and "schedule_expr" in patch:
                job.schedule_expr = patch["schedule_expr"]
            if "run_at" in event and event["run_at"] is not None:
                job.metadata["run_at"] = event["run_at"]
                job.unset_keys.discard("run_at")
            status = event.get("status")
            if status == "disabled":
                job.disabled = True
            elif status == "scheduled":
                job.disabled = False
                job.paused = False
                job.metadata["paused"] = False
            elif status == "scheduled_paused":
                job.paused = True
                job.metadata["paused"] = True
            elif status == "archived":
                job.deleted = True
            
        elif event_type == "SCHEDULER_JOB_FIRED":
            # standard ISO timestamp converted to unix or fallback to time.time()
            job.last_run = event.get("timestamp_ts", time.time())
            job.last_run_tick = event.get("tick", 0)
            job.active_run_id = event.get("run_id")
            job.active_trace_id = event.get("trace_id")
            job.unset_keys.discard("active_run_id")
            job.unset_keys.discard("active_trace_id")
            
        elif event_type == "SCHEDULER_JOB_COMPLETED":
            if event.get("run_id") == job.active_run_id or job.active_run_id is None:
                job.active_run_id = None
                job.active_trace_id = None
                job.metadata.pop("active_run_id", None)
                job.metadata.pop("active_trace_id", None)
                job.unset_keys.add("active_run_id")
                job.unset_keys.add("active_trace_id")
                
        elif event_type == "SCHEDULER_JOB_PAUSED":
            job.paused = True
            job.metadata["paused"] = True
            job.unset_keys.discard("paused")
            
        elif event_type == "SCHEDULER_JOB_RESUMED":
            job.paused = False
            job.disabled = False
            job.metadata["paused"] = False
            job.unset_keys.discard("paused")

        elif event_type == "SCHEDULER_JOB_DISABLED":
            job.disabled = True
            
        elif event_type == "SCHEDULER_JOB_DELETED":
            job.deleted = True

class SchedulerJournal:
    def __init__(self):
        self.journal_dir = DATA_DIR / "scheduler"
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.journal_dir / "scheduler_journal.jsonl"

    def emit(
        self,
        event_type: str,
        payload: Dict[str, Any],
        memory: Any = None,
    ) -> Dict[str, Any]:
        # Sequence derived from the journal tail (O(1)) instead of a full replay.
        seq = self._last_sequence() + 1

        event = {
            "event_type": event_type,
            "event_schema_version": "1.0",
            "sequence": seq,
            "timestamp": utc_now(),
            "timestamp_ts": time.time(),
            **payload
        }

        with self.journal_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

        try:
            rebuild_scheduler_projections(payload.get("job_id"), memory=memory)
        except Exception as e:
            logger.warning(
                f"Failed to update write-through projection for scheduler jobs: {e}"
            )

        return event

    def _last_sequence(self) -> int:
        """Reads the last parseable line of the journal and returns its sequence."""
        if not self.journal_path.exists():
            return -1
        try:
            with self.journal_path.open("rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 65536))
                tail_lines = f.read().decode("utf-8", errors="replace").splitlines()
            for line in reversed(tail_lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    return int(json.loads(line).get("sequence", -1))
                except (ValueError, json.JSONDecodeError):
                    continue
        except OSError as e:
            logger.warning("Failed to read scheduler journal tail: %s", e)
        return -1

    def read_events(self) -> List[Dict[str, Any]]:
        """
        Loads events tolerantly: malformed lines (e.g. torn writes from a crash)
        are skipped with a warning instead of poisoning the journal permanently.
        """
        if not self.journal_path.exists():
            return []

        events = []
        with self.journal_path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError as e:
                    logger.warning(
                        "Skipping corrupt scheduler journal line %d (%s)", lineno, e
                    )
        return events

def rebuild_scheduler_projections(
    target_job_id: Optional[str] = None,
    memory: Any = None,
) -> None:
    journal = SchedulerJournal()
    events = journal.read_events()
    if not events:
        return
    
    if target_job_id:
        events = [e for e in events if e.get("job_id") == target_job_id]
        if not events:
            return
            
    reducer = SchedulerReducer()
    jobs = reducer.reduce(events)
    
    from aja.memory.sqlite_store import encode_vector, vector_length
    if memory is not None:
        mem = memory
    else:
        from aja.runtime.lance_stores import LanceRuntimeStore

        mem = LanceRuntimeStore().memory

    for job_id, job in jobs.items():
        existing = mem.db.fetchone(
            "SELECT metadata_json FROM aja_tasks WHERE task_id = ? LIMIT 1",
            (job_id,),
        )

        if job.deleted:
            status = "archived"
        elif job.disabled:
            status = "disabled"
        elif job.paused:
            status = "scheduled_paused"
        else:
            status = "scheduled"

        existing_meta: Dict[str, Any] = {}
        if existing:
            try:
                loaded = json.loads(existing["metadata_json"] or "{}")
                if isinstance(loaded, dict):
                    existing_meta = loaded
            except (ValueError, TypeError):
                logger.warning(
                    "Could not parse existing metadata for scheduler job %s; "
                    "rebuilding metadata from scratch.",
                    job_id,
                )

        meta = {
            **existing_meta,
            **job.metadata,
            "schedule_expr": job.schedule_expr,
            "last_run": job.last_run,
            "last_run_tick": job.last_run_tick,
            "paused": job.paused,
        }
        for key in job.unset_keys:
            meta.pop(key, None)
        if job.active_run_id:
            meta["active_run_id"] = job.active_run_id
        else:
            meta.pop("active_run_id", None)
        if job.active_trace_id:
            meta["active_trace_id"] = job.active_trace_id
        else:
            meta.pop("active_trace_id", None)

        now = utc_now()
        if existing:
            mem.db.execute(
                """
                UPDATE aja_tasks
                SET title = ?, context = ?, owner = 'scheduler', status = ?,
                    priority = 'medium', metadata_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    f"Scheduled Job: {job.goal}",
                    job.goal,
                    status,
                    json.dumps(meta),
                    now,
                    job_id,
                ),
            )
        else:
            vector = _embedded_vector(job.goal, meta)
            mem.db.execute(
                """
                INSERT INTO aja_tasks (
                    task_id, title, context, owner, due_date, priority, status,
                    created_at, updated_at, completion_note, metadata_json,
                    vector, vector_dim
                )
                VALUES (?, ?, ?, 'scheduler', '', 'medium', ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    job.job_id,
                    f"Scheduled Job: {job.goal}",
                    job.goal,
                    status,
                    now,
                    now,
                    json.dumps(meta),
                    encode_vector(vector),
                    vector_length(vector),
                ),
            )
