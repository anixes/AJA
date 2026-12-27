"""P2 Telegram daily-driver & Tier 3 unit tests."""

import asyncio
import contextlib
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("telegram")

import aja.gateway.audio_transcriber as transcriber_mod
import aja.gateway.orchestrator as orch_mod
from aja.gateway.base import MessageEvent, MessageType
from aja.gateway.orchestrator import TELEGRAM_HOME_KEY, UnifiedGateway, _extract_reminder_parts, _session_key
from aja.gateway.reply_extras import send_documents
from aja.gateway.telegram_menu import CORE_COMMANDS
from aja.gateway.tg_client import (
    STATUS_BUBBLE_INITIAL_TEXT,
    StatusBubble,
    TelegramAdapter,
    continuous_chat_action,
)
from aja.interface.tui_widgets.sessions import FileSessionStore


@pytest.fixture(params=["asyncio"])
def anyio_backend(request):
    return request.param


class _FakeBot:
    def __init__(self, username: str = "ajabot", bot_id: int = 999):
        self.username = username
        self.id = bot_id
        self.sent = []
        self.edits = []
        self.deletes = []
        self.reactions = []
        self.actions = []
        self.documents = []
        self._fail_parse_once = False

    async def send_message(self, chat_id, text, **kwargs):
        if self._fail_parse_once and kwargs.get("parse_mode") is not None:
            self._fail_parse_once = False
            raise RuntimeError("BadRequest: Can't parse entities: can't find end of the entity")
        msg_id = len(self.sent) + 1
        rec = {"chat_id": chat_id, "text": text, "message_id": msg_id, **kwargs}
        self.sent.append(rec)
        return SimpleNamespace(chat_id=chat_id, text=text, message_id=msg_id)

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})

    async def delete_message(self, chat_id, message_id):
        self.deletes.append((chat_id, message_id))

    async def set_message_reaction(self, chat_id, message_id, reaction, **kwargs):
        self.reactions.append((chat_id, message_id, reaction))

    async def send_chat_action(self, chat_id, action, **kwargs):
        self.actions.append({"chat_id": chat_id, "action": action, **kwargs})

    async def send_document(self, chat_id, document, caption="", **kwargs):
        self.documents.append({"chat_id": chat_id, "caption": caption, **kwargs})


class _FakeGatewayState:
    def __init__(self):
        self.sessions = {}

    def get_session(self, key):
        data = self.sessions.get(str(key))
        if data is None:
            return {"history": [], "metadata": {}}
        return {**data, "history": list(data.get("history", []))}

    def update_session(self, key, update):
        cur = self.get_session(key)
        cur.update(update)
        self.sessions[str(key)] = cur

    def append_history(self, key, entry, max_items=50):
        cur = self.get_session(key)
        hist = list(cur.get("history", []))
        hist.append(entry)
        cur["history"] = hist[-max_items:]
        self.sessions[str(key)] = cur


class _FakeMemory:
    def __init__(self, missions=None):
        self._missions = list(missions or [])

    def list_missions(self, status=None):
        if status is None:
            return list(self._missions)
        return [m for m in self._missions if m.get("status") == status]

    def get_active_workers(self, timeout_seconds=120):
        return [{"name": "worker-1", "pid": 1234}]


def _make_gateway_with_adapter(missions=None):
    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "test:model"
    gw._open_gateway_warned = False
    gw.gateway_state = _FakeGatewayState()
    gw.aja_memory = _FakeMemory(missions=missions)
    gw.active_telemetry_bridges = set()
    gw.error_policy = None
    adapter = TelegramAdapter({"token": "test-token"})
    adapter._bot = _FakeBot()
    adapter.gateway = gw
    adapter.start_tail = MagicMock()
    gw.telegram_adapter = adapter
    return gw, adapter


