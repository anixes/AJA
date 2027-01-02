"""
libs/aja-core/aja/memory/experience_store.py
============================================
CoALA Episodic Experience Store backed by persistent SQLite table (core_experiences).
Preserves goal trajectories, action sequences, outcomes, rewards, and reflections
with temporal decay scoring and embedding model verification.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from aja.memory.manager import list_tables_defensive
from aja.memory.sqlite_store import (
    DEFAULT_VECTOR_DIM,
    SQLiteStore,
    encode_vector,
    get_sqlite_store,
    row_to_dict,
    vector_length,
)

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


class Experience:
    """Represents a discrete task execution experience."""

    def __init__(self, goal: str, plan: Any, result: Any, metrics: Any, timestamp: float):
        self.goal = goal
        self.plan = plan
        self.result = result
        self.metrics = metrics
        self.timestamp = timestamp


class ExperienceStore:
    """Persistent CoALA Experience Store backed by SQLite table ``core_experiences``."""

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[SQLiteStore] = None,
    ):
        self.store: List[Dict[str, Any]] = []
        self.learning_enabled: bool = True

        if db is not None:
            self.db = db
        else:
            self.db = get_sqlite_store(db_path)

        self.table_name = "core_experiences"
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
        return DEFAULT_VECTOR_DIM

    def _init_table(self) -> None:
        self.db.ensure_table(self.table_name)

    def save(
        self,
        goal: str,
        plan: Any,
        result: Any,
        metrics: Any,
        reward: Optional[float] = None,
        reflection: Optional[str] = None,
    ) -> str:
        if not self.learning_enabled:
            return ""

        exp_timestamp = time.time()
        success = (
            getattr(result, "success", False)
            if not isinstance(result, dict)
            else result.get("success", False)
        )
        error = (
            getattr(result, "error", "")
            if not isinstance(result, dict)
            else result.get("error", "")
        )
        latency = (
            getattr(metrics, "latency", 0.0)
            if not isinstance(metrics, dict)
            else metrics.get("latency", 0.0)
        )

        if hasattr(plan, "to_dict"):
            try:
                plan_str = json.dumps(plan.to_dict())
            except Exception:
                plan_str = str(plan.to_dict())
        elif isinstance(plan, (dict, list)):
            plan_str = json.dumps(plan)
        else:
            plan_str = str(plan)

        goal_emb = None
        active_model = "mock-bag-of-words"
        if self.embedding_service:
            try:
                goal_emb = self.embedding_service.embed(goal)
                active_model = self.embedding_service.get_model_name()
            except Exception:
                goal_emb = None

        dim = self._get_dimension()
        vector = goal_emb if (goal_emb is not None and len(goal_emb) == dim) else [0.0] * dim

        if reward is None:
            reward = 1.0 if success else 0.0
            if latency > 10.0:
                reward = max(0.0, reward - 0.2)

        eff_reflection = reflection or error or (
            "Task completed successfully" if success else "Task failed"
        )
        outcome = "SUCCESS" if success else "FAILED"
        now_iso = datetime.now(timezone.utc).isoformat()
        exp_id = f"exp_{uuid.uuid4().hex[:12]}"

        record = {
            "experience_id": exp_id,
            "goal": goal,
            "objective": goal,
            "goal_embedding": goal_emb,
            "embedding_model": active_model,
            "plan_structure": plan_str,
            "action_sequence": plan_str,
            "outcome": outcome,
            "success": bool(success),
            "reward": float(reward),
            "reflection": eff_reflection,
            "latency": float(latency),
            "fail_reason": error,
            "timestamp": exp_timestamp,
            "created_at": now_iso,
        }
        self.store.append(record)

        try:
            self._init_table()
            meta_json = json.dumps(
                {
                    "latency": latency,
                    "fail_reason": error,
                    "plan_type": type(plan).__name__,
                    "metrics": metrics if isinstance(metrics, dict) else {},
                }
            )
            self.db.execute(
                """
                INSERT INTO core_experiences (
                    experience_id, goal, action_sequence, outcome, success,
                    reward, reflection, timestamp, created_at, embedding_model,
                    metadata_json, vector, vector_dim
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp_id,
                    goal,
                    plan_str,
                    outcome,
                    int(bool(success)),
                    float(reward),
                    eff_reflection,
                    float(exp_timestamp),
                    now_iso,
                    active_model,
                    meta_json,
                    encode_vector(vector),
                    vector_length(vector),
                ),
            )
        except Exception as exc:
            logger.warning("[ExperienceStore] Failed persisting to SQLite: %s", exc)

        self._check_stability()
        return exp_id

    @staticmethod
    def _parse_metadata_json(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                pass
        return {}

    @staticmethod
    def _has_embedding(vec: Any) -> bool:
        if vec is None:
            return False
        try:
            return len(vec) > 0
        except TypeError:
            return False

    @classmethod
    def _row_to_record(
        cls, row: Dict[str, Any], score: Optional[float] = None
    ) -> Dict[str, Any]:
        meta = cls._parse_metadata_json(row.get("metadata_json"))
        raw_latency = meta.get("latency", 0.0)
        try:
            latency = float(raw_latency) if raw_latency not in (None, "") else 0.0
        except (ValueError, TypeError):
            latency = 0.0
        rec: Dict[str, Any] = {
            "experience_id": row.get("experience_id"),
            "goal": row.get("goal"),
            "objective": row.get("goal"),
            "action_sequence": row.get("action_sequence"),
            "plan_structure": row.get("action_sequence"),
            "outcome": row.get("outcome"),
            "success": bool(row.get("success", False)),
            "reward": float(row.get("reward", 0.0)),
            "reflection": row.get("reflection") or "",
            "latency": latency,
            "fail_reason": meta.get("fail_reason", ""),
            "plan_type": meta.get("plan_type", ""),
            "metrics": meta.get("metrics") if isinstance(meta.get("metrics"), dict) else {},
            "timestamp": float(row.get("timestamp") or 0.0),
            "created_at": row.get("created_at") or "",
            "embedding_model": row.get("embedding_model") or "",
            "goal_embedding": row.get("vector"),
        }
        if score is not None:
            rec["score"] = float(score)
        return rec

    def _check_stability(self) -> None:
        if len(self.store) < 10:
            return
        recent = self.store[-10:]
        success_rate = sum(1 for r in recent if r.get("success", False)) / len(recent)
        if success_rate < 0.4:
            logger.warning(
                "[ExperienceStore] [STABILITY GUARD] Success rate dropped significantly. Disabling learning."
            )
            self.learning_enabled = False

    def retrieve_similar(self, goal: str, top_k: int = 3) -> List[Dict]:
        if not self.learning_enabled or top_k <= 0:
            return []
        if not self.store:
            return self.retrieve_similar_experiences(goal, limit=top_k)

        scored_mem = self._score_memory_candidates(goal)
        db_hits = self.retrieve_similar_experiences(goal, limit=top_k)

        merged: Dict[Any, Tuple[float, Dict[str, Any]]] = {}
        for score, rec in scored_mem:
            key = rec.get("experience_id") or (rec.get("goal"), rec.get("timestamp"))
            existing = merged.get(key)
            if existing is None or score > existing[0]:
                merged[key] = (score, rec)
        for rec in db_hits:
            key = rec.get("experience_id") or (rec.get("goal"), rec.get("timestamp"))
            score = float(rec.get("score", 0.0))
            if key not in merged:
                merged[key] = (score, rec)

        ranked = sorted(merged.values(), key=lambda x: x[0], reverse=True)
        return [rec for _, rec in ranked[:top_k]]

    def _score_memory_candidates(self, goal: str) -> List[Tuple[float, Dict[str, Any]]]:
        if not self.embedding_service or not self.store:
            return []

        goal_emb = self.embedding_service.embed(goal)
        curr_model = self.embedding_service.get_model_name()
        clean_curr = curr_model.replace("fastembed/", "")
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for record in self.store:
            rec_emb = record.get("goal_embedding")
            if self._has_embedding(rec_emb):
                rec_model = record.get("embedding_model", "mock-bag-of-words")
                clean_rec = rec_model.replace("fastembed/", "")
                if clean_rec != clean_curr:
                    logger.warning(
                        "[ExperienceStore] Mismatched embedding model '%s' vs current '%s'. Skipping record.",
                        rec_model,
                        curr_model,
                    )
                    continue

                sim = cosine_similarity(goal_emb, rec_emb)
                elapsed_hours = max(
                    0.0, (time.time() - record.get("timestamp", time.time())) / 3600.0
                )
                decay_factor = math.exp(-0.01 * elapsed_hours)
                decayed_sim = sim * decay_factor
                scored.append((decayed_sim, record))

        scored.sort(key=lambda x: x[0], reverse=True)
        return scored

    def _retrieve_similar_from_memory(self, goal: str, top_k: int = 3) -> List[Dict]:
        return [r for _, r in self._score_memory_candidates(goal)[:top_k]]

    def retrieve_similar_experiences(
        self,
        goal: str,
        limit: int = 3,
        filter_str: Optional[str] = None,
        min_reward: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if not self.learning_enabled:
            return []

        if self.table_name not in list_tables_defensive(self.db):
            return []

        try:
            if self.db.count_rows(self.table_name) == 0:
                return []
        except Exception:
            return []

        goal_emb = None
        curr_model = "unknown"
        if self.embedding_service:
            try:
                goal_emb = self.embedding_service.embed(goal)
                curr_model = self.embedding_service.get_model_name()
            except Exception:
                goal_emb = None

        dim = self._get_dimension()
        try:
            clauses: List[str] = []
            params: List[Any] = []
            if filter_str:
                clauses.append(f"({filter_str})")
            if min_reward is not None:
                clauses.append("reward >= ?")
                params.append(float(min_reward))
            where_sql = " AND ".join(clauses)

            if self._has_embedding(goal_emb) and len(goal_emb) == dim:
                candidates = self.db.vector_search(
                    self.table_name,
                    goal_emb,
                    vector_col="vector",
                    where_sql=where_sql,
                    params=params,
                    limit=limit * 3,
                    bool_cols=("success",),
                )
            else:
                sql = f"SELECT * FROM {self.table_name}"
                if where_sql:
                    sql += f" WHERE {where_sql}"
                sql += " LIMIT ?"
                rows = self.db.fetchall(sql, params + [int(limit * 3)])
                candidates = [
                    row_to_dict(r, vector_cols=("vector",), bool_cols=("success",))
                    for r in rows
                ]
        except Exception as exc:
            logger.debug("[ExperienceStore] SQLite query failed: %s", exc)
            return []

        scored = []
        for row in candidates:
            rec_model = row.get("embedding_model") or "unknown"
            if curr_model != "unknown" and rec_model != "unknown":
                clean_rec = rec_model.replace("fastembed/", "")
                clean_curr = curr_model.replace("fastembed/", "")
                if clean_rec != clean_curr:
                    continue

            sim = 1.0
            row_vec = row.get("vector")
            if (
                self._has_embedding(goal_emb)
                and self._has_embedding(row_vec)
                and len(row_vec) == len(goal_emb)
            ):
                sim = cosine_similarity(goal_emb, row_vec)
            elif "_distance" in row:
                sim = max(0.0, 1.0 - (row["_distance"] / 2.0))

            ts = row.get("timestamp") or time.time()
            elapsed_hours = max(0.0, (time.time() - ts) / 3600.0)
            decay_factor = math.exp(-0.01 * elapsed_hours)
            decayed_sim = sim * decay_factor

            rec = self._row_to_record({**row, "timestamp": float(ts)}, score=decayed_sim)
            scored.append((decayed_sim, rec))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [r for _s, r in scored[:limit]]

    def search(
        self, query: str, limit: int = 3, filter_str: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        return self.retrieve_similar_experiences(
            goal=query, limit=limit, filter_str=filter_str
        )

    def count(self) -> int:
        try:
            if self.table_name in list_tables_defensive(self.db):
                return self.db.count_rows(self.table_name)
        except Exception:
            pass
        return len(self.store)

    def sync_from_db(self) -> int:
        try:
            if self.table_name in list_tables_defensive(self.db):
                raw_rows = self.db.fetchall(f"SELECT * FROM {self.table_name}")
                existing_ids = {
                    r.get("experience_id")
                    for r in self.store
                    if r.get("experience_id")
                }
                for raw in raw_rows:
                    r = row_to_dict(raw, vector_cols=("vector",), bool_cols=("success",))
                    exp_id = r.get("experience_id")
                    if exp_id and exp_id in existing_ids:
                        continue
                    self.store.append(self._row_to_record(r))
                    if exp_id:
                        existing_ids.add(exp_id)
                return len(self.store)
        except Exception as exc:
            logger.warning("[ExperienceStore] Sync failed: %s", exc)
        return 0

    def clear(self) -> None:
        self.store.clear()
        try:
            if self.db.table_exists(self.table_name):
                self.db.execute(f"DELETE FROM {self.table_name}")
            else:
                self._init_table()
        except Exception as exc:
            logger.debug("[ExperienceStore] Clear table failed: %s", exc)


class _LazyExperienceStore:
    """Defer SQLite connection/table creation until first attribute access."""

    def __init__(self) -> None:
        object.__setattr__(self, "_instance", None)

    def _get(self) -> ExperienceStore:
        inst = object.__getattribute__(self, "_instance")
        if inst is None:
            inst = ExperienceStore()
            object.__setattr__(self, "_instance", inst)
        return inst

    def __getattr__(self, name: str):
        return getattr(self._get(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._get(), name, value)

    def __repr__(self) -> str:
        inst = object.__getattribute__(self, "_instance")
        return repr(inst) if inst is not None else "<LazyExperienceStore (uninitialized)>"


experience_store = _LazyExperienceStore()
