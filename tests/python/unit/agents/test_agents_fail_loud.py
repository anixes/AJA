# tests/python/unit/agents/test_agents_fail_loud.py
import pytest
from aja.agents.base import CodingAgent, BrowserAgent
from aja.core.exceptions import ToolNotAvailableError
from aja.testing.fakes import FakeToolExecutor

def test_coding_agent_raises_if_executor_missing():
    agent = CodingAgent(executor=None)
    with pytest.raises(ToolNotAvailableError, match="Coding execution tools not initialized"):
        agent.run("Write fibonacci function", {}, {})

def test_browser_agent_raises_if_browser_missing():
    agent = BrowserAgent(browser=None)
    with pytest.raises(ToolNotAvailableError, match="Browser capability not initialized"):
        agent.run("https://example.com", {}, {})

def test_coding_agent_delegates_to_real_executor():
    fake_executor = FakeToolExecutor(default_result={"status": "success", "output": "file created"})
    agent = CodingAgent(executor=fake_executor)
    res = agent.run("Write fibonacci function", {}, {})

    assert res["status"] == "success"
    assert res["output"] == "file created"
    assert len(fake_executor.call_history) == 1
    assert fake_executor.call_history[0]["tool"] == "terminal.exec"
