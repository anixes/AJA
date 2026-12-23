import pytest
import typer
from unittest.mock import patch, MagicMock

from aja.orchestration.plan_gate import plan_gate

@pytest.mark.anyio
async def test_plan_gate_no_plan_needed():
    # Mock get_gateway_for_model to return needs_plan: false
    mock_gateway = MagicMock()

    async def mock_chat(*args, **kwargs):
        if "evaluation bot" in kwargs.get("system", ""):
            return '{"needs_plan": false}'
        return "unexpected call"

    mock_gateway.chat = mock_chat
    with patch("aja.llm.get_gateway_for_model", return_value=(mock_gateway, "mock-model")):
        result = await plan_gate("ls -l")
        assert result == "ls -l"


@pytest.mark.anyio
async def test_plan_gate_plan_needed_accepted():
    # Mock get_gateway_for_model to return needs_plan: true, then a plan
    mock_gateway = MagicMock()

    async def mock_chat(*args, **kwargs):
        if "evaluation bot" in kwargs.get("system", ""):
            return '{"needs_plan": true}'
        elif "execution plans" in kwargs.get("system", ""):
            return "1. Do A\n2. Do B"
        return ""

    mock_gateway.chat = mock_chat
    with (
        patch("aja.llm.get_gateway_for_model", return_value=(mock_gateway, "mock-model")),
        patch("rich.prompt.Prompt.ask", return_value="y"),
    ):
        result = await plan_gate("refactor the backend")
        assert "refactor the backend" in result
        assert "Execution Plan to follow" in result
        assert "1. Do A\n2. Do B" in result


@pytest.mark.anyio
async def test_plan_gate_plan_aborted():
    mock_gateway = MagicMock()

    async def mock_chat(*args, **kwargs):
        return '{"needs_plan": true}'

    mock_gateway.chat = mock_chat
    with (
        patch("aja.llm.get_gateway_for_model", return_value=(mock_gateway, "mock-model")),
        patch("rich.prompt.Prompt.ask", return_value="n"),
        pytest.raises(typer.Exit),
    ):
        await plan_gate("refactor the backend")


@pytest.mark.anyio
async def test_plan_gate_plan_adjusted():
    mock_gateway = MagicMock()

    async def mock_chat(*args, **kwargs):
        if "evaluation bot" in kwargs.get("system", ""):
            return '{"needs_plan": true}'
        elif "execution plans" in kwargs.get("system", ""):
            return "1. Do A\n2. Do B"
        return ""

    mock_gateway.chat = mock_chat
    with (
        patch("aja.llm.get_gateway_for_model", return_value=(mock_gateway, "mock-model")),
        patch("rich.prompt.Prompt.ask", return_value="also do C"),
    ):
        result = await plan_gate("refactor the backend")
        assert "User Adjustments:\nalso do C" in result
