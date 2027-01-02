import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from aja.memory.manager import get_memory_manager
from aja.memory.sqlite_store import row_to_dict

logger = logging.getLogger("agent.decision.rules")

CAUSAL_ACTION_MAP = {
    "AUTH_ERROR": "ASK",
    "RATE_LIMIT": "RETRY_WITH_DELAY",
    "TOOL_NOT_FOUND": "REJECT",
    "INVALID_INPUT": "ASK",
    "GENERAL": "ASK",
}
FAILURE_THRESHOLD = 3
RULES_DECAY_DAYS = 60


class _LazyManagerProxy:
    def __getattr__(self, name: str):
        return getattr(get_memory_manager(), name)


_manager = _LazyManagerProxy()


def _ensure_rules_table() -> None:
    _manager.db.ensure_table("decision_rules")


_AUTH_PATTERNS = re.compile(
    r"(authentication|auth|unauthorized|401|403|invalid.?api.?key|token.?expired|forbidden)",
    re.I,
)
_RATE_PATTERNS = re.compile(
    r"(rate.?limit|429|too.?many.?request|quota.?exceeded|throttl)", re.I
)
_TOOL_PATTERNS = re.compile(
    r"(module.?not.?found|no.?module|tool.?not.?found|command.?not.?found|filenotfound|notimplemented)",
    re.I,
)
_INPUT_PATTERNS = re.compile(
    r"(invalid.?input|bad.?request|400|validation.?error|missing.?parameter)", re.I
)


def classify_failure(error: str, result: str = "") -> str:
    combined = f"{error} {result}"
    if _AUTH_PATTERNS.search(combined):
        return "AUTH_ERROR"
    if _RATE_PATTERNS.search(combined):
        return "RATE_LIMIT"
    if _TOOL_PATTERNS.search(combined):
        return "TOOL_NOT_FOUND"
    if _INPUT_PATTERNS.search(combined):
        return "INVALID_INPUT"
    return "GENERAL"


def create_rule(
    pattern: str,
    condition_type: str,
    condition_payload: Dict[str, Any],
    action: str,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    try:
        _ensure_rules_table()
        existing = _manager.db.fetchone(
            "SELECT 1 FROM decision_rules "
            "WHERE pattern = ? AND condition_type = ? AND action = ? LIMIT 1",
            (pattern, condition_type, action),
        )
        if existing:
            return
        _manager.db.execute(
            """
            INSERT INTO decision_rules (
                rule_id, pattern, condition_type, condition_payload_json, action, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                pattern,
                condition_type,
                json.dumps(condition_payload),
                action,
                now,
            ),
        )
        logger.info(
            "[Rules] RULE_CREATED_CAUSAL: pattern=%s condition_type=%s action=%s",
            pattern,
            condition_type,
            action,
        )
        print(f"[Rules] RULE_CREATED_CAUSAL: '{pattern}' ({condition_type}) → {action}")
    except Exception as exc:
        logger.error("Failed to create rule: %s", exc)


def check_rules(objective: str, context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    obj_lower = objective.lower()
    try:
        _ensure_rules_table()
        rows = _manager.db.fetchall("SELECT * FROM decision_rules ORDER BY rowid DESC")
        for raw in rows:
            rule = row_to_dict(raw, vector_cols=())
            if str(rule["pattern"]).lower() not in obj_lower:
                continue
            condition_met = True
            payload_raw = rule.get("condition_payload_json", "{}")
            if payload_raw:
                payload = json.loads(payload_raw)
                for k, v in payload.items():
                    if context.get(k) != v:
                        condition_met = False
                        break
            if condition_met:
                action = rule["action"]
                ctype = rule["condition_type"]
                logger.info(
                    "[Rules] RULE_APPLIED_CAUSAL: pattern=%s action=%s",
                    rule["pattern"],
                    action,
                )
                return {
                    "type": action,
                    "confidence": 1.0,
                    "reason": f"Causal rule override: '{rule['pattern']}' ({ctype})",
                    "evidence": [f"Rule matched: {rule['pattern']} ({ctype}) → {action}"],
                }
    except Exception as exc:
        logger.error("Failed to check rules: %s", exc)
    return None


def check_rules_for_failure(condition_type: str) -> Optional[str]:
    try:
        _ensure_rules_table()
        row = _manager.db.fetchone(
            "SELECT action FROM decision_rules WHERE condition_type = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (condition_type,),
        )
        if row:
            return str(row["action"])
    except Exception as exc:
        logger.error("Failed to lookup rule for failure: %s", exc)
    return CAUSAL_ACTION_MAP.get(condition_type)


def extract_rule_from_failures(
    objective: str, context: Dict[str, Any], error: str = "", result: str = ""
) -> None:
    from aja.decision.feedback import extract_tags, get_feedback_stats

    stats = get_feedback_stats(objective)
    total_failures = sum(v.get("FAILURE", 0) for v in stats.values())
    if total_failures < FAILURE_THRESHOLD:
        return
    condition_type = classify_failure(error, result)
    action = CAUSAL_ACTION_MAP.get(condition_type, "ASK")
    tags = extract_tags(objective).split(",")
    pattern = tags[0] if tags else objective[:60]
    create_rule(
        pattern=pattern,
        condition_type=condition_type,
        condition_payload=context or {},
        action=action,
    )
