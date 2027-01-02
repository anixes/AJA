import os
import re
import json
import asyncio
import time
import uuid
import logging
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Set
from aja.config import PROJECT_ROOT, DATA_DIR, TELEGRAM_ALLOWED_USER_ID, AJA_PLANNER_MODEL
from aja.utils.redact import redact_secrets
from aja.runtime.memory import MemoryTree
from aja.runtime.handover import BatonManager
from aja.memory.vector import VectorMemory
from aja.api.universal import UniversalRequest, UniversalItem, ContentBlock, Role
from aja.llm import completion
from aja.gateway.tg_client import TelegramAdapter
from aja.memory.secretary import AJAMemory
from aja.gateway.persistence import GatewayState
from aja.gateway.vision import VisionBridge
from aja.gateway.base import MessageEvent, MessageType

import contextvars
import contextlib

logger = logging.getLogger(__name__)

# Max chars for a data URL persisted in session["last_image_url"] (~4MB raw
# image → ~5.3MB base64). Larger payloads stay turn-local only.
_MAX_PERSISTED_IMAGE_URL_CHARS = 4 * 1024 * 1024

TELEGRAM_HOME_KEY = "__telegram_home__"


def _session_key(chat_id: Any, thread_id: Optional[Any] = None) -> str:
    """Return topic-isolated session key when thread_id is set, else chat_id."""
    if thread_id is not None and not isinstance(thread_id, bool):
        tid = str(thread_id).strip()
        if tid:
            return f"{chat_id}:thread:{tid}"
    return str(chat_id)


