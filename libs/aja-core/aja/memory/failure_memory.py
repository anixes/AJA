"""
libs/aja-core/aja/memory/failure_memory.py
=========================================
CoALA Failure Memory backed by persistent LanceDB tables (core_failures).
Tracks failure patterns, error signatures, root causes, and suggested mitigations
to prevent repetitive failure cycles and bias plan generation away from broken paths.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import pyarrow as pa
from aja.memory.manager import get_lancedb_connection, list_tables_defensive

logger = logging.getLogger(__name__)

try:
    from aja.embeddings.service import EmbeddingService, get_embedding_service
except ImportError:
    EmbeddingService = None
    get_embedding_service = None

try:
    from aja.embeddings.similarity import cosine_similarity
except ImportError:
    def cosine_similarity(v1, v2):
        dot = sum(a * b for a, b in zip(v1, v2, strict=True))
        norm1 = math.sqrt(sum(a * a for a in v1))
        norm2 = math.sqrt(sum(b * b for b in v2))
        return dot / (norm1 * norm2) if norm1 > 0 and norm2 > 0 else 0.0


def _compute_failure_signature(error_type: str, error_message: str) -> str:
    """Compute deterministic hash signature from normalized error components."""
    msg = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", str(error_message))
    msg = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", msg)
    msg = re.sub(r"line \d+", "line N", msg)
    msg = re.sub(r"[a-zA-Z]:\\[^\s:]+", "<PATH>", msg)
    msg = re.sub(r"/(?:usr|home|Users|var|tmp)/[^\s:]+", "<PATH>", msg)
    norm_msg = re.sub(r"\s+", " ", msg).strip().lower()
    raw = f"{error_type.strip().lower()}:{norm_msg}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _derive_suggested_mitigation(error_type: str, error_message: str) -> str:
    """Derive standard mitigation recommendation based on categorized root cause."""
    error_lower = f"{error_type} {error_message}".lower()
    if "timeout" in error_lower:
        return "Increase timeout duration, reduce batch size, or check for hanging child processes."
    if "permission" in error_lower or "auth" in error_lower or "access is denied" in error_lower:
        return "Verify execution privileges, API keys, file permissions, or token expiration."
    if "not found" in error_lower or "filenotfound" in error_lower:
        return "Verify target file/resource existence and path normalization before execution."
    if "connection" in error_lower or "socket" in error_lower:
        return "Check network connectivity, host resolution, or retry with exponential backoff."
    return f"Review error diagnostic and inspect failing inputs: {str(error_message)[:100]}"


class FailureMemory:
    """
    Persistent CoALA Failure Memory.
    Captures failure patterns, computes error signatures, and allows semantic search
    and plan penalty evaluation over persistent LanceDB table 'core_failures'.
    """

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[Any] = None,
    ):
        self.records: List[Dict[str, Any]] = []

        if db is not None:
            self.db = db
        else:
            self.db = get_lancedb_connection(db_path)

        self.table_name = "core_failures"
        self._embedding_service_instance = None
        try:
            if get_embedding_service is not None:
                self._embedding_service_instance = get_embedding_service()
            elif EmbeddingService is not None:
                self._embedding_service_instance = EmbeddingService()
        except Exception:
            self._embedding_service_instance = None

        self._init_table()

    @property
    def embedding_service(self):
        if self._embedding_service_instance is None:
            try:
                if get_embedding_service is not None:
                    self._embedding_service_instance = get_embedding_service()
                elif EmbeddingService is not None:
                    self._embedding_service_instance = EmbeddingService()
            except Exception:
                pass
        return self._embedding_service_instance

    @embedding_service.setter
    def embedding_service(self, value):
        self._embedding_service_instance = value

    def _get_dimension(self) -> int:
        if self.embedding_service and hasattr(self.embedding_service, "get_dimension"):
            try:
                return int(self.embedding_service.get_dimension())
            except Exception:
                pass
        return 384

    def _init_table(self):
        existing = list_tables_defensive(self.db)
        if self.table_name not in existing:
            dim = self._get_dimension()
            schema = pa.schema(
                [
                    ("failure_id", pa.string()),
                    ("failure_pattern", pa.string()),
                    ("error_signature", pa.string()),
                    ("root_cause", pa.string()),
                    ("suggested_mitigation", pa.string()),
                    ("timestamp", pa.float64()),
                    ("created_at", pa.string()),
                    ("goal", pa.string()),
                    ("failed_node", pa.string()),
                    ("error_type", pa.string()),
                    ("error_message", pa.string()),
                    ("state_json", pa.string()),
                    ("plan_json", pa.string()),
                    ("vector", pa.list_(pa.float32(), dim)),
                ]
            )
            self.db.create_table(self.table_name, schema=schema)

    def _classify(self, error: Any) -> str:
        error_lower = str(error).lower()
        if "timeout" in error_lower:
            return "TIMEOUT"
        if "permission" in error_lower or "access is denied" in error_lower:
            return "AUTH_ERROR"
        if "not found" in error_lower:
            return "NOT_FOUND"
        return "UNKNOWN_ERROR"

    def update(
        self,
        goal: str,
        failed_node: str,
        error: Any,
        system_state: Dict,
        plan: Any,
        suggested_mitigation: str = "",
    ) -> str:
        error_msg = str(error)
        error_type = self._classify(error)
        sig = _compute_failure_signature(error_type, error_msg)
        mitigation = suggested_mitigation or _derive_suggested_mitigation(error_type, error_msg)
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        fail_id = f"fail_{uuid.uuid4().hex[:12]}"

        plan_str = ""
        if plan is not None:
            if hasattr(plan, "to_dict"):
                try:
                    plan_str = json.dumps(plan.to_dict())
                except Exception:
                    plan_str = str(plan.to_dict())
            elif isinstance(plan, (dict, list)):
                plan_str = json.dumps(plan)
            else:
                plan_str = str(plan)

        plan_emb = None
        if self.embedding_service:
            try:
                embed_text = plan_str if plan_str else f"{goal} {error_type} {error_msg}"
                plan_emb = self.embedding_service.embed(embed_text)
            except Exception:
                plan_emb = None

        dim = self._get_dimension()
        vector = plan_emb if (plan_emb and len(plan_emb) == dim) else [0.0] * dim

        record = {
            "failure_id": fail_id,
            "failure_pattern": goal,
            "error_signature": sig,
            "root_cause": error_type,
            "suggested_mitigation": mitigation,
            "timestamp": now_ts,
            "created_at": now_iso,
            "goal": goal,
            "failed_node": str(failed_node),
            "error_type": error_type,
            "error_message": error_msg,
            "state": system_state if isinstance(system_state, dict) else {},
            "plan_embedding": plan_emb,
        }
        self.records.append(record)

        try:
            self._init_table()
            table = self.db.open_table(self.table_name)
            arrow_row = [
                {
                    "failure_id": fail_id,
                    "failure_pattern": goal,
                    "error_signature": sig,
                    "root_cause": error_type,
                    "suggested_mitigation": mitigation,
                    "timestamp": float(now_ts),
                    "created_at": now_iso,
                    "goal": goal,
                    "failed_node": str(failed_node),
                    "error_type": error_type,
                    "error_message": error_msg,
                    "state_json": json.dumps(system_state if isinstance(system_state, dict) else {}),
                    "plan_json": plan_str,
                    "vector": vector,
                }
            ]
            table.add(arrow_row)
        except Exception as exc:
            logger.debug("[FailureMemory] Failed writing failure to LanceDB: %s", exc)

        return fail_id

    def find_matching_failures(
        self,
        query: str,
        limit: int = 3,
        error_type: Optional[str] = None,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        existing = list_tables_defensive(self.db)
        if self.table_name not in existing:
            return self._find_in_memory(query, limit, error_type)

        try:
            table = self.db.open_table(self.table_name)
            count = table.count_rows() if hasattr(table, "count_rows") else len(table)
            if count == 0:
                return self._find_in_memory(query, limit, error_type)
        except Exception:
            return self._find_in_memory(query, limit, error_type)

        query_emb = None
        dim = self._get_dimension()
        if self.embedding_service:
            try:
                query_emb = self.embedding_service.embed(query)
            except Exception:
                query_emb = None

        try:
            if query_emb and len(query_emb) == dim:
                search_builder = table.search(query_emb)
            else:
                search_builder = table.search()

            filters = []
            if error_type:
                filters.append(f"error_type = '{error_type}'")
            if filter_str:
                filters.append(f"({filter_str})")

            if filters:
                search_builder = search_builder.where(" AND ".join(filters))

            candidates = search_builder.limit(limit).to_arrow().to_pylist()
            results = []
            for row in candidates:
                results.append(
                    {
                        "failure_id": row.get("failure_id"),
                        "failure_pattern": row.get("failure_pattern") or row.get("goal"),
                        "goal": row.get("goal") or row.get("failure_pattern"),
                        "error_signature": row.get("error_signature"),
                        "root_cause": row.get("root_cause") or row.get("error_type"),
                        "error_type": row.get("error_type") or row.get("root_cause"),
                        "suggested_mitigation": row.get("suggested_mitigation"),
                        "failed_node": row.get("failed_node"),
                        "error_message": row.get("error_message"),
                        "timestamp": float(row.get("timestamp") or 0.0),
                        "created_at": row.get("created_at") or "",
                        "state": json.loads(row.get("state_json") or "{}"),
                        "score": float(row.get("_distance", 0.0)),
                    }
                )
            return results
        except Exception as exc:
            logger.debug("[FailureMemory] LanceDB search failed: %s", exc)
            return self._find_in_memory(query, limit, error_type)

    def _find_in_memory(
        self, query: str, limit: int = 3, error_type: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        results = []
        q_lower = query.lower()
        for r in self.records:
            if error_type and r.get("error_type") != error_type:
                continue
            if (
                q_lower in r.get("failure_pattern", "").lower()
                or q_lower in r.get("error_message", "").lower()
                or q_lower in r.get("error_type", "").lower()
            ):
                results.append(r)
        return results[:limit]

    def search(
        self, query: str, limit: int = 3, filter_str: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        return self.find_matching_failures(query=query, limit=limit, filter_str=filter_str)

    def similarity_to_failed_plans(self, plan: Any) -> float:
        if self.records:
            try:
                if self.embedding_service:
                    plan_str = json.dumps(plan.to_dict() if hasattr(plan, "to_dict") else str(plan))
                    plan_emb = self.embedding_service.embed(plan_str)
                    sims = [
                        cosine_similarity(plan_emb, r["plan_embedding"])
                        for r in self.records
                        if r.get("plan_embedding")
                    ]
                    if sims:
                        return max(sims)
            except Exception:
                pass

        try:
            if self.table_name in list_tables_defensive(self.db):
                table = self.db.open_table(self.table_name)
                count = table.count_rows() if hasattr(table, "count_rows") else len(table)
                if count > 0 and self.embedding_service:
                    plan_str = json.dumps(plan.to_dict() if hasattr(plan, "to_dict") else str(plan))
                    plan_emb = self.embedding_service.embed(plan_str)
                    if plan_emb:
                        hits = table.search(plan_emb).limit(5).to_arrow().to_pylist()
                        sims = []
                        for h in hits:
                            h_vec = h.get("vector")
                            if h_vec and len(h_vec) == len(plan_emb):
                                sims.append(cosine_similarity(plan_emb, h_vec))
                        if sims:
                            return max(sims)
        except Exception:
            pass

        return 0.0

    def cluster_failures_by_embedding(self):
        records = self.records
        if not records and self.table_name in list_tables_defensive(self.db):
            self.sync_from_db()
            records = self.records
        clusters = {}
        for idx, rec in enumerate(records):
            if rec.get("plan_embedding"):
                clusters.setdefault(rec.get("error_type", "UNKNOWN"), []).append(idx)
        return clusters

    def analyze_failures(self):
        records = self.records
        if not records and self.table_name in list_tables_defensive(self.db):
            self.sync_from_db()
            records = self.records
        types = {}
        for r in records:
            t = r.get("error_type") or r.get("root_cause") or "UNKNOWN_ERROR"
            types[t] = types.get(t, 0) + 1
        return {
            "top_failure_types": types,
            "most_failed_modes": {},
            "common_state_issues": {},
        }

    def count(self) -> int:
        try:
            if self.table_name in list_tables_defensive(self.db):
                table = self.db.open_table(self.table_name)
                return int(table.count_rows() if hasattr(table, "count_rows") else len(table))
        except Exception:
            pass
        return len(self.records)

    def sync_from_db(self) -> int:
        try:
            if self.table_name in list_tables_defensive(self.db):
                table = self.db.open_table(self.table_name)
                rows = table.to_arrow().to_pylist()
                self.records = [
                    {
                        "failure_id": r.get("failure_id"),
                        "failure_pattern": r.get("failure_pattern"),
                        "goal": r.get("goal"),
                        "failed_node": r.get("failed_node"),
                        "error_type": r.get("error_type"),
                        "root_cause": r.get("root_cause"),
                        "suggested_mitigation": r.get("suggested_mitigation"),
                        "state": json.loads(r.get("state_json") or "{}"),
                        "plan_embedding": r.get("vector"),
                        "timestamp": float(r.get("timestamp") or 0.0),
                        "created_at": r.get("created_at") or "",
                    }
                    for r in rows
                ]
                return len(self.records)
        except Exception as exc:
            logger.debug("[FailureMemory] Sync failed: %s", exc)
        return 0

    def clear(self) -> None:
        self.records.clear()
        try:
            if self.table_name in list_tables_defensive(self.db):
                self.db.drop_table(self.table_name)
                self._init_table()
        except Exception as exc:
            logger.debug("[FailureMemory] Clear table failed: %s", exc)


class _LazyFailureMemory:
    """Defer LanceDB connection/table creation until first attribute access."""

    def __init__(self) -> None:
        object.__setattr__(self, "_instance", None)

    def _get(self) -> FailureMemory:
        inst = object.__getattribute__(self, "_instance")
        if inst is None:
            inst = FailureMemory()
            object.__setattr__(self, "_instance", inst)
        return inst

    def __getattr__(self, name: str):
        return getattr(self._get(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._get(), name, value)

    def __repr__(self) -> str:
        inst = object.__getattribute__(self, "_instance")
        return repr(inst) if inst is not None else "<LazyFailureMemory (uninitialized)>"


failure_memory = _LazyFailureMemory()
