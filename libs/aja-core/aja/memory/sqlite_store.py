"""
Unified SQLite storage engine for AJA (WAL + FTS5 + numpy float32 cosine).

Replaces LanceDB + PyArrow with pure stdlib ``sqlite3`` + ``numpy``:
- Canonical path cache (Windows case-insensitive safety) with clean close on
  eviction / ``reset_sqlite_connections()``.
- WAL mode with automatic DELETE fallback for UNC network shares and
  ``:memory:`` databases (matching ``orchestration/run_journal.py``).
- External-content FTS5 virtual tables with sync triggers and sanitized
  ``MATCH`` queries (matching ``cognitive/temporal_graph.py``).
- Contiguous float32 BLOB vector search via ``numpy`` with mandatory
  zero-vector guards and LanceDB-compatible distance polarity
  (``distance = 1.0 - cos_sim`` in ``[0.0, 2.0]``, lower is better).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

import numpy as np

from aja import config as _aja_config

logger = logging.getLogger(__name__)

DEFAULT_DB_FILENAME = "aja.db"
DEFAULT_VECTOR_DIM = 384
DEFAULT_BGE_DIM = 1024
DEFAULT_GEMMA_DIM = 768

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_config", "_docsize", "_content")
_FTS_OPERATORS = frozenset({"and", "or", "not", "near"})


def validate_ident(name: str) -> str:
    """Validate a SQL identifier (table or column name) to prevent injection."""
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def encode_vector(vec: Optional[Sequence[float]]) -> Optional[bytes]:
    """Encode a numeric vector as a little-endian float32 BLOB."""
    if vec is None:
        return None
    arr = np.asarray(vec, dtype="<f4").reshape(-1)
    if arr.size == 0:
        return None
    return arr.tobytes()


def decode_vector(blob: Any) -> Optional[List[float]]:
    """Decode a little-endian float32 BLOB back into a Python list of floats."""
    if blob is None:
        return None
    if isinstance(blob, (list, tuple)):
        return [float(x) for x in blob]
    if isinstance(blob, (bytes, bytearray, memoryview)):
        raw = bytes(blob)
        if not raw or len(raw) % 4 != 0:
            return None
        return np.frombuffer(raw, dtype="<f4").tolist()
    return None


def vector_length(vec: Optional[Sequence[float]]) -> int:
    """Return element count of a vector sequence, or 0 when absent."""
    if vec is None:
        return 0
    return int(np.asarray(vec, dtype="<f4").size)


def sanitize_fts_query(query: str, max_terms: int = 8) -> str:
    """Reduce raw user text to safe quoted FTS5 MATCH terms.

    Strips syntax characters (quotes, hyphens, colons, wildcards, parens) and
    drops bare FTS5 operator words so adversarial or punctuation-heavy input
    degrades cleanly to plain keyword search instead of crashing SQLite.
    """
    if not query:
        return ""
    raw_tokens = re.findall(r"\w{1,64}", str(query), flags=re.UNICODE)
    tokens = [t for t in raw_tokens if t.lower() not in _FTS_OPERATORS]
    if not tokens:
        tokens = raw_tokens
    if not tokens:
        return ""
    return " ".join(f'"{t}"' for t in tokens[:max_terms])


def row_to_dict(
    row: sqlite3.Row,
    vector_cols: Sequence[str] = ("vector", "bge_vector", "gemma_vector"),
    bool_cols: Sequence[str] = (),
) -> Dict[str, Any]:
    """Convert a ``sqlite3.Row`` to a plain dict, decoding known vector BLOBs."""
    out = dict(row)
    for col in vector_cols:
        if col in out and out[col] is not None:
            out[col] = decode_vector(out[col])
    for col in bool_cols:
        if col in out and out[col] is not None:
            out[col] = bool(out[col])
    return out


# ── Canonical Table Schemas & Indexes ────────────────────────────────────────

SCHEMA_DEFINITIONS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "agent_activity": (
        """
        CREATE TABLE IF NOT EXISTS agent_activity (
            id TEXT PRIMARY KEY,
            type TEXT DEFAULT 'activity',
            content TEXT DEFAULT '',
            timestamp REAL DEFAULT 0.0,
            metadata TEXT DEFAULT '{}',
            parent_id TEXT DEFAULT ''
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_agent_activity_ts ON agent_activity(timestamp)",),
    ),
    "aja_approvals": (
        """
        CREATE TABLE IF NOT EXISTS aja_approvals (
            approval_id TEXT PRIMARY KEY,
            kind TEXT DEFAULT 'manual',
            description TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            resolution_note TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_approvals_status ON aja_approvals(status)",
            "CREATE INDEX IF NOT EXISTS idx_aja_approvals_created ON aja_approvals(created_at)",
        ),
    ),
    "aja_chat_history": (
        """
        CREATE TABLE IF NOT EXISTS aja_chat_history (
            message_id TEXT PRIMARY KEY,
            role TEXT DEFAULT '',
            content TEXT DEFAULT '',
            timestamp REAL DEFAULT 0.0,
            metadata_json TEXT DEFAULT '{}'
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_aja_chat_history_ts ON aja_chat_history(timestamp)",),
    ),
    "aja_communications": (
        """
        CREATE TABLE IF NOT EXISTS aja_communications (
            message_id TEXT PRIMARY KEY,
            recipient TEXT DEFAULT '',
            content TEXT DEFAULT '',
            draft_content TEXT DEFAULT '',
            channel TEXT DEFAULT '',
            delivery_status TEXT DEFAULT 'pending',
            approval_status TEXT DEFAULT 'awaiting',
            rejection_reason TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_comms_approval ON aja_communications(approval_status)",
            "CREATE INDEX IF NOT EXISTS idx_aja_comms_delivery ON aja_communications(delivery_status)",
            "CREATE INDEX IF NOT EXISTS idx_aja_comms_recipient ON aja_communications(recipient)",
        ),
    ),
    "aja_missions": (
        """
        CREATE TABLE IF NOT EXISTS aja_missions (
            mission_id TEXT PRIMARY KEY,
            goal TEXT DEFAULT '',
            status TEXT DEFAULT 'PENDING',
            priority INTEGER DEFAULT 1,
            assigned_worker TEXT DEFAULT '',
            result_summary TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_aja_missions_status ON aja_missions(status)",),
    ),
    "aja_runtime_events": (
        """
        CREATE TABLE IF NOT EXISTS aja_runtime_events (
            event_id TEXT PRIMARY KEY,
            kind TEXT DEFAULT '',
            target TEXT DEFAULT '',
            status TEXT DEFAULT '',
            message TEXT DEFAULT '',
            command TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            timestamp TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_events_kind ON aja_runtime_events(kind)",
            "CREATE INDEX IF NOT EXISTS idx_aja_events_target ON aja_runtime_events(target)",
            "CREATE INDEX IF NOT EXISTS idx_aja_events_ts ON aja_runtime_events(timestamp)",
        ),
    ),
    "aja_skill_sources": (
        """
        CREATE TABLE IF NOT EXISTS aja_skill_sources (
            skill_id TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            version INTEGER DEFAULT 1,
            captured_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_skill_sources_skill ON aja_skill_sources(skill_id)",
            "CREATE INDEX IF NOT EXISTS idx_aja_skill_sources_task ON aja_skill_sources(task_id)",
        ),
    ),
    "aja_skills": (
        """
        CREATE TABLE IF NOT EXISTS aja_skills (
            skill_id TEXT PRIMARY KEY,
            family_id TEXT DEFAULT '',
            version INTEGER DEFAULT 1,
            name TEXT DEFAULT '',
            description TEXT DEFAULT '',
            input_pattern TEXT DEFAULT '',
            tags_json TEXT DEFAULT '[]',
            tool_sequence_json TEXT DEFAULT '[]',
            risk_level TEXT DEFAULT 'LOW',
            success_count INTEGER DEFAULT 0,
            confidence_score REAL DEFAULT 1.0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_aja_skills_family ON aja_skills(family_id)",),
    ),
    "aja_tasks": (
        """
        CREATE TABLE IF NOT EXISTS aja_tasks (
            task_id TEXT PRIMARY KEY,
            title TEXT DEFAULT '',
            context TEXT DEFAULT '',
            owner TEXT DEFAULT '',
            due_date TEXT,
            priority TEXT DEFAULT 'medium',
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            completion_note TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_tasks_status ON aja_tasks(status)",
            "CREATE INDEX IF NOT EXISTS idx_aja_tasks_owner ON aja_tasks(owner)",
            "CREATE INDEX IF NOT EXISTS idx_aja_tasks_updated ON aja_tasks(updated_at)",
        ),
    ),
    "aja_territory_knowledge": (
        """
        CREATE TABLE IF NOT EXISTS aja_territory_knowledge (
            id TEXT PRIMARY KEY,
            path TEXT DEFAULT '',
            content TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            updated_at TEXT DEFAULT '',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_aja_territory_path ON aja_territory_knowledge(path)",),
    ),
    "aja_worker_executions": (
        """
        CREATE TABLE IF NOT EXISTS aja_worker_executions (
            log_id TEXT PRIMARY KEY,
            worker_id TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            objective TEXT DEFAULT '',
            success INTEGER DEFAULT 0,
            duration_ms REAL DEFAULT 0.0,
            error TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            created_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_worker_exec_worker ON aja_worker_executions(worker_id)",
            "CREATE INDEX IF NOT EXISTS idx_aja_worker_exec_created ON aja_worker_executions(created_at)",
        ),
    ),
    "aja_workers": (
        """
        CREATE TABLE IF NOT EXISTS aja_workers (
            worker_id TEXT PRIMARY KEY,
            hostname TEXT DEFAULT '',
            pid INTEGER DEFAULT 0,
            last_heartbeat TEXT DEFAULT '',
            status TEXT DEFAULT 'OFFLINE',
            name TEXT DEFAULT '',
            availability_status TEXT DEFAULT 'active',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            worker_name TEXT DEFAULT '',
            worker_type TEXT DEFAULT '',
            description TEXT DEFAULT '',
            model TEXT DEFAULT '',
            preferred_task_types_json TEXT DEFAULT '[]',
            blocked_task_types_json TEXT DEFAULT '[]',
            supports_tests INTEGER DEFAULT 0,
            supports_git_operations INTEGER DEFAULT 0,
            supports_deployment INTEGER DEFAULT 0,
            reliability_score REAL DEFAULT 0.5,
            execution_speed TEXT DEFAULT 'medium',
            cost_profile TEXT DEFAULT 'subscription',
            approval_risk_level TEXT DEFAULT 'medium',
            historical_success_rate REAL DEFAULT 0.0,
            total_tasks_executed INTEGER DEFAULT 0,
            success_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            primary_strengths_json TEXT DEFAULT '[]',
            recent_failures_json TEXT DEFAULT '[]'
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_aja_workers_avail ON aja_workers(availability_status)",
            "CREATE INDEX IF NOT EXISTS idx_aja_workers_status ON aja_workers(status)",
        ),
    ),
    "core_experiences": (
        """
        CREATE TABLE IF NOT EXISTS core_experiences (
            experience_id TEXT PRIMARY KEY,
            goal TEXT DEFAULT '',
            action_sequence TEXT DEFAULT '',
            outcome TEXT DEFAULT '',
            success INTEGER DEFAULT 0,
            reward REAL DEFAULT 0.0,
            reflection TEXT DEFAULT '',
            timestamp REAL DEFAULT 0.0,
            created_at TEXT DEFAULT '',
            embedding_model TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_core_exp_ts ON core_experiences(timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_core_exp_reward ON core_experiences(reward)",
        ),
    ),
    "core_failures": (
        """
        CREATE TABLE IF NOT EXISTS core_failures (
            failure_id TEXT PRIMARY KEY,
            failure_pattern TEXT DEFAULT '',
            error_signature TEXT DEFAULT '',
            root_cause TEXT DEFAULT '',
            suggested_mitigation TEXT DEFAULT '',
            timestamp REAL DEFAULT 0.0,
            created_at TEXT DEFAULT '',
            goal TEXT DEFAULT '',
            failed_node TEXT DEFAULT '',
            error_type TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            state_json TEXT DEFAULT '{}',
            plan_json TEXT DEFAULT '',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_core_fail_type ON core_failures(error_type)",
            "CREATE INDEX IF NOT EXISTS idx_core_fail_sig ON core_failures(error_signature)",
            "CREATE INDEX IF NOT EXISTS idx_core_fail_ts ON core_failures(timestamp)",
        ),
    ),
    "core_plans": (
        """
        CREATE TABLE IF NOT EXISTS core_plans (
            plan_id TEXT PRIMARY KEY,
            goal TEXT DEFAULT '',
            steps_json TEXT DEFAULT '[]',
            status TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_core_plans_status ON core_plans(status)",),
    ),
    "core_tasks": (
        """
        CREATE TABLE IF NOT EXISTS core_tasks (
            task_id TEXT PRIMARY KEY,
            run_id TEXT DEFAULT '',
            node_id TEXT DEFAULT '',
            objective TEXT DEFAULT '',
            status TEXT DEFAULT 'PENDING',
            retry_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}'
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_core_tasks_status ON core_tasks(status)",
            "CREATE INDEX IF NOT EXISTS idx_core_tasks_run ON core_tasks(run_id)",
            "CREATE INDEX IF NOT EXISTS idx_core_tasks_created ON core_tasks(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_core_tasks_updated ON core_tasks(updated_at)",
        ),
    ),
    "core_tool_executions": (
        """
        CREATE TABLE IF NOT EXISTS core_tool_executions (
            execution_id TEXT PRIMARY KEY,
            task_id TEXT DEFAULT '',
            tool_name TEXT DEFAULT '',
            args_json TEXT DEFAULT '{}',
            status TEXT DEFAULT '',
            output_summary TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_core_tool_exec_task ON core_tool_executions(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_core_tool_exec_created ON core_tool_executions(created_at)",
        ),
    ),
    "core_triggers": (
        """
        CREATE TABLE IF NOT EXISTS core_triggers (
            trigger_id TEXT PRIMARY KEY,
            event_pattern TEXT DEFAULT '',
            action_json TEXT DEFAULT '{}',
            status TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_core_triggers_status ON core_triggers(status)",),
    ),
    "decision_logs": (
        """
        CREATE TABLE IF NOT EXISTS decision_logs (
            objective_hash TEXT DEFAULT '',
            decision_type TEXT DEFAULT '',
            confidence REAL DEFAULT 0.0,
            outcome TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            tags TEXT DEFAULT '',
            original_objective TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            vector BLOB,
            vector_dim INTEGER DEFAULT 384
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_decision_logs_hash ON decision_logs(objective_hash)",
            "CREATE INDEX IF NOT EXISTS idx_decision_logs_created ON decision_logs(created_at)",
        ),
    ),
    "decision_rules": (
        """
        CREATE TABLE IF NOT EXISTS decision_rules (
            rule_id TEXT PRIMARY KEY,
            pattern TEXT DEFAULT '',
            condition_type TEXT DEFAULT '',
            condition_payload_json TEXT DEFAULT '{}',
            action TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_decision_rules_ctype ON decision_rules(condition_type)",
            "CREATE INDEX IF NOT EXISTS idx_decision_rules_pattern ON decision_rules(pattern)",
        ),
    ),
    "gateway_sessions": (
        """
        CREATE TABLE IF NOT EXISTS gateway_sessions (
            chat_id TEXT PRIMARY KEY,
            session_json TEXT DEFAULT '{}',
            last_updated REAL DEFAULT 0.0
        )
        """,
        (),
    ),
    "mission_semantic": (
        """
        CREATE TABLE IF NOT EXISTS mission_semantic (
            vector BLOB,
            vector_dim INTEGER DEFAULT 384,
            text TEXT DEFAULT '',
            metadata TEXT DEFAULT '{}',
            timestamp REAL DEFAULT 0.0
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_mission_semantic_ts ON mission_semantic(timestamp)",),
    ),
    "task_failures": (
        """
        CREATE TABLE IF NOT EXISTS task_failures (
            failure_id TEXT PRIMARY KEY,
            task_id TEXT DEFAULT '',
            objective TEXT DEFAULT '',
            root_cause TEXT DEFAULT '',
            error_summary TEXT DEFAULT '',
            result_summary TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_task_failures_task ON task_failures(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_task_failures_created ON task_failures(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_task_failures_cause ON task_failures(root_cause)",
        ),
    ),
    "vault_index_metadata": (
        """
        CREATE TABLE IF NOT EXISTS vault_index_metadata (
            file_path TEXT PRIMARY KEY,
            sha256_hash TEXT DEFAULT '',
            chunk_count INTEGER DEFAULT 0,
            last_indexed REAL DEFAULT 0.0
        )
        """,
        (),
    ),
    "vault_multimodal_memory": (
        """
        CREATE TABLE IF NOT EXISTS vault_multimodal_memory (
            bge_vector BLOB,
            bge_vector_dim INTEGER DEFAULT 1024,
            gemma_vector BLOB,
            gemma_vector_dim INTEGER DEFAULT 768,
            content TEXT DEFAULT '',
            content_type TEXT DEFAULT 'note',
            file_path TEXT DEFAULT '',
            metadata TEXT DEFAULT '{}',
            timestamp REAL DEFAULT 0.0
        )
        """,
        (
            "CREATE INDEX IF NOT EXISTS idx_vault_mm_path ON vault_multimodal_memory(file_path)",
            "CREATE INDEX IF NOT EXISTS idx_vault_mm_type ON vault_multimodal_memory(content_type)",
            "CREATE INDEX IF NOT EXISTS idx_vault_mm_ts ON vault_multimodal_memory(timestamp)",
        ),
    ),
    "worker_registry": (
        """
        CREATE TABLE IF NOT EXISTS worker_registry (
            worker_id TEXT PRIMARY KEY,
            name TEXT DEFAULT '',
            specialty TEXT DEFAULT '',
            reliability REAL DEFAULT 1.0,
            latency REAL DEFAULT 0.0,
            cost_index REAL DEFAULT 0.5,
            vram_available_mb INTEGER DEFAULT 0,
            cpu_load REAL DEFAULT 0.0,
            status TEXT DEFAULT 'idle',
            last_seen TEXT DEFAULT '',
            metadata_json TEXT DEFAULT '{}'
        )
        """,
        ("CREATE INDEX IF NOT EXISTS idx_worker_registry_status ON worker_registry(status)",),
    ),
}

FTS_DEFINITIONS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "aja_territory_knowledge": ("aja_territory_knowledge_fts", ("path", "content")),
    "mission_semantic": ("mission_semantic_fts", ("text",)),
    "agent_activity": ("agent_activity_fts", ("content",)),
    "vault_multimodal_memory": ("vault_multimodal_memory_fts", ("file_path", "content")),
}


class SQLiteStore:
    """Thread-safe SQLite database wrapper with WAL, FTS5, and numpy cosine search."""

    def __init__(
        self,
        db_path: Union[str, Path] = ":memory:",
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.db_path: Union[str, Path] = (
            ":memory:" if str(db_path) == ":memory:" else Path(db_path).resolve()
        )
        self.uri = str(self.db_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self._lock = threading.RLock()
        self._closed = False

        # UNC path detection on Windows (WAL mode fails on network shares)
        self._is_unc = self.uri.startswith(r"\\") or self.uri.startswith("//")

        if self.uri != ":memory:":
            Path(self.uri).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            self.uri,
            timeout=self.busy_timeout_ms / 1000.0,
            check_same_thread=False,
            isolation_level=None,  # Autocommit; transactions managed explicitly
        )
        self._conn.row_factory = sqlite3.Row
        self._journal_mode = "delete"
        self._configure_database()

    def _configure_database(self) -> None:
        """Configure SQLite pragmas with WAL or DELETE fallback."""
        with self._lock:
            cursor = self._conn.cursor()
            cursor.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")

            if self._is_unc or self.uri == ":memory:":
                cursor.execute("PRAGMA journal_mode = DELETE;")
                cursor.execute("PRAGMA synchronous = NORMAL;")
                self._journal_mode = "delete"
            else:
                try:
                    row = cursor.execute("PRAGMA journal_mode = WAL;").fetchone()
                    mode = str(row[0]).lower() if row else ""
                    if mode == "wal":
                        cursor.execute("PRAGMA synchronous = NORMAL;")
                        self._journal_mode = "wal"
                    else:
                        cursor.execute("PRAGMA journal_mode = DELETE;")
                        cursor.execute("PRAGMA synchronous = FULL;")
                        self._journal_mode = "delete"
                except sqlite3.OperationalError as exc:
                    logger.warning(
                        "Failed to enable WAL mode (%s); falling back to DELETE mode",
                        exc,
                    )
                    cursor.execute("PRAGMA journal_mode = DELETE;")
                    cursor.execute("PRAGMA synchronous = FULL;")
                    self._journal_mode = "delete"

    @property
    def journal_mode(self) -> str:
        return self._journal_mode

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a multi-statement block inside an explicit IMMEDIATE transaction."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def executemany(
        self, sql: str, seq_of_params: Sequence[Sequence[Any]]
    ) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executemany(sql, seq_of_params)

    def executescript(self, sql: str) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executescript(sql)

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def list_tables(self) -> List[str]:
        """List user tables, excluding sqlite internal and FTS5 shadow tables."""
        rows = self.fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        all_names = [str(r["name"]) for r in rows]
        fts_names = {n for n in all_names if n.endswith("_fts")}
        out: List[str] = []
        for name in all_names:
            if name in fts_names:
                continue
            if any(
                name.endswith(sfx) and name[: -len(sfx)] in fts_names
                for sfx in _FTS_SHADOW_SUFFIXES
            ):
                continue
            out.append(name)
        return out

    def table_exists(self, name: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        )
        return row is not None

    def table_columns(self, table: str) -> List[str]:
        ident = validate_ident(table)
        rows = self.fetchall(f"PRAGMA table_info({ident})")
        return [str(r["name"]) for r in rows]

    def count_rows(
        self, table: str, where_sql: str = "", params: Sequence[Any] = ()
    ) -> int:
        ident = validate_ident(table)
        sql = f"SELECT COUNT(*) AS cnt FROM {ident}"
        if where_sql:
            sql += f" WHERE {where_sql}"
        row = self.fetchone(sql, params)
        return int(row["cnt"]) if row else 0

    def ensure_table(
        self,
        name: str,
        ddl: Optional[str] = None,
        indexes: Sequence[str] = (),
    ) -> None:
        """Create a table and its indexes idempotently.

        If ``ddl`` is omitted, looks up the canonical DDL in ``SCHEMA_DEFINITIONS``.
        """
        if ddl is None:
            if name not in SCHEMA_DEFINITIONS:
                raise KeyError(f"Unknown table schema: {name}")
            ddl, default_indexes = SCHEMA_DEFINITIONS[name]
            if not indexes:
                indexes = default_indexes
        with self._lock:
            self._conn.execute(ddl)
            for idx_sql in indexes:
                self._conn.execute(idx_sql)
            if name in FTS_DEFINITIONS:
                fts_name, fts_cols = FTS_DEFINITIONS[name]
                self.ensure_fts(name, fts_name, fts_cols)

    def ensure_fts(
        self,
        table_name: str,
        fts_name: str,
        columns: Sequence[str],
    ) -> None:
        """Create an external-content FTS5 virtual table and sync triggers."""
        tbl = validate_ident(table_name)
        fts = validate_ident(fts_name)
        cols = [validate_ident(c) for c in columns]
        col_list = ", ".join(cols)
        new_vals = ", ".join(f"new.{c}" for c in cols)
        old_vals = ", ".join(f"old.{c}" for c in cols)

        with self._lock:
            fts_existed = self.table_exists(fts)
            self._conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5("
                f"{col_list}, content='{tbl}', content_rowid='rowid')"
            )
            self._conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {fts}_ai AFTER INSERT ON {tbl} BEGIN "
                f"INSERT INTO {fts}(rowid, {col_list}) VALUES (new.rowid, {new_vals}); "
                f"END;"
            )
            self._conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {fts}_ad AFTER DELETE ON {tbl} BEGIN "
                f"INSERT INTO {fts}({fts}, rowid, {col_list}) "
                f"VALUES ('delete', old.rowid, {old_vals}); "
                f"END;"
            )
            self._conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {fts}_au AFTER UPDATE ON {tbl} BEGIN "
                f"INSERT INTO {fts}({fts}, rowid, {col_list}) "
                f"VALUES ('delete', old.rowid, {old_vals}); "
                f"INSERT INTO {fts}(rowid, {col_list}) VALUES (new.rowid, {new_vals}); "
                f"END;"
            )
            if not fts_existed and self.table_exists(tbl) and self.count_rows(tbl) > 0:
                self._conn.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")

    def drop_fts(self, fts_name: str) -> None:
        """Drop an FTS5 virtual table and its sync triggers if present."""
        fts = validate_ident(fts_name)
        with self._lock:
            for suffix in ("_ai", "_ad", "_au"):
                self._conn.execute(f"DROP TRIGGER IF EXISTS {fts}{suffix}")
            self._conn.execute(f"DROP TABLE IF EXISTS {fts}")

    def drop_table(self, name: str) -> None:
        """Drop a table and any associated FTS5 table/triggers."""
        tbl = validate_ident(name)
        with self._lock:
            if name in FTS_DEFINITIONS:
                self.drop_fts(FTS_DEFINITIONS[name][0])
            self._conn.execute(f"DROP TABLE IF EXISTS {tbl}")

    def fts_search(
        self,
        fts_name: str,
        query: str,
        *,
        base_table: Optional[str] = None,
        limit: int = 10,
        vector_cols: Sequence[str] = ("vector", "bge_vector", "gemma_vector"),
    ) -> List[Dict[str, Any]]:
        """Execute a sanitized FTS5 MATCH query ordered by BM25 rank."""
        fts_q = sanitize_fts_query(query)
        if not fts_q or limit <= 0:
            return []
        fts = validate_ident(fts_name)
        if not self.table_exists(fts):
            return []
        try:
            if base_table:
                tbl = validate_ident(base_table)
                rows = self.fetchall(
                    f"SELECT b.*, bm25({fts}) AS _bm25 "
                    f"FROM {fts} f JOIN {tbl} b ON b.rowid = f.rowid "
                    f"WHERE {fts} MATCH ? "
                    f"ORDER BY _bm25 LIMIT ?",
                    (fts_q, int(limit)),
                )
            else:
                rows = self.fetchall(
                    f"SELECT rowid, *, bm25({fts}) AS _bm25 "
                    f"FROM {fts} WHERE {fts} MATCH ? "
                    f"ORDER BY _bm25 LIMIT ?",
                    (fts_q, int(limit)),
                )
            return [row_to_dict(r, vector_cols=vector_cols) for r in rows]
        except sqlite3.OperationalError as exc:
            logger.debug("FTS5 search failed on %s for %r: %s", fts, query[:80], exc)
            return []

    def get_table_vector_dim(
        self, table: str, vector_col: str = "vector"
    ) -> Optional[int]:
        """Inspect a table's stored vector dimension from data or schema."""
        tbl = validate_ident(table)
        vec_col = validate_ident(vector_col)
        if not self.table_exists(tbl):
            return None
        dim_col = f"{vec_col}_dim"
        cols = self.table_columns(tbl)
        row = self.fetchone(
            f"SELECT length({vec_col}) AS blen FROM {tbl} "
            f"WHERE {vec_col} IS NOT NULL AND length({vec_col}) > 0 LIMIT 1"
        )
        if row and row["blen"] and int(row["blen"]) % 4 == 0:
            return int(row["blen"]) // 4
        if dim_col in cols:
            row = self.fetchone(
                f"SELECT {dim_col} AS dim FROM {tbl} "
                f"WHERE {dim_col} IS NOT NULL AND {dim_col} > 0 LIMIT 1"
            )
            if row and row["dim"]:
                return int(row["dim"])
            for info in self.fetchall(f"PRAGMA table_info({tbl})"):
                if str(info["name"]) == dim_col and info["dflt_value"] is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        default_dim = int(str(info["dflt_value"]).strip().strip("'\""))
                        if default_dim > 0:
                            return default_dim
        return None

    def vector_search(
        self,
        table: str,
        query_vector: Sequence[float],
        *,
        vector_col: str = "vector",
        where_sql: str = "",
        params: Sequence[Any] = (),
        limit: int = 5,
        vector_cols: Sequence[str] = ("vector", "bge_vector", "gemma_vector"),
        bool_cols: Sequence[str] = (),
    ) -> List[Dict[str, Any]]:
        """Exact cosine distance search over float32 BLOB column using numpy.

        Returns rows ordered ascending by ``_distance = 1.0 - cos_sim``
        (range ``[0.0, 2.0]``, lower is better — matching LanceDB polarity).
        Zero-norm row vectors or query vectors produce ``cos_sim = 0.0``
        (``_distance = 1.0``) without NaN or divide-by-zero warnings.
        """
        if limit <= 0 or query_vector is None:
            return []
        q = np.asarray(query_vector, dtype="<f4").reshape(-1)
        if q.size == 0:
            return []
        if not np.all(np.isfinite(q)):
            q = np.nan_to_num(q, nan=0.0, posinf=0.0, neginf=0.0)

        tbl = validate_ident(table)
        vec_col = validate_ident(vector_col)
        if not self.table_exists(tbl):
            return []

        expected_bytes = int(q.size) * 4
        sql = f"SELECT rowid AS _rowid, {vec_col} AS _vec_blob FROM {tbl}"
        clauses: List[str] = [f"{vec_col} IS NOT NULL", f"length({vec_col}) = ?"]
        query_params: List[Any] = [expected_bytes]
        if where_sql:
            clauses.append(f"({where_sql})")
            query_params.extend(params)
        sql += " WHERE " + " AND ".join(clauses)

        raw_rows = self.fetchall(sql, query_params)
        if not raw_rows:
            return []

        n = len(raw_rows)
        rowids = np.empty(n, dtype=np.int64)
        matrix = np.empty((n, q.size), dtype=np.float32)
        for i, r in enumerate(raw_rows):
            rowids[i] = int(r["_rowid"])
            matrix[i] = np.frombuffer(bytes(r["_vec_blob"]), dtype="<f4")

        # Guard against NaN/Inf in stored vectors
        if not np.all(np.isfinite(matrix)):
            matrix = np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0)

        # Mandatory zero-vector guard: live DB contains zero-vectors in
        # aja_tasks and core_plans.
        norms = np.linalg.norm(matrix, axis=1)
        safe_norms = np.where(norms > 0, norms, 1.0)
        q_norm = float(np.linalg.norm(q))

        if q_norm > 0.0:
            cos_sim = (matrix @ q) / (safe_norms * q_norm)
            cos_sim = np.where(norms > 0, cos_sim, 0.0)
        else:
            cos_sim = np.zeros(n, dtype=np.float32)

        cos_sim = np.clip(cos_sim, -1.0, 1.0)
        distances = 1.0 - cos_sim

        k = min(int(limit), n)
        if k < n:
            top_idx = np.argpartition(distances, k - 1)[:k]
            top_idx = top_idx[np.argsort(distances[top_idx], kind="stable")]
        else:
            top_idx = np.argsort(distances, kind="stable")

        chosen_rowids = [int(rowids[i]) for i in top_idx]
        dist_map = {int(rowids[i]): float(distances[i]) for i in top_idx}

        placeholders = ", ".join("?" for _ in chosen_rowids)
        full_rows = self.fetchall(
            f"SELECT rowid AS _rowid, * FROM {tbl} WHERE rowid IN ({placeholders})",
            chosen_rowids,
        )
        by_id: Dict[int, Dict[str, Any]] = {}
        for r in full_rows:
            rid = int(r["_rowid"])
            d = row_to_dict(r, vector_cols=vector_cols, bool_cols=bool_cols)
            d.pop("_rowid", None)
            d["_distance"] = dist_map[rid]
            by_id[rid] = d

        return [by_id[rid] for rid in chosen_rowids if rid in by_id]

    def maintenance(self) -> Dict[str, Any]:
        """Run non-blocking WAL checkpoint and SQLite query-planner optimize."""
        result: Dict[str, Any] = {"journal_mode": self._journal_mode}
        with self._lock:
            if self._journal_mode == "wal":
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);").fetchone()
                if row is not None:
                    result["wal_busy"] = int(row[0])
                    result["wal_log_pages"] = int(row[1])
                    result["wal_checkpointed_pages"] = int(row[2])
            self._conn.execute("PRAGMA optimize;")
        return result

    def checkpoint_truncate(self) -> None:
        """Flush and truncate WAL file to zero bytes (used after migration/bulk load)."""
        with self._lock:
            if self._journal_mode == "wal":
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    def integrity_check(self) -> str:
        """Run ``PRAGMA integrity_check;`` and return the result string."""
        row = self.fetchone("PRAGMA integrity_check;")
        return str(row[0]) if row else "unknown"

    def get_metrics(self) -> Dict[str, Any]:
        """Return lightweight SQLite storage metrics for status/bridge endpoints."""
        db_size_bytes = 0
        wal_pages: Optional[int] = None
        if self.uri != ":memory:":
            db_file = Path(self.uri)
            if db_file.exists():
                with contextlib.suppress(OSError):
                    db_size_bytes = int(db_file.stat().st_size)
            wal_file = Path(f"{self.uri}-wal")
            if wal_file.exists():
                with contextlib.suppress(OSError):
                    page_row = self.fetchone("PRAGMA page_size;")
                    page_size = int(page_row[0]) if page_row and page_row[0] else 4096
                    wal_bytes = int(wal_file.stat().st_size)
                    # WAL header is 32 bytes; each frame is 24 + page_size bytes.
                    if wal_bytes > 32:
                        wal_pages = (wal_bytes - 32) // (24 + page_size)
                    else:
                        wal_pages = 0
            elif self._journal_mode == "wal":
                wal_pages = 0
        return {
            "db_size_bytes": db_size_bytes,
            "sqlite_wal_pages": wal_pages,
            "journal_mode": self._journal_mode,
        }

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            if not self._closed:
                self._closed = True
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()


def init_all_schemas(store: SQLiteStore) -> None:
    """Create all canonical AJA tables, indexes, and FTS5 triggers idempotently."""
    for table_name in SCHEMA_DEFINITIONS:
        store.ensure_table(table_name)


# ── Connection Factory Internals ─────────────────────────────────────────────

_CONNECTION_CACHE: Dict[str, SQLiteStore] = {}
_CONNECTION_LOCK = threading.RLock()


def resolve_db_path(
    db_path: Optional[Union[str, Path]] = None,
) -> Tuple[str, Union[Path, str]]:
    """Resolve DB path and return a Windows case-normalized cache key."""
    if db_path is None:
        target: Union[Path, str] = (
            Path(_aja_config.DATA_DIR) / DEFAULT_DB_FILENAME
        ).resolve()
        return os.path.normcase(str(target)), target

    if str(db_path) == ":memory:":
        return ":memory:", ":memory:"

    candidate = Path(db_path).resolve()
    if candidate.is_dir():
        candidate = candidate / DEFAULT_DB_FILENAME
    return os.path.normcase(str(candidate)), candidate


def get_sqlite_store(db_path: Optional[Union[str, Path]] = None) -> SQLiteStore:
    """Thread-safe singleton factory for ``SQLiteStore`` instances."""
    key, target = resolve_db_path(db_path)

    # Note: never cache shared :memory: handles across unrelated callers.
    if key == ":memory:":
        return SQLiteStore(":memory:")

    store = _CONNECTION_CACHE.get(key)
    if store is not None and not store._closed:
        return store

    with _CONNECTION_LOCK:
        store = _CONNECTION_CACHE.get(key)
        if store is None or store._closed:
            store = SQLiteStore(target)
            _CONNECTION_CACHE[key] = store
        return store


def close_sqlite_store(db_path: Union[str, Path]) -> None:
    """Close and evict a specific cached ``SQLiteStore`` by path."""
    key, _ = resolve_db_path(db_path)
    with _CONNECTION_LOCK:
        store = _CONNECTION_CACHE.pop(key, None)
    if store is not None:
        store.close()


def reset_sqlite_connections() -> None:
    """Close and clear all cached ``SQLiteStore`` connections (test isolation)."""
    with _CONNECTION_LOCK:
        stores = list(_CONNECTION_CACHE.values())
        _CONNECTION_CACHE.clear()
    for store in stores:
        store.close()