def _parse_thread_id(thread_id: Optional[Any]) -> Optional[int]:
    """Return an int Telegram message_thread_id when numeric, else None."""
    if thread_id is None or isinstance(thread_id, bool):
        return None
    raw = str(thread_id).strip()
    if raw and raw.lstrip("-").isdigit():
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _extract_reminder_parts(text: str) -> tuple[str, str]:
    """Extract (task, when_raw) from a natural-language reminder request."""
    body = re.sub(
        r"^\s*remind\s+me\b\s*(?:to\s+)?", "", (text or "").strip(), flags=re.IGNORECASE
    ).strip()
    if not body:
        return "", ""

    unit_pat = (
        r"(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
        r"h|hr|hrs|hour|hours|d|day|days)"
    )
    day_pat = (
        r"(?:tomorrow|today|tonight|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    )
    clock_req_pat = r"\d{1,2}(?::\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?|\s*(?:a\.?m\.?|p\.?m\.?))(?!\w)"
    clock_at_pat = r"at\s+\d{1,2}(?::\d{2})?(?:\s*(?:a\.?m\.?|p\.?m\.?))?(?!\w)"

    patterns = (
        rf"\bin\s+\d+\s*{unit_pat}\b",
        rf"\bevery\s+\d+\s*{unit_pat}\b",
        rf"\b(?:{clock_at_pat}|{clock_req_pat})\s+(?:on\s+)?{day_pat}\b",
        rf"\b{day_pat}(?:\s+(?:{clock_at_pat}|{clock_req_pat}))?(?!\w)",
        rf"\b{clock_at_pat}",
        rf"\b{clock_req_pat}",
    )
    for pat in patterns:
        match = re.search(pat, body, flags=re.IGNORECASE)
        if match:
            when_raw = match.group(0).strip()
            task = (body[: match.start()] + " " + body[match.end() :]).strip()
            task = re.sub(r"^(?:to|that)\s+", "", task, flags=re.IGNORECASE).strip()
            task = re.sub(r"\s+(?:at|on|by)$", "", task, flags=re.IGNORECASE).strip()
            task = re.sub(r"\s{2,}", " ", task)
            return (task or body), when_raw
    return body, ""


def _build_help_text() -> str:
    """Return concise mobile-friendly Telegram command reference."""
    return "\n".join([
        "🤖 *AJA Command Reference*",
        "",
        "*Core*",
        "• `/start` — Introduce AJA and check connection",
        "• `/help` — Show this command list",
        "• `/status` — Worker and mission summary",
        "• `/kanban` — Mission board summary",
        "• `/missions` — List recent missions",
        "• `/models` — List / switch available models",
        "• `/local` — Host hardware & local GGUF models",
        "• `/doctor` — Run system health diagnostics",
        "• `/clear` — Clear chat session history",
        "",
        "*Operator & Workspace*",
        "• `/workspaces` — List registered workspaces",
        "• `/switch <name>` — Change active workspace",
        "• `/mode <local|cloud|hybrid|swarm>` — Switch mode",
        "• `/model [status|use <id>]` — Inspect or switch model",
        "• `/exec <cmd>` — Guarded shell command",
        "• `/swarm <goal>` — Force full multi-agent swarm",
        "• `/reminders` — List active reminders",
        "• `/sethome` — Route unaddressed alerts to this chat/topic",
        "• `/app` — Open Mission Control dashboard",
    ])

# Explicit-responder routing: the gateway_runner sets this per event so
# replies/telemetry route back to the platform the message CAME FROM.
# A ContextVar (not shared mutable state) means concurrent platform pollers
# never clobber each other's routing and no event serialization is needed.
# Falls back to the Telegram adapter when unset (direct gateway-server mode).
_current_responder: "contextvars.ContextVar" = contextvars.ContextVar(
    "aja_current_responder", default=None
)


def _analyze_trajectory(
    messages: List[Dict[str, Any]],
    limit: int,
    head: int = 2,
    tail: int = 2,
    model_id: str = "",
) -> Dict[str, Any]:
    """Compute message token count and compression window in a single pass."""
    from aja.utils.tokenizer_map import estimate_messages_tokens

    provider, sep, model_name = (model_id or "").partition(":")
    if not sep:
        provider, model_name = "", model_id or ""
    total_tokens = estimate_messages_tokens(messages, provider=provider, model=model_name)
    should_compress = total_tokens > limit and len(messages) > (head + tail)
    return {
        "total_tokens": total_tokens,
        "should_compress": should_compress,
        "compress_start": head if should_compress else 0,
        "compress_end": len(messages) - tail if should_compress else 0,
    }


class UnifiedGateway:
    """
    The main integration hub for AJA.
    Combines high-performance orchestration core logic with the AJA Gateway.
    """

    def __init__(self, model_id: Optional[str] = None):
        self._explicit_model_id = model_id
        self.memory = MemoryTree()
        self._open_gateway_warned = False

        # DUAL BRAIN: MemoryTree (Structured) + VectorMemory (LanceDB/Semantic)
        self.vector_memory = VectorMemory(table_name="mission_semantic")
        from aja.memory.secretary import get_aja_memory
        self.aja_memory = get_aja_memory()

        # ARROW-BACKED HANDOVER (Baton Protocol)
        self.handover = BatonManager()

        self.active_sub_agents: Dict[str, Any] = {}

        # Trajectory compression threshold (tokens)
        self.context_threshold = 4000

        # AJA Gateway Components
        self.gateway_state = GatewayState()
        from aja.llm import get_gateway
        self.vision_bridge = VisionBridge(gateway=get_gateway())
        self.telegram_adapter: Optional[TelegramAdapter] = None
        self.active_telemetry_bridges: Set[str] = set()

        from aja.gateway.reply_extras import ErrorPolicy
        self.error_policy = ErrorPolicy(policy=os.getenv("AJA_ERROR_POLICY", "once"))

    @property
    def model_id(self) -> str:
        if self._explicit_model_id:
            return self._explicit_model_id
        from aja.models.local_manager import LocalModelManager
        active_info = LocalModelManager.get_active_model()
        return active_info.get("active_model") or AJA_PLANNER_MODEL

    @model_id.setter
    def model_id(self, val: Optional[str]):
        self._explicit_model_id = val

    def _build_model_status_card(self) -> str:
        from aja.models.local_manager import LocalModelManager
        from aja.models.model_spec import parse_model_spec

        hw = LocalModelManager.get_hardware_profile()
        active_info = LocalModelManager.get_active_model()
        mode = active_info.get("mode", "hybrid").lower()
        act_m = active_info.get("active_model", "Unknown")
        vis_m = LocalModelManager.get_active_vision_model()
        engines = LocalModelManager.probe_engines()
        llama_eng = engines.get("llama_cpp")
        llama_running = bool(llama_eng and llama_eng.running)

        spec = parse_model_spec(act_m)
        caps_list = [c.value.title() for c in spec.capabilities] if spec.capabilities else ["General Reasoning"]
        caps_str = " | ".join(caps_list)

        mode_emojis = {
            "local": "🏠",
            "cloud": "☁️",
            "hybrid": "⚡",
            "swarm": "🐝",
        }
        mode_emoji = mode_emojis.get(mode, "⚙️")

        lines = [
            "🤖 **AJA Model & Capability Status**\n",
            f"• **Operating Mode**: {mode_emoji} `{mode.upper()}`",
            f"• **Active Model**: `{act_m}`",
            f"• **Capabilities**: {caps_str}",
        ]
        if vis_m:
            v_note = "🟢 Port 8080 (llama-server)" if llama_running else "Configured"
            lines.append(f"• **Vision Engine**: `{vis_m}` ({v_note})")
        elif llama_running:
            lines.append("• **Vision Engine**: 🟢 Port 8080 (llama-server ready)")

        if hw.gpu_name:
            vram_gb = f"{hw.vram_total_mb / 1024:.1f} GB" if hw.vram_total_mb else "N/A"
            lines.append(f"• **GPU Acceleration**: {hw.gpu_name} ({vram_gb} VRAM)")

        lines.extend([
            "\n**Operating Modes**:",
            "• 🏠 `/mode local`: 100% on-device (CUDA / llama.cpp / Ollama), zero cloud egress",
            "• ☁️ `/mode cloud`: 100% cloud models (Copilot, Gemini, Claude, OpenAI)",
            "• ⚡ `/mode hybrid`: Auto-router (Text reasoning + local GPU vision)",
            "• 🐝 `/mode swarm`: Multi-agent background swarm missions",
            "\n💡 *Commands:* `/mode <name>`, `/models`, `/status`",
        ])
        return "\n".join(lines)

    async def initialize(self, semantic_db_path: Optional[str] = None):
        """Ensures the SQLite semantic store parent directory exists."""
        from aja.memory.sqlite_store import DEFAULT_DB_FILENAME

        target = Path(semantic_db_path) if semantic_db_path else (DATA_DIR / DEFAULT_DB_FILENAME)
        try:
            parent_dir = target.parent if target.suffix.lower() in (".db", ".sqlite", ".sqlite3") else target
            await asyncio.to_thread(parent_dir.mkdir, parents=True, exist_ok=True)
            logger.info("AJA: Semantic Memory ready at %s", target)
        except Exception as e:
            logger.warning("AJA: Semantic memory init skipped (%s).", e)

    def capture_state(self) -> Dict[str, Any]:
        """Serializes the current AJA orchestrator state for handover."""
        return {
            "model_id": self.model_id,
            "timestamp": time.time(),
            "history_count": len(self.memory.get_recent_history(limit=100)),
            "active_agents": list(self.active_sub_agents.keys()),
            "orchestrator_state": {
                "run_id": f"run-{int(time.time())}",
                "version": "1.0.0-aja",
            },
        }

    async def chat(
        self, user_input: str, chat_history: Optional[List[Dict[str, Any]]] = None, image_url: Optional[str] = None
    ) -> str:
        """
        Main AJA reasoning entry point.
        Implements Trajectory Compression to maintain performance and VLM Image processing.
        """
        # 1. Record activity
        self.memory.add_activity(user_input, {"role": "user", "model": self.model_id})

        # 2. Native Context Optimization (AJA Native Core)
        if chat_history is not None:
            messages = []
            for h in chat_history:
                role = h.get("role", "user")
                # Handle different key names: "content" or "text"
                content = h.get("content", h.get("text", ""))
                if "AJA Warning" in content or "Unable to generate response" in content:
                    continue
                messages.append({
                    "role": role,
                    "content": content,
                })
            # Format multimodal structure if image_url is provided
            if image_url:
                multimodal_content = [
                    {"type": "text", "text": user_input},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
                if not messages or messages[-1]["role"] != "user":
                    messages.append({"role": "user", "content": multimodal_content})
                else:
                    messages[-1]["content"] = multimodal_content
            else:
                if not messages or messages[-1]["content"] != user_input or messages[-1]["role"] != "user":
                    messages.append({"role": "user", "content": user_input})
        else:
            history = self.memory.get_recent_history(limit=50)
            # Sort history chronologically (oldest first, newest last)
            history_sorted = sorted(history, key=lambda h: h["timestamp"])
            messages = [
                {
                    "role": "user" if h["type"] == "activity" else "assistant",
                    "content": h["content"],
                }
                for h in history_sorted
            ]

        # Determine active model from self.model_id (dynamic property)
        active_model = self.model_id

        # Single-pass trajectory analysis off the event loop (no double-tokenization)
        analysis = await asyncio.to_thread(
            _analyze_trajectory,
            messages,
            self.context_threshold,
            2,
            2,
            active_model,
        )
        logger.info(
            "AJA [Trajectory]: %d messages, ~%d tokens (threshold=%d, compress=%s)",
            len(messages),
            analysis["total_tokens"],
            self.context_threshold,
            analysis["should_compress"],
        )

        if analysis.get("should_compress") and analysis.get("compress_end", 0) > analysis.get("compress_start", 0):
            logger.info(
                "AJA [Trajectory]: Pressure detected. Optimizing via Dynamic Compression..."
            )
            messages = await asyncio.to_thread(
                self.compress_trajectory,
                messages,
                analysis["compress_start"],
                analysis["compress_end"],
            )

        if image_url:
            from aja.models.local_manager import LocalModelManager
            from aja.models.model_spec import infer_capabilities, ModelCapability

            caps = infer_capabilities(active_model)
            if ModelCapability.VISION not in caps:
                vis_model = LocalModelManager.get_active_vision_model()
                if vis_model:
                    logger.info("AJA [Vision Router]: Auto-routing vision query from '%s' to '%s'", active_model, vis_model)
                    active_model = vis_model

            sys_prompt = (
                "You are AJA, an expert multimodal AI assistant. "
                "Analyze the provided image in detail, extract any text/code, explain diagrams, and directly answer the user's request about the visual content."
            )
        else:
            from aja.cognitive.prompts import build_system_prompt
            sys_prompt = build_system_prompt(
                goal=user_input,
                specialist_name="AJA Systems Companion",
                specialist_instructions=(
                    "Your role is to assist the operator with system diagnostics, repository engineering, research, and mission orchestration.\n"
                    "Always prefer grounded tool calls or CodeAct actions to verify facts before answering."
                ),
            )

        # 4. General Natural Language Tool-Calling Execution Loop
        from aja.orchestration.tools.native import NativeToolRegistry
        from aja.orchestration.tools.executor import ToolExecutor

        tool_registry = NativeToolRegistry()
        native_schemas = tool_registry.get_schemas()
        executor = ToolExecutor()

        response_payload = await asyncio.to_thread(
            completion,
            prompt=messages,
            system_prompt=sys_prompt,
            model=active_model,
            tools=native_schemas,
        )

        response_text = ""
        tool_results = []

        # Names advertised via get_schemas() (incl. browser.*/desktop.*/mcp.*
        # externals) that are NOT registered for direct registry execution.
        _advertised_names = {
            (s.get("function") or s).get("name", "")
            for s in native_schemas
            if isinstance(s, dict)
        }

        if isinstance(response_payload, dict):
            content = response_payload.get("content", "")
            tool_calls = response_payload.get("tool_calls", [])
            if tool_calls:
                logger.info(
                    "[AJA Chat] Model emitted %d native tool call(s). Executing in-process...",
                    len(tool_calls),
                )
                for tc in tool_calls:
                    fn_name = tc.get("name")
                    fn_args = tc.get("arguments", {})
                    malformed_args = False
                    if isinstance(fn_args, str):
                        try:
                            fn_args = json.loads(fn_args)
                        except Exception:
                            logger.debug(
                                "[AJA Chat] Malformed JSON arguments for tool '%s': %.200r",
                                fn_name,
                                fn_args,
                            )
                            malformed_args = True
                            fn_args = {}
                    logger.info(
                        "[AJA Chat] Executing tool '%s' with args %s",
                        fn_name,
                        redact_secrets(str(fn_args)),
                    )
                    args_note = (
                        " (note: your arguments were invalid JSON and were reset to {}; "
                        "retry the call with valid JSON)"
                        if malformed_args
                        else ""
                    )
                    try:
                        if fn_name in tool_registry.tools:
                            res = await asyncio.to_thread(tool_registry.execute, fn_name, fn_args)
                        elif isinstance(fn_name, str) and (
                            "." in fn_name or fn_name in _advertised_names
                        ):
                            # Advertised-but-unregistered tool (browser.*, desktop.*,
                            # mcp.*): never shell-execute the bare name.
                            logger.warning(
                                "[AJA Chat] Model called unregistered tool '%s'; "
                                "returning tool-error instead of shell fallback",
                                fn_name,
                            )
                            res = f"Tool error: '{fn_name}' is not available in this session."
                        else:
                            res = await asyncio.to_thread(executor.execute, fn_name, fn_args)
                    except Exception as ex:
                        res = f"Tool execution error: {ex}"
                    tool_results.append(f"[{fn_name} output]: {res}{args_note}")

        # Auto-tool fallback for real-time time/date requests if SLM omitted tool_call
        last_content = messages[-1].get("content", "") if messages else ""
        if isinstance(last_content, list):
            # Multimodal payload: extract the text parts only.
            last_content = " ".join(
                str(p.get("text", ""))
                for p in last_content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        user_last_text = str(last_content).lower() if messages else ""
        if not tool_results and any(kw in user_last_text for kw in ("time", "date", "clock", "today", "day is it")):
            local_now = datetime.now().astimezone().strftime("%A, %B %d, %Y at %I:%M:%S %p %Z (UTC %z)")
            logger.info("[AJA Chat] Real-time time query detected. Injecting system clock observation: %s", local_now)
            tool_results.append(f"[system_clock output]: Current System Time is {local_now}")

        if tool_results:
            followup_prompt = list(messages)
            followup_prompt.append({"role": "assistant", "content": "Checking live information..."})
            followup_prompt.append({
                "role": "user",
                "content": "Live Tool/System Observations:\n" + "\n\n".join(tool_results) + "\n\nPlease provide your final answer to the user based on these observations."
            })

            final_reply = await asyncio.to_thread(
                completion,
                prompt=followup_prompt,
                system_prompt=sys_prompt,
                model=active_model,
            )
            response_text = (
                final_reply
                if isinstance(final_reply, str)
                else (final_reply.get("content", "") if isinstance(final_reply, dict) else "")
            )
        else:
            response_text = response_payload.get("content", "") if isinstance(response_payload, dict) else (response_payload or "")


        if not response_text and image_url:
            from aja.models.local_manager import LocalModelManager

            vis_model = LocalModelManager.get_active_vision_model()
            if vis_model and vis_model != active_model:
                logger.info(
                    "[AJA Chat] Primary model '%s' failed vision; retrying with dedicated vision model '%s'",
                    active_model,
                    vis_model,
                )
                try:
                    fallback_reply = await asyncio.to_thread(
                        completion,
                        prompt=messages,
                        system_prompt=sys_prompt,
                        model=vis_model,
                    )
                    response_text = fallback_reply.get("content", "") if isinstance(fallback_reply, dict) else (fallback_reply or "")
                except Exception as ex:
                    logger.warning("[AJA Chat] Vision fallback to '%s' failed: %s", vis_model, ex)

        if not response_text:
            response_text = (
                f"⚠️ **AJA Warning**: Unable to generate response from model '{active_model}'. "
                "Please verify that your LLM provider endpoint is online and accessible."
            )

        # Record response
        self.memory.add_activity(
            response_text, {"role": "assistant", "model": self.model_id}
        )

        return response_text


    def compress_trajectory(
        self, messages: List[Dict[str, str]], start: int, end: int
    ) -> List[Dict[str, str]]:
        """
        Compresses the middle of an AJA trajectory into LanceDB.

        Blocking (batch embedding + LanceDB writes): async callers must
        invoke via ``asyncio.to_thread``.
        """
        head = messages[:start]
        tail = messages[end:]
        middle = messages[start:end]

        summary_text = f"[AJA COMPRESSION: {len(middle)} turns offloaded to LanceDB Semantic Store]"

        # Offload middle to VectorMemory with REAL embeddings so offloaded
        # turns remain semantically retrievable later. All texts are embedded
        # in ONE batched backend call.
        texts = [str(turn.get("content", "")) for turn in middle]
        vectors = self._embed_offload_batch(texts)
        for turn, vec in zip(middle, vectors, strict=False):
            self.vector_memory.add(
                turn["content"], vector=vec, metadata={"role": turn.get("role", "user")}
            )

        return head + [{"role": "system", "content": summary_text}] + tail

    @staticmethod
    def _embed_offload_batch(texts: list[str]) -> list[list[float]]:
        """Batch-embeds offload texts via the shared EmbeddingService singleton.

        Degrades gracefully to zero vectors on backend failure (fail-loud
        service) so compression never loses the offloaded turns.
        """
        try:
            from aja.embeddings.service import get_embedding_service

            return get_embedding_service().embed_many(texts)
        except Exception as e:
            logger.warning("Embedding failed during trajectory offload: %s", e)
            return [[0.0] * 384 for _ in texts]

    async def summarize(self, text: str, objective: str = "") -> str:
        """Summarizes results for AJA objective."""
        prompt = f"Summarize the following task results for the AJA objective '{objective}':\n\n{text}"
        return await self.chat(prompt)

    async def spawn_sub_agent(self, agent_id: str, task: str) -> str:
        """
        Creates an AJA 'Baton' and spawns a sub-worker.
        """
        state = self.capture_state()
        code = self.handover.capture(task, state)

        logger.info("AJA: Spawning sub-agent '%s' with mission baton '%s'", agent_id, code)

        # Detached background process
        await asyncio.to_thread(
            subprocess.Popen,
            [sys.executable, "-m", "aja", "pickup", code],
            start_new_session=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )

        self.active_sub_agents[agent_id] = None

        return code

    def _responder(self):
        """The platform adapter replies/telemetry for the CURRENT event should
        route through. Explicit per-event responder (set by GatewayRunner)
        wins; falls back to the Telegram adapter for direct-server mode."""
        return _current_responder.get() or self.telegram_adapter

    async def start(self):
        """Starts the gateway services (Telegram, etc)."""
        token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
        if not token:
            logger.warning("TELEGRAM_BOT_TOKEN not found in environment. Gateway will run without Telegram support.")
            return

        # Start the telegram gateway as a background task
        self.telegram_task = asyncio.create_task(self.run_telegram_gateway(token))
        
    async def stop(self):
        """Cleanly shuts down the gateway services."""
        if hasattr(self, "telegram_task"):
            self.telegram_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.telegram_task
        
        if self.telegram_adapter:
             await self.telegram_adapter.stop()

    async def run_telegram_gateway(self, token: str):
        """Starts the AJA Telegram Gateway."""
        if self.telegram_adapter:
            return

        self.telegram_adapter = TelegramAdapter(token)
        logger.info("AJA Gateway: Initializing Telegram connection...")
        try:
            await self.telegram_adapter.start(self)
        except Exception as e:
            logger.exception("Failed to start Telegram adapter: %s", e)
            return

        # Pre-register telemetry tailing for configured operator chat ID(s) so
        # scheduled events (reminders, briefings, workflows, research) emitted
        # before the first inbound message after restart are not dropped.
        if (
            TELEGRAM_ALLOWED_USER_ID
            and getattr(self.telegram_adapter, "is_running", True)
            and hasattr(self.telegram_adapter, "start_tail")
        ):
            for raw_id in str(TELEGRAM_ALLOWED_USER_ID).split(","):
                uid = raw_id.strip()
                if uid:
                    self.telegram_adapter.start_tail(uid)
                    self.active_telemetry_bridges.add(uid)

        # Also pre-register saved Telegram home channel so unaddressed events
        # route there immediately after a restart.
        if (
            getattr(self.telegram_adapter, "is_running", True)
            and hasattr(self.telegram_adapter, "start_tail")
            and getattr(self, "gateway_state", None) is not None
        ):
            try:
                saved_home = await asyncio.to_thread(
                    self.gateway_state.get_session, TELEGRAM_HOME_KEY
                )
                home_chat_id = (
                    str(saved_home.get("home_chat_id")).strip()
                    if isinstance(saved_home, dict) and saved_home.get("home_chat_id")
                    else ""
                )
                if home_chat_id and home_chat_id not in self.active_telemetry_bridges:
                    self.telegram_adapter.start_tail(home_chat_id)
                    self.active_telemetry_bridges.add(home_chat_id)
            except Exception as home_err:
                logger.debug("Could not pre-register Telegram home tail: %s", home_err)

        # Supervisor: a crashed poll loop used to die permanently while
        # health snapshots stayed green (silent gateway death). Restart with
        # exponential backoff; reset after a healthy stretch.
        restart_delay = 5.0
        while True:
            loop_started = time.time()
            try:
                async for event in self.telegram_adapter.poll():
                    try:
                        await self.handle_gateway_event(event)
                    except Exception as e:
                        logger.exception("Error processing Telegram event: %s", e)
                logger.info("Telegram polling loop ended cleanly.")
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if time.time() - loop_started > 60:
                    restart_delay = 5.0
                logger.exception(
                    "Telegram polling loop crashed (%s); restarting in %.0fs",
                    e,
                    restart_delay,
                )
                await asyncio.sleep(restart_delay)
                restart_delay = min(restart_delay * 2, 300.0)

    async def handle_gateway_event(self, event: MessageEvent):
        """Processes events via the AJA Gateway."""
        chat_id = event.chat_id
        thread_id = getattr(event, "thread_id", None)
        message_thread_id = (
            _parse_thread_id(thread_id) if event.platform == "telegram" else None
        )
        thread_kwargs: Dict[str, Any] = (
            {"message_thread_id": message_thread_id}
            if message_thread_id is not None
            else {}
        )
        correlation_id = (
            event.message_id
            if event.message_id not in (None, "")
            else uuid.uuid4().hex
        )

        # 0. Security Whitelist (always validate by Telegram user_id)
        logger.info(
            "telegram_event_received",
            extra={
                "correlation_id": correlation_id,
                "chat_id": str(chat_id),
                "user_id": str(event.user_id),
                "message_type": event.message_type.value,
            },
        )
        if not self._is_telegram_user_authorized(event):
            logger.warning(
                "telegram_event_unauthorized",
                extra={
                    "correlation_id": correlation_id,
                    "chat_id": str(chat_id),
                    "user_id": str(event.user_id),
                    "expected_user_id": str(TELEGRAM_ALLOWED_USER_ID),
                },
            )
            msg = (
                "🚫 **AJA Security Notification**\n\n"
                "Access Denied. Your Telegram account is not authorized.\n\n"
                f"**Your Telegram User ID**: `{event.user_id}`\n\n"
                "To authorize your account, please update your `.env` file with:\n"
                f"`TELEGRAM_ALLOWED_USER_ID={event.user_id}`\n\n"
                "Then, restart the AJA Gateway process."
            )
            logger.warning(
                "[AJA Security] Unauthorized access attempt by user_id %s: '%s'",
                event.user_id,
                redact_secrets(event.text),
            )
            await self._responder().send_message(chat_id, msg, **thread_kwargs)
            return

        status_bubble = None
        responder = self._responder()
        bot = (
            getattr(responder, "_bot", None)
            or getattr(responder, "bot", None)
            or getattr(getattr(responder, "target_adapter", None), "bot", None)
            or getattr(getattr(responder, "target_adapter", None), "_bot", None)
        )
        try:
            from aja.gateway.tg_client import StatusBubble

            if bot is not None and event.platform == "telegram":
                status_bubble = StatusBubble(
                    bot, chat_id, message_thread_id=message_thread_id
                )
                await status_bubble.start()
        except Exception:
            logger.debug("status bubble unavailable; continuing without it")

        import contextlib
        chat_action_cm = contextlib.nullcontext()
        if bot is not None and event.platform == "telegram":
            try:
                from aja.gateway.tg_client import continuous_chat_action
                chat_action_cm = continuous_chat_action(
                    bot,
                    chat_id,
                    action="typing",
                    message_thread_id=message_thread_id,
                )
            except Exception:
                chat_action_cm = contextlib.nullcontext()

        async with chat_action_cm:
            try:
                await self._process_gateway_event(event, chat_id, correlation_id, status_bubble)
            except Exception as exc:
                if bot is not None and event.platform == "telegram" and event.message_id:
                    try:
                        from aja.gateway.tg_client import _safe_set_reaction, ERROR_REACTION_EMOJI
                        await _safe_set_reaction(bot, str(chat_id), event.message_id, ERROR_REACTION_EMOJI)
                    except Exception:
                        pass
                logger.exception(
                    "telegram_event_error",
                    extra={
                        "correlation_id": correlation_id,
                        "chat_id": str(chat_id),
                        "user_id": str(event.user_id),
                        "error": str(exc),
                    },
                )
                from aja.gateway.reply_extras import format_error_reply

                err_reply = format_error_reply(exc, context="AJA Gateway")
                if getattr(self, "error_policy", None) is None or self.error_policy.should_send(err_reply):
                    sent_via_bubble = False
                    if status_bubble is not None:
                        with contextlib.suppress(Exception):
                            sent_via_bubble = await status_bubble.finalize(err_reply)
                    if not sent_via_bubble:
                        kwargs: Dict[str, Any] = dict(thread_kwargs)
                        if event.platform == "telegram" and event.message_id:
                            with contextlib.suppress(TypeError, ValueError):
                                kwargs["reply_to_message_id"] = int(event.message_id)
                        try:
                            await self._responder().send_message(chat_id, err_reply, **kwargs)
                        except Exception as send_err:
                            logger.error("Failed to deliver error response: %s", send_err)

    async def _process_gateway_event(
        self,
        event: MessageEvent,
        chat_id: Any,
        correlation_id: str,
        status_bubble: Optional[Any],
    ) -> None:
        thread_id = getattr(event, "thread_id", None)
        session_key = _session_key(chat_id, thread_id)
        message_thread_id = (
            _parse_thread_id(thread_id) if event.platform == "telegram" else None
        )
        thread_kwargs: Dict[str, Any] = (
            {"message_thread_id": message_thread_id}
            if message_thread_id is not None
            else {}
        )
        session = await asyncio.to_thread(self.gateway_state.get_session, session_key)
        prev_last_image_url = session.get("last_image_url")
        core_owned_turn = False
        skip_history_persist = False

        # 1. Media Enrichment (AJA Vision)
        content = event.text or "What can you see in this image?"
        image_url = None
        if content.startswith("/"):
            session.pop("last_image_url", None)

        if event.message_type == MessageType.PHOTO or event.media_urls:
            if event.media_urls:
                image_url = event.media_urls[0]
                # Size cap: full base64 data URLs (>4MB) are kept in-memory for
                # this turn only and NOT persisted into session["last_image_url"],
                # because update_session() re-serializes the whole session into
                # the LanceDB session_json cell on every turn — a multi-MB blob
                # would be rewritten on each subsequent message until evicted.
                # Tradeoff: follow-up turns lose reattach context for oversized
                # images (acceptable vs. unbounded storage bloat).
                if len(image_url) > _MAX_PERSISTED_IMAGE_URL_CHARS:
                    logger.info(
                        "AJA Vision Bridge: image payload (%d chars) exceeds session "
                        "persistence cap; keeping in-memory for this turn only.",
                        len(image_url),
                    )
                    session.pop("last_image_url", None)
                else:
                    session["last_image_url"] = image_url
                logger.info("AJA Vision Bridge: Processing incoming photo payload for chat %s...", chat_id)
        elif session.get("last_image_url"):
            VISION_FOLLOWUP_TRIGGERS = (
                "image", "photo", "picture", "screen", "see", "describe",
                "look", "drawing", "diagram", "what is in", "what's in"
            )
            content_lower = content.lower()
            if any(term in content_lower for term in VISION_FOLLOWUP_TRIGGERS):
                image_url = session.get("last_image_url")
                logger.info("AJA Vision Bridge: Attaching active image context for chat %s...", chat_id)
            else:
                # Clear image context when conversation shifts to standard text
                logger.debug(
                    "AJA Vision Bridge: dropping prior image context for chat %s "
                    "(follow-up text matched no vision trigger)",
                    chat_id,
                )
                session.pop("last_image_url", None)


        # 2. History Persistence & Eviction (Max 50 turns, 24h image TTL)
        if session.get("last_image_url"):
            newest = max((h.get("time", 0) for h in session.get("history", [])), default=0)
            if newest > 0 and (time.time() - newest) > 24 * 3600:
                session.pop("last_image_url", None)

        user_entry = {"role": "user", "text": content, "time": time.time()}
        session.setdefault("history", [])


        from aja.gateway.remote_control import (
            execute_local_control,
            is_local_control_command,
            strip_local_control_prefix,
        )
        from aja.workspace.context import workspace_scope
        from aja.workspace.manager import get_workspace_registry

        reg = get_workspace_registry()
        content_stripped = content.strip()

        # Handle Multi-Workspace Telegram Commands
        if content_stripped.lower() in ("/workspaces", "/ws", "/projects"):
            workspaces = reg.list_all()
            if not workspaces:
                ws_msg = "ℹ️ **AJA Kernel**: No workspaces registered yet.\n\nRun `aja ws add <path>` on your host/VPS to register a project."
            else:
                lines = ["🗂️ **AJA Agent OS — Registered Workspaces**\n"]
                for w in workspaces:
                    badge = "🟢 **[ACTIVE]**" if w.active else "⚪"
                    lines.append(f"{badge} `{w.name}` (`{w.id}`)\n  📁 `{w.path}`")
                lines.append("\n_Use `/switch <name>` to change default workspace or `@<name> <goal>` for single tasks._")
                ws_msg = "\n".join(lines)
            await self._responder().send_message(chat_id, ws_msg, **thread_kwargs)
            return

        if content_stripped.lower().startswith("/switch ") or content_stripped.lower().startswith("/use "):
            parts = content_stripped.split(maxsplit=1)
            target = parts[1].strip() if len(parts) > 1 else ""
            if reg.set_active(target):
                ws = reg.get(target)
                msg = f"✅ **Switched Active Workspace to:** `{ws.name}`\n📁 `{ws.path}`"
            else:
                msg = f"❌ Workspace `{target}` not found. Use `/workspaces` to see registered projects."
            await self._responder().send_message(chat_id, msg, **thread_kwargs)
            return

        # Check for @<workspace> syntax (e.g. "@backend fix migrations")
        explicit_ws = None
        if content_stripped.startswith("@") and " " in content_stripped:
            ws_token, rest = content_stripped.split(" ", 1)
            candidate_name = ws_token[1:].strip()
            ws_match = reg.get(candidate_name)
            if ws_match:
                explicit_ws = ws_match
                content_stripped = rest.strip()
                content = content_stripped

        target_ws = explicit_ws or reg.get_active()
        ws_ctx = reg.create_context(target_ws) if target_ws is not None else None

        content_lower = content_stripped.lower()

        # Handle Operating Mode & Active Model Commands (/mode, /model)
        if content_lower == "/mode" or content_lower.startswith("/mode "):
            parts = content_stripped.split(maxsplit=1)
            if len(parts) > 1:
                target_mode = parts[1].strip().lower()
                from aja.models.local_manager import LocalModelManager

                if LocalModelManager.set_operating_mode(target_mode):
                    reply = f"✅ **Operating Mode Switched to `{target_mode.upper()}`**\n\n" + self._build_model_status_card()
                else:
                    reply = f"❌ Invalid mode `{target_mode}`. Choose from: `local`, `cloud`, `hybrid`, `swarm`."
            else:
                reply = self._build_model_status_card()
            await self._responder().send_message(chat_id, reply, **thread_kwargs)
            return

        if content_lower in ("/model", "/model status"):
            reply = self._build_model_status_card()
            await self._responder().send_message(chat_id, reply, **thread_kwargs)
            return

        if content_lower.startswith("/model use "):
            parts = content_stripped.split(maxsplit=2)
            target_model = parts[2].strip() if len(parts) > 2 else ""
            from aja.models.local_manager import LocalModelManager

            ok = LocalModelManager.activate_model(target_model)
            if ok:
                reply = f"✅ **Active Model Switched to `{target_model}`**\n\n" + self._build_model_status_card()
            else:
                reply = f"❌ Failed to activate model `{target_model}`."
            await self._responder().send_message(chat_id, reply, **thread_kwargs)
            return

        # Natural Language Interception for Model Identity / Mode questions
        # Directly answers user without running heavy hardware inspection tools
        is_model_query = (
            bool(re.search(r"\b(what|which|current)\s+(model|mode)\s+(are you|is active|are you using|do you use|running)\b", content_lower))
            or content_lower in (
                "what model are you running on",
                "what model are you running on?",
                "what model are you running",
                "what model are you running?",
                "what model are you using",
                "what model are you using?",
                "which model are you using",
                "which model are you using?",
                "what is your model",
                "what is your model?",
                "what model is this",
                "what model is this?",
                "what mode are you in",
                "what mode are you in?",
                "what is your mode",
                "what is your mode?",
                "who are you running on",
                "who are you running on?",
            )
        )
        if is_model_query:
            reply = self._build_model_status_card()
            await self._responder().send_message(chat_id, reply, **thread_kwargs)
            return

        # Handle Local Models & Host Hardware Commands (/local, /models)
        if (
            content_lower in ("/local", "/models", "/models list", "/local status", "/local models")
            or (content_lower.startswith(("/local ", "/models ")) and any(cmd in content_lower for cmd in ("start", "stop", "status", "list", "use", "models", "rescan", "refresh")))
        ):
            from aja.gateway.telegram_local import build_local_models_card
            from aja.models.local_manager import LocalModelManager

            if content_lower in ("/local stop", "/models stop"):
                ok, stop_msg = LocalModelManager.stop_llama_server()
                card_text, markup = build_local_models_card(chat_id)
                reply = f"⏹ **llama-server Stopped**: {stop_msg}\n\n" + card_text
                await self._responder().send_message(
                    chat_id, reply, reply_markup=markup, **thread_kwargs
                )
                return

            if content_lower.startswith(("/local start ", "/models start ")):
                parts = content_stripped.split(maxsplit=2)
                target_model = parts[2].strip() if len(parts) > 2 else ""
                ok, start_msg = LocalModelManager.start_llama_server(target_model)
                if ok:
                    LocalModelManager.activate_model(f"llama_cpp:{target_model}")
                card_text, markup = build_local_models_card(chat_id)
                prefix = f"✅ **Started `{target_model}` on CUDA!**\n\n" if ok else f"❌ **Failed to Start**: {start_msg}\n\n"
                await self._responder().send_message(
                    chat_id, prefix + card_text, reply_markup=markup, **thread_kwargs
                )
                return

            # Default /local or /models dashboard
            card_text, markup = build_local_models_card(chat_id)
            await self._responder().send_message(
                chat_id, card_text, reply_markup=markup, **thread_kwargs
            )
            return

        if is_local_control_command(content):
            local_request = strip_local_control_prefix(content)
            with workspace_scope(ws_ctx):
                response = await execute_local_control(
                    local_request,
                    history=session["history"],
                    mission_id=f"telegram-{chat_id}-{correlation_id}",
                    trace_id=f"telegram-{correlation_id}",
                )
            await self._responder().send_message(chat_id, response, **thread_kwargs)
            entry = {"role": "assistant", "text": response, "time": time.time()}
            session["history"].append(user_entry)
            session["history"].append(entry)
            if len(session["history"]) > 50:
                session["history"] = session["history"][-50:]
            if hasattr(self.gateway_state, "append_history"):
                await asyncio.to_thread(self.gateway_state.append_history, session_key, user_entry, 50)
                await asyncio.to_thread(self.gateway_state.append_history, session_key, entry, 50)
                if prev_last_image_url is not None and "last_image_url" not in session:
                    await asyncio.to_thread(
                        self.gateway_state.update_session,
                        session_key,
                        {"last_image_url": None},
                    )
            else:
                if prev_last_image_url is not None and "last_image_url" not in session:
                    session["last_image_url"] = None
                await asyncio.to_thread(self.gateway_state.update_session, session_key, session)
            logger.info(
                "telegram_local_control_replied",
                extra={
                    "correlation_id": correlation_id,
                    "chat_id": str(chat_id),
                    "user_id": str(event.user_id),
                    "response_length": len(response or ""),
                },
            )
            return

        # Handle /exec Command
        if content_stripped.lower() == "/exec":
            await self._responder().send_message(
                chat_id,
                "ℹ️ **AJA Exec Usage**: `/exec <shell command>`\nRuns a command through CommandGuard security policy (with approval for elevated risk).",
                **thread_kwargs,
            )
            return

        if content_stripped.lower().startswith("/exec "):
            exec_cmd = content_stripped[6:].strip()
            from aja.security.command_guard import classify_command
            from aja.security.pending_commands import get_pending_command_store

            with workspace_scope(ws_ctx):
                classification = classify_command(exec_cmd)
                store = get_pending_command_store()

                if classification["decision"] == "deny":
                    store.journal_event(
                        "EXEC_DENIED",
                        exec_cmd,
                        f"tg-{chat_id}",
                        f"Denied by policy: {'; '.join(classification.get('reasons', []))}",
                        status="DENIED",
                    )
                    reply = (
                        f"🚫 **Execution Denied**: Command blocked by security policy.\n\n"
                        f"**Reasons**: {'; '.join(classification.get('reasons', []))}"
                    )
                    await self._responder().send_message(chat_id, reply, **thread_kwargs)
                    return

                if classification["decision"] == "allow":
                    from aja.orchestration.tools.executor import ToolExecutor

                    executor = ToolExecutor()
                    result = await executor.execute_async(exec_cmd)
                    status_str = result.get("status", "unknown")
                    exit_code = result.get("code", -1)
                    store.journal_event(
                        "EXEC_COMPLETED",
                        exec_cmd,
                        f"tg-{chat_id}",
                        f"Completed: code={exit_code}, status={status_str}",
                    )

                    status_emoji = "✅" if status_str == "success" and exit_code == 0 else "❌"
                    stdout_text = redact_secrets(result.get("stdout", "")).strip()
                    stderr_text = redact_secrets(result.get("stderr", "") or result.get("message", "")).strip()

                    out_lines = [f"{status_emoji} **Command Completed** (exit code {exit_code}): `{redact_secrets(exec_cmd)}`"]
                    if stdout_text:
                        out_lines.append(f"**Stdout**:\n```\n{stdout_text[:2000]}\n```")
                    if stderr_text:
                        out_lines.append(f"**Stderr**:\n```\n{stderr_text[:1000]}\n```")
                    if not stdout_text and not stderr_text:
                        out_lines.append("*(No output)*")

                    await self._responder().send_message(
                        chat_id, "\n\n".join(out_lines), **thread_kwargs
                    )
                    return

                # classification["decision"] == "ask" -> create pending command & send approval buttons
                pc = store.create(exec_cmd, chat_id=str(chat_id), user_id=str(event.user_id))
                reply_markup = None
                try:
                    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                    keyboard = [
                        [
                            InlineKeyboardButton("✅ Approve", callback_data=f"execok_{pc.token}"),
                            InlineKeyboardButton("❌ Reject", callback_data=f"execno_{pc.token}"),
                        ]
                    ]
                    reply_markup = InlineKeyboardMarkup(keyboard)
                except Exception:
                    reply_markup = None

                prompt_text = (
                    f"⚠️ **Approval Required** for shell execution:\n\n"
                    f"`{redact_secrets(exec_cmd)}`\n\n"
                    f"**Risk**: {classification.get('risk_level', 'elevated')}\n"
                    f"**Reasons**: {'; '.join(classification.get('reasons', []))}"
                )
                kwargs = dict(thread_kwargs)
                if reply_markup is not None:
                    kwargs["reply_markup"] = reply_markup
                await self._responder().send_message(chat_id, prompt_text, **kwargs)
                return

        # Parse /swarm override
        force_swarm = False
        content_stripped = content.strip()
        content_lower = content_stripped.lower()
        if content_lower.startswith("/swarm"):
            force_swarm = True
            content_stripped = content_stripped[6:].strip()
        elif content_lower.endswith("/swarm"):
            force_swarm = True
            content_stripped = content_stripped[:-6].strip()

        if not content_stripped:
            content_stripped = content

        # 3. LLM-Driven Context-Aware Intent Routing
        if force_swarm:
            intent = "MISSION"
        else:
            intent = await self.route_intent(
                content_stripped,
                has_image=bool(image_url),
                history=session.get("history", []),
            )

        if intent == "MISSION":
            # Worker Health Check & Auto-Healing for autonomous missions
            active_workers = self.aja_memory.get_active_workers(timeout_seconds=120)
            if not active_workers:
                self._auto_boot_local_worker()
                active_workers = self.aja_memory.get_active_workers(timeout_seconds=120)
                if not active_workers:
                    await self._responder().send_message(
                        chat_id,
                        "⚠️ **AJA Info**: Terminal Worker auto-boot initiated in background. Terminal missions will be available shortly.",
                        **thread_kwargs,
                    )

            # Deploy to Terminal Worker via LanceDB Mission Hub
            actual_goal = content_stripped if force_swarm else content
            mission = self.aja_memory.create_mission(actual_goal)

            if not mission or not mission.get("mission_id"):
                # create_mission is Optional under transient Mission Hub /
                # LanceDB contention — never index into it unconditionally.
                logger.error(
                    "create_mission returned no mission for goal %r",
                    redact_secrets(actual_goal),
                )
                response = (
                    "⚠️ **AJA Error**: I couldn't register the mission in the "
                    "Mission Hub (transient storage issue). Please try again "
                    "in a moment."
                )
            else:
                mission_meta: Dict[str, Any] = {}
                if force_swarm:
                    mission_meta["force_swarm"] = True
                if target_ws is not None:
                    mission_meta["workspace_id"] = target_ws.id
                    mission_meta["workspace_name"] = target_ws.name
                    mission_meta["workspace_path"] = str(target_ws.resolved_path)
                if mission_meta:
                    self.aja_memory.update_mission(
                        mission["mission_id"],
                        {"metadata_json": json.dumps(mission_meta)},
                    )
                if force_swarm:
                    response = (
                        f"🚀 **AJA Swarm Mode Activated** ({mission['mission_id']}). "
                        f"I'm bypassing low-complexity paths and safe overrides to deploy the full **Planner-Worker-Critic swarm** for this task: '{actual_goal}'. "
                        f"Deploying terminal workers now..."
                    )
                else:
                    response = f"Mission Accepted ({mission['mission_id']}). I'm deploying a worker to the terminal to handle this: '{actual_goal}'. I'll live-report any progress here."

            # Start telemetry bridge for this chat (lifecycle-tracked by the adapter)
            if chat_id not in self.active_telemetry_bridges:
                if hasattr(self._responder(), "start_tail"):
                    self._responder().start_tail(chat_id)
                else:  # adapters without per-chat tail management (e.g. stubs)
                    asyncio.create_task(self._responder().tail_events(chat_id))
                self.active_telemetry_bridges.add(chat_id)

        elif intent == "HELP":
            response = _build_help_text()

        elif intent == "MISSIONS_LIST":
            missions = await asyncio.to_thread(self.aja_memory.list_missions)
            if not missions:
                response = "📭 No missions yet."
            else:
                missions_sorted = sorted(
                    missions, key=lambda m: m.get("updated_at", ""), reverse=True
                )
                lines = [f"📋 **Missions** ({len(missions_sorted)} total):"]
                for m in missions_sorted[:15]:
                    mid = m.get("mission_id", "N/A")
                    mstatus = m.get("status", "UNKNOWN")
                    goal = str(m.get("goal", "") or "").replace("\n", " ").strip()
                    if len(goal) > 80:
                        goal = goal[:77] + "..."
                    line = f"• `{mid}` [{mstatus}] {goal}"
                    summary = str(m.get("result_summary", "") or "").replace("\n", " ").strip()
                    if summary:
                        if len(summary) > 100:
                            summary = summary[:97] + "..."
                        line += f"\n  ↳ {summary}"
                    lines.append(line)
                response = "\n".join(lines)

        elif intent == "CLEAR_SESSION":
            skip_history_persist = True
            from aja.interface.tui_widgets.sessions import (
                FileSessionStore,
                _atomic_write_json,
                _now_iso,
            )

            # Clear FileSessionStore directly without booting ConversationCore/LLM gateway.
            existing_core = getattr(self, "_conversation_core", None)
            existing_sessions = (
                getattr(existing_core, "_sessions", None)
                if existing_core is not None
                else None
            )
            file_store = (
                existing_sessions
                if isinstance(existing_sessions, FileSessionStore)
                else FileSessionStore()
            )
            existing_meta = await asyncio.to_thread(file_store._read_raw, session_key)
            existing_meta = existing_meta if isinstance(existing_meta, dict) else {}
            now_iso = _now_iso()
            empty_record = {
                "id": session_key,
                "title": "New session",
                "created_at": existing_meta.get("created_at") or now_iso,
                "updated_at": now_iso,
                "model": existing_meta.get("model") or "",
                "active_agent": existing_meta.get("active_agent") or "generalist",
                "workspace": existing_meta.get("workspace") or str(Path.cwd()),
                "surface": existing_meta.get("surface") or event.platform or "telegram",
                "user_id": existing_meta.get("user_id") or str(event.user_id),
                "history": [],
                "tasks": [],
            }
            await asyncio.to_thread(
                _atomic_write_json, file_store._path_for(session_key), empty_record
            )
            if (
                existing_sessions is not None
                and not isinstance(existing_sessions, FileSessionStore)
                and hasattr(existing_sessions, "save")
            ):
                await existing_sessions.save(
                    session_key,
                    {"history": [], "tasks": [], "title": "New session"},
                )

            session["history"] = []
            session.pop("last_image_url", None)
            await asyncio.to_thread(
                self.gateway_state.update_session,
                session_key,
                {"history": [], "last_image_url": None},
            )
            response = "🧹 Session history cleared. Ready for a fresh start!"

        elif intent == "SET_HOME":
            home_payload = {
                "home_chat_id": str(chat_id),
                "home_thread_id": (
                    str(thread_id) if thread_id is not None and str(thread_id).strip() else None
                ),
            }
            await asyncio.to_thread(
                self.gateway_state.update_session,
                TELEGRAM_HOME_KEY,
                home_payload,
            )
            responder = self._responder()
            if str(chat_id) not in self.active_telemetry_bridges:
                if hasattr(responder, "start_tail"):
                    responder.start_tail(str(chat_id))
                elif hasattr(responder, "tail_events"):
                    asyncio.create_task(responder.tail_events(str(chat_id)))
                self.active_telemetry_bridges.add(str(chat_id))
            if home_payload["home_thread_id"] is not None:
                response = (
                    f"🏠 Home channel set to `{chat_id}` "
                    f"(topic `{home_payload['home_thread_id']}`). "
                    "Unaddressed alerts, briefings, and reports will route here."
                )
            else:
                response = (
                    f"🏠 Home channel set to `{chat_id}`. "
                    "Unaddressed alerts, briefings, and reports will route here."
                )

        elif intent == "REMINDER":
            # Personal-assistant: natural-language reminder creation
            from aja.scheduler.cron_scheduler import create_reminder

            task_text, when_raw = _extract_reminder_parts(content_stripped)
            if not when_raw:
                response = (
                    "⚠️ Couldn't find a time in that reminder. "
                    "Try: 'remind me to call mom tomorrow 3pm' or 'remind me check deploy in 30m'."
                )
            else:
                job = await asyncio.to_thread(
                    create_reminder,
                    task_text,
                    when_raw,
                    chat_id=chat_id,
                    platform="telegram",
                )
                if job:
                    response = f"⏰ Saved — I'll remind you here at {job.get('run_at', 'the scheduled time')}."
                else:
                    response = "⚠️ Couldn't parse that time. Try: 'remind me to call mom tomorrow 3pm'."

        elif intent == "REMINDERS_LIST":
            from aja.scheduler.cron_scheduler import CronScheduler

            jobs = [
                j for j in await asyncio.to_thread(CronScheduler().list_jobs)
                if str(j.get("goal", "")).startswith("Reminder:")
            ]
            if not jobs:
                response = "📭 No active reminders."
            else:
                lines = [f"⏰ **Reminders** ({len(jobs)}):"] + [
                    f"  - [{j.get('job_id')}] {str(j.get('goal', ''))[10:]} → {j.get('schedule_expr', '')}"
                    for j in jobs[:15]
                ]
                response = "\n".join(lines)

        elif intent == "TASK_CAPTURE":
            # Personal-assistant: frictionless task capture
            task_text = re.sub(r"^(remember to|add task|note that)\s*", "", content_stripped, flags=re.IGNORECASE)
            self.aja_memory.create_task({
                "title": task_text[:120] or content_stripped[:120],
                "context": content_stripped,
                "owner": "assistant_capture",
                "status": "pending",
            })
            response = f"📌 Saved — *{task_text[:100]}*"

        elif intent == "STATUS":
            first_cmd = content_stripped.lower().split(maxsplit=1)[0]
            if "@" in first_cmd:
                first_cmd = first_cmd.split("@", 1)[0]
            if first_cmd == "/doctor":
                from aja.utils.diagnostics import run_diagnostics

                checks = await asyncio.to_thread(run_diagnostics)
                ok_count = sum(1 for _, ok, _ in checks if ok)
                lines = [f"🩺 **AJA Doctor** ({ok_count}/{len(checks)} OK)"]
                for name, ok, msg in checks:
                    icon = "✅" if ok else "⚠️"
                    short_msg = str(msg).replace("\n", " ").strip()
                    if len(short_msg) > 120:
                        short_msg = short_msg[:117] + "..."
                    lines.append(f"{icon} **{name}**: {short_msg}")
                response = "\n".join(lines)
            else:
                active_workers = self.aja_memory.get_active_workers(timeout_seconds=120)
                status_report = "📊 **AJA Mission & System Status**\n\n"
                if active_workers:
                    status_report += f"✅ **Worker**: ONLINE ({len(active_workers)} active)\n"
                    for w in active_workers:
                        status_report += f"  - {w.get('name', 'Worker')} (PID: {w.get('pid', 'N/A')})\n"
                else:
                    status_report += "⚠️ **Worker**: AUTO-BOOTING in background...\n"
                    self._auto_boot_local_worker()

                pending_missions = self.aja_memory.list_missions(status="PENDING")
                active_missions = self.aja_memory.list_missions(status="ACTIVE")
                status_report += f"\n📋 **Missions**:\n  - Active: {len(active_missions)}\n  - Pending: {len(pending_missions)}"

                all_recent = sorted(active_missions + pending_missions, key=lambda m: m.get("updated_at", ""), reverse=True)
                if all_recent:
                    top = all_recent[0]
                    status_report += f"\n\n🎯 **Latest Mission** ({top.get('mission_id', 'N/A')}):\n"
                    status_report += f"• **Goal**: {top.get('goal', '')}\n"
                    status_report += f"• **Status**: {top.get('status', 'PENDING')}\n"
                    summary = top.get("result_summary")
                    if summary:
                        status_report += f"• **Report**: {summary}\n"
                response = status_report
        else:
            # Simple Chat Reasoning — delegated to ConversationCore.
            with workspace_scope(ws_ctx):
                if image_url:
                    try:
                        response = await self.chat(
                            content_stripped,
                            chat_history=list(session["history"]) + [user_entry],
                            image_url=image_url,
                        )
                    except Exception as exc:
                        # Never leave the user with silence on a provider vision
                        # rejection (e.g. 400 from a non-vision model).
                        logger.warning(
                            "Vision chat failed for chat %s: %s", chat_id, exc
                        )
                        response = (
                            f"I couldn't analyze that image with the current model "
                            f"({str(exc)[:200]}). Try /models to switch to a "
                            "vision-capable model."
                        )
                else:
                    core_owned_turn = True
                    import inspect

                    accepts_bubble = False
                    try:
                        params = inspect.signature(self._chat_via_core).parameters
                        accepts_bubble = "status_bubble" in params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in params.values()
                        )
                    except (TypeError, ValueError):
                        accepts_bubble = False
                    if accepts_bubble:
                        response = await self._chat_via_core(
                            event, content_stripped, status_bubble=status_bubble
                        )
                    else:
                        response = await self._chat_via_core(event, content_stripped)

        # 4. AJA Response — finalize the bubble into the reply when possible;
        # fall back to a plain send otherwise. reply_to_message_id lets the
        # adapter swap the 👀 ack reaction to ✅ on the user's message.
        sent_via_bubble = False
        if status_bubble is not None:
            sent_via_bubble = await status_bubble.finalize(response)
        if not sent_via_bubble:
            kwargs: Dict[str, Any] = dict(thread_kwargs)
            if event.platform == "telegram" and event.message_id:
                with contextlib.suppress(TypeError, ValueError):
                    kwargs["reply_to_message_id"] = int(event.message_id)
            await self._responder().send_message(chat_id, response, **kwargs)
        else:
            # When delivered via status bubble edit, swap user reaction to ✅ / 👍
            if event.platform == "telegram" and event.message_id and status_bubble and getattr(status_bubble, "_bot", None):
                try:
                    from aja.gateway.tg_client import (
                        _safe_set_reaction,
                        DONE_REACTION_EMOJI,
                        DONE_REACTION_FALLBACK_EMOJI,
                    )
                    if not await _safe_set_reaction(
                        status_bubble._bot, str(chat_id), event.message_id, DONE_REACTION_EMOJI
                    ):
                        await _safe_set_reaction(
                            status_bubble._bot, str(chat_id), event.message_id, DONE_REACTION_FALLBACK_EMOJI
                        )
                except Exception:
                    pass
        logger.info(
            "telegram_event_replied",
            extra={
                "correlation_id": correlation_id,
                "chat_id": str(chat_id),
                "user_id": str(event.user_id),
                "intent": intent,
                "response_length": len(response or ""),
            },
        )

        # 5. Finalize Session Update
        # When ConversationCore owns the turn, it persists both user and
        # assistant messages to FileSessionStore — avoid duplicating them in
        # legacy GatewayState history.
        if not core_owned_turn and not skip_history_persist:
            session["history"].append(user_entry)
            if response and "AJA Warning" not in response:
                session["history"].append(
                    {"role": "assistant", "text": response, "time": time.time()}
                )
            if len(session.get("history", [])) > 50:
                session["history"] = session["history"][-50:]
            if prev_last_image_url is not None and "last_image_url" not in session:
                session["last_image_url"] = None
            await asyncio.to_thread(self.gateway_state.update_session, session_key, session)
        elif not skip_history_persist and session.get("last_image_url") != prev_last_image_url:
            await asyncio.to_thread(
                self.gateway_state.update_session,
                session_key,
                {"last_image_url": session.get("last_image_url")},
            )


    def _get_conversation_core(self):
        """Lazy-init the shared ConversationCore brain for gateway chat turns."""
        curr_model = self.model_id
        if getattr(self, "_conversation_core", None) is None:
            from aja.config import CONFIG
            from aja.core.conversation import ConversationCore
            from aja.interface.tui_widgets.sessions import FileSessionStore, _now_iso, _path_lock
            from aja.llm import get_gateway
            from aja.orchestration.tools.executor import ToolExecutor
            from aja.orchestration.tools.native import NativeToolRegistry

            class _LegacySeededFileSessionStore(FileSessionStore):
                """FileSessionStore that seeds legacy GatewayState history once."""

                def __init__(self, gateway_state, base_dir=None):
                    super().__init__(base_dir=base_dir)
                    self._gateway_state = gateway_state

                async def load(self, chat_id: str) -> dict:
                    path = self._path_for(chat_id)

                    def _check_and_read():
                        with _path_lock(path):
                            return path.exists(), self._read_raw(chat_id)

                    file_exists, raw = await asyncio.to_thread(_check_and_read)
                    if raw is not None:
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
                    state = {
                        "id": chat_id,
                        "title": "New session",
                        "history": [],
                        "tasks": [],
                        "created_at": _now_iso(),
                        "updated_at": _now_iso(),
                    }
                    if not file_exists and self._gateway_state is not None:
                        try:
                            legacy = await asyncio.to_thread(
                                self._gateway_state.get_session, chat_id
                            )
                            legacy_hist = (legacy or {}).get("history") or []
                            seeded = []
                            for item in legacy_hist:
                                if not isinstance(item, dict):
                                    continue
                                role = item.get("role")
                                content = item.get("content")
                                if content is None or content == "":
                                    content = item.get("text")
                                if role and content:
                                    normalized_content = (
                                        content
                                        if isinstance(content, (str, list, dict))
                                        else str(content)
                                    )
                                    entry = {
                                        "role": str(role),
                                        "content": normalized_content,
                                    }
                                    if "time" in item:
                                        entry["time"] = item["time"]
                                    seeded.append(entry)
                            if seeded:
                                state["history"] = seeded
                        except Exception as exc:
                            logger.debug(
                                "Legacy GatewayState seed skipped for %s: %s",
                                chat_id,
                                exc,
                            )
                    return state

            def _recall(query):
                from aja.gateway.recall import hybrid_recall

                return hybrid_recall(query, vector_memory=self.vector_memory)

            session_store = _LegacySeededFileSessionStore(
                gateway_state=getattr(self, "gateway_state", None)
            )
            self._conversation_core = ConversationCore(
                gateway=get_gateway(curr_model),
                tools_registry=NativeToolRegistry(),
                executor=ToolExecutor(),
                sessions=session_store,
                recall_fn=_recall,
                model=curr_model,
                loop_overrides={"settings": CONFIG.swarm_settings},
            )
        else:
            self._conversation_core._model = curr_model
            gw = getattr(self._conversation_core, "_gateway", None)
            if gw is not None and hasattr(gw, "_default_model"):
                gw._default_model = curr_model
            elif gw is None:
                from aja.llm import get_gateway

                self._conversation_core._gateway = get_gateway(curr_model)
        return self._conversation_core

    async def _chat_via_core(
        self,
        event: MessageEvent,
        text: str,
        status_bubble: Optional[Any] = None,
    ) -> str:
        """Runs a CHAT turn through ConversationCore, streaming progress to status_bubble."""
        from aja.core.events import Delta, Error, Final, ToolStarted
        from aja.messaging.envelope import InboundMessage

        msg = InboundMessage(
            surface="telegram",
            chat_id=_session_key(event.chat_id, getattr(event, "thread_id", None)),
            user_id=str(event.user_id),
            text=text,
        )
        acc_text: List[str] = []
        final_text = ""
        error_text = ""
        try:
            async for ev in self._get_conversation_core().handle(msg):
                if isinstance(ev, ToolStarted):
                    if status_bubble is not None:
                        tool_name = getattr(ev, "name", "tool")
                        await status_bubble.update(f"🔧 Running {tool_name}…")
                elif isinstance(ev, Delta):
                    if ev.text and status_bubble is not None:
                        acc_text.append(ev.text)
                        await status_bubble.update("".join(acc_text))
                elif isinstance(ev, Error):
                    error_text = getattr(ev, "message", "") or getattr(ev, "code", "Error")
                    if status_bubble is not None:
                        await status_bubble.update(f"⚠️ {error_text}")
                elif isinstance(ev, Final):
                    final_text = ev.text
        except Exception as exc:
            logger.exception("ConversationCore handle error: %s", exc)
            from aja.gateway.reply_extras import format_error_reply

            return format_error_reply(exc, context="Brain Chat")
        if final_text:
            return final_text
        if error_text:
            return f"⚠️ **AJA Error**: {error_text}"
        return (
            "⚠️ **AJA Warning**: Unable to generate response. "
            "Please verify that your LLM provider endpoint is online and accessible."
        )

    def _auto_boot_local_worker(self):
        """Launches supervised daemon & background autonomous worker loop.

        Boot-once guard: DaemonManager.start_daemon is idempotent, but the
        status probe has a cost and repeated triggers would spam logs.
        """
        if getattr(self, "_worker_boot_attempted", False):
            return
        self._worker_boot_attempted = True
        try:
            from aja.gateway.daemon_manager import DaemonManager
            dm = DaemonManager()
            dm.start_daemon(background=True)
            logger.info("Auto-booted AJA local background worker daemon via DaemonManager.")
        except Exception as e:
            logger.warning(f"Failed to auto-boot local worker: {e}")

    def _is_telegram_user_authorized(self, event: MessageEvent) -> bool:
        """Returns True when the platform user_id passes the whitelist policy.

        Delegates to the unified per-platform policy in aja.gateway.auth
        (fail-safe: token configured + no allowlist => DENY; no token =>
        allow for local-only setups). The warn-once log is preserved here.
        """
        from aja.gateway.auth import has_bot_token, is_user_authorized

        authorized = is_user_authorized("telegram", event.user_id)
        if not authorized and not self._open_gateway_warned:
            if has_bot_token("telegram"):
                logger.warning(
                    "Gateway authorization is OPEN: a bot token is configured but "
                    "TELEGRAM_ALLOWED_USER_ID is not set. Remote users will be DENIED "
                    "until you set TELEGRAM_ALLOWED_USER_ID to your numeric user id."
                )
            self._open_gateway_warned = True
        return authorized

    async def route_intent(
        self,
        user_input: str,
        has_image: bool = False,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """
        3-layer hybrid intent router: deterministic -> heuristic -> LLM fallback.
        """
        text = user_input.strip()
        text_lower = text.lower()

        # ── Layer 1: Deterministic fast-paths (<1ms) ──
        if text.startswith("/"):
            first_token = text_lower.split(maxsplit=1)[0]
            if "@" in first_token:
                first_token = first_token.split("@", 1)[0]
            if first_token == "/swarm":
                return "MISSION"
            if first_token == "/help":
                return "HELP"
            if first_token == "/missions":
                return "MISSIONS_LIST"
            if first_token == "/clear":
                return "CLEAR_SESSION"
            if first_token == "/sethome":
                return "SET_HOME"
            if first_token in ("/status", "/health", "/doctor", "/logs", "/live", "/kanban"):
                return "STATUS"
            if first_token in ("/run", "/todo", "/doing", "/done", "/failed", "/rmtask", "/boot", "/start_all"):
                return "MISSION"
            if first_token == "/reminders":
                return "REMINDERS_LIST"

            return "CHAT"

        # Personal-assistant intents: reminders & task capture (<1ms regex)
        if re.match(r"^remind me\b", text_lower) or (
            text_lower.startswith("snooze") and "reminder" in text_lower
        ):
            return "REMINDER"
        if re.match(r"^(remember to|add task|note that)\b", text_lower):
            return "TASK_CAPTURE"

        if has_image:
            return "CHAT"

        # Explicit deterministic terminal / file action commands (<1ms)
        DETERMINISTIC_MISSION_STARTS = (
            "dir", "ls", "pwd", "cd ", "cat ", "open ", "read ", "type ", "tail ", "head ",
            "list files", "show files", "find file", "search file", "run ", "python ",
            "node ", "git ", "npm ", "pip ", "cargo ", "pytest", "make ", "docker "
        )
        if text_lower in ("dir", "ls", "pwd", "list files", "show files") or text_lower.startswith(DETERMINISTIC_MISSION_STARTS):
            return "MISSION"

        STATUS_KEYWORDS = {
            "status", "health", "uptime", "are you alive", "what are you doing", "how are things",
            "is it started", "is it running", "give live report", "live report", "report", "progress",
            "any update", "update", "is it done"
        }
        if text_lower in STATUS_KEYWORDS or any(phrase in text_lower for phrase in ("live report", "give live report", "is it started", "is it running")):
            return "STATUS"

        # ── Layer 2: Heuristic classifier (<5ms) ──
        words = text.split()

        # Short conversational messages (<=6 words, no shell tokens) -> CHAT
        SHELL_TOKENS = {
            "run", "install", "pip", "npm", "git", "rm", "mkdir",
            "deploy", "create", "build", "compile", "execute",
            "analyze", "scan", "refactor", "migrate", "fix", "script",
            "dir", "ls", "cat", "open", "read", "list", "show", "files", "python", "node"
        }
        if len(words) <= 6 and not any(w.lower() in SHELL_TOKENS for w in words):
            return "CHAT"

        # Greetings, information lookups & social phrases -> CHAT
        GREETING_STARTS = (
            "hi", "hey", "hello", "good morning", "good evening", "good afternoon",
            "thanks", "thank you", "lol", "haha", "ok", "sure",
            "yes", "no", "what is", "who is", "explain", "tell me about",
            "fetch", "get", "read", "lookup", "check", "find", "search"
        )
        if text_lower.startswith(GREETING_STARTS) and not any(k in text_lower for k in ("create file", "write file", "delete", "rm -rf", "git commit", "install")):
            return "CHAT"

        # Questions (starting with question words and ending with ?) -> CHAT
        QUESTION_WORDS = (
            "what", "why", "how", "when", "where", "which", "can you",
            "could you", "would you", "do you", "is there", "are there"
        )
        if text_lower.startswith(QUESTION_WORDS) and text_lower.endswith("?"):
            return "CHAT"

        # ── Layer 3: LLM Context-Aware Classifier Fallback ──
        system_prompt = (
            "You are the AJA Gateway Intent Router.\n"
            "Analyze the user request and classify the intent into exactly one category:\n"
            "- 'CHAT': Conversational questions, web fetching/lookups, image/vision analysis, greetings, code explanations, advice, discussions, or general Q&A.\n"
            "- 'MISSION': Requests to run shell commands, write/modify local files, execute build scripts, or run multi-step background swarms.\n"
            "- 'STATUS': Diagnostics, health checks, or worker/task progress queries.\n\n"
            "Rules:\n"
            "1. Photo/Vision requests or questions about images are CHAT.\n"
            "2. Questions starting with 'how', 'why', 'what', 'explain', 'fetch', 'get', 'can you' are CHAT unless explicitly asking to modify local files or run build tasks.\n"
            "3. Only classify as MISSION when the user intends to perform local machine file changes, command execution, or run multi-step background swarms.\n\n"
            "Respond ONLY in valid JSON matching this schema:\n"
            '{"intent": "CHAT" | "MISSION" | "STATUS", "reasoning": "short explanation"}'
        )


        prompt = f'User Message: "{user_input}"\nContext: has_image={has_image}'
        if history:
            recent_turns = history[-3:]
            prompt += "\nRecent Conversation:\n" + "\n".join([f"{h.get('role', 'user')}: {h.get('text', '')}" for h in recent_turns])

        active_model = self.model_id or AJA_PLANNER_MODEL

        try:
            raw_response = await asyncio.to_thread(
                completion,
                prompt=prompt,
                system_prompt=system_prompt,
                model=active_model,
            )
            if raw_response:
                cleaned = raw_response.strip()
                if "```json" in cleaned:
                    cleaned = cleaned.split("```json")[1].split("```")[0].strip()
                elif "```" in cleaned:
                    cleaned = cleaned.split("```")[1].split("```")[0].strip()
                parsed = json.loads(cleaned)
                intent_decision = str(parsed.get("intent", "")).upper()
                reasoning = parsed.get("reasoning", "")
                logger.info(f"AJA Intent Router Decision: {intent_decision} (Reasoning: {reasoning})")
                if intent_decision in ["CHAT", "MISSION", "STATUS"]:
                    return intent_decision
        except Exception as e:
            logger.warning(f"LLM Intent Classification failed ({e}), falling back to safe CHAT default.")

        return "CHAT"


