import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock
from aja.gateway.vision import VisionBridge
from aja.core.exceptions import CapabilityUnavailableError

def test_vision_bridge_calls_gateway_describe_multimodal(tmp_path):
    mock_gw = MagicMock()
    mock_gw.describe_multimodal = AsyncMock(return_value="A diagram showing AJA agent architecture.")

    bridge = VisionBridge(cache_dir=str(tmp_path), gateway=mock_gw)
    description = asyncio.run(bridge.describe_image(b"\x89PNG\r\n\x1a\nfake_image_bytes", ext=".png"))

    assert "diagram showing AJA agent architecture" in description
    assert "Semantic description pending" not in description

def test_vision_bridge_calls_gateway_chat_fallback(tmp_path):
    mock_gw = MagicMock(spec=["chat"])
    mock_gw.chat = AsyncMock(return_value="A photo of a dog sitting in grass.")

    bridge = VisionBridge(cache_dir=str(tmp_path), gateway=mock_gw)
    description = asyncio.run(bridge.describe_image(b"fake_image_bytes", ext=".jpg"))

    assert "dog sitting in grass" in description
    assert "Semantic description pending" not in description

def test_vision_bridge_raises_capability_unavailable_if_no_gateway(tmp_path):
    bridge = VisionBridge(cache_dir=str(tmp_path), gateway=None)
    with pytest.raises(CapabilityUnavailableError, match="VLM Gateway not configured"):
        asyncio.run(bridge.describe_image(b"fake_image_bytes", ext=".jpg"))
