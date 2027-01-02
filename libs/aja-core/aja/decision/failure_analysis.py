"""aja/decision/failure_analysis.py
=======================================
Phase 16 — Failure Attribution Layer, backed by SQLite (task_failures).

Root-cause taxonomy:
    TOOL_ERROR      — the external tool / subprocess failed
    DECISION_ERROR  — the engine chose the wrong strategy
    REASONING_ERROR — the LLM produced malformed or contradictory output
    CONTEXT_ERROR   — missing, stale, or insufficient context

All rows are persisted to SQLite table ``task_failures``.
Logs: FAILURE_ATTRIBUTED
"""

import contextlib
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from aja.memory.manager import get_memory_manager

logger = logging.getLogger("agent.decision.failure_analysis")


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()


def _ensure_failure_table() -> None:
    _manager.db.ensure_table("task_failures")


# ── Classifiers (pure regex, zero LLM) ──────────────────────────────────────
_TOOL_P = re.compile(
    r"(subprocess|command not found|filenotfound|no such file|importerror|oserror|permissionerror|timeouterror|connectionerror)",
    re.I,
)
_DECISION_P = re.compile(
    r"(wrong strategy|skill mismatch|no matching skill|fallback triggered|incompatible.*skill)",
    re.I,
)
_REASONING_P = re.compile(
    r"(parse error|invalid json|malformed|json decode|unexpected.*output|response.*empty|model.*hallucin)",
    re.I,
)
_CONTEXT_P = re.compile(
    r"(missing.*context|stale.*context|missing parameter|no objective|missing api key|keyerror|attributeerror)",
    re.I,
)


def classify_root_cause(error: str, result: str = "") -> str:
    combined = f"{error} {result}"
    if _CONTEXT_P.search(combined):
        return "CONTEXT_ERROR"
    if _REASONING_P.search(combined):
        return "REASONING_ERROR"
    if _DECISION_P.search(combined):
        return "DECISION_ERROR"
    if _TOOL_P.search(combined):
        return "TOOL_ERROR"
    return "TOOL_ERROR"


def record_failure(
    task_id, objective: str, error: str, result: str = "", tracker=None
) -> str:
    root_cause = classify_root_cause(error, result)
    try:
        _ensure_failure_table()
        _manager.db.execute(
            """
            INSERT INTO task_failures (
                failure_id, task_id, objective, root_cause,
                error_summary, result_summary, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                str(task_id) if task_id else "",
                (objective or "")[:500],
                root_cause,
                (error or "")[:500],
                (result or "")[:500],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except Exception as exc:
        logger.error("[FailureAnalysis] SQLite write failed: %s", exc)

    logger.info(
        "[FailureAnalysis] FAILURE_ATTRIBUTED: task_id=%s root_cause=%s",
        task_id,
        root_cause,
    )
    print(f"[FailureAnalysis] FAILURE_ATTRIBUTED: {root_cause} (task={task_id})")

    if tracker:
        with contextlib.suppress(Exception):
            tracker.log_event(
                "FAILURE_ATTRIBUTED",
                {
                    "task_id": task_id,
                    "root_cause": root_cause,
                    "error": (error or "")[:200],
                },
            )
    return root_cause


def get_failure_summary() -> Dict[str, Any]:
    try:
        _ensure_failure_table()
        rows = _manager.db.fetchall(
            "SELECT root_cause, COUNT(*) AS cnt FROM task_failures GROUP BY root_cause"
        )
        return {str(r["root_cause"]): int(r["cnt"]) for r in rows}
    except Exception as exc:
        logger.error("[FailureAnalysis] Failed to read summary: %s", exc)
        return {}


def cleanup_old_failures(ttl_days: int = 30) -> None:
    """Prune task failure records older than ``ttl_days``."""
    try:
        _ensure_failure_table()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
        _manager.db.execute(
            "DELETE FROM task_failures WHERE created_at < ?",
            (cutoff,),
        )
        print(f"[Maintenance] Pruned task failures older than {cutoff}")
    except Exception as exc:
        logger.error("[FailureAnalysis] Failed to prune failures: %s", exc)