# ---------------------------------------------------------------------------
# 1. Menu command routing & zero leaked StatusBubble
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_route_intent_p2_commands():
    gw, _ = _make_gateway_with_adapter()
    assert await gw.route_intent("/help") == "HELP"
    assert await gw.route_intent("/help@ajabot") == "HELP"
    assert await gw.route_intent("/missions") == "MISSIONS_LIST"
    assert await gw.route_intent("/missions@ajabot") == "MISSIONS_LIST"
    assert await gw.route_intent("/clear") == "CLEAR_SESSION"
    assert await gw.route_intent("/sethome") == "SET_HOME"
    assert await gw.route_intent("/doctor") == "STATUS"
    assert await gw.route_intent("/kanban") == "STATUS"


@pytest.mark.anyio
async def test_help_missions_doctor_sethome_finalize_status_bubble(monkeypatch):
    monkeypatch.setattr(UnifiedGateway, "_is_telegram_user_authorized", lambda self, ev: True)
    missions = [
        {
            "mission_id": "M-1",
            "status": "DONE",
            "goal": "Deploy staging service",
            "result_summary": "Deployed cleanly",
            "updated_at": "2026-12-27T08:00:00Z",
        }
    ]
    gw, adapter = _make_gateway_with_adapter(missions=missions)

    # /help
    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="100", user_id="1", message_type=MessageType.TEXT, text="/help", message_id="1")
    )
    assert len(adapter._bot.edits) == 1
    help_text = adapter._bot.edits[-1]["text"]
    assert help_text != STATUS_BUBBLE_INITIAL_TEXT
    for cmd, _ in CORE_COMMANDS:
        assert f"/{cmd}" in help_text
    assert "/sethome" in help_text
    assert "/workspaces" in help_text

    # /missions
    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="100", user_id="1", message_type=MessageType.TEXT, text="/missions", message_id="2")
    )
    missions_text = adapter._bot.edits[-1]["text"]
    assert "M-1" in missions_text
    assert "Deploy staging service" in missions_text
    assert "Deployed cleanly" in missions_text

    # /missions empty
    gw.aja_memory = _FakeMemory(missions=[])
    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="100", user_id="1", message_type=MessageType.TEXT, text="/missions", message_id="3")
    )
    assert "No missions yet" in adapter._bot.edits[-1]["text"]

    # /doctor calls run_diagnostics() off-loop and renders compact summary
    def _fake_diag():
        return [("Config Validation", True, "ok"), ("Memory Manager", False, "timeout")]

    with patch("aja.utils.diagnostics.run_diagnostics", _fake_diag):
        await gw.handle_gateway_event(
            MessageEvent(platform="telegram", chat_id="100", user_id="1", message_type=MessageType.TEXT, text="/doctor", message_id="4")
        )
    doc_text = adapter._bot.edits[-1]["text"]
    assert "1/2 OK" in doc_text
    assert "Config Validation" in doc_text
    assert "Memory Manager" in doc_text

    # /sethome persists __telegram_home__ + starts tail
    await gw.handle_gateway_event(
        MessageEvent(
            platform="telegram",
            chat_id="-100555",
            user_id="1",
            message_type=MessageType.TEXT,
            text="/sethome",
            message_id="5",
            thread_id="42",
        )
    )
    saved = gw.gateway_state.get_session(TELEGRAM_HOME_KEY)
    assert saved["home_chat_id"] == "-100555"
    assert saved["home_thread_id"] == "42"
    adapter.start_tail.assert_called_once_with("-100555")
    assert "topic `42`" in adapter._bot.edits[-1]["text"]


