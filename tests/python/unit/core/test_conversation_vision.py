"""Unit tests for ConversationCore image vision routing, Copilot vision header, and capability detection."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aja.core.conversation import ConversationCore, InMemorySessionStore
from aja.core.events import Delta, Final
from aja.llm import ModelRouter, _detect_message_capability
from aja.messaging.envelope import Attachment, InboundMessage, Kind
from aja.models.model_spec import ModelCapability, infer_capabilities
from aja.orchestration.context_window import compress_history


class _Registry:
    def get_schemas(self, interactive=True):
        return []


class _Executor:
    async def dispatch_tool_calls(self, tool_calls=None, **kw):
        return []


async def _drain(core: ConversationCore, msg: InboundMessage):
    return [ev async for ev in core.handle(msg)]


@pytest.mark.anyio
async def test_conversation_core_routes_image_bytes_via_chat_without_persisting_base64():
    captured = {}

    class VisionChatGateway:
        async def chat(self, model=None, prompt=None, system=None, tools=None, **kw):
            captured["model"] = model
            captured["prompt"] = prompt
            return "A red square icon."

    store = InMemorySessionStore()
    core = ConversationCore(
        gateway=VisionChatGateway(),
        tools_registry=_Registry(),
        executor=_Executor(),
        sessions=store,
        recall_enabled=False,
        model="copilot:gpt-4.1",
        loop_overrides={
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw,
            "trace_id_fn": lambda: "",
        },
    )

    img_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    msg = InboundMessage(
        surface="pwa",
        chat_id="vision-1",
        user_id="operator",
        text="What is in this screenshot?",
        kind=Kind.IMAGE,
        attachments=[
            Attachment(kind="image", data=img_bytes, mime="image/png", name="shot.png")
        ],
    )
    events = await _drain(core, msg)
    finals = [e for e in events if isinstance(e, Final)]
    assert finals and finals[-1].text == "A red square icon."
    assert any(isinstance(e, Delta) for e in events)

    # Gateway received multimodal content on the user's message (not on ephemeral [Memory Reminder])
    assert captured["model"] == "copilot:gpt-4.1"
    mm_msgs = [m for m in captured["prompt"] if isinstance(m.get("content"), list)]
    assert len(mm_msgs) == 1
    user_msg = mm_msgs[0]
    assert user_msg["content"][0] == {"type": "text", "text": "What is in this screenshot?\n[Attached image(s): shot.png]"}
    expected_b64 = base64.b64encode(img_bytes).decode("ascii")
    assert user_msg["content"][1] == {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{expected_b64}"},
    }

    # Persisted session history must NOT contain base64 blobs or ephemeral _image_parts
    saved = await store.load("vision-1")
    assert "_image_parts" not in saved
    assert isinstance(saved["history"][0]["content"], str)
    assert "data:image/png;base64" not in saved["history"][0]["content"]
    assert "shot.png" in saved["history"][0]["content"]


@pytest.mark.anyio
async def test_conversation_core_routes_image_via_stream_events_and_default_prompt():
    captured = {}

    class VisionStreamGateway:
        async def chat_stream_events(self, model=None, messages=None, system=None, tools=None, **kw):
            captured["model"] = model
            captured["messages"] = messages
            yield {"type": "text", "delta": "Screenshot "}
            yield {"type": "text", "delta": "looks green."}
            yield {"type": "done", "finish_reason": "stop"}

    core = ConversationCore(
        gateway=VisionStreamGateway(),
        tools_registry=_Registry(),
        executor=_Executor(),
        recall_enabled=False,
        model="copilot:gpt-4o",
        loop_overrides={
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw,
            "trace_id_fn": lambda: "",
        },
    )

    msg = InboundMessage(
        surface="pwa",
        chat_id="vision-stream",
        user_id="operator",
        text="",
        kind=Kind.IMAGE,
        attachments=[
            Attachment(kind="image", url="https://example.com/ui.png", mime="image/png", name="ui.png")
        ],
    )
    events = await _drain(core, msg)
    finals = [e for e in events if isinstance(e, Final)]
    assert finals and finals[-1].text == "Screenshot looks green."

    mm_msgs = [m for m in captured["messages"] if isinstance(m.get("content"), list)]
    assert len(mm_msgs) == 1
    user_msg = mm_msgs[0]
    assert "describe and analyze" in user_msg["content"][0]["text"].lower()
    assert user_msg["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "https://example.com/ui.png"},
    }


@pytest.mark.anyio
async def test_conversation_core_routes_mission_like_image_prompt_to_chat():
    captured = {}

    class VisionGateway:
        async def chat(self, model=None, prompt=None, **kw):
            captured["prompt"] = prompt
            return "Move the button padding up 4px."

    core = ConversationCore(
        gateway=VisionGateway(),
        tools_registry=_Registry(),
        executor=_Executor(),
        recall_enabled=False,
        swarm_missions_enabled=True,
        model="copilot:gpt-4.1",
        loop_overrides={
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw,
            "trace_id_fn": lambda: "",
        },
    )
    msg = InboundMessage(
        surface="pwa",
        chat_id="vision-mission",
        user_id="operator",
        text="fix the button alignment in this screenshot",
        kind=Kind.IMAGE,
        attachments=[Attachment(kind="image", data=b"\x89PNG\r\n\x1a\n123", mime="image/png", name="ui.png")],
    )
    events = await _drain(core, msg)
    finals = [e for e in events if isinstance(e, Final)]
    assert finals and "padding" in finals[-1].text
    mm_msgs = [m for m in captured["prompt"] if isinstance(m.get("content"), list)]
    assert len(mm_msgs) == 1


@pytest.mark.anyio
async def test_copilot_adapter_sets_vision_header_only_on_image_requests():
    from aja_copilot.adapter import CopilotAdapter

    captured_headers = []

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}

    class FakeSession:
        def post(self, url, json=None, headers=None):
            captured_headers.append(dict(headers or {}))
            return FakeResp()

    adapter = CopilotAdapter.__new__(CopilotAdapter)
    adapter.base_url = "https://api.githubcopilot.com"
    adapter.api_key = "test-api-token"
    adapter.extra_headers = {"Editor-Version": "vscode/test"}
    adapter._session_getter = lambda: FakeSession()
    adapter._session = None

    # 1. Image request must include Copilot-Vision-Request: true
    await adapter._chat_responses_api(
        model="gpt-4.1",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            }
        ],
        system="sys",
        tools=None,
        temperature=None,
        extra_body=None,
        retries=1,
    )
    # 2. Subsequent text-only request must NOT leak Copilot-Vision-Request
    await adapter._chat_responses_api(
        model="gpt-4.1",
        messages=[{"role": "user", "content": "plain text"}],
        system="sys",
        tools=None,
        temperature=None,
        extra_body=None,
        retries=1,
    )

    assert captured_headers[0].get("Copilot-Vision-Request") == "true"
    assert "Copilot-Vision-Request" not in captured_headers[1]


def test_model_router_detects_and_forwards_vision_capability():
    mm_prompt = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        }
    ]
    assert _detect_message_capability(mm_prompt) == "vision"
    assert _detect_message_capability([{"role": "user", "content": "hi"}]) is None
    assert _detect_message_capability("hi") is None

    seen_capabilities = []

    class FakeGW:
        async def chat(self, **kw):
            return "vision ok"

    def fake_get_gw(model_str, capability=None):
        seen_capabilities.append((model_str, capability))
        return FakeGW(), model_str

    router = ModelRouter(default_model="copilot:gpt-4.1")
    with patch("aja.llm.get_gateway_for_model", side_effect=fake_get_gw):
        res = asyncio.run(router.chat(model="copilot:gpt-4.1", prompt=mm_prompt))
        assert res == "vision ok"
        asyncio.run(router.chat(model="copilot:gpt-4.1", prompt="hello"))

    assert seen_capabilities == [
        ("copilot:gpt-4.1", "vision"),
        ("copilot:gpt-4.1", None),
    ]


def test_infer_capabilities_includes_gpt_4_1_and_gpt_5_vision():
    assert ModelCapability.VISION in infer_capabilities("gpt-4.1", provider="copilot")
    assert ModelCapability.VISION in infer_capabilities("gpt-4.1-mini", provider="copilot")
    assert ModelCapability.VISION in infer_capabilities("gpt-5.4-nano", provider="copilot")


def test_compress_history_handles_multimodal_base64_without_wiping_history():
    big_b64 = "A" * 300_000
    history = [
        {"role": "user", "content": "first objective"},
        {"role": "assistant", "content": "working on it"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check this screenshot"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{big_b64}"}},
            ],
        },
        {"role": "assistant", "content": "looks good"},
    ]
    compress_history(history, model="gpt-4.1", provider="copilot")
    assert len(history) == 4


@pytest.mark.anyio
async def test_direct_loop_keeps_image_parts_on_original_user_msg_after_tool_calls():
    """On iteration >= 2 after tool calls / feedback user messages, images stay on the original prompt."""
    from aja.orchestration.direct_loop import DirectLoopHooks, run_direct_loop

    calls = []

    class TwoStepGateway:
        async def chat(self, model=None, prompt=None, system=None, tools=None, **kw):
            calls.append(prompt)
            if len(calls) == 1:
                return {
                    "content": "",
                    "tool_calls": [{"id": "tc-1", "name": "noop", "arguments": "{}"}],
                }
            return "All done inspecting screenshot."

    history = [{"role": "user", "content": "Inspect this screenshot and run noop."}]
    img_parts = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]

    # Append a mid-turn feedback/guard user message on iteration 1 to simulate Batch Guard / nudge
    class ToolExecWithUserFeedback:
        async def dispatch_tool_calls(self, tool_calls=None, **kw):
            # Force a synthetic/feedback user message right after tool result inside history
            history.append({"role": "user", "content": "[Batch Guard: please analyze first.]"})
            return [SimpleNamespace(tool="noop", success=True, data="ok", error=None, stderr=None)]

    res = await run_direct_loop(
        "Inspect this screenshot and run noop.",
        gateway=TwoStepGateway(),
        tools_registry=_Registry(),
        executor=ToolExecWithUserFeedback(),
        session_history=history,
        model="copilot:gpt-4.1",
        provider="copilot",
        hooks=DirectLoopHooks(),
        history_compressor=lambda h, **kw: None,
        result_truncator=lambda s: s,
        trace_id_fn=lambda: "",
        image_parts=img_parts,
    )
    assert res and res["status"] == "completed"
    assert len(calls) == 2

    # On iteration 2, ONLY the original prompt message should carry image_parts —
    # NOT the [Batch Guard] user message appended mid-turn.
    iter2_mm = [m for m in calls[1] if isinstance(m.get("content"), list)]
    assert len(iter2_mm) == 1
    assert iter2_mm[0]["content"][0]["text"] == "Inspect this screenshot and run noop."
    assert iter2_mm[0]["content"][1] == img_parts[0]

    # Original session history stays text-only
    assert all(isinstance(m.get("content"), str) for m in history)


def test_webp_mime_and_url_validation_edge_cases():
    webp_header = b"RIFF\x10\x00\x00\x00WEBPVP8 "
    parts, loaded, bad = ConversationCore._build_image_parts(
        [
            Attachment(kind="image", data=webp_header, mime="application/octet-stream", name="pic.webp"),
            Attachment(kind="image", data=webp_header, mime="", name="noext"),
            Attachment(kind="image", url="HTTPS://example.com/a.png", mime="image/png", name="upper.png"),
            Attachment(kind="image", url="data:image/png;base64,", mime="image/png", name="empty-data.png"),
            Attachment(kind="image", url="data:image/png;base64,   ", mime="image/png", name="ws-data.png"),
        ]
    )
    assert loaded == ["pic.webp", "noext", "upper.png"]
    assert bad == ["empty-data.png", "ws-data.png"]
    assert parts[0]["image_url"]["url"].startswith("data:image/webp;base64,")
    assert parts[1]["image_url"]["url"].startswith("data:image/webp;base64,")
    assert parts[2]["image_url"]["url"] == "HTTPS://example.com/a.png"


@pytest.mark.anyio
async def test_natural_language_status_with_image_routes_to_chat():
    captured = {}

    class VisionGateway:
        async def chat(self, model=None, prompt=None, **kw):
            captured["prompt"] = prompt
            return "The dashboard shows the service is running."

    core = ConversationCore(
        gateway=VisionGateway(),
        tools_registry=_Registry(),
        executor=_Executor(),
        recall_enabled=False,
        model="copilot:gpt-4.1",
        loop_overrides={
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw,
            "trace_id_fn": lambda: "",
        },
    )
    msg = InboundMessage(
        surface="pwa",
        chat_id="vision-status-nl",
        user_id="operator",
        text="is it running?",
        kind=Kind.IMAGE,
        attachments=[Attachment(kind="image", data=b"\x89PNG\r\n\x1a\n123", mime="image/png", name="dash.png")],
    )
    events = await _drain(core, msg)
    finals = [e for e in events if isinstance(e, Final)]
    assert finals and "running" in finals[-1].text
    assert any(isinstance(m.get("content"), list) for m in captured["prompt"])


@pytest.mark.anyio
async def test_ephemeral_image_parts_cleaned_on_exception():
    shared_session = {"history": [], "tasks": [], "active_agent": "generalist"}

    class SharedStore:
        async def load(self, chat_id):
            return shared_session

        async def save(self, chat_id, data):
            pass

    class ExplodingGateway:
        async def chat(self, **kw):
            raise RuntimeError("boom")

    class DirectSessionCore(ConversationCore):
        async def _stage_intake(self, msg):
            return shared_session

    core = DirectSessionCore(
        gateway=ExplodingGateway(),
        tools_registry=_Registry(),
        executor=_Executor(),
        sessions=SharedStore(),
        recall_enabled=False,
        model="copilot:gpt-4.1",
        loop_overrides={
            "history_compressor": lambda history, **kw: None,
            "result_truncator": lambda raw: raw,
            "trace_id_fn": lambda: "",
        },
    )
    msg = InboundMessage(
        surface="pwa",
        chat_id="vision-exc",
        user_id="operator",
        text="look",
        kind=Kind.IMAGE,
        attachments=[Attachment(kind="image", data=b"\x89PNG\r\n\x1a\n123", mime="image/png", name="x.png")],
    )
    events = await _drain(core, msg)
    assert events
    assert "_image_parts" not in shared_session
    assert "_working_history" not in shared_session
    assert "_recall_block" not in shared_session
