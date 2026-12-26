"""
=============================================================================
AJA Model Context Protocol (MCP) Client Manager Normalization & Budget Tests
=============================================================================
"""

from types import SimpleNamespace

import pytest

from aja.api.mcp_client import (
    MCPClientManager,
    MCPToolDefinition,
    _expand_env_mapping,
    normalize_call_result,
)


def test_normalize_call_result_text_and_blocks():
    result = SimpleNamespace(
        isError=False,
        content=[
            SimpleNamespace(type="text", text="line 1"),
            SimpleNamespace(type="image", mimeType="image/png"),
            SimpleNamespace(type="resource", resource=SimpleNamespace(uri="file:///tmp/a.txt", text="res text")),
        ],
        structuredContent=None,
    )
    norm = normalize_call_result(result, max_token_budget=4096)
    assert norm["ok"] is True
    assert norm["is_error"] is False
    assert "line 1" in norm["text"]
    assert "[image: image/png]" in norm["text"]
    assert "res text" in norm["text"]


def test_normalize_call_result_preserves_is_error_and_structured():
    result = SimpleNamespace(
        isError=True,
        content=[],
        structuredContent={"code": "E_FAIL", "detail": "boom"},
    )
    norm = normalize_call_result(result, max_token_budget=4096)
    assert norm["ok"] is False
    assert norm["is_error"] is True
    assert "E_FAIL" in norm["text"]


def test_normalize_call_result_truncates_by_max_token_budget():
    payload = "x" * 100
    result = SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=payload)])
    norm = normalize_call_result(result, max_token_budget=10)
    assert norm["ok"] is True
    assert norm["text"].startswith("x" * 40)
    assert "Truncated by MCP maxTokenBudget" in norm["text"]


def test_expand_env_mapping_resolves_and_skips_unset(monkeypatch, caplog):
    monkeypatch.setenv("AJA_TEST_TOKEN", "secret-val")
    monkeypatch.delenv("AJA_MISSING_VAR", raising=False)
    expanded = _expand_env_mapping(
        {
            "TOKEN": "${AJA_TEST_TOKEN}",
            "AUTH": "Bearer $AJA_TEST_TOKEN",
            "SKIP_ME": "${AJA_MISSING_VAR}",
            "LITERAL": "plain-value",
        }
    )
    assert expanded == {
        "TOKEN": "secret-val",
        "AUTH": "Bearer secret-val",
        "LITERAL": "plain-value",
    }
    assert "SKIP_ME" not in expanded
    assert "AJA_MISSING_VAR" in caplog.text
    assert "secret-val" not in caplog.text


@pytest.mark.anyio
async def test_mcp_call_tool_applies_server_token_budget():
    class BigResultSession:
        async def call_tool(self, tool_name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text="A" * 500)],
                structuredContent=None,
            )

    manager = MCPClientManager()
    manager.sessions["big"] = BigResultSession()
    manager.server_configs["big"] = SimpleNamespace(max_token_budget=20, timeout_s=5.0)
    manager.tools["mcp.big.dump"] = MCPToolDefinition(server_id="big", name="dump")

    result = await manager.call_tool("big", "dump", {})
    assert result["ok"] is True
    assert result["is_error"] is False
    assert "Truncated by MCP maxTokenBudget" in result["text"]
    assert result["text"].startswith("A" * 80)