@pytest.mark.anyio
async def test_clear_resets_file_store_and_gateway_state_without_booting_core(tmp_path, monkeypatch):
    monkeypatch.setattr(UnifiedGateway, "_is_telegram_user_authorized", lambda self, ev: True)
    gw, adapter = _make_gateway_with_adapter()

    # Seed FileSessionStore with non-default title + metadata + history
    store = FileSessionStore(base_dir=tmp_path / "sessions")
    await store.save(
        "100",
        {
            "title": "My custom chat",
            "model": "ollama/qwen3",
            "active_agent": "coder",
            "workspace": str(tmp_path / "ws"),
            "created_at": "2026-01-01T00:00:00+00:00",
            "history": [{"role": "user", "content": "hi"}],
            "tasks": [{"t": 1}],
        },
    )
    gw.gateway_state.update_session("100", {"history": [{"role": "user", "text": "hi"}], "last_image_url": "data:image/png;base64,abc"})

    # Make sure _get_conversation_core is NEVER called
    gw._get_conversation_core = MagicMock(side_effect=AssertionError("must not boot ConversationCore"))

    import aja.interface.tui_widgets.sessions as sessions_mod

    monkeypatch.setattr(sessions_mod, "_default_data_dir", lambda: tmp_path)

    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="100", user_id="1", message_type=MessageType.TEXT, text="/clear", message_id="9")
    )

    gw._get_conversation_core.assert_not_called()
    cleared_file = await store.load("100")
    assert cleared_file["history"] == []
    assert cleared_file["tasks"] == []
    assert cleared_file["title"] == "New session"
    assert cleared_file["model"] == "ollama/qwen3"
    assert cleared_file["active_agent"] == "coder"
    assert cleared_file["workspace"] == str(tmp_path / "ws")
    assert cleared_file["created_at"] == "2026-01-01T00:00:00+00:00"

    cleared_gs = gw.gateway_state.get_session("100")
    assert cleared_gs["history"] == []
    assert cleared_gs["last_image_url"] is None
    assert "cleared" in adapter._bot.edits[-1]["text"].lower()


# ---------------------------------------------------------------------------
# 2. create_reminder() NL extraction
# ---------------------------------------------------------------------------


def test_extract_reminder_parts():
    assert _extract_reminder_parts("remind me to call mom tomorrow 3pm") == ("call mom", "tomorrow 3pm")
    assert _extract_reminder_parts("remind me in 10 minutes to check deploy") == ("check deploy", "in 10 minutes")
    assert _extract_reminder_parts("remind me check deploy in 2 hours") == ("check deploy", "in 2 hours")
    assert _extract_reminder_parts("remind me standup at 9:30am") == ("standup", "at 9:30am")
    assert _extract_reminder_parts("remind me to take out the trash in 1 day") == ("take out the trash", "in 1 day")
    assert _extract_reminder_parts("remind me to ping in 1 second") == ("ping", "in 1 second")
    assert _extract_reminder_parts("remind me to call mom at 3pm tomorrow") == ("call mom", "at 3pm tomorrow")
    assert _extract_reminder_parts("remind me to call mom at 3pm today") == ("call mom", "at 3pm today")
    assert _extract_reminder_parts("remind me to check PR at 3:00 p.m.") == ("check PR", "at 3:00 p.m.")
    assert _extract_reminder_parts("remind me to call mom tomorrow at 3:00 p.m.") == ("call mom", "tomorrow at 3:00 p.m.")
    from datetime import datetime
    from aja.utils.nl_time import parse_nl_time

    now = datetime(2026, 12, 27, 10, 0, 0)
    assert parse_nl_time(_extract_reminder_parts("remind me to take out the trash in 1 day")[1], now=now) == datetime(2026, 12, 28, 10, 0, 0)
    assert parse_nl_time(_extract_reminder_parts("remind me to ping in 1 second")[1], now=now) == datetime(2026, 12, 27, 10, 0, 1)
    assert parse_nl_time(_extract_reminder_parts("remind me to call mom at 3pm tomorrow")[1], now=now) == datetime(2026, 12, 28, 15, 0, 0)
    assert parse_nl_time(_extract_reminder_parts("remind me to call mom at 3pm today")[1], now=now) == datetime(2026, 12, 27, 15, 0, 0)
    assert parse_nl_time(_extract_reminder_parts("remind me to call mom tomorrow at 3:00 p.m.")[1], now=now) == datetime(2026, 12, 28, 15, 0, 0)
    task, when = _extract_reminder_parts("remind me to buy milk")
    assert task == "buy milk"
    assert when == ""


