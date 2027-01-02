from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from aja.memory.sqlite_store import get_sqlite_store, resolve_db_path, row_to_dict


class WorkerRegistry:
    """Worker Registry for Agent Swarm backed by SQLite table ``worker_registry``."""

    def __init__(self, db_path: Optional[Path | str] = None):
        _, target = resolve_db_path(db_path)
        self.db_path = target
        self.db = get_sqlite_store(self.db_path)
        self._init_table()

    def _init_table(self) -> None:
        self.db.ensure_table("worker_registry")

    def register_worker(
        self, worker_id: str, name: str, specialty: List[str]
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            """
            INSERT INTO worker_registry (
                worker_id, name, specialty, reliability, latency, cost_index,
                vram_available_mb, cpu_load, status, last_seen, metadata_json
            )
            VALUES (?, ?, ?, 1.0, 0.0, 0.5, 0, 0.0, 'idle', ?, '{}')
            ON CONFLICT(worker_id) DO UPDATE SET
                name = excluded.name,
                specialty = excluded.specialty,
                last_seen = excluded.last_seen
            """,
            (worker_id, name, ",".join(specialty), now),
        )

    def update_metrics(
        self,
        worker_id: str,
        success: bool,
        latency: float,
        telemetry: Optional[Dict] = None,
    ) -> None:
        row = self.db.fetchone(
            "SELECT reliability, latency FROM worker_registry WHERE worker_id = ? LIMIT 1",
            (worker_id,),
        )
        if not row:
            return

        alpha = 0.2
        new_reliability = (float(row["reliability"]) * (1 - alpha)) + (
            1.0 if success else 0.0
        ) * alpha
        new_latency = (float(row["latency"]) * (1 - alpha)) + float(latency) * alpha
        now = datetime.now(timezone.utc).isoformat()

        if telemetry:
            self.db.execute(
                """
                UPDATE worker_registry
                SET reliability = ?, latency = ?, last_seen = ?,
                    vram_available_mb = ?, cpu_load = ?
                WHERE worker_id = ?
                """,
                (
                    new_reliability,
                    new_latency,
                    now,
                    int(telemetry.get("vram_available", 0)),
                    float(telemetry.get("cpu_load", 0.0)),
                    worker_id,
                ),
            )
        else:
            self.db.execute(
                """
                UPDATE worker_registry
                SET reliability = ?, latency = ?, last_seen = ?
                WHERE worker_id = ?
                """,
                (new_reliability, new_latency, now, worker_id),
            )

    def get_best_worker(
        self, required_specialty: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if required_specialty:
            escaped = (
                required_specialty.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            row = self.db.fetchone(
                """
                SELECT * FROM worker_registry
                WHERE specialty LIKE ? ESCAPE '\\'
                ORDER BY reliability DESC, latency ASC
                LIMIT 1
                """,
                (f"%{escaped}%",),
            )
        else:
            row = self.db.fetchone(
                "SELECT * FROM worker_registry "
                "ORDER BY reliability DESC, latency ASC LIMIT 1"
            )
        return row_to_dict(row, vector_cols=()) if row else None

    def list_workers(self) -> List[Dict[str, Any]]:
        rows = self.db.fetchall("SELECT * FROM worker_registry")
        return [row_to_dict(r, vector_cols=()) for r in rows]
