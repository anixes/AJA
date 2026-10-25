"""
Unit tests for conversation streaming, thinking extraction, and tool argument normalization.
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock

from aja.core.conversation import ConversationCore
from aja.core.events import Delta, Final, ThinkingDelta, ToolFinished, ToolStarted
from aja.messaging.envelope import InboundMessage


@pytest.mark.anyio
async def test_conversation_core_thinking_extraction_and_tool_args():
    """Verify that ConversationCore extracts <think> reasoning blocks into ThinkingDelta

    and normalizes tool arguments from 'args' instead of defaulting to empty '{}'.
    """
    mock_gateway = MagicMock()
    mock_tools_registry = MagicMock()
    mock_tools_registry.get_schemas.return_value = []

    mock_executor = MagicMock()
    mock_executor.dispatch_tool_calls = AsyncMock(return_value=[
        MagicMock(tool="search_vault", success=True)
    ])

    # Direct loop mock outcome:
    # First turn: returns <think> tag and tool call with 'args'
    # Second turn: returns final answer with <think> tag
    async def mock_run_direct_loop(*args, **kwargs):
        hooks = kwargs.get("hooks")
        # Trigger thinking hook
        if hooks and hooks.on_thinking:
            hooks.on_thinking("Analyzing operator identity...", "Step 1 Reasoning")

        # Trigger tool dispatch through wrapped executor
        executor = kwargs.get("executor")
        await executor.dispatch_tool_calls([
            {"tool": "search_vault", "args": {"query": "operator_identity"}}
        ])

        return {
            "status": "completed",
            "result": "<think>Synthesizing response for operator</think>\nSo: you're the Operator, I'm the agent.",
        }

    core = ConversationCore(
        gateway=mock_gateway,
        tools_registry=mock_tools_registry,
        executor=mock_executor,
    )

    with pytest.MonkeyPatch.context() as mp:
        import aja.orchestration.direct_loop
        mp.setattr(aja.orchestration.direct_loop, "run_direct_loop", mock_run_direct_loop)

        msg = InboundMessage(surface="cli", chat_id="test_stream", user_id="operator", text="who are you? who am I?")
        events = []
        async for ev in core.handle(msg):
            events.append(ev)

        # Verify event sequence
        types = [type(e) for e in events]
        assert ThinkingDelta in types
        assert ToolStarted in types
        assert ToolFinished in types
        assert Delta in types
        assert Final in types

        # Check tool args summary is normalized from 'args'
        tool_start = next(e for e in events if isinstance(e, ToolStarted))
        assert "query='operator_identity'" in tool_start.args_summary

        # Check thinking content
        thinkings = [e for e in events if isinstance(e, ThinkingDelta)]
        assert any("Analyzing operator identity..." in t.text for t in thinkings)
        assert any("Synthesizing response for operator" in t.text for t in thinkings)

        # Check final clean text has NO raw <think> tags
        final_ev = next(e for e in events if isinstance(e, Final))
        assert "<think>" not in final_ev.text
        assert "So: you're the Operator, I'm the agent." in final_ev.text

        # Verify Delta streaming occurred in multiple chunks (not single monolithic dump)
        deltas = [e for e in events if isinstance(e, Delta)]
        assert len(deltas) > 1
        full_streamed = "".join(d.text for d in deltas)
        assert full_streamed == final_ev.text
