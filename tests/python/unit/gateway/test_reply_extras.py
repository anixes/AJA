"""Regression tests for reply_extras document delivery and file handle lifecycle."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aja.gateway.reply_extras as reply_extras


def test_send_documents_closes_file_handles(tmp_path):
    report = tmp_path / "report.txt"
    report.write_text("summary", encoding="utf-8")

    seen_handles = []

    async def fake_send_document(chat_id, document, caption=""):
        seen_handles.append(document)
        assert document.closed is False
        assert document.read() == b"summary"

    bot = MagicMock()
    bot.send_document = AsyncMock(side_effect=fake_send_document)

    delivered, failed = asyncio.run(
        reply_extras.send_documents(bot, "chat-1", [report], caption="here")
    )

    assert delivered == [report]
    assert failed == []
    assert len(seen_handles) == 1
    assert seen_handles[0].closed is True
    # Windows rejects unlinking an open handle; verify it is completely unlocked.
    report.unlink()


def test_send_documents_skips_oversized_files(tmp_path, monkeypatch):
    huge = tmp_path / "huge.bin"
    huge.write_bytes(b"12345")
    monkeypatch.setattr(reply_extras, "MAX_DOCUMENT_BYTES", 4)

    bot = MagicMock()
    bot.send_document = AsyncMock()

    delivered, failed = asyncio.run(reply_extras.send_documents(bot, "chat-1", [huge]))

    assert delivered == []
    assert len(failed) == 1 and "too large" in failed[0]
    bot.send_document.assert_not_called()