@pytest.mark.anyio
async def test_reminder_intent_passes_when_raw_and_prompts_when_missing(monkeypatch):
    monkeypatch.setattr(UnifiedGateway, "_is_telegram_user_authorized", lambda self, ev: True)
    gw, adapter = _make_gateway_with_adapter()
    calls = []

    def _fake_create_reminder(task, when_raw, chat_id=None, platform=None):
        calls.append((task, when_raw, chat_id, platform))
        return {"job_id": "J-1", "run_at": "2026-12-28T15:00:00"}

    with patch("aja.scheduler.cron_scheduler.create_reminder", _fake_create_reminder):
        await gw.handle_gateway_event(
            MessageEvent(
                platform="telegram",
                chat_id="100",
                user_id="1",
                message_type=MessageType.TEXT,
                text="remind me to call mom tomorrow 3pm",
                message_id="10",
            )
        )
        assert calls == [("call mom", "tomorrow 3pm", "100", "telegram")]
        assert "Saved" in adapter._bot.edits[-1]["text"]

        # Missing time clause -> clear prompt, no TypeError, no create_reminder call
        await gw.handle_gateway_event(
            MessageEvent(
                platform="telegram",
                chat_id="100",
                user_id="1",
                message_type=MessageType.TEXT,
                text="remind me to call mom",
                message_id="11",
            )
        )
        assert len(calls) == 1
        assert "Couldn't find a time" in adapter._bot.edits[-1]["text"]


# ---------------------------------------------------------------------------
# 3. send_message() chunked parse_mode & 400 retry
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_send_message_drops_parse_mode_on_multi_chunk_and_preserves_single():
    adapter = TelegramAdapter({"token": "test-token"})
    adapter._bot = _FakeBot()
    markup = object()

    await adapter.send_message("100", "*hello*", parse_mode="Markdown", reply_markup=markup)
    assert adapter._bot.sent[-1]["parse_mode"] == "Markdown"
    assert adapter._bot.sent[-1]["reply_markup"] is markup

    adapter._bot.sent.clear()
    await adapter.send_message("100", "x" * 9000, parse_mode="Markdown", reply_markup=markup)
    assert len(adapter._bot.sent) >= 2
    assert all(m["parse_mode"] is None for m in adapter._bot.sent)
    assert all(m.get("reply_markup") is None for m in adapter._bot.sent[:-1])
    assert adapter._bot.sent[-1]["reply_markup"] is markup


@pytest.mark.anyio
async def test_send_message_retries_plain_text_on_parse_entity_error():
    adapter = TelegramAdapter({"token": "test-token"})
    adapter._bot = _FakeBot()
    adapter._bot._fail_parse_once = True

    res = await adapter.send_message("100", "broken *markdown", parse_mode="Markdown")
    assert res is not None
    assert len(adapter._bot.sent) == 1
    assert adapter._bot.sent[0]["parse_mode"] is None
    assert adapter.metrics["messages_sent"] == 1
    assert adapter.metrics["send_failures"] == 0


