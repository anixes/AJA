import logging
import os
from datetime import datetime, timedelta, timezone

from aja.config import DATA_DIR
from aja.memory.manager import get_memory_manager

logger = logging.getLogger(__name__)


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()


def get_system_state() -> dict:
    state = {
        "active_tasks": 0,
        "pending_tasks": 0,
        "failed_tasks": 0,
        "loop_status": "stopped",
        "recent_events": [],
        "trigger_count": 0,
        "last_loop_tick": None,
        "is_healthy": True,
        "load_level": "LOW",
        "stalled_tasks_exist": False,
        "circuit_breaker_triggered": False,
        "recent_failures": 0,
    }

    try:
        if os.path.exists(str(DATA_DIR / "stop_loop")):
            state["loop_status"] = "stopped (flagged)"
            state["circuit_breaker_triggered"] = True

        # ── Task counts via SQL GROUP BY status ──────────────────────────────
        rows = _manager.db.fetchall(
            "SELECT status, COUNT(*) AS cnt FROM core_tasks GROUP BY status"
        )
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        state["active_tasks"] = counts.get("RUNNING", 0)
        state["pending_tasks"] = counts.get("PENDING", 0)
        state["failed_tasks"] = counts.get("FAILED", 0)
        state["stalled_tasks_exist"] = counts.get("FAILED_PERMANENT", 0) > 0

        # ── Trigger count ────────────────────────────────────────────────────
        try:
            state["trigger_count"] = _manager.db.count_rows(
                "core_triggers", "status = ?", ("ACTIVE",)
            )
        except Exception:
            logger.debug(
                "Trigger count unavailable (core_triggers table missing?)", exc_info=True
            )

        # ── Recent events from SQLite event feed ─────────────────────────────
        try:
            ev_rows = _manager.db.fetchall(
                "SELECT * FROM aja_runtime_events ORDER BY timestamp DESC, rowid DESC LIMIT 20"
            )
            recent = [dict(r) for r in ev_rows]
            for ev in recent:
                etype = ev.get("event_type") or ev.get("kind") or ""
                ev_ts = ev.get("created_at") or ev.get("timestamp")
                if etype == "AGENT_LOOP_TICK" and not state["last_loop_tick"]:
                    state["last_loop_tick"] = ev_ts
                if etype == "CIRCUIT_BREAKER_TRIGGERED":
                    state["circuit_breaker_triggered"] = True
                if etype == "TASK_FAILED":
                    state["recent_failures"] += 1
            state["recent_events"] = recent
        except Exception:
            logger.warning(
                "Recent-events read failed: loop_status/health signals degraded to defaults",
                exc_info=True,
            )

        # ── Loop status from last tick timestamp ─────────────────────────────
        if state["loop_status"] != "stopped (flagged)" and state["last_loop_tick"]:
            last_tick_dt = datetime.fromisoformat(
                str(state["last_loop_tick"]).replace("Z", "+00:00")
            )
            if last_tick_dt.tzinfo is None:
                last_tick_dt = last_tick_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - last_tick_dt < timedelta(minutes=2):
                state["loop_status"] = "running"
            else:
                state["loop_status"] = "stopped (timeout)"

        # ── Health & Load ─────────────────────────────────────────────────────
        if (
            state["circuit_breaker_triggered"]
            or state["recent_failures"] >= 5
            or state["stalled_tasks_exist"]
        ):
            state["is_healthy"] = False

        pt = state["pending_tasks"]
        state["load_level"] = "HIGH" if pt > 20 else "MEDIUM" if pt > 5 else "LOW"

    except Exception as exc:
        print(f"[State] Error retrieving system state: {exc}")
        state["is_healthy"] = False

    return state
