import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from aja.memory.manager import get_memory_manager
from aja.memory.sqlite_store import (
    DEFAULT_VECTOR_DIM,
    encode_vector,
    row_to_dict,
    vector_length,
)

logger = logging.getLogger("agent.decision.feedback")
FEEDBACK_DECAY_DAYS = 30


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()


def _ensure_feedback_table() -> None:
    _manager.db.ensure_table("decision_logs")


def get_objective_hash(objective: str) -> str:
    return hashlib.sha256(objective.strip().lower().encode("utf-8")).hexdigest()


def extract_tags(objective: str) -> str:
    words = re.findall(r"\b\w+\b", objective.lower())
    stopwords = {"and", "the", "to", "a", "of", "for", "in", "on", "with", "is", "it"}
    return ",".join(w for w in words if len(w) > 3 and w not in stopwords)


def log_decision_outcome(
    objective: str,
    decision_type: str,
    confidence: float,
    outcome: str,
    task_id=None,
    error: str = "",
    result: str = "",
) -> None:
    try:
        _ensure_feedback_table()
        obj_hash = get_objective_hash(objective)
        tags = extract_tags(objective)
        try:
            from aja.memory.territory import get_text_embedding

            vector = get_text_embedding(objective)
        except Exception:
            logger.warning("Embedding failed; storing zero-vector", exc_info=True)
            vector = [0.0] * DEFAULT_VECTOR_DIM
        _manager.db.execute(
            """
            INSERT INTO decision_logs (
                objective_hash, decision_type, confidence, outcome, task_id,
                tags, original_objective, created_at, vector, vector_dim
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                obj_hash,
                decision_type,
                float(confidence),
                outcome,
                str(task_id) if task_id else "",
                tags,
                objective,
                datetime.now(timezone.utc).isoformat(),
                encode_vector(vector),
                vector_length(vector),
            ),
        )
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
        obj_hash = get_objective_hash(objective)
        rows = _manager.db.fetchall(
            "SELECT * FROM decision_logs WHERE objective_hash = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (obj_hash, int(limit)),
        )
        return [row_to_dict(r, vector_cols=("vector",)) for r in rows]
    except Exception:
        logger.warning("Failed to retrieve history", exc_info=True)
        return []


def get_similar_decisions(objective: str, limit: int = 10):
    """Semantic similarity via stored 384-dim float32 BLOBs, with tag-LIKE fallback."""
    try:
        _ensure_feedback_table()

        query_vec = None
        try:
            from aja.memory.territory import get_text_embedding

            candidate_vec = get_text_embedding(objective)
            if candidate_vec and any(float(x) != 0.0 for x in candidate_vec):
                query_vec = candidate_vec
        except Exception:
            logger.debug(
                "Query embedding unavailable; falling back to tag matching",
                exc_info=True,
            )

        if query_vec is not None:
            hits = _manager.db.vector_search(
                "decision_logs",
                query_vec,
                vector_col="vector",
                limit=max(limit * 3, 30),
            )
            scored = []
            for row in hits:
                row_vec = row.get("vector")
                if not row_vec or not any(float(x) != 0.0 for x in row_vec):
                    continue
                sim = 1.0 - float(row.get("_distance", 1.0))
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

        # Fallback: parameterized tag-based match with dedupe and recency sort
        tags = [t for t in extract_tags(objective).split(",") if t]
        results = []
        for tag in tags[:3]:
            escaped_tag = tag.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = _manager.db.fetchall(
                "SELECT * FROM decision_logs WHERE tags LIKE ? ESCAPE '\\'",
                (f"%{escaped_tag}%",),
            )
            results.extend(row_to_dict(r, vector_cols=("vector",)) for r in rows)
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
        stats[dtype][entry.get("outcome", "FAILURE")] = (
            stats[dtype].get(entry.get("outcome", "FAILURE"), 0) + 1
        )
    return stats


def cleanup_old_decisions(ttl_days: int = 30) -> None:
    """Prune decision logs older than ``ttl_days``."""
    try:
        _ensure_feedback_table()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
        _manager.db.execute(
            "DELETE FROM decision_logs WHERE created_at < ?",
            (cutoff,),
        )
        print(f"[Maintenance] Pruned decision logs older than {cutoff}")
    except Exception as exc:
        print(f"[Feedback] Failed to prune decision logs: {exc}")
