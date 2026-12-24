"""Atomic file-backed SessionStore and prompt history persistence for AJA TUI."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _default_data_dir() -> Path:
    try:
        from aja.config import DATA_DIR

        return Path(DATA_DIR)
    except Exception:
        return Path.home() / ".aja"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _safe_id(chat_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (chat_id or "session").strip()).strip("._-")
    return cleaned[:96] or "session"


def _derive_title(history: List[Dict[str, Any]], fallback: str = "New session") -> str:
    for msg in history:
        if msg.get("role") == "user":
            raw = str(msg.get("content") or "").strip()
            if raw.startswith("[MODE: PLAN") and "\n\n" in raw:
                raw = raw.split("\n\n", 1)[1].strip()
            text = raw.replace("\n", " ")
            if text:
                return text[:50] + ("..." if len(text) > 50 else "")
    return fallback


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    for attempt in range(5):
        try:
            os.replace(tmp_path, target_path)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


class FileSessionStore:
    """JSON-file-backed SessionStore under DATA_DIR/sessions/."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else (_default_data_dir() / "sessions")
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _path_for(self, chat_id: str) -> Path:
        return self.base_dir / f"{_safe_id(chat_id)}.json"

    def _read_raw(self, chat_id: str) -> Optional[Dict[str, Any]]:
        path = self._path_for(chat_id)
        if not path.exists():
            return None
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("Failed reading session %s: %s", path, exc)
        return None

    async def load(self, chat_id: str) -> dict:
        raw = self._read_raw(chat_id)
        if raw is None:
            return {
                "id": chat_id,
                "title": "New session",
                "history": [],
                "tasks": [],
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
        return {
            "id": raw.get("id", chat_id),
            "title": raw.get("title", "New session"),
            "history": list(raw.get("history", [])),
            "tasks": list(raw.get("tasks", [])),
            "surface": raw.get("surface"),
            "user_id": raw.get("user_id"),
            "active_agent": raw.get("active_agent"),
            "model": raw.get("model"),
            "workspace": raw.get("workspace"),
            "created_at": raw.get("created_at") or _now_iso(),
            "updated_at": raw.get("updated_at") or _now_iso(),
        }

    async def save(self, chat_id: str, state: dict) -> None:
        existing = self._read_raw(chat_id) or {}
        history = list(state.get("history", []))
        now = _now_iso()
        existing_title = existing.get("title") or state.get("title") or ""
        if not existing_title or existing_title == "New session":
            title = _derive_title(history, fallback=existing_title or "New session")
        else:
            title = existing_title

        record: Dict[str, Any] = {
            "id": chat_id,
            "title": title,
            "created_at": existing.get("created_at") or state.get("created_at") or now,
            "updated_at": now,
            "model": state.get("model") or existing.get("model") or "",
            "active_agent": state.get("active_agent") or existing.get("active_agent") or "generalist",
            "workspace": state.get("workspace") or existing.get("workspace") or str(Path.cwd()),
            "surface": state.get("surface") or existing.get("surface") or "cli",
            "user_id": state.get("user_id") or existing.get("user_id") or "operator",
            "history": history,
            "tasks": list(state.get("tasks", [])),
        }
        _atomic_write_json(self._path_for(chat_id), record)

    def ensure_session_metadata(
        self,
        chat_id: str,
        *,
        model: str = "",
        active_agent: str = "generalist",
        workspace: str = "",
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update metadata without clobbering existing history."""
        existing = self._read_raw(chat_id) or {
            "id": chat_id,
            "title": title or "New session",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "history": [],
            "tasks": [],
        }
        if title:
            existing["title"] = title
        if model:
            existing["model"] = model
        if active_agent:
            existing["active_agent"] = active_agent
        if workspace:
            existing["workspace"] = workspace
        existing["updated_at"] = _now_iso()
        _atomic_write_json(self._path_for(chat_id), existing)
        return existing

    def get_session(self, chat_id: str) -> Optional[Dict[str, Any]]:
        return self._read_raw(chat_id)

    def list_sessions(self) -> List[Dict[str, Any]]:
        """Return all persisted sessions sorted by updated_at (then mtime_ns) descending."""
        ranked: List[tuple[str, int, Dict[str, Any]]] = []
        if not self.base_dir.exists():
            return []
        for path in self.base_dir.glob("*.json"):
            try:
                mtime_ns = path.stat().st_mtime_ns
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("id"):
                    ranked.append((str(data.get("updated_at") or ""), mtime_ns, data))
            except Exception as exc:
                logger.debug("Skipping corrupt session file %s: %s", path, exc)
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in ranked]

    def delete_session(self, chat_id: str) -> bool:
        path = self._path_for(chat_id)
        if not path.exists():
            return False
        try:
            path.unlink()
            return True
        except Exception as exc:
            logger.debug("Failed deleting session %s: %s", path, exc)
            return False

    def rename_session(self, chat_id: str, title: str) -> bool:
        clean_title = (title or "").strip()
        if not clean_title:
            return False
        raw = self._read_raw(chat_id)
        if raw is None:
            raw = {
                "id": chat_id,
                "created_at": _now_iso(),
                "history": [],
                "tasks": [],
            }
        raw["title"] = clean_title[:80]
        raw["updated_at"] = _now_iso()
        _atomic_write_json(self._path_for(chat_id), raw)
        return True

    def export_markdown(self, chat_id: str, dest: Optional[Path] = None) -> Path:
        """Export session transcript as a clean Markdown file."""
        raw = self._read_raw(chat_id) or {
            "id": chat_id,
            "title": "Session",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "model": "",
            "active_agent": "",
            "workspace": str(Path.cwd()),
            "history": [],
        }
        title = raw.get("title") or chat_id
        target = Path(dest) if dest is not None else (
            self.base_dir.parent / "exports" / f"{_safe_id(chat_id)}.md"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# {title}",
            "",
            f"- **Session ID:** `{raw.get('id', chat_id)}`",
            f"- **Model:** `{raw.get('model') or 'unknown'}`",
            f"- **Agent:** `{raw.get('active_agent') or 'generalist'}`",
            f"- **Workspace:** `{raw.get('workspace') or ''}`",
            f"- **Updated:** `{raw.get('updated_at') or ''}`",
            "",
            "---",
            "",
        ]
        for msg in raw.get("history", []):
            role = str(msg.get("role") or "message").capitalize()
            content = str(msg.get("content") or "")
            lines.append(f"## {role}")
            lines.append("")
            lines.append(content)
            lines.append("")
        target.write_text("\n".join(lines), encoding="utf-8")
        return target


def load_prompt_history(path: Optional[Path] = None, limit: int = 100) -> List[str]:
    """Load persisted prompt history ring buffer."""
    target = Path(path) if path is not None else (_default_data_dir() / "tui_history.json")
    if not target.exists():
        return []
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x) for x in data if isinstance(x, str)][-limit:]
    except Exception as exc:
        logger.debug("Failed loading prompt history: %s", exc)
    return []


def save_prompt_history(entries: List[str], path: Optional[Path] = None, limit: int = 100) -> None:
    """Persist prompt history atomically."""
    target = Path(path) if path is not None else (_default_data_dir() / "tui_history.json")
    try:
        _atomic_write_json(target, list(entries)[-limit:])
    except Exception as exc:
        logger.debug("Failed saving prompt history: %s", exc)


__all__ = [
    "FileSessionStore",
    "load_prompt_history",
    "save_prompt_history",
]