# ---------------------------------------------------------------------------
# 4. Group require_mention + observe mode
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_group_require_mention_observe_mode_and_triggers(monkeypatch):
    monkeypatch.setenv("AJA_TELEGRAM_REQUIRE_MENTION", "1")
    gw, adapter = _make_gateway_with_adapter()

    # Unmentioned supergroup message: skip ack, skip queue, record observe history
    unmentioned = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            text="just chatting with teammates",
            caption=None,
            entities=None,
            caption_entities=None,
            reply_to_message=None,
            message_id=10,
            message_thread_id=7,
        )
    )
    ev = await adapter._handle_message(unmentioned, None)
    assert ev is None
    assert adapter._queue.qsize() == 0
    assert adapter._bot.reactions == []
    hist = gw.gateway_state.get_session("-1001:thread:7")["history"]
    assert len(hist) == 1
    assert hist[0]["observed"] is True
    assert hist[0]["text"] == "just chatting with teammates"

    # Reply to a DIFFERENT bot -> still ignored
    reply_other_bot = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            text="hey other bot",
            caption=None,
            entities=None,
            caption_entities=None,
            reply_to_message=SimpleNamespace(from_user=SimpleNamespace(id=777, is_bot=True, username="otherbot")),
            message_id=11,
        )
    )
    assert await adapter._handle_message(reply_other_bot, None) is None

    # Reply to THIS bot -> allowed
    reply_self = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            text="follow up question",
            caption=None,
            entities=None,
            caption_entities=None,
            reply_to_message=SimpleNamespace(from_user=SimpleNamespace(id=999, is_bot=True, username="ajabot")),
            message_id=12,
        )
    )
    ev2 = await adapter._handle_message(reply_self, None)
    assert ev2 is not None
    assert adapter._queue.qsize() == 1

    # @ajabot mention entity -> allowed
    mentioned = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="group"),
            from_user=SimpleNamespace(id=42),
            text="@ajabot status please",
            caption=None,
            entities=[SimpleNamespace(type="mention", offset=0, length=7)],
            caption_entities=None,
            reply_to_message=None,
            message_id=13,
        )
    )
    ev3 = await adapter._handle_message(mentioned, None)
    assert ev3 is not None

    # Emoji-prefixed /cmd@ajabot with UTF-16 entity offset -> allowed
    emoji_text = "🔥 /status@ajabot please"
    cmd_start_u16 = len("🔥 ".encode("utf-16-le")) // 2
    cmd_len_u16 = len("/status@ajabot".encode("utf-16-le")) // 2
    emoji_cmd = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            text=emoji_text,
            caption=None,
            entities=[SimpleNamespace(type="bot_command", offset=cmd_start_u16, length=cmd_len_u16)],
            caption_entities=None,
            reply_to_message=None,
            message_id=16,
        )
    )
    assert await adapter._handle_message(emoji_cmd, None) is not None

    # caption_entities text_mention matching bot_id -> allowed
    caption_mention = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=-1001,
            chat=SimpleNamespace(id=-1001, type="supergroup"),
            from_user=SimpleNamespace(id=42),
            text=None,
            caption="check this image",
            entities=None,
            caption_entities=[
                SimpleNamespace(type="text_mention", user=SimpleNamespace(id=999))
            ],
            reply_to_message=None,
            message_id=17,
        )
    )
    assert await adapter._handle_message(caption_mention, None) is not None

    # Private chat & fake without chat.type -> unaffected
    private_msg = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=50,
            chat=SimpleNamespace(id=50, type="private"),
            from_user=SimpleNamespace(id=42),
            text="hello privately",
            caption=None,
            message_id=14,
        )
    )
    assert await adapter._handle_message(private_msg, None) is not None

    no_type_msg = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=51,
            chat=SimpleNamespace(id=51),
            from_user=SimpleNamespace(id=42),
            text="legacy fake",
            caption=None,
            message_id=15,
        )
    )
    assert await adapter._handle_message(no_type_msg, None) is not None

    # Env disable -> allows unmentioned group msg
    monkeypatch.setenv("AJA_TELEGRAM_REQUIRE_MENTION", "0")
    assert await adapter._handle_message(unmentioned, None) is not None


