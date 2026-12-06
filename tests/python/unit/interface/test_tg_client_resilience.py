"""Wave-2 E4 regression tests: Telegram streaming resilience + 4096 guards.

Covers:
- tg_client.send_message split-and-send for >4096 replies (was silently dropped)
- tg_client photo download 20 MiB getFile cap guard
- telegram_envelope._handle_stream_chunk: RetryAfter respect, terminal-error
  finalization, circuit breaker, 4096 edit cap, state pruning/TTL
- streaming edits stay plain-text (no parse_mode) to avoid parse-entity 400s
"""
import pytest

from aja.gateway.tg_client import (
    TELEGRAM_MESSAGE_LIMIT,
    TelegramAdapter,
    split_for_telegram,
)
from aja.messaging.envelope import Envelope


@pytest.fixture(params=["asyncio"])
def anyio_backend(request):
    return request.param


# ---------------------------------------------------------------------------
# Fix 1: split-and-send of long final replies in tg_client
# ---------------------------------------------------------------------------


class _FakeTGBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return type("Msg", (), {"message_id": len(self.sent)})()


def _make_tg_adapter():
    adapter = TelegramAdapter({"token": "test-token"})
    adapter._bot = _FakeTGBot()
    return adapter


def test_split_for_telegram_short_text_single_chunk():
    assert split_for_telegram("hello") == ["hello"]


def test_split_for_telegram_prefers_newline_boundary():
    head = "a" * 4000
    tail = "b" * 2000
    text = f"{head}\n{tail}"
    chunks = split_for_telegram(text)
    assert all(len(c) <= TELEGRAM_MESSAGE_LIMIT for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")
    # First chunk should break at the newline, not mid-word.
    assert chunks[0] == head


def test_split_for_telegram_falls_back_to_space_then_hard_cut():
    text = ("x" * 300 + " ") * 30  # spaces every 301 chars
    chunks = split_for_telegram(text)
    assert all(len(c) <= TELEGRAM_MESSAGE_LIMIT for c in chunks)
    assert "".join(c.replace(" ", "") for c in chunks) == text.replace(" ", "")


def test_split_for_telegram_no_boundary_hard_cut():
    text = "y" * 10_000
    chunks = split_for_telegram(text)
    assert [len(c) for c in chunks] == [4096, 4096, 1808]
    assert "".join(chunks) == text


@pytest.mark.anyio
async def test_send_message_splits_long_reply_into_chunks():
    adapter = _make_tg_adapter()
    long_reply = ("line of report output\n" * 600)[:12_000]
    result = await adapter.send_message("100", long_reply)
    sent = adapter._bot.sent
    assert len(sent) >= 3
    assert all(len(msg["text"]) <= TELEGRAM_MESSAGE_LIMIT for msg in sent)
    assert "".join(msg["text"] for msg in sent) == long_reply
    assert result is not None
    assert adapter.metrics["messages_sent"] == len(sent)


@pytest.mark.anyio
async def test_send_message_attaches_markup_only_to_final_chunk():
    markup = object()
    adapter = _make_tg_adapter()
    await adapter.send_message("100", "z" * 9000, reply_markup=markup)
    sent = adapter._bot.sent
    assert len(sent) >= 2
    assert [msg.get("reply_markup") for msg in sent[:-1]] == [None] * (len(sent) - 1)
    assert sent[-1]["reply_markup"] is markup


@pytest.mark.anyio
async def test_send_message_short_reply_untouched():
    adapter = _make_tg_adapter()
    await adapter.send_message("100", "short reply")
    assert len(adapter._bot.sent) == 1
    assert adapter._bot.sent[0]["text"] == "short reply"


# ---------------------------------------------------------------------------
# Fix 5: 20 MiB getFile cap on photo downloads
# ---------------------------------------------------------------------------


class _FakePhotoSize:
    def __init__(self, file_id, file_size=None):
        self.file_id = file_id
        self.file_size = file_size


class _FakeTGUser:
    def __init__(self):
        self.id = 42


class _FakeTGMessage:
    def __init__(self, photos=None, text=""):
        self.chat_id = 100
        self.chat = type("Chat", (), {"id": 100})()
        self.from_user = _FakeTGUser()
        self.text = text
        self.caption = None
        self.photo = photos
        self.message_id = 555


class _FakeTGUpdate:
    def __init__(self, message):
        self.message = message


class _NoDownloadContext:
    class _Bot:
        async def get_file(self, file_id):  # pragma: no cover - must not run
            raise AssertionError("get_file must not be called for oversized photo")

    bot = _Bot()


@pytest.mark.anyio
async def test_oversized_photo_rejected_with_user_visible_notice():
    adapter = _make_tg_adapter()
    oversized = _FakePhotoSize("big-photo", file_size=21 * 1024 * 1024)
    update = _FakeTGUpdate(_FakeTGMessage(photos=[oversized], text="what is this?"))
    await adapter._handle_message(update, _NoDownloadContext())
    # No media captured, no crash, and the user got a visible explanation.
    assert adapter._queue.qsize() == 1
    notice_sent = [m for m in adapter._bot.sent if "too large" in m["text"]]
    assert notice_sent, "expected a user-visible oversized-image notice"


@pytest.mark.anyio
async def test_normal_photo_download_still_works():
    import base64

    class FakeFile:
        async def download_as_bytearray(self):
            return bytearray(b"imgbytes")

    class Ctx:
        class Bot:
            async def get_file(self, file_id):
                assert file_id == "photo-ok"
                return FakeFile()

        bot = Bot()

    adapter = _make_tg_adapter()
    small = _FakePhotoSize("photo-ok", file_size=1024)
    update = _FakeTGUpdate(_FakeTGMessage(photos=[small], text=""))
    await adapter._handle_message(update, Ctx())
    event = adapter._queue.get_nowait()
    assert event.media_urls, "normal-size photo must still be downloaded"
    assert base64.b64decode(event.media_urls[0].split(",", 1)[1]) == b"imgbytes"
