import pytest
from unittest.mock import AsyncMock, MagicMock
from aja.utils.self_healer import SelfHealer
from aja.core.exceptions import ExecutionFailedError

def test_dummy_mode_raises_execution_failed_error():
    healer = SelfHealer(ai_key="dummy")
    with pytest.raises(ExecutionFailedError, match="requires a valid LLM key"):
        healer.heal("def foo():\n    return finaPrice;\n")

def test_healer_calls_real_gateway_when_valid_key_provided():
    mock_gw = MagicMock()
    mock_gw.chat = AsyncMock(return_value="def foo():\n    return correctedPrice;\n")

    healer = SelfHealer(ai_key="valid-test-key", gateway=mock_gw)
    fixed = healer.heal("def foo():\n    return unknwon;\n", error_log="NameError")

    assert "correctedPrice" in fixed
    mock_gw.chat.assert_called_once()