# ---------------------------------------------------------------------------
# 5. message_thread_id topic-per-session isolation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_thread_id_isolates_sessions_and_forwards_kwarg(tmp_path, monkeypatch):
    monkeypatch.setattr(UnifiedGateway, "_is_telegram_user_authorized", lambda self, ev: True)
    gw, adapter = _make_gateway_with_adapter()

    assert _session_key("-1001", "7") == "-1001:thread:7"
    assert _session_key("100", None) == "100"

    seen_inbound_ids = []

    async def _fake_chat_via_core(ev, text, status_bubble=None):
        seen_inbound_ids.append(_session_key(ev.chat_id, ev.thread_id))
        return f"ok:{ev.thread_id}"

    gw._chat_via_core = _fake_chat_via_core

    # Topic 7
    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="-1001", user_id="1", message_type=MessageType.TEXT, text="topic a", message_id="1", thread_id="7")
    )
    # Topic 8
    await gw.handle_gateway_event(
        MessageEvent(platform="telegram", chat_id="-1001", user_id="1", message_type=MessageType.TEXT, text="topic b", message_id="2", thread_id="8")
    )
    assert seen_inbound_ids == ["-1001:thread:7", "-1001:thread:8"]
    assert adapter._bot.sent[0]["chat_id"] == "-1001"
    assert adapter._bot.sent[0]["message_thread_id"] == 7
    assert adapter._bot.sent[1]["chat_id"] == "-1001"
    assert adapter._bot.sent[1]["message_thread_id"] == 8

    # Private chat omits message_thread_id kwarg everywhere
    bot = _FakeBot()
    bubble = StatusBubble(bot, "100")
    await bubble.start()
    assert "message_thread_id" not in bot.sent[0]
    async with continuous_chat_action(bot, "100", interval=0.05):
        await asyncio.sleep(0.01)
    assert "message_thread_id" not in bot.actions[0]

    doc = tmp_path / "note.txt"
    doc.write_text("hi")
    await send_documents(bot, "100", [doc])
    assert "message_thread_id" not in bot.documents[0]
    await send_documents(bot, "-1001", [doc], message_thread_id=7)
    assert bot.documents[1]["message_thread_id"] == 7


# ---------------------------------------------------------------------------
# 6. Home-channel routing
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_home_channel_routing_and_event_field_preservation(monkeypatch):
    gw, adapter = _make_gateway_with_adapter()
    gw.gateway_state.update_session(TELEGRAM_HOME_KEY, {"home_chat_id": "-100555", "home_thread_id": "42"})
    adapter._chat_queues["-100555"] = asyncio.Queue()
    adapter._chat_queues["999"] = asyncio.Queue()

    # _make_event_handler preserves chat_id/platform/thread_id
    handler = adapter._make_event_handler("MISSION_COMPLETED")
    handler({"mission_id": "M-9", "message": "done", "chat_id": "999", "platform": "telegram", "thread_id": "3"})
    ev = adapter.telemetry_queue.get_nowait()
    adapter.telemetry_queue.task_done()
    assert ev["chat_id"] == "999"
    assert ev["platform"] == "telegram"
    assert ev["thread_id"] == "3"

    # Dispatcher routes addressed event only to chat 999, unaddressed (and empty chat_id)
    # only to home -100555, and skips non-telegram platform events.
    dispatcher = asyncio.create_task(adapter._dispatch_telemetry())
    try:
        await adapter.telemetry_queue.put({"event_id": "e1", "kind": "MISSION_COMPLETED", "message": "for 999", "chat_id": "999"})
        await adapter.telemetry_queue.put({"event_id": "e2", "kind": "MISSION_COMPLETED", "message": "unaddressed"})
        await adapter.telemetry_queue.put({"event_id": "e2b", "kind": "MISSION_COMPLETED", "message": "empty cid", "chat_id": "  ", "thread_id": ""})
        await adapter.telemetry_queue.put({"event_id": "e3", "kind": "MISSION_COMPLETED", "message": "slack only", "platform": "slack"})
        await asyncio.wait_for(adapter.telemetry_queue.join(), timeout=2.0)
    finally:
        dispatcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await dispatcher

    assert adapter._chat_queues["999"].qsize() == 1
    assert adapter._chat_queues["999"].get_nowait()["event_id"] == "e1"
    assert adapter._chat_queues["-100555"].qsize() == 2
    home_ev = adapter._chat_queues["-100555"].get_nowait()
    assert home_ev["event_id"] == "e2"
    assert home_ev["thread_id"] == "42"
    home_ev2 = adapter._chat_queues["-100555"].get_nowait()
    assert home_ev2["event_id"] == "e2b"
    assert home_ev2["thread_id"] == "42"


