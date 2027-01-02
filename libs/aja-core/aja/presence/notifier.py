import os
import json
try:
    import requests
except ImportError:  # Optional [telegram] extra; keep NotificationRateLimiter importable without it
    requests = None  # type: ignore[assignment]
import hashlib
import threading
from datetime import datetime, timezone, timedelta
from typing import Callable

# Config
NOTIFICATIONS_ENABLED = os.environ.get("AJA_NOTIFICATIONS_ENABLED", "True").lower() in ("true", "1", "yes")
MAX_NOTIFICATIONS_PER_MINUTE = 10
DEDUP_WINDOW_SECONDS = 300
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")


class NotificationRateLimiter:
    """Thread-safe sliding rate limiter (10/min) + duplicate suppression (5 min)."""

    def __init__(
        self,
        *,
        max_per_minute: int = MAX_NOTIFICATIONS_PER_MINUTE,
        dedup_window_seconds: int = DEDUP_WINDOW_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.max_per_minute = max(1, int(max_per_minute))
        self.dedup_window = timedelta(seconds=max(0, int(dedup_window_seconds)))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._timestamps: list[datetime] = []
        self._last_hashes: dict[str, tuple[str, datetime]] = {}
        self._lock = threading.RLock()

    def allow(self, event_type: str, message: str) -> bool:
        now = self._clock()
        msg_hash = hashlib.md5(message.encode("utf-8", errors="replace")).hexdigest()
        with self._lock:
            # Prune expired timestamps and stale dedup hashes.
            self._timestamps = [t for t in self._timestamps if now - t < timedelta(minutes=1)]
            if len(self._timestamps) >= self.max_per_minute:
                return False

            last_entry = self._last_hashes.get(event_type)
            if last_entry is not None:
                last_hash, last_time = last_entry
                if last_hash == msg_hash and (now - last_time) < self.dedup_window:
                    return False

            self._last_hashes[event_type] = (msg_hash, now)
            self._timestamps.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()
            self._last_hashes.clear()
def _first_telegram_id(raw: str | None) -> str:
    if not raw:
        return ""
    return next((part.strip() for part in raw.split(",") if part.strip()), "")


def _pick_telegram_allowlist() -> str:
    for env_name in ("TELEGRAM_ALLOWED_USER_ID", "TELEGRAM_ALLOWED_USER_IDS"):
        val = (os.environ.get(env_name) or "").strip()
        if _first_telegram_id(val):
            return val
    return ""


TELEGRAM_CHAT_ID = _pick_telegram_allowlist()

# Rate Limiting State
_notification_timestamps = []
_last_alert_hashes = {}  # { event_type: (hash, timestamp) }

def _can_send(event_type: str, message: str) -> bool:
    if not NOTIFICATIONS_ENABLED:
        return False
        
    now = datetime.now(timezone.utc)
    
    # Check rate limit
    global _notification_timestamps
    _notification_timestamps = [t for t in _notification_timestamps if now - t < timedelta(minutes=1)]
    if len(_notification_timestamps) >= MAX_NOTIFICATIONS_PER_MINUTE:
        return False
        
    # Collapse duplicates (same type + same hash within 5 minutes)
    msg_hash = hashlib.md5(message.encode()).hexdigest()
    if event_type in _last_alert_hashes:
        last_hash, last_time = _last_alert_hashes[event_type]
        if last_hash == msg_hash and (now - last_time) < timedelta(minutes=5):
            return False
            
    _last_alert_hashes[event_type] = (msg_hash, now)
    _notification_timestamps.append(now)
    return True

def _send_telegram(message: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or TELEGRAM_BOT_TOKEN
    chat_id = (
        _first_telegram_id(os.environ.get("TELEGRAM_CHAT_ID"))
        or _first_telegram_id(os.environ.get("TELEGRAM_ALLOWED_USER_ID"))
        or _first_telegram_id(os.environ.get("TELEGRAM_ALLOWED_USER_IDS"))
        or _first_telegram_id(TELEGRAM_CHAT_ID)
    )
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": f"🤖 *Agent Alert*\n\n{message}",
        "parse_mode": "Markdown",
    }
    try:
        if requests is None:
            print("[Notifier] Telegram send skipped: 'requests' not installed (install aja[telegram]).")
            return

        resp = requests.post(url, json=payload, timeout=5)
        if resp.status_code == 400:
            plain_payload = {
                "chat_id": chat_id,
                "text": f"🤖 Agent Alert\n\n{message}",
            }
            requests.post(url, json=plain_payload, timeout=5)
    except Exception as e:
        from aja.utils.redact import redact_secrets

        safe_err = redact_secrets(str(e))
        if token:
            safe_err = safe_err.replace(token, "[REDACTED_BOT_TOKEN]")
        print(f"[Notifier] Telegram send failed: {safe_err}")

def send_notification(event_type: str, payload: dict):
    """
    Supported event types:
    - TASK_COMPLETED
    - TASK_FAILED
    - TASK_STALLED
    - CIRCUIT_BREAKER_TRIGGERED
    - HIGH_RISK_TASK_STARTED
    """
    message = ""
    
    if event_type == "TASK_COMPLETED":
        task_id = payload.get("task_id", "?")
        obj = payload.get("objective", "Unknown")
        message = f"✅ *Task Completed*\nID: {task_id}\n`{obj}`"
        
    elif event_type == "TASK_FAILED":
        task_id = payload.get("task_id", "?")
        obj = payload.get("objective", "Unknown")
        err = payload.get("error", "Unknown error")
        message = f"❌ *Task Failed*\nID: {task_id}\n`{obj}`\n\nError: _{err}_"
        
    elif event_type == "TASK_STALLED":
        task_id = payload.get("task_id", "?")
        message = f"🛑 *Task Stalled*\nTask {task_id} has made no progress after multiple retries and has been marked as permanently failed."
        
    elif event_type == "CIRCUIT_BREAKER_TRIGGERED":
        reason = payload.get("reason", "Unknown")
        message = f"🚨 *CIRCUIT BREAKER TRIGGERED*\nAgent Loop has been paused.\nReason: _{reason}_"
        
    elif event_type == "HIGH_RISK_TASK_STARTED":
        task_id = payload.get("task_id", "?")
        obj = payload.get("objective", "Unknown")
        message = f"⚠️ *High Risk Task Started*\nID: {task_id}\n`{obj}`"
        
    elif event_type == "TRIGGER_FIRED":
        trigger_id = payload.get("trigger_id", "?")
        task_id = payload.get("task_id", "?")
        message = f"⚡ *Trigger Fired*\nTrigger: {trigger_id}\nTask created: {task_id}"
        
    else:
        # Ignore unknown types for notifications
        return
        
    if _can_send(event_type, message):
        _send_telegram(message)
