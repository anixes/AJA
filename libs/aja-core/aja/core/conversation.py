"""ConversationCore — THE single conversation brain.

One entry point (:meth:`ConversationCore.handle`) that consumes an
``InboundMessage`` from any surface and yields typed :data:`CoreEvent`s that
platform adapters render natively.

Pipeline (each stage a private method, executed in order):

    INTAKE -> CLASSIFY -> GROUND -> PLAN -> EXECUTE -> PERSIST

Import-time purity contract: module scope imports ONLY the standard library
plus ``aja.core.events`` / ``aja.messaging.envelope`` (both stdlib-pure).
Every AJA subsystem (recall, scheduler, approvals, direct_loop) is resolved
lazily inside methods or injected by the caller, so a full mocked turn runs
without importing lancedb / aja.config / aja.api.bridge.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import time
import types
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Protocol, runtime_checkable

from aja.core.events import (
    CoreEvent,
    Delta,
    Error,
    Final,
    ThinkingDelta,
    ToolFinished,
    ToolStarted,
)
from aja.messaging.envelope import InboundMessage

logger = logging.getLogger(__name__)

__all__ = [
    "SessionStore",
    "InMemorySessionStore",
    "IntentResult",
    "ConversationCore",
]

_TEMPORAL_KEYWORDS = (
    "yesterday",
    "earlier",
    "last week",
    "this morning",
    "recently",
)

_STATUS_KEYWORDS = {
    "status",
    "system status",
    "status report",
    "give live report",
    "live report",
    "health check",
}

_REMINDERS_LIST_PATTERNS = (
    "/reminders",
    "list reminders",
    "show reminders",
    "what are my reminders",
    "my reminders",
)

_MISSION_STARTS = (
    "run ",
    "execute ",
    "create ",
    "write ",
    "fix ",
    "build ",
    "deploy ",
    "install ",
    "delete ",
    "refactor ",
    "set up ",
    "setup ",
)

_TASK_PREFIX_RE = re.compile(r"^(remember to|add task|note that)\s*", re.IGNORECASE)
_TIME_TAIL_RE = re.compile(
    r"(\b(?:at|on)\s+\S+.*|\b(?:tomorrow|today|tonight)\b.*"
    r"|\bin\s+\d+\s+\w+\b.*|\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b.*)$",
    re.IGNORECASE,
)


@runtime_checkable
class SessionStore(Protocol):
    """Persistence protocol for rolling session state."""

    async def load(self, chat_id: str) -> dict: ...

    async def save(self, chat_id: str, state: dict) -> None: ...


def _freeze_recursive(val: Any) -> Any:
    """Recursively freeze dicts and lists to eliminate aliasing and deepcopy overhead."""
    if isinstance(val, dict):
        return MappingProxyType({k: _freeze_recursive(v) for k, v in val.items()})
    if isinstance(val, (list, set, tuple)):
        return tuple(_freeze_recursive(v) for v in val)
    return val


class InMemorySessionStore:
    """High-throughput session store with recursive boundary freezing (Zero deepcopy)."""

    def __init__(self) -> None:
        self._states: Dict[str, dict] = {}

    async def load(self, chat_id: str) -> dict:
        if chat_id not in self._states:
            self._states[chat_id] = {"history": [], "tasks": []}
        # Returns an immutable, frozen snapshot. O(1) reads, zero cross-turn mutation.
        return _freeze_recursive(self._states[chat_id])

    async def save(self, chat_id: str, state: dict) -> None:
        # Commit raw mutable primitives; callers cannot touch internal state
        self._states[chat_id] = {
            "history": list(state.get("history", [])),
            "tasks": list(state.get("tasks", [])),
            "surface": state.get("surface"),
            "user_id": state.get("user_id"),
            "active_agent": state.get("active_agent"),
        }


@dataclass
class IntentResult:
    type: str  # CHAT / MISSION / REMINDER / TASK_CAPTURE / REMINDERS_LIST / STATUS
    task: str = ""
    when_raw: str = ""
    mission_id: Optional[str] = None


def _maybe_await(value):
    if asyncio.iscoroutine(value) or hasattr(value, "__await__"):
        return value
    return _identity_coro(value)


async def _identity_coro(v):
    return v


class ConversationCore:
    def __init__(
        self,
        *,
        gateway,
        tools_registry,
        executor,
        sessions: Optional[SessionStore] = None,
        recall_enabled: bool = True,
        vector_memory: Optional[Any] = None,
        vector_grounding_enabled: Optional[bool] = None,
        sync_indexing: bool = False,
        policy: Any = None,
        authorizer: Optional[Callable[..., Any]] = None,
        recall_fn: Optional[Callable[..., Any]] = None,
        reminder_creator: Optional[Callable[..., Any]] = None,
        reminders_lister: Optional[Callable[[], list]] = None,
        task_store: Any = None,
        mission_store: Any = None,
        status_provider: Optional[Callable[[], Any]] = None,
        max_history_turns: int = 15,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        loop_overrides: Optional[dict] = None,
        swarm_missions_enabled: Optional[bool] = None,
        swarm_session_factory: Optional[Callable[..., Any]] = None,
        active_agent: Optional[str] = "generalist",
    ) -> None:
        self._gateway = gateway
        self._tools_registry = tools_registry
        self._executor = executor
        self._sessions: SessionStore = sessions or InMemorySessionStore()
        self._recall_enabled = recall_enabled
        self._vector_memory = vector_memory
        self._vector_grounding_enabled = (
            vector_grounding_enabled if vector_grounding_enabled is not None else recall_enabled
        )
        self._sync_indexing = sync_indexing
        self._pending_indexing_tasks: set[asyncio.Task] = set()
        self._indexed_turn_ids: set[str] = set()
        self._policy = policy
        self._authorizer = authorizer
        self._recall_fn = recall_fn
        self._reminder_creator = reminder_creator
        self._reminders_lister = reminders_lister
        self._task_store = task_store
        self._mission_store = mission_store
        self._status_provider = status_provider
        self._max_history_turns = max_history_turns
        self._system_prompt = system_prompt
        self._model = model
        self._provider = provider
        self._active_agent = (active_agent or "generalist").strip().lower()
        self._swarm_missions_enabled = (
            swarm_missions_enabled
            if swarm_missions_enabled is not None
            else (os.getenv("AJA_SWARM_MISSIONS_ENABLED", "0").lower() in ("1", "true", "yes"))
        )
        self._swarm_session_factory = swarm_session_factory
        # Purity-preserving direct-loop injectables; callers may override via
        # loop_overrides (e.g. real compressors/trace fns in production wiring).
        self._loop_overrides: dict = {
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw[:4000],
            "trace_id_fn": lambda: "",
        }
        if loop_overrides:
            self._loop_overrides.update(loop_overrides)

    @property
    def active_model(self) -> Optional[str]:
        """Current active model identifier."""
        return self._model

    def set_active_model(self, model: str, provider: Optional[str] = None) -> None:
        """Mutate active model and optional provider used by direct loop."""
        self._model = model
        if provider:
            self._provider = provider
        logger.info("ConversationCore: active model updated to '%s' (provider: %s)", model, self._provider)

    @property
    def active_agent(self) -> str:
        """Current active agent / specialist role name."""
        return self._active_agent

    @property
    def active_specialist(self) -> Any:
        """Current active specialist instance."""
        return self.get_specialist(self._active_agent)

    def set_active_agent(self, agent_name: str) -> Any:
        """Dynamically switch active agent / specialist role mid-conversation.

        Preserves all conversation history and session working memory.
        Updates active specialist, system instructions, and tool scoping.
        """
        from aja.cognitive.specialists import get_specialist

        specialist = get_specialist(agent_name)
        self._active_agent = specialist.name
        logger.info(
            "ConversationCore: active agent role switched to '%s' (%s)",
            specialist.name,
            specialist.description,
        )
        return specialist

    def get_specialist(self, agent_name: Optional[str] = None) -> Any:
        """Resolve a specialist instance for the given role or the active agent."""
        from aja.cognitive.specialists import get_specialist

        target = agent_name or self._active_agent
        return get_specialist(target)

    def list_available_agents(self) -> List[Dict[str, Any]]:
        """List all canonical agent roles, active status, and descriptions."""
        from aja.cognitive.specialists import list_specialists

        specs = list_specialists()
        for s in specs:
            s["active"] = (
                s["role"] == self._active_agent
                or s["name"] == self._active_agent
                or self._active_agent.startswith(s["role"])
            )
        return specs


    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #

    _IMAGE_EXT_MIME: Dict[str, str] = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }

    @staticmethod
    def _sniff_image_mime(raw: bytes, name: str) -> str:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image/webp"
        ext = os.path.splitext(name)[1].lower()
        if ext in ConversationCore._IMAGE_EXT_MIME:
            return ConversationCore._IMAGE_EXT_MIME[ext]
        guessed = mimetypes.guess_type(name)[0] or ""
        return guessed if guessed.startswith("image/") else "image/png"

    @staticmethod
    def _is_valid_image_url(url: str) -> bool:
        low = url.lower()
        if low.startswith(("https://", "http://")):
            return True
        if low.startswith("data:image/"):
            _, sep, payload = url.partition(",")
            return bool(sep and payload.strip())
        return False

    @staticmethod
    def _build_image_parts(image_attachments: List[Any]) -> tuple[List[Dict[str, Any]], List[str], List[str]]:
        """Convert image Attachments into OpenAI-compatible ``image_url`` parts.

        Returns ``(image_parts, loaded_names, unreadable_names)``.
        Only in-memory bytes (encoded as ``data:`` URLs) and explicit
        ``data:image/`` (with non-empty payload) / ``http(s)://`` URLs are
        accepted; relative or local filesystem URLs are not read directly for safety.
        """
        parts: List[Dict[str, Any]] = []
        loaded_names: List[str] = []
        unreadable_names: List[str] = []
        for att in image_attachments:
            name = (getattr(att, "name", None) or "image").strip() or "image"
            data = getattr(att, "data", None)
            url = (getattr(att, "url", None) or "").strip()
            mime = (getattr(att, "mime", None) or "").split(";", 1)[0].strip().lower()
            if isinstance(data, (bytes, bytearray)) and data:
                raw = bytes(data)
                if not mime.startswith("image/"):
                    mime = ConversationCore._sniff_image_mime(raw, name)
                b64 = base64.b64encode(raw).decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                loaded_names.append(name)
            elif ConversationCore._is_valid_image_url(url):
                parts.append({"type": "image_url", "image_url": {"url": url}})
                loaded_names.append(name)
            else:
                unreadable_names.append(name)
        return parts, loaded_names, unreadable_names

    async def handle(
        self,
        msg: InboundMessage,
        status_callback: Optional[Callable[[str], Any]] = None,
    ) -> AsyncIterator[CoreEvent]:
        """Single entry point. Yields typed events (CoreEvent subclasses)."""
        text = (msg.text or "").strip()
        image_attachments = [
            a for a in (msg.attachments or []) if getattr(a, "kind", "") == "image"
        ]
        image_parts: List[Dict[str, Any]] = []
        loaded_image_names: List[str] = []
        unreadable_image_names: List[str] = []
        if image_attachments:
            image_parts, loaded_image_names, unreadable_image_names = self._build_image_parts(
                image_attachments
            )
            if not image_parts:
                names = ", ".join(unreadable_image_names[:3]) or "image"
                yield Final(
                    text=(
                        f"🖼️ Couldn't load the attached image(s) ({names}). "
                        "Please re-upload the image or describe it in text."
                    )
                )
                return
            if not text:
                text = "Please describe and analyze the attached image(s)."
        if not text and not (msg.attachments or []):
            yield Final(text="")
            return
        try:
            session = await self._stage_intake(msg)
        except PermissionError as e:
            yield Error(code="AUTH_DENIED", message=str(e), recoverable=False)
            return
        except Exception as e:
            yield Error(code="INTAKE_FAILED", message=str(e))
            return

        history_text = text
        if loaded_image_names:
            label = ", ".join(loaded_image_names[:5])
            history_text = f"{text}\n[Attached image(s): {label}]"
        if unreadable_image_names:
            bad_label = ", ".join(unreadable_image_names[:5])
            history_text = f"{history_text}\n[Note: could not load image(s): {bad_label}]"

        intent = self._stage_classify(session, text)
        if image_parts and intent.type != "CHAT":
            # Only preserve explicit slash commands; natural-language queries
            # (status, reminders, missions, task captures) with attached images
            # must route through CHAT so image_parts are never silently dropped.
            is_explicit_cmd = (
                intent.type == "AGENT_SWAP"
                or text.lstrip().lower().startswith(("/status", "/reminders"))
            )
            if not is_explicit_cmd:
                intent = IntentResult(type="CHAT", task=text)
        try:
            # Stage 3: GROUND runs before Stage 4: PLAN
            messages = await self._stage_ground(session, history_text, status_callback=status_callback)
            if image_parts:
                session["_image_parts"] = image_parts
            if intent.type == "MISSION":
                if status_callback is not None:
                    status_callback("Planning mission...")
                intent.mission_id = await self._stage_plan(
                    intent.type, text, recall_context=session.get("_recall_block", "")
                )
            final_text = ""
            history_len_before = len(session["history"])
            if status_callback is not None:
                if intent.type == "CHAT":
                    status_callback("Calling model...")
                elif intent.type == "MISSION":
                    status_callback("Executing mission...")
            async for ev in self._stage_execute(intent, session, messages):
                if isinstance(ev, Final):
                    final_text = ev.text
                yield ev
            if intent.type != "CHAT" and history_text and len(session["history"]) == history_len_before:
                # Non-chat handlers that don't mutate history via the direct loop;
                # record the exchange here exactly once so sessions stay replayable.
                session["history"].append({"role": "user", "content": history_text})
                if final_text:
                    session["history"].append({"role": "assistant", "content": final_text})

            msg_meta = getattr(msg, "meta", None) or getattr(msg, "metadata", None) or {}
            turn_meta = {
                "surface": msg.surface,
                "user_id": msg.user_id,
                "chat_id": msg.chat_id,
                "message_id": getattr(msg, "message_id", None) or msg_meta.get("message_id"),
            }
            await self._stage_persist(
                session,
                msg.chat_id,
                user_text=history_text,
                assistant_text=final_text,
                metadata=turn_meta,
            )
        except Exception as e:
            logger.exception("ConversationCore pipeline failure")
            yield Error(code="PIPELINE_FAILED", message=f"{type(e).__name__}: {e}")
        finally:
            # Ephemeral per-turn keys must never leak into the session store or
            # bleed into subsequent turns, even on exception or cancellation.
            session.pop("_recall_block", None)
            session.pop("_working_history", None)
            session.pop("_image_parts", None)

    # ------------------------------------------------------------------ #
    # Stage 1: INTAKE
    # ------------------------------------------------------------------ #

    async def _stage_intake(self, msg: InboundMessage) -> dict:
        snapshot = await self._sessions.load(msg.chat_id)
        # Convert frozen snapshot to a turn-local working dict
        session = {
            "history": list(snapshot.get("history", [])),
            "tasks": list(snapshot.get("tasks", [])),
            "surface": msg.surface,
            "user_id": msg.user_id,
            "_chat_id": msg.chat_id,
            "active_agent": snapshot.get("active_agent") or self._active_agent,
        }
        ok = True
        if self._authorizer is not None:
            ok = await _maybe_await(
                self._authorizer(msg.surface, msg.user_id, msg.chat_id)
            )
        elif self._policy is not None and hasattr(self._policy, "authorize"):
            ok = await _maybe_await(
                self._policy.authorize(msg.surface, msg.user_id, msg.chat_id)
            )
        if not ok:
            raise PermissionError(
                f"user {msg.user_id!r} is not authorized on {msg.surface}"
            )
        return session

    # ------------------------------------------------------------------ #
    # Stage 2: CLASSIFY
    # ------------------------------------------------------------------ #

    def _stage_classify(self, session: dict, text: str) -> IntentResult:
        low = text.lower().strip()

        if low.startswith("/agent ") or low == "/agent" or low.startswith("/agents") or low.startswith("/role"):
            return IntentResult(type="AGENT_SWAP", task=text)

        if low.startswith("/mission ") or low == "/mission":
            return IntentResult(type="MISSION", task=text[len("/mission"):].strip())
        if any(low.startswith(p) or low == p.strip() for p in _REMINDERS_LIST_PATTERNS):
            return IntentResult(type="REMINDERS_LIST")

        if low.startswith("remind me") or low.startswith("reminder:"):
            body = re.sub(r"^(remind me to|remind me|reminder:)\s*", "", low, flags=re.IGNORECASE)
            m = _TIME_TAIL_RE.search(body)
            if m:
                when_raw = m.group(0).strip()
                task = body[: m.start()].strip(" ,") or body.strip()
                return IntentResult(type="REMINDER", task=task, when_raw=when_raw)
            return IntentResult(type="REMINDER", task=body, when_raw="")

        stripped_prefix = _TASK_PREFIX_RE.sub("", text, count=1)
        if stripped_prefix != text:
            return IntentResult(type="TASK_CAPTURE", task=stripped_prefix.strip())

        if low in _STATUS_KEYWORDS or any(p in low for p in ("live report", "is it started", "is it running")):
            return IntentResult(type="STATUS")
        if low.startswith("/status"):
            return IntentResult(type="STATUS")

        if any(low.startswith(s) for s in _MISSION_STARTS) and len(text.split()) >= 3:
            return IntentResult(type="MISSION", task=text)

        return IntentResult(type="CHAT", task=text)

    # ------------------------------------------------------------------ #
    # Stage 3: GROUND
    # ------------------------------------------------------------------ #

    def _get_vector_memory(self) -> Any:
        """Lazily resolves VectorMemory for mission_semantic table."""
        if self._vector_memory is not None:
            return self._vector_memory
        try:
            from aja.memory.vector import VectorMemory

            self._vector_memory = VectorMemory(table_name="mission_semantic")
            return self._vector_memory
        except Exception as e:
            logger.debug("VectorMemory unavailable in ConversationCore: %s", e)
            return None

    async def _stage_ground(
        self,
        session: dict,
        text: str,
        status_callback: Optional[Callable[[str], Any]] = None,
    ) -> List[Dict[str, str]]:
        history: List[Dict[str, str]] = session["history"]
        self._compress_history(history)

        messages: List[Dict[str, str]] = []
        if self._recall_enabled:
            from aja.gateway.recall import is_trivial_greeting

            if not is_trivial_greeting(text):
                if status_callback is not None:
                    status_callback("Recalling memory...")
                block = await self._recall_block(text)
                if block:
                    # The recall block rides the system role into the LLM prompt
                    # (run_direct_loop builds its prompt from session_history).
                    session["_recall_block"] = block
                    messages.append({"role": "system", "content": block})

        working_history = list(history)
        working_history.append({"role": "user", "content": text})
        messages.extend(working_history)
        # Stash for execute/persist so the direct loop mutates the same copy.
        session["_working_history"] = working_history
        return messages

    async def _recall_block(self, query: str) -> str:
        from aja.gateway.recall import format_recall_context

        semantic: list[dict] = []
        temporal: list[dict] = []
        try:
            semantic, temporal = self._split_recall_result(
                await self._invoke_recall(query)
            )
        except Exception as e:  # best-effort: recall must never kill the turn
            logger.debug("recall_fn failed: %s", e)
        if any(k in query.lower() for k in _TEMPORAL_KEYWORDS):
            try:
                from aja.gateway.recall import time_recall

                temporal = await asyncio.to_thread(time_recall, hours_back=48) or []
            except Exception as e:  # best-effort
                logger.debug("time_recall unavailable: %s", e)
        if not semantic and not temporal:
            return ""
        return format_recall_context(semantic, temporal)

    async def _invoke_recall(self, query: str):
        """Invokes the injected recall_fn or defaults to hybrid_recall over VectorMemory."""
        fn = self._recall_fn
        if fn is None:
            vm = self._get_vector_memory()
            if vm is None:
                return []
            from aja.gateway.recall import hybrid_recall

            def _default_recall(q: str):
                return hybrid_recall(q, vector_memory=vm)

            fn = _default_recall

        if asyncio.iscoroutinefunction(fn):
            return await fn(query)
        result = await asyncio.to_thread(fn, query)
        if asyncio.iscoroutine(result):  # pragma: no cover - defensive
            return await result
        return result

    @staticmethod
    def _split_recall_result(result) -> tuple:
        """Normalizes recall_fn output shapes.

        Supported contracts: a flat list of semantic entries (production
        recall_fn lambdas) or a ``(semantic, temporal)`` tuple of two lists.
        """
        if (
            isinstance(result, tuple)
            and len(result) == 2
            and all(isinstance(part, (list, tuple)) for part in result)
        ):
            return list(result[0] or []), list(result[1] or [])
        return list(result or []), []

    def _compress_history(self, history: List[Dict[str, str]]) -> None:
        max_msgs = self._max_history_turns * 2
        while len(history) > max_msgs:
            history.pop(0)

    @staticmethod
    def _extract_tool_field(result: Any, keys: tuple[str, ...]) -> Any:
        if result is None:
            return None
        if isinstance(result, dict):
            for k in keys:
                val = result.get(k)
                if val:
                    return val
            return None
        for k in keys:
            val = getattr(result, k, None)
            if val:
                return val
        return None

    @staticmethod
    def _extract_tool_output(result: Any, limit: int = 1500) -> Optional[str]:
        if result is None:
            return None

        def _fmt_value(val: Any) -> Optional[str]:
            if val is None:
                return None
            if isinstance(val, str):
                stripped = val.strip()
                return stripped or None
            if isinstance(val, (dict, list, tuple)) and not val:
                return None
            try:
                text_val = json.dumps(val, ensure_ascii=False, default=str).strip()
            except Exception:
                text_val = str(val).strip()
            return text_val or None

        if isinstance(result, str):
            text = result.strip()
        elif isinstance(result, dict):
            parts: List[str] = []
            for key in ("output", "stdout", "result", "data", "content", "message"):
                formatted = _fmt_value(result.get(key))
                if formatted:
                    parts.append(formatted)
                    break
            stderr_fmt = _fmt_value(result.get("stderr"))
            if stderr_fmt:
                parts.append(f"[stderr]\n{stderr_fmt}")
            err_fmt = _fmt_value(result.get("error"))
            if err_fmt and not parts:
                parts.append(err_fmt)
            text = "\n".join(parts).strip()
        else:
            parts = []
            for attr in ("output", "stdout", "result", "data", "content"):
                formatted = _fmt_value(getattr(result, attr, None))
                if formatted:
                    parts.append(formatted)
                    break
            stderr_fmt = _fmt_value(getattr(result, "stderr", None))
            if stderr_fmt:
                parts.append(f"[stderr]\n{stderr_fmt}")
            err_fmt = _fmt_value(getattr(result, "error", None))
            if err_fmt and not parts:
                parts.append(err_fmt)
            text = "\n".join(parts).strip()
        if not text:
            return None
        if len(text) > limit:
            return text[:limit] + "\n... [truncated]"
        return text

    async def clear_session(self, chat_id: str) -> None:
        """Clear rolling history for a session."""
        await _maybe_await(self._sessions.save(chat_id, {"history": [], "tasks": []}))

    async def compact_session(self, chat_id: str, keep_recent: int = 6) -> int:
        """Compact a session's history by summarizing older messages into one note.

        Returns the number of messages removed.
        """
        state = await _maybe_await(self._sessions.load(chat_id))
        history = [dict(m) for m in state.get("history", [])]
        if len(history) <= keep_recent:
            return 0
        older = history[:-keep_recent]
        recent = history[-keep_recent:]
        summary_lines = []
        for msg in older[-12:]:
            role = msg.get("role", "message")
            content = str(msg.get("content") or "").replace("\n", " ").strip()
            if content:
                summary_lines.append(f"- {role}: {content[:140]}")
        summary = (
            f"[Compacted context: {len(older)} earlier messages summarized]\n"
            + "\n".join(summary_lines)
        )
        new_history = [{"role": "system", "content": summary}] + recent
        new_state = dict(state)
        new_state["history"] = new_history
        await _maybe_await(self._sessions.save(chat_id, new_state))
        return len(older)

    def list_sessions(self) -> List[Dict[str, Any]]:
        """Delegate session listing when supported by the backing store."""
        lister = getattr(self._sessions, "list_sessions", None)
        if callable(lister):
            return list(lister())
        return []

    def delete_session(self, chat_id: str) -> bool:
        """Delegate session deletion when supported by the backing store."""
        deleter = getattr(self._sessions, "delete_session", None)
        if callable(deleter):
            return bool(deleter(chat_id))
        return False

    # ------------------------------------------------------------------ #
    # Stage 4: PLAN
    # ------------------------------------------------------------------ #

    async def _stage_plan(
        self, intent_type: str, text: str, recall_context: str = ""
    ) -> Optional[str]:
        if intent_type != "MISSION":
            return None
        if self._mission_store is not None and hasattr(self._mission_store, "create_mission"):
            try:
                mission = await _maybe_await(
                    self._mission_store.create_mission(text, recall_context=recall_context)
                )
            except TypeError:
                mission = await _maybe_await(self._mission_store.create_mission(text))
            if isinstance(mission, dict):
                return mission.get("mission_id")
        return f"M-{uuid.uuid4().hex[:12]}"

    # ------------------------------------------------------------------ #
    # Stage 5: EXECUTE
    # ------------------------------------------------------------------ #

    async def _stage_execute(
        self, intent: IntentResult, session: dict, messages: List[Dict[str, str]]
    ) -> AsyncIterator[CoreEvent]:
        handler = {
            "AGENT_SWAP": self._exec_agent_swap,
            "CHAT": self._exec_chat,
            "REMINDER": self._exec_reminder,
            "TASK_CAPTURE": self._exec_task_capture,
            "REMINDERS_LIST": self._exec_reminders_list,
            "STATUS": self._exec_status,
            "MISSION": self._exec_mission,
        }.get(intent.type, self._exec_chat)
        async for ev in handler(intent, session, messages):
            yield ev

    async def _exec_agent_swap(self, intent, session, messages):
        raw_cmd = intent.task.strip()
        parts = raw_cmd.split(None, 1)
        target_role = parts[1].strip() if len(parts) > 1 else ""

        from aja.cognitive.specialists import list_specialists, get_specialist

        if not target_role:
            current_role = session.get("active_agent") or self._active_agent
            specs = list_specialists()
            lines = [f"🤖 **Current Active Agent:** `{current_role}`\n\n**Available Specialist Roles:**"]
            for s in specs:
                active_marker = " *(active)*" if (s["role"] == current_role or s["name"] == current_role) else ""
                lines.append(f"• **{s['role']}** (`{s['name']}`){active_marker}: {s['description']}")
            lines.append("\nSwitch roles anytime with `/agent <name>` (e.g. `/agent coder`, `/agent researcher`, `/agent sysadmin`, `/agent generalist`).")
            yield Final(text="\n".join(lines), artifacts={"active_agent": current_role, "available_agents": specs})
            return

        try:
            specialist = get_specialist(target_role)
            session["active_agent"] = specialist.name
            self._active_agent = specialist.name
            tools = specialist.get_available_tools()
            tools_summary = "all tools" if "*" in tools else f"{len(tools)} scoped tools"
            msg = (
                f"⚡ Switched active agent to **{specialist.description}** (`{specialist.name}`).\n"
                f"• Tool permissions re-scoped to: `{tools_summary}`\n"
                f"• System instructions updated. Working memory and conversation history preserved."
            )
            yield Final(
                text=msg,
                artifacts={
                    "active_agent": specialist.name,
                    "role_description": specialist.description,
                    "tools": tools,
                },
            )
        except ValueError as ex:
            yield Error(code="INVALID_AGENT", message=str(ex))

    async def _exec_chat(self, intent, session, messages):
        queue: asyncio.Queue = asyncio.Queue()

        def _wrap_executor(executor):
            orig_dispatch = executor.dispatch_tool_calls

            async def dispatch(tool_calls=None, **kw):
                calls = tool_calls or []
                call_id_map: Dict[int, str] = {}
                for idx, tc in enumerate(calls):
                    t_name = tc.get("tool") or tc.get("name") or "?"
                    raw_args = tc.get("args") or tc.get("arguments") or {}
                    if isinstance(raw_args, dict):
                        args_summary = ", ".join(f"{k}={repr(v)[:30]}" for k, v in raw_args.items())
                    elif isinstance(raw_args, str):
                        args_summary = raw_args[:100]
                    else:
                        args_summary = str(raw_args)[:100]

                    call_id = tc.get("id") or getattr(tc, "id", None) or f"{t_name}_{uuid.uuid4().hex[:6]}"
                    call_id_map[idx] = call_id
                    queue.put_nowait(
                        ToolStarted(
                            name=t_name,
                            args_summary=args_summary,
                            call_id=call_id,
                        )
                    )
                t0 = time.perf_counter()
                results = await orig_dispatch(tool_calls=calls, **kw)
                dur_ms = (time.perf_counter() - t0) * 1000.0
                for idx, r in enumerate(results or []):
                    r_call_id = getattr(r, "call_id", None) or call_id_map.get(idx)
                    r_output = self._extract_tool_output(r)
                    r_data = r.get("data") if isinstance(r, dict) else getattr(r, "data", None)
                    r_diff = self._extract_tool_field(r, ("diff_output", "diff"))
                    if r_diff is None and isinstance(r_data, dict):
                        r_diff = self._extract_tool_field(r_data, ("diff_output", "diff"))
                    r_path = self._extract_tool_field(r, ("output_path", "path", "file_path"))
                    if r_path is None:
                        r_env = r.get("env_state") if isinstance(r, dict) else getattr(r, "env_state", None)
                        if isinstance(r_env, dict):
                            mod_files = r_env.get("modified_files")
                            if isinstance(mod_files, list) and mod_files:
                                r_path = next((str(p) for p in mod_files if p), None)
                    if r_path is None and isinstance(r_data, dict):
                        r_path = self._extract_tool_field(r_data, ("output_path", "path", "file_path"))
                    r_dur = getattr(r, "duration_ms", None)
                    if not r_dur:
                        r_dur = round(dur_ms / max(1, len(results or [])), 2)
                    queue.put_nowait(
                        ToolFinished(
                            name=getattr(r, "tool", getattr(r, "name", "?")),
                            success=bool(getattr(r, "success", True)),
                            duration_ms=float(r_dur),
                            diff_output=r_diff if isinstance(r_diff, str) else None,
                            output_path=str(r_path) if r_path else None,
                            call_id=r_call_id,
                            output=r_output,
                        )
                    )
                return results

            return SimpleNamespace(dispatch_tool_calls=dispatch, execute=getattr(executor, "execute", None))

        def _on_command(cmd, result):
            success = result.get("status") == "success" if isinstance(result, dict) else True
            out_preview = self._extract_tool_output(result)
            queue.put_nowait(ToolStarted(name="shell", args_summary=cmd[:200]))
            queue.put_nowait(ToolFinished(name="shell", success=bool(success), output=out_preview))

        streamed_any = False
        streamed_thinking_any = False
        streamed_thinking_parts: List[str] = []

        def _on_thinking(text: str, title: Optional[str] = None):
            nonlocal streamed_thinking_any
            if text and (text.strip() or streamed_thinking_any):
                streamed_thinking_any = True
                streamed_thinking_parts.append(text)
                queue.put_nowait(ThinkingDelta(text=text, title=title or "Reasoning"))

        def _on_delta(chunk: str):
            nonlocal streamed_any
            if chunk:
                streamed_any = True
                queue.put_nowait(Delta(text=chunk))

        from aja.orchestration.direct_loop import DirectLoopHooks

        hooks = DirectLoopHooks(
            on_command=_on_command,
            on_tool_result=None,
            on_synthesis=None,
            on_quota_exceeded=None,
            on_thinking=_on_thinking,
            on_delta=_on_delta,
        )
        outcome: Dict[str, Any] = {}
        history = session["_working_history"]
        recall_block = session.get("_recall_block", "")
        image_parts = session.get("_image_parts") or None

        # Resolve active specialist for the turn
        current_agent = session.get("active_agent") or self._active_agent
        try:
            specialist = self.get_specialist(current_agent)
        except Exception:
            from aja.cognitive.specialists import GeneralistSpecialist
            specialist = GeneralistSpecialist()

        system_prompt = self._system_prompt
        if not system_prompt:
            try:
                from aja.cognitive.prompts import build_system_prompt

                system_prompt = build_system_prompt(
                    goal=intent.task,
                    specialist_name=specialist.name,
                    specialist_instructions=specialist.get_system_instructions(),
                )
            except Exception:
                system_prompt = f"You are AJA ({specialist.description}).\n\n{specialist.get_system_instructions()}"
        else:
            if current_agent not in ("generalist", "generalist_specialist"):
                spec_inst = specialist.get_system_instructions()
                if spec_inst and specialist.name not in system_prompt:
                    system_prompt = f"{system_prompt}\n\n## Active Role: {specialist.name.upper()}\n{spec_inst}"

        # Re-scope tool visibility and execution permissions to match the active specialist
        from aja.orchestration.tools.scoped import ScopedToolRegistry, ScopedToolExecutor
        turn_tools_registry = ScopedToolRegistry(self._tools_registry, specialist.get_available_tools())
        turn_executor = ScopedToolExecutor(self._executor, specialist.get_available_tools(), specialist_name=specialist.name)

        async def runner():
            from aja.orchestration.direct_loop import run_direct_loop

            extra_loop_kw: Dict[str, Any] = dict(self._loop_overrides)
            if image_parts:
                extra_loop_kw["image_parts"] = image_parts

            outcome["result"] = await run_direct_loop(
                intent.task,
                gateway=self._gateway,
                tools_registry=turn_tools_registry,
                executor=_wrap_executor(turn_executor),
                system_prompt=system_prompt,
                session_history=history,
                interactive=True,
                model=self._model,
                provider=self._provider,
                hooks=hooks,
                context_reminder=recall_block or None,
                **extra_loop_kw,
            )

        task = asyncio.create_task(runner())
        while True:
            get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({task, get_task}, return_when=asyncio.FIRST_COMPLETED)
            if get_task in done:
                yield get_task.result()
                continue
            get_task.cancel()  # loop finished with empty queue (at this instant)
            await asyncio.gather(get_task, return_exceptions=True)  # suppress CancelledError
            break
        await asyncio.gather(task, return_exceptions=True)
        # Drain events queued between the last wait and runner completion so
        # tool activity emitted just before Final is never silently dropped.
        while not queue.empty():
            yield queue.get_nowait()

        err = outcome.get("error")
        if err is None and task.exception():
            err = task.exception()
        if err is not None:
            yield Error(code="EXECUTE_FAILED", message=f"{type(err).__name__}: {err}")
            return

        res = outcome.get("result") or {}
        final_text = ""
        structured = res.get("result") if isinstance(res, dict) else None
        if isinstance(structured, dict):
            final_text = str(structured.get("answer") or structured.get("report") or json.dumps(structured)[:1500])
        elif structured:
            final_text = str(structured)
        else:
            for m in reversed(history):
                if m.get("role") == "assistant":
                    text = m.get("content") or ""
                    if re.match(r"^\[Invoking \d+ tool\(s\)\]$", text.strip()):
                        continue
                    final_text = text
                    break

        # Extract and emit unparsed <think> blocks if present in final text
        # (skip re-emitting content already streamed via on_thinking)
        if final_text and "<think>" in final_text:
            think_match = re.search(r"<think>(.*?)(?:</think>|$)", final_text, flags=re.DOTALL)
            if think_match:
                th_text = think_match.group(1).strip()
                th_norm = re.sub(r"\s+", " ", th_text).strip()
                streamed_norm = re.sub(r"\s+", " ", "".join(streamed_thinking_parts)).strip()
                already_emitted = streamed_thinking_any and bool(th_norm) and th_norm in streamed_norm
                if th_text and not already_emitted:
                    yield ThinkingDelta(text=th_text, title="Thought Process")
                final_text = re.sub(r"<think>.*?(?:</think>|$)", "", final_text, flags=re.DOTALL).strip()

        if final_text and not streamed_any:
            words = re.findall(r"\S+|\s+", final_text)
            chunk_size = 3
            for i in range(0, len(words), chunk_size):
                chunk = "".join(words[i : i + chunk_size])
                yield Delta(text=chunk)
        session["history"].extend(history[len(session["history"]) :])

        usage_obj = None
        if isinstance(res, dict):
            raw_usage = res.get("token_usage") or (
                (res.get("attribution") or {}).get("token_usage")
                if isinstance(res.get("attribution"), dict)
                else None
            )
            if isinstance(raw_usage, dict):
                prompt_tok = int(raw_usage.get("prompt_tokens") or 0)
                completion_tok = int(raw_usage.get("completion_tokens") or 0)
                total_tok = int(raw_usage.get("total_tokens") or (prompt_tok + completion_tok))
                if total_tok > 0:
                    usage_dict = dict(raw_usage)
                    usage_dict.setdefault("prompt_tokens", prompt_tok)
                    usage_dict.setdefault("completion_tokens", completion_tok)
                    usage_dict["total_tokens"] = total_tok
                    usage_obj = SimpleNamespace(**usage_dict)

        yield Final(
            text=final_text,
            artifacts={"turns": res.get("turns"), "status": res.get("status")},
            usage=usage_obj,
        )

    async def _exec_reminder(self, intent, session, messages):
        job = None
        if intent.when_raw:
            creator = self._reminder_creator
            if creator is None:
                from aja.scheduler.cron_scheduler import create_reminder as creator
            job = await _maybe_await(
                creator(intent.task, when_raw=intent.when_raw, chat_id=session.get("_chat_id"))
            )
        if job:
            yield Final(text=f"⏰ Saved — I'll remind you at {job.get('run_at', 'the scheduled time')}.")
        else:
            yield Error(
                code="REMINDER_UNPARSED",
                message="Couldn't parse that time. Try: 'remind me to call mom tomorrow 3pm'.",
            )

    async def _exec_task_capture(self, intent, session, messages):
        task_entry = {
            "title": intent.task[:120],
            "context": intent.task,
            "owner": "assistant_capture",
            "status": "pending",
        }
        created = None
        if self._task_store is not None and hasattr(self._task_store, "create_task"):
            created = await _maybe_await(self._task_store.create_task(dict(task_entry)))
        session["tasks"].append(task_entry)
        label = (created or {}).get("title", intent.task) if isinstance(created, dict) else intent.task
        yield Final(text=f"📌 Saved — *{label[:100]}*", artifacts={"task": task_entry})

    async def _exec_reminders_list(self, intent, session, messages):
        lister = self._reminders_lister
        if lister is None:
            from aja.scheduler.cron_scheduler import CronScheduler

            def lister():
                return [
                    j
                    for j in CronScheduler().list_jobs()
                    if str(j.get("goal", "")).startswith("Reminder:")
                ]

        try:
            jobs = await _maybe_await(lister()) or []
        except Exception as e:
            yield Error(code="REMINDERS_LIST_FAILED", message=str(e))
            return
        if not jobs:
            yield Final(text="📭 No active reminders.")
            return
        lines = [f"⏰ **Reminders** ({len(jobs)}):"]
        for j in jobs[:15]:
            goal = str(j.get("goal", ""))[10:]
            lines.append(f"  - [{j.get('job_id')}] {goal} → {j.get('schedule_expr', '')}")
        yield Final(text="\n".join(lines))

    async def _exec_status(self, intent, session, messages):
        if self._status_provider is not None:
            try:
                info = await _maybe_await(self._status_provider())
            except Exception as e:
                yield Error(code="STATUS_FAILED", message=str(e))
                return
            report = info if isinstance(info, str) else "\n".join(
                f"{k}: {v}" for k, v in (info or {}).items()
            )
        else:
            report = (
                "📊 **AJA Status**\n\n"
                f"• Sessions tracked: 1\n"
                f"• History turns this session: {len(session['history']) // 2}\n"
                f"• Captured tasks: {len(session['tasks'])}"
            )
        yield Final(text=report)

    async def _exec_mission(self, intent, session, messages):
        mid = intent.mission_id
        if not mid and self._mission_store is not None and hasattr(self._mission_store, "create_mission"):
            try:
                rec = await _maybe_await(self._mission_store.create_mission(intent.task))
                if isinstance(rec, dict) and rec.get("mission_id"):
                    mid = rec["mission_id"]
            except Exception as e:
                logger.debug("Mission creation in mission_store failed: %s", e)
        if not mid:
            mid = f"M-{uuid.uuid4().hex[:8]}"

        task_id = None
        task_entry = {
            "title": intent.task[:120],
            "context": intent.task,
            "mission_id": mid,
            "owner": "assistant_mission",
            "status": "running",
        }
        session["tasks"].append(task_entry)

        if self._task_store is not None and hasattr(self._task_store, "create_task"):
            try:
                created = await _maybe_await(self._task_store.create_task(dict(task_entry)))
                if isinstance(created, dict):
                    task_id = created.get("task_id") or created.get("id")
            except Exception as e:
                logger.debug("Task creation in task_store failed: %s", e)
        if not task_id:
            try:
                from aja.persistence.tasks import create_task, update_task_status
                task_id = create_task({"task": intent.task, "mission_id": mid})
                update_task_status(task_id, "RUNNING")
            except Exception as e:
                logger.debug("Persistence task creation failed: %s", e)

        # -------------------------------------------------------------
        # BRANCH: Fallback to single-agent direct loop if swarm disabled
        # -------------------------------------------------------------
        if not self._swarm_missions_enabled:
            yield Delta(
                text=(
                    f"🚀 **Mission Accepted ({mid})**: '{intent.task}'\n"
                    f"Deploying worker loop...\n\n"
                )
            )

            has_error = False
            has_final = False
            try:
                async for ev in self._exec_chat(intent, session, messages):
                    if isinstance(ev, Error):
                        has_error = True
                        yield ev
                    elif isinstance(ev, Final):
                        has_final = True
                        arts = dict(ev.artifacts or {})
                        arts["mission_id"] = mid
                        yield Final(
                            text=f"🚀 [{mid}] {ev.text}" if mid not in ev.text else ev.text,
                            artifacts=arts,
                        )
                    else:
                        yield ev

                self._update_task_status_safe(task_id, task_entry, completed=(has_final and not has_error))
            except Exception:
                self._update_task_status_safe(task_id, task_entry, completed=False)
                raise
            return

        # -------------------------------------------------------------
        # BRANCH: GoalSwarmSession Multi-Agent Execution Loop
        # -------------------------------------------------------------
        has_error = False
        has_final = False
        try:
            if self._swarm_session_factory is not None:
                swarm_session = self._swarm_session_factory(
                    objective=intent.task,
                    mission_id=mid,
                    gateway=self._gateway,
                    tools_registry=self._tools_registry,
                    executor=self._executor,
                )
            else:
                from aja.orchestration.goal_session import GoalSwarmSession

                swarm_session = GoalSwarmSession(
                    gateway=self._gateway,
                    tools_registry=self._tools_registry,
                    executor=self._executor,
                    mission_id=mid,
                )

            async for ev in swarm_session.run_events(intent.task):
                if isinstance(ev, Error):
                    has_error = True
                    yield ev
                elif isinstance(ev, Final):
                    has_final = True
                    arts = dict(ev.artifacts or {})
                    arts["mission_id"] = mid
                    yield Final(text=ev.text, artifacts=arts)
                else:
                    yield ev

            self._update_task_status_safe(task_id, task_entry, completed=(has_final and not has_error))
        except Exception as exc:
            self._update_task_status_safe(task_id, task_entry, completed=False)
            yield Error(code="SWARM_EXECUTION_ERROR", message=f"{type(exc).__name__}: {exc}")
            yield Final(
                text=f"❌ Swarm mission [{mid}] encountered an error: {exc}",
                artifacts={"mission_id": mid, "status": "failed", "error": str(exc)},
            )

    def _update_task_status_safe(self, task_id: Optional[str], task_entry: dict, completed: bool) -> None:
        status_str = "COMPLETED" if completed else "FAILED"
        task_entry["status"] = "completed" if completed else "failed"
        if not task_id:
            return
        if self._task_store is not None and hasattr(self._task_store, "update_task_status"):
            try:
                res = self._task_store.update_task_status(task_id, status_str)
                if asyncio.iscoroutine(res):
                    asyncio.create_task(res)
            except Exception as e:
                logger.debug("Task store update failed: %s", e)
        else:
            try:
                from aja.persistence.tasks import update_task_status
                update_task_status(task_id, status_str)
            except Exception as e:
                logger.debug("Failed to update final task status: %s", e)


    # ------------------------------------------------------------------ #
    # Stage 6: PERSIST + APPROVE hook
    # ------------------------------------------------------------------ #

    async def _stage_persist(
        self,
        session: dict,
        chat_id: str,
        user_text: str = "",
        assistant_text: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        session.pop("_chat_id", None)
        await self._sessions.save(chat_id, session)

        if not user_text and session.get("history"):
            # Fallback extraction from history for external / legacy callers
            for m in reversed(session["history"]):
                if not assistant_text and m.get("role") == "assistant":
                    assistant_text = m.get("content", "")
                elif not user_text and m.get("role") == "user":
                    user_text = m.get("content", "")
                if user_text and assistant_text:
                    break

        if self._vector_grounding_enabled and user_text and assistant_text:
            from aja.gateway.recall import is_trivial_greeting

            if not is_trivial_greeting(user_text):
                task = asyncio.create_task(
                    self._index_turn_to_vector_memory(
                        chat_id=chat_id,
                        user_text=user_text,
                        assistant_text=assistant_text,
                        metadata=metadata or {},
                    )
                )
                self._pending_indexing_tasks.add(task)
                task.add_done_callback(self._pending_indexing_tasks.discard)
                if self._sync_indexing:
                    await task

    async def _index_turn_to_vector_memory(
        self,
        chat_id: str,
        user_text: str,
        assistant_text: str,
        metadata: Dict[str, Any],
    ) -> None:
        """Indexes user prompt and assistant response into mission_semantic table with deduplication."""
        if not self._vector_grounding_enabled:
            return

        vm = self._get_vector_memory()
        if vm is None:
            return

        import hashlib
        from datetime import datetime, timezone

        to_index = []
        user_clean = (user_text or "").strip()
        if user_clean:
            msg_id = metadata.get("message_id")
            if msg_id:
                u_turn_id = f"{chat_id}:{msg_id}:user"
            else:
                u_hash = hashlib.sha256(f"{chat_id}:user:{user_clean}".encode("utf-8")).hexdigest()[:16]
                u_turn_id = f"{chat_id}:user:{u_hash}"
            to_index.append(("user", user_clean, u_turn_id))

        asst_clean = (assistant_text or "").strip()
        if asst_clean and not re.match(r"^\[Invoking \d+ tool\(s\)\]$", asst_clean):
            msg_id = metadata.get("message_id")
            if msg_id:
                a_turn_id = f"{chat_id}:{msg_id}:assistant"
            else:
                a_hash = hashlib.sha256(f"{chat_id}:assistant:{user_clean}:{asst_clean}".encode("utf-8")).hexdigest()[:16]
                a_turn_id = f"{chat_id}:assistant:{a_hash}"
            to_index.append(("assistant", asst_clean, a_turn_id))

        if not to_index:
            return

        def _sync_worker():
            try:
                from aja.embeddings.service import get_embedding_service

                embed_service = get_embedding_service()
            except Exception as e:
                logger.debug("Embedding service unavailable for turn indexing: %s", e)
                return

            try:
                table = vm.db.open_table(vm.table_name)
            except Exception as e:
                logger.debug("Failed opening vector table '%s': %s", vm.table_name, e)
                return

            now_iso = datetime.now(timezone.utc).isoformat()
            for role, content, turn_id in to_index:
                if turn_id in self._indexed_turn_ids:
                    continue

                # Tier 2 persistent deduplication check
                try:
                    escaped_tid = str(turn_id).replace("'", "''")
                    existing = table.search().where(f"metadata LIKE '%\"{escaped_tid}\"%'").limit(1).to_list()
                    if existing:
                        self._indexed_turn_ids.add(turn_id)
                        continue
                except Exception:
                    pass

                try:
                    vec = embed_service.embed(content)
                except Exception as e:
                    logger.debug("Embedding failed for turn '%s': %s", turn_id, e)
                    continue

                get_model_name = getattr(embed_service, "get_model_name", None)
                rec_metadata = {
                    "role": role,
                    "content": content,
                    "chat_id": chat_id,
                    "turn_id": turn_id,
                    "timestamp": now_iso,
                    "user_id": metadata.get("user_id", ""),
                    "surface": metadata.get("surface", ""),
                    "embedding_model": get_model_name() if callable(get_model_name) else "unknown",
                }
                try:
                    vm.add(text=content, vector=vec, metadata=rec_metadata)
                    self._indexed_turn_ids.add(turn_id)
                except Exception as e:
                    logger.debug("VectorMemory.add failed for turn '%s': %s", turn_id, e)

        await asyncio.to_thread(_sync_worker)

    async def flush_vector_indexing(self) -> None:
        """Awaits all pending background vector indexing tasks."""
        if self._pending_indexing_tasks:
            await asyncio.gather(*list(self._pending_indexing_tasks), return_exceptions=True)

    async def resolve_approval(self, approval_id: str, approved: bool, approver_id: str = "") -> dict:
        """APPROVE stage: delegate to the shared gateway approval engine.

        ``approval_id`` is the mission id; the engine's signature is
        ``(platform, user_id, mission_id, action)`` so keyword args are
        mandatory — positional mapping here once routed the approver id into
        the mission lookup and made reject unreachable.
        """
        from aja.gateway.approvals import resolve_approval

        handled, message = await _maybe_await(
            resolve_approval(
                platform="cli",
                user_id=approver_id,
                mission_id=approval_id,
                action="approve" if approved else "reject",
            )
        )
        return {"handled": handled, "message": message}
