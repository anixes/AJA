"""
libs/aja-core/aja/agents/base.py
================================
Base agent definitions and fail-loud execution delegation.
Replaces deceptive lying success stubs (audit P0).
"""
from typing import Dict, Any, Optional
from aja.core.ports import ToolExecutor
from aja.core.exceptions import ToolNotAvailableError

class SubAgent:
    name: str = "base.aja"
    max_steps: int = 10
    allowed_tools: list[str] = []

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes a task under strict boundaries.
        Returns the result payload.
        """
        raise NotImplementedError("SubAgent must implement run()")

class CodingAgent(SubAgent):
    name = "agent.coder"
    max_steps = 15
    allowed_tools = ["file.read", "file.write", "terminal.exec"]

    def __init__(self, executor: Optional[ToolExecutor] = None) -> None:
        self.executor = executor

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        if not self.executor:
            raise ToolNotAvailableError(
                "Coding execution tools not initialized. Run `aja doctor` to check tool environment.",
                component="CodingAgent"
            )
        # Real delegation to executor
        return self.executor.execute("terminal.exec", {"command": task, "limits": limits})

class BrowserAgent(SubAgent):
    name = "agent.browser"
    max_steps = 20
    allowed_tools = ["browser.navigate", "browser.click", "browser.read"]

    def __init__(self, browser: Optional[Any] = None) -> None:
        self.browser = browser

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        if not self.browser:
            raise ToolNotAvailableError(
                "Browser capability not initialized. Ensure Obscura/Playwright is available via `aja doctor`.",
                component="BrowserAgent"
            )
        # Real delegation to browser capability
        if hasattr(self.browser, "execute"):
            res = self.browser.execute({"url": task})
            if hasattr(res, "success"):
                return {"status": "success" if res.success else "error", "output": getattr(res, "output", {})}
            return res if isinstance(res, dict) else {"status": "success", "output": str(res)}
        return {"status": "error", "error": "Browser instance lacks execute() method"}


class SysAdminAgent(SubAgent):
    name = "agent.sysadmin"
    max_steps = 15
    allowed_tools = [
        "get_system_specs",
        "get_service_status",
        "inspect_docker_containers",
        "get_disk_usage",
        "get_active_ports",
        "terminal.exec",
        "file.read",
        "file.write",
    ]

    def __init__(self, executor: Optional[ToolExecutor] = None) -> None:
        self.executor = executor

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        if not self.executor:
            raise ToolNotAvailableError(
                "SysAdmin execution tools not initialized. Run `aja doctor` to check tool environment.",
                component="SysAdminAgent"
            )
        return self.executor.execute("terminal.exec", {"command": task, "limits": limits})


class ResearchAgent(SubAgent):
    name = "agent.researcher"
    max_steps = 20
    allowed_tools = ["search_web", "fetch_url", "http_fetch", "file.read", "file.write"]

    def __init__(self, executor: Optional[ToolExecutor] = None) -> None:
        self.executor = executor

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        if not self.executor:
            raise ToolNotAvailableError(
                "Research execution tools not initialized. Run `aja doctor` to check tool environment.",
                component="ResearchAgent"
            )
        return self.executor.execute("search_web", {"query": task, "limits": limits})


class GeneralistAgent(SubAgent):
    name = "agent.generalist"
    max_steps = 25
    allowed_tools = ["*"]

    def __init__(self, executor: Optional[ToolExecutor] = None) -> None:
        self.executor = executor

    def run(self, task: str, context: Dict[str, Any], limits: Dict[str, Any]) -> Dict[str, Any]:
        if not self.executor:
            raise ToolNotAvailableError(
                "Generalist execution tools not initialized. Run `aja doctor` to check tool environment.",
                component="GeneralistAgent"
            )
        return self.executor.execute("terminal.exec", {"command": task, "limits": limits})


AGENT_CLASSES: Dict[str, type[SubAgent]] = {
    "coder": CodingAgent,
    "agent.coder": CodingAgent,
    "browser": BrowserAgent,
    "agent.browser": BrowserAgent,
    "researcher": ResearchAgent,
    "agent.researcher": ResearchAgent,
    "sysadmin": SysAdminAgent,
    "agent.sysadmin": SysAdminAgent,
    "generalist": GeneralistAgent,
    "agent.generalist": GeneralistAgent,
}