@pytest.mark.anyio
async def test_tail_events_forwards_thread_id_and_isolates_system_note_history():
    gw, adapter = _make_gateway_with_adapter()
    adapter.is_running = True
    q = asyncio.Queue()
    adapter._chat_queues["-100555"] = q
    await q.put(
        {
            "event_id": "evt-app",
            "kind": "AWAITING_APPROVAL",
            "target": "cmd-1",
            "status": "INFO",
            "message": "approve rm?",
            "thread_id": "42",
        }
    )
    await q.put(
        {
            "event_id": "evt-done",
            "kind": "MISSION_COMPLETED",
            "target": "M-5",
            "status": "SUCCESS",
            "message": "build green",
            "thread_id": "42",
        }
    )

    task = asyncio.create_task(adapter.tail_events("-100555"))
    try:
        await asyncio.wait_for(q.join(), timeout=2.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert len(adapter._bot.sent) == 2
    assert adapter._bot.sent[0]["message_thread_id"] == 42
    assert adapter._bot.sent[1]["message_thread_id"] == 42
    # System note lands in topic-isolated session key, NOT raw chat_id.
    assert gw.gateway_state.get_session("-100555")["history"] == []
    topic_hist = gw.gateway_state.get_session("-100555:thread:42")["history"]
    assert len(topic_hist) == 1
    assert "build green" in topic_hist[0]["text"]


@pytest.mark.anyio
async def test_send_message_forwards_thread_id_to_media_documents(tmp_path):
    adapter = TelegramAdapter({"token": "test-token"})
    adapter._bot = _FakeBot()
    doc = tmp_path / "report.txt"
    doc.write_text("ok")

    await adapter.send_message(
        "-100555",
        f"See attached.\nMEDIA: {doc}",
        message_thread_id=42,
    )
    assert adapter._bot.sent[0]["message_thread_id"] == 42
    assert len(adapter._bot.documents) == 1
    assert adapter._bot.documents[0]["message_thread_id"] == 42


@pytest.mark.anyio
async def test_run_telegram_gateway_preregisters_saved_home_tail(monkeypatch):
    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw.telegram_adapter = None
    gw.gateway_state = _FakeGatewayState()
    gw.gateway_state.update_session(
        TELEGRAM_HOME_KEY, {"home_chat_id": "-100888", "home_thread_id": "9"}
    )
    gw.active_telemetry_bridges = set()
    started_tails = []

    class _FakeAdapter:
        def __init__(self, token):
            self.token = token
            self.is_running = True

        async def start(self, gateway):
            return None

        def start_tail(self, chat_id):
            started_tails.append(chat_id)

        async def poll(self):
            raise asyncio.CancelledError()
            yield  # pragma: no cover

    monkeypatch.setattr(orch_mod, "TelegramAdapter", _FakeAdapter)
    monkeypatch.setattr(orch_mod, "TELEGRAM_ALLOWED_USER_ID", "111")

    with pytest.raises(asyncio.CancelledError):
        await gw.run_telegram_gateway("fake-token")

    assert started_tails == ["111", "-100888"]
    assert "-100888" in gw.active_telemetry_bridges


@pytest.mark.anyio
async def test_poll_lancedb_events_preserves_routing_fields(monkeypatch):
    adapter = TelegramAdapter({"token": "test-token"})
    adapter.is_running = True
    rows = [
        {
            "event_id": "evt-route-1",
            "kind": "MISSION_COMPLETED",
            "target": "M-7",
            "status": "success",
            "message": "finished",
            "metadata_json": json.dumps({"chat_id": "-100777", "platform": "telegram", "thread_id": 15}),
            "timestamp": "2026-12-27T08:00:00Z",
        }
    ]

    class _Query:
        def __init__(self, data):
            self._data = data

        def where(self, expr):
            return self

        def limit(self, n):
            return self

        def to_list(self):
            return list(self._data)

    class _Table:
        def __init__(self):
            self.calls = 0

        def search(self):
            self.calls += 1
            return _Query([] if self.calls == 1 else rows)

    import aja.memory.secretary as secretary

    table = _Table()
    monkeypatch.setattr(secretary, "get_aja_memory", lambda: SimpleNamespace(db=SimpleNamespace(open_table=lambda name: table)))

    task = asyncio.create_task(adapter._poll_lancedb_events())
    try:
        item = await asyncio.wait_for(adapter.telemetry_queue.get(), timeout=5.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert item["chat_id"] == "-100777"
    assert item["platform"] == "telegram"
    assert item["thread_id"] == "15"


# ---------------------------------------------------------------------------
# 7. audio_transcriber opt-in faster-whisper + docs typo
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_faster_whisper_opt_in_and_fallback(monkeypatch):
    orig_model = transcriber_mod._FASTER_WHISPER_MODEL
    orig_name = transcriber_mod._FASTER_WHISPER_MODEL_NAME
    transcriber_mod._FASTER_WHISPER_MODEL = None
    transcriber_mod._FASTER_WHISPER_MODEL_NAME = None

    try:
        # When AJA_STT_PREFER_LOCAL=1 and faster_whisper present -> used before cloud APIs
        monkeypatch.setenv("AJA_STT_PREFER_LOCAL", "1")
        monkeypatch.setenv("AJA_STT_LOCAL_MODEL", "tiny")
        monkeypatch.setenv("GOOGLE_API_KEY", "fake-gemini-key")

        class _FakeModel:
            def __init__(self, model_name):
                self.model_name = model_name

            def transcribe(self, path):
                return ([SimpleNamespace(text="hello"), SimpleNamespace(text="world")], None)

        gemini_mock = AsyncMock(return_value="from gemini")
        monkeypatch.setattr(transcriber_mod, "_transcribe_with_gemini", gemini_mock)

        with patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=_FakeModel)}):
            out = await transcriber_mod.transcribe_telegram_audio(b"oggbytes")
        assert out == "hello world"
        gemini_mock.assert_not_awaited()

        # When faster_whisper raises ImportError -> falls back cleanly to Gemini
        transcriber_mod._FASTER_WHISPER_MODEL = None
        transcriber_mod._FASTER_WHISPER_MODEL_NAME = None
        with patch.dict(sys.modules, {"faster_whisper": None}):
            out2 = await transcriber_mod.transcribe_telegram_audio(b"oggbytes")
        assert out2 == "from gemini"
        gemini_mock.assert_awaited_once()

        # When AJA_STT_PREFER_LOCAL is unset -> skips faster_whisper completely
        monkeypatch.delenv("AJA_STT_PREFER_LOCAL", raising=False)
        gemini_mock.reset_mock()
        with patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=MagicMock(side_effect=AssertionError("should not be called")))}):
            out3 = await transcriber_mod.transcribe_telegram_audio(b"oggbytes")
        assert out3 == "from gemini"
    finally:
        transcriber_mod._FASTER_WHISPER_MODEL = orig_model
        transcriber_mod._FASTER_WHISPER_MODEL_NAME = orig_name


def test_telegram_docs_reference_transcribe_telegram_audio():
    doc = Path(orch_mod.PROJECT_ROOT) / "docs" / "clients" / "TELEGRAM.md"
    text = doc.read_text(encoding="utf-8")
    assert "aja.gateway.audio_transcriber.transcribe_telegram_audio" in text
    assert "AudioTranscriber" not in text
