import pytest
from aja.gateway.orchestrator import UnifiedGateway

pytestmark = pytest.mark.anyio


@pytest.mark.anyio
async def test_layer1_deterministic_slash_commands():
    gw = UnifiedGateway()
    assert await gw.route_intent("/swarm do complex task") == "MISSION"
    assert await gw.route_intent("/status") == "STATUS"
    assert await gw.route_intent("/health") == "STATUS"
    assert await gw.route_intent("/doctor") == "STATUS"

@pytest.mark.anyio
async def test_layer1_image_context_is_chat():
    gw = UnifiedGateway()
    assert await gw.route_intent("What is in this image?", has_image=True) == "CHAT"

@pytest.mark.anyio
async def test_layer2_short_conversational():
    gw = UnifiedGateway()
    assert await gw.route_intent("hello there") == "CHAT"
    assert await gw.route_intent("how are you doing today") == "CHAT"
    assert await gw.route_intent("thanks for the help") == "CHAT"

@pytest.mark.anyio
async def test_layer2_questions():
    gw = UnifiedGateway()
    assert await gw.route_intent("What is Python?") == "CHAT"
    assert await gw.route_intent("Why does this happen?") == "CHAT"

@pytest.mark.anyio
async def test_layer3_mission_heuristic(monkeypatch):
    import json
    from unittest.mock import MagicMock

    import aja.gateway.orchestrator as orchestrator_mod

    gw = UnifiedGateway()
    mock_completion = MagicMock(
        return_value=json.dumps({"intent": "MISSION", "reasoning": "build and install command"})
    )
    monkeypatch.setattr(orchestrator_mod, "completion", mock_completion)
    # Complex mission with shell token "run" and length > 6 words should reach Layer 3 offline
    res = await gw.route_intent("Please run the build script and install all dependencies now", history=[])
    assert res == "MISSION"
    mock_completion.assert_called_once()

    # Failure in Layer 3 falls back safely to CHAT without propagating exceptions
    monkeypatch.setattr(orchestrator_mod, "completion", MagicMock(side_effect=RuntimeError("offline")))
    assert await gw.route_intent("Please run the build script and install all dependencies now", history=[]) == "CHAT"
