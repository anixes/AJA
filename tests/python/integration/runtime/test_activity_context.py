import pytest
import os
from unittest.mock import MagicMock
from aja.runtime.execution.activity import ActivityContext, get_activity_context
from aja.orchestration.swarm import SwarmEngine

def test_activity_id_for_monotonicity_and_frames():
    ctx = ActivityContext(is_replay=False)
    id1 = ctx.activity_id_for("test_act")
    id2 = ctx.activity_id_for("test_act")
    assert id1 != id2
    assert "test_act" in id1
    assert "test_act" in id2

    # Using explicit sequence should bypass frame tracking
    id3 = ctx.activity_id_for("test_act", sequence=42)
    assert id3 == "test_act_42"

@pytest.mark.anyio
async def test_activity_context_in_direct_execution():
    engine = SwarmEngine(model="gpt-4", presenter=MagicMock())
    engine.dry_run = True
    
    # Mock chat to return empty/simulated prompt to exit quickly
    engine.gateway = MagicMock()
    async def mock_chat(*args, **kwargs):
        return ""
    engine.gateway.chat = mock_chat
    
    # Run execute_direct and verify it doesn't crash
    await engine.execute_direct("Perform basic check")
