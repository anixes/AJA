import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from aja.memory.sqlite_store import (
    DEFAULT_VECTOR_DIM,
    encode_vector,
    get_sqlite_store,
    resolve_db_path,
    row_to_dict,
    vector_length,
)

logger = logging.getLogger(__name__)

# Reserved tag prefix used inside tags_json to record embedding provenance.
EMBEDDING_MODEL_TAG_PREFIX = "embedding_model:"
EMBEDDING_MODEL_NONE = EMBEDDING_MODEL_TAG_PREFIX + "none"

_SKILL_ALLOWED_UPDATE_COLS = frozenset(
    {
        "family_id",
        "version",
        "name",
        "description",
        "input_pattern",
        "tags_json",
        "tool_sequence_json",
        "risk_level",
        "success_count",
        "confidence_score",
        "updated_at",
        "vector",
        "vector_dim",
    }
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat() + "Z"


def _embed_or_zero(text: str) -> tuple[list[float], str]:
    """Embed ``text`` via the shared embedding service, falling back to zero vector."""
    if not (text or "").strip():
        return [0.0] * DEFAULT_VECTOR_DIM, "none"
    try:
        from aja.embeddings.service import get_embedding_service

        service = get_embedding_service()
        vector = service.embed(text)
        return vector, service.get_model_name()
    except Exception as exc:
        logger.warning(
            "Embedding backend unavailable; storing tagged zero vector for skill '%s': %s",
            text[:80],
            exc,
        )
        return [0.0] * DEFAULT_VECTOR_DIM, "none"


def _is_unembedded_row(row: dict[str, Any]) -> bool:
    """True when the row's vector is a tagged placeholder (never embedded)."""
    try:
        tags = json.loads(row.get("tags_json") or "[]")
    except (ValueError, TypeError):
        return False
    if not isinstance(tags, list):
        return False
    return any(str(t) == EMBEDDING_MODEL_NONE for t in tags)


class SkillStore:
    """Persistent Skill Store backed by SQLite (``aja_skills`` + ``aja_skill_sources``)."""

    def __init__(self, db_path: Optional[Path | str] = None):
        _, target = resolve_db_path(db_path)
        self.db_path = target
        self.db = get_sqlite_store(self.db_path)
        self._init_tables()

    def _init_tables(self) -> None:
        self.db.ensure_table("aja_skills")
        self.db.ensure_table("aja_skill_sources")

    def save_skill(self, data: Dict[str, Any]) -> str:
        sk_id = data.get("skill_id") or uuid.uuid4().hex
        now = utc_now()

        tags = list(data.get("tags", []))
        text = " ".join(
            part
            for part in (data.get("name", ""), data.get("description", ""))
            if part
        )
        vector, model_name = _embed_or_zero(text)
        tags.append(EMBEDDING_MODEL_TAG_PREFIX + model_name)

        self.db.execute(
            """
            INSERT INTO aja_skills (
                skill_id, family_id, version, name, description, input_pattern,
                tags_json, tool_sequence_json, risk_level, success_count,
                confidence_score, created_at, updated_at, vector, vector_dim
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sk_id,
                data.get("family_id", sk_id),
                int(data.get("version", 1)),
                data.get("name", "Unnamed Skill"),
                data.get("description", ""),
                data.get("input_pattern", ""),
                json.dumps(tags),
                json.dumps(data.get("tool_sequence", [])),
                data.get("risk_level", "LOW"),
                1,
                1.0,
                now,
                now,
                encode_vector(vector),
                vector_length(vector),
            ),
        )
        return sk_id

    def update_skill(self, skill_id: str, updates: Dict[str, Any]) -> None:
        db_updates = updates.copy()
        if "tags" in db_updates:
            db_updates["tags_json"] = json.dumps(db_updates.pop("tags"))
        if "tool_sequence" in db_updates:
            db_updates["tool_sequence_json"] = json.dumps(
                db_updates.pop("tool_sequence")
            )
        if "vector" in db_updates:
            vec = db_updates["vector"]
            db_updates["vector"] = encode_vector(vec)
            db_updates["vector_dim"] = vector_length(vec)

        db_updates["updated_at"] = utc_now()
        filtered = {k: v for k, v in db_updates.items() if k in _SKILL_ALLOWED_UPDATE_COLS}
        if not filtered:
            return
        set_sql = ", ".join(f"{col} = ?" for col in filtered)
        params = list(filtered.values()) + [skill_id]
        self.db.execute(
            f"UPDATE aja_skills SET {set_sql} WHERE skill_id = ?",
            params,
        )

    def delete_skill(self, skill_id: str) -> None:
        self.db.execute("DELETE FROM aja_skills WHERE skill_id = ?", (skill_id,))

    def search_skills(self, query_text: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Semantic search for skills using numpy float32 cosine distance."""
        from aja.memory.territory import get_text_embedding

        query_vector = get_text_embedding(query_text)
        results = self.db.vector_search(
            "aja_skills",
            query_vector,
            vector_col="vector",
            limit=limit,
        )
        return [row for row in results if not _is_unembedded_row(row)]

    def get_skill(self, skill_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            "SELECT * FROM aja_skills WHERE skill_id = ? LIMIT 1",
            (skill_id,),
        )
        return row_to_dict(row, vector_cols=("vector",)) if row else None

    def list_skills(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM aja_skills LIMIT ?",
            (int(limit),),
        )
        return [row_to_dict(r, vector_cols=("vector",)) for r in rows]


def update_skill_metrics(skill_id: str, success: bool) -> None:
    """Fold an execution outcome into the skill's track record."""
    store = SkillStore()
    skill = store.get_skill(skill_id)
    if not skill:
        return
    total = int(skill.get("success_count") or 0) + (1 if success else 0)
    updates = {
        "success_count": total,
        "confidence_score": (
            1.0
            if success
            else max(0.0, float(skill.get("confidence_score") or 1.0) - 0.05)
        ),
        "updated_at": utc_now(),
    }
    store.update_skill(skill_id, updates)


# ---------------------------------------------------------------------------
# Recommendation + normalization (store-row → execute_skill() contract)
# ---------------------------------------------------------------------------

STALE_AFTER_DAYS = 30


def _is_stale_row(row: Dict[str, Any], stale_after_days: int = STALE_AFTER_DAYS) -> bool:
    updated_at = row.get("updated_at")
    if not updated_at:
        return False
    try:
        ts = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        age_days = (datetime.now(timezone.utc) - ts).days
        return age_days >= stale_after_days
    except (ValueError, TypeError):
        return False


def normalize_skill_row(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        tool_sequence = json.loads(row.get("tool_sequence_json") or "[]")
        if not isinstance(tool_sequence, list):
            tool_sequence = []
    except (ValueError, TypeError):
        tool_sequence = []
    try:
        tags = json.loads(row.get("tags_json") or "[]")
        if not isinstance(tags, list):
            tags = []
    except (ValueError, TypeError):
        tags = []

    normalized = dict(row)
    normalized["id"] = row.get("skill_id") or row.get("id") or "unknown"
    normalized["tool_sequence"] = tool_sequence
    normalized["tags"] = tags
    return normalized


def recommend_skill(
    query_text: str,
    min_confidence: float = 0.0,
    include_stale: bool = False,
) -> Optional[Dict[str, Any]]:
    try:
        store = SkillStore()
        candidates = store.search_skills(query_text, limit=25)
    except Exception as exc:
        logger.warning("recommend_skill() search failed: %s", exc)
        return None

    for row in candidates:
        try:
            confidence = float(row.get("confidence_score") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < min_confidence:
            continue
        if not include_stale and _is_stale_row(row):
            continue
        return normalize_skill_row(row)
    return None
