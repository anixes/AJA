import hashlib
import json
import logging
import pyarrow as pa
from datetime import datetime, timezone
from aja.memory.manager import MemoryManager, get_memory_manager

logger = logging.getLogger("agent.decision.feedback")
FEEDBACK_DECAY_DAYS = 30

class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()
_feedback_table_db_key = None

_FEEDBACK_SCHEMA = pa.schema([
    ("objective_hash", pa.string()),
    ("decision_type", pa.string()),
    ("confidence", pa.float32()),
    ("outcome", pa.string()),
    ("task_id", pa.string()),
    ("tags", pa.string()),
    ("original_objective", pa.string()),
    ("created_at", pa.string()),
    ("vector", pa.list_(pa.float32(), 384)),  # For semantic similarity search
])


def _ensure_feedback_table():
    global _feedback_table_db_key
    db = _manager.db
    db_key = (id(db), str(getattr(db, "uri", "")))
    if _feedback_table_db_key == db_key:
        return
    existing = db.list_tables()
    if hasattr(existing, "tables"):
        existing = existing.tables
    if "decision_logs" not in existing:
        db.create_table("decision_logs", schema=_FEEDBACK_SCHEMA)
    _feedback_table_db_key = db_key


def get_objective_hash(objective: str) -> str:
    return hashlib.sha256(objective.strip().lower().encode("utf-8")).hexdigest()


def extract_tags(objective: str) -> str:
    import re
    words = re.findall(r"\b\w+\b", objective.lower())
    stopwords = {"and", "the", "to", "a", "of", "for", "in", "on", "with", "is", "it"}
    return ",".join(w for w in words if len(w) > 3 and w not in stopwords)


def _sql_escape(value: str) -> str:
    return str(value).replace("'", "''")


def log_decision_outcome(
    objective: str,
    decision_type: str,
    confidence: float,
    outcome: str,
    task_id=None,
    error: str = "",
    result: str = "",
):
    try:
        _ensure_feedback_table()
        table = _manager.db.open_table("decision_logs")
        obj_hash = get_objective_hash(objective)
        tags = extract_tags(objective)
        # Real embedding so past-decision retrieval is semantic, not arbitrary.
        try:
            from aja.memory.territory import get_text_embedding

            vector = get_text_embedding(objective)
        except Exception:
            logger.warning("Embedding failed; storing zero-vector", exc_info=True)
            vector = [0.0] * 384
        table.add([{
            "objective_hash": obj_hash,
            "decision_type": decision_type,
            "confidence": float(confidence),
            "outcome": outcome,
            "task_id": str(task_id) if task_id else "",
            "tags": tags,
            "original_objective": objective,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "vector": vector,
        }])
        if outcome == "FAILURE":
            stats = get_feedback_stats(objective)
            if stats.get(decision_type, {}).get("FAILURE", 0) >= 3:
                try:
                    from aja.decision.rules import extract_rule_from_failures
                    err_str = str(error or "")
                    res_str = str(result or "")
                    rule_ctx = {
                        k: v for k, v in (("error", err_str), ("result", res_str)) if v
                    }
                    extract_rule_from_failures(
                        objective,
                        rule_ctx,
                        error=err_str,
                        result=res_str,
                    )
                except Exception:
                    logger.warning("Failed to extract rule", exc_info=True)
    except Exception:
        logger.warning("Failed to log outcome", exc_info=True)


def get_recent_decisions(objective: str, limit: int = 10):
    try:
        _ensure_feedback_table()
        table = _manager.db.open_table("decision_logs")
        obj_hash = _sql_escape(get_objective_hash(objective))
        results = table.search().where(f"objective_hash = '{obj_hash}'").to_list()
        results.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return results[:limit]
    except Exception:
        logger.warning("Failed to retrieve history", exc_info=True)
        return []


def get_similar_decisions(objective: str, limit: int = 10):
    """Semantic similarity via stored 384-dim vectors, with tag-LIKE fallback."""
    try:
        _ensure_feedback_table()
        table = _manager.db.open_table("decision_logs")

        query_vec = None
        try:
            from aja.memory.territory import get_text_embedding
            candidate_vec = get_text_embedding(objective)
            if candidate_vec and any(float(x) != 0.0 for x in candidate_vec):
                query_vec = candidate_vec
        except Exception:
            logger.debug("Query embedding unavailable; falling back to tag matching", exc_info=True)

        if query_vec is not None:
            from aja.embeddings.similarity import cosine_similarity
            all_rows = table.search().to_list()
            scored = []
            for row in all_rows:
                row_vec = row.get("vector")
                if row_vec is None or len(row_vec) != len(query_vec):
                    continue
                if not any(float(x) != 0.0 for x in row_vec):
                    continue
                sim = cosine_similarity(query_vec, row_vec)
                scored.append((sim, row.get("created_at", ""), row))
            if scored:
                scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                seen = set()
                unique = []
                for _, _, row in scored:
                    key = row["objective_hash"]
                    if key not in seen:
                        seen.add(key)
                        unique.append(row)
                return unique[:limit]

        # Fallback: tag-based match with deduplication and recency sort before slicing
        tags = [t for t in extract_tags(objective).split(",") if t]
        results = []
        for tag in tags[:3]:
            rows = table.search().where(f"tags LIKE '%{_sql_escape(tag)}%'").to_list()
            results.extend(rows)
        results.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        seen = set()
        unique = []
        for r in results:
            key = r["objective_hash"]
            if key not in seen:
                seen.add(key)
                unique.append(r)
        return unique[:limit]
    except Exception:
        logger.warning("Failed to get similar decisions", exc_info=True)
        return []


def get_feedback_stats(objective: str, limit: int = 100):
    history = get_recent_decisions(objective, limit=limit)
    stats = {}
    for entry in history:
        dtype = entry["decision_type"]
        if dtype not in stats:
            stats[dtype] = {"SUCCESS": 0, "FAILURE": 0, "FALLBACK": 0}
        stats[dtype][entry.get("outcome", "FAILURE")] = \
            stats[dtype].get(entry.get("outcome", "FAILURE"), 0) + 1
    return stats


def cleanup_old_decisions(ttl_days: int = 30):
    """
    Prune decision logs older than ttl_days to maintain database performance.
    """
    from datetime import timedelta
    try:
        _ensure_feedback_table()
        table = _manager.db.open_table("decision_logs")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
        table.delete(f"created_at < '{_sql_escape(cutoff)}'")
        print(f"[Maintenance] Pruned decision logs older than {cutoff}")
    except Exception as e:
        print(f"[Feedback] Failed to prune decision logs: {e}")
