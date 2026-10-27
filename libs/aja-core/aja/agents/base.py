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
