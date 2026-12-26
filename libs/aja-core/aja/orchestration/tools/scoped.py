"""
Scoped Tool Registry and Tool Executor for AJA Agent Specialists.
Dynamically re-scopes tool visibility and execution permissions to match
the active agent's role (e.g. Coder, Researcher, SysAdmin, Generalist).
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Set

logger = logging.getLogger(__name__)

# Known tool family groupings
TOOL_GROUPS: Dict[str, Set[str]] = {
    "git_tools": {
        "git_status",
        "git_diff",
        "git_commit",
        "apply_patch",
    },
    "web_tools": {
        "search_web",
        "fetch_url",
        "http_fetch",
        "browser.navigate",
        "browser.click",
        "browser.read",
        "browser.extract_markdown",
        "browser.wait_for_selector",
        "browser.close",
    },
    "sys_tools": {
        "inspect_host_hardware",
        "run_shell_command",
    },
    "file_tools": {
        "read_file",
        "write_file",
        "apply_patch",
        "multi_replace",
        "grep_search",
        "list_directory",
        "find_files",
        "get_file_info",
        "create_directory",
        "delete_path",
        "copy_path",
        "move_path",
    },
}

# Synonyms and aliases mapping to canonical tool names
TOOL_ALIASES: Dict[str, str] = {
    "run_shell": "run_shell_command",
    "shell": "run_shell_command",
    "bash": "run_shell_command",
    "terminal.exec": "run_shell_command",
    "file.read": "read_file",
    "file.write": "write_file",
}

# Always-allowed conversational and utility tools
UNIVERSAL_TOOLS: Set[str] = {
    "ask_user",
    "get_datetime",
}


def expand_allowed_tools(allowed_tools: Sequence[str]) -> Set[str]:
    """Expands tool groups and aliases into a normalized set of tool identifiers."""
    if not allowed_tools or "*" in allowed_tools or "all" in allowed_tools:
        return {"*"}

    expanded: Set[str] = set(UNIVERSAL_TOOLS)
    for t in allowed_tools:
        norm = t.strip().lower()
        if norm == "*":
            return {"*"}
        if norm in TOOL_GROUPS:
            expanded.update(TOOL_GROUPS[norm])
        else:
            expanded.add(norm)
            if norm in TOOL_ALIASES:
                expanded.add(TOOL_ALIASES[norm])
    return expanded


def is_tool_in_scope(tool_name: str, allowed_tools: Sequence[str]) -> bool:
    """Checks whether a given tool name is permitted by the allowed tools list."""
    expanded = expand_allowed_tools(allowed_tools)
    if "*" in expanded:
        return True

    name = tool_name.strip().lower()
    # Direct match or alias match
    if name in expanded:
        return True
    if TOOL_ALIASES.get(name) in expanded:
        return True

    # Check provider sanitized names (double underscore replaced)
    desanitized = name.replace("__", ".")
    if desanitized in expanded:
        return True

    # Prefix wildcard matching (e.g. "mcp.*" matches "mcp.github.list_issues")
    for entry in expanded:
        if entry.endswith(".*"):
            prefix = entry[:-1]
            if name.startswith(prefix) or desanitized.startswith(prefix):
                return True
    return False


class ScopedToolRegistry:
    """Wraps an underlying tool registry to filter advertised schemas based on the active agent."""

    def __init__(self, inner_registry: Any, allowed_tools: Optional[Sequence[str]] = None) -> None:
        self._inner = inner_registry
        self._allowed_tools = list(allowed_tools or ["*"])

    @property
    def allowed_tools(self) -> List[str]:
        return list(self._allowed_tools)

    def get_schemas(self, interactive: bool = True, profile: Optional[str] = None) -> List[Dict[str, Any]]:
        if not hasattr(self._inner, "get_schemas"):
            return []

        try:
            raw_schemas = self._inner.get_schemas(interactive=interactive, profile=profile)
        except TypeError:
            raw_schemas = self._inner.get_schemas(interactive=interactive)

        if "*" in self._allowed_tools or not self._allowed_tools:
            return raw_schemas

        filtered = []
        for s in raw_schemas:
            fn = s.get("function", s)
            name = fn.get("name", "")
            if is_tool_in_scope(name, self._allowed_tools):
                filtered.append(s)
        return filtered

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ScopedToolExecutor:
    """Wraps an executor to enforce specialist tool boundaries at execution time."""

    def __init__(
        self,
        inner_executor: Any,
        allowed_tools: Optional[Sequence[str]] = None,
        specialist_name: str = "specialist",
    ) -> None:
        self._inner = inner_executor
        self._allowed_tools = list(allowed_tools or ["*"])
        self._specialist_name = specialist_name

    def is_tool_allowed(self, tool_name: str) -> bool:
        return is_tool_in_scope(tool_name, self._allowed_tools)

    @staticmethod
    def _missing_tool_result(call: Dict[str, Any], message: str = "Execution failed or timed out") -> SimpleNamespace:
        t_name = call.get("tool") or call.get("name") or "?"
        return SimpleNamespace(
            tool=t_name,
            name=t_name,
            success=False,
            data=None,
            output=message,
            error=message,
            stderr=message,
            call_id=call.get("id") or getattr(call, "id", None),
        )

    async def dispatch_tool_calls(
        self,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> List[Any]:
        calls = tool_calls or []
        if "*" in self._allowed_tools or not self._allowed_tools:
            if not hasattr(self._inner, "dispatch_tool_calls"):
                return [
                    self._missing_tool_result(tc, "Inner executor does not implement dispatch_tool_calls")
                    for tc in calls
                ]
            raw_results = await self._inner.dispatch_tool_calls(tool_calls=calls, **kwargs)
            raw_list = list(raw_results) if raw_results is not None else []
            results = []
            for idx, tc in enumerate(calls):
                res = raw_list[idx] if idx < len(raw_list) else None
                results.append(self._missing_tool_result(tc) if res is None else res)
            return results

        allowed_calls = []
        rejected_indices = {}

        for idx, tc in enumerate(calls):
            t_name = tc.get("tool") or tc.get("name") or "?"
            if self.is_tool_allowed(t_name):
                allowed_calls.append((idx, tc))
            else:
                err_msg = (
                    f"Tool '{t_name}' is not permitted for active role '{self._specialist_name}'. "
                    f"Switch roles via /agent <name> (e.g. coder, researcher, sysadmin, generalist)."
                )
                logger.warning("ScopedToolExecutor: blocked unauthorized tool '%s' for role '%s'", t_name, self._specialist_name)
                rejected_indices[idx] = SimpleNamespace(
                    tool=t_name,
                    name=t_name,
                    success=False,
                    data=None,
                    output=err_msg,
                    error=err_msg,
                    stderr=err_msg,
                    call_id=tc.get("id") or getattr(tc, "id", None),
                )

        # Dispatch permitted calls
        results_map = {}
        if allowed_calls and hasattr(self._inner, "dispatch_tool_calls"):
            sub_calls = [tc for _, tc in allowed_calls]
            sub_results = await self._inner.dispatch_tool_calls(tool_calls=sub_calls, **kwargs)
            for (idx, _), res in zip(allowed_calls, sub_results or [], strict=False):
                if res is not None:
                    results_map[idx] = res

        # Re-assemble results in original call order
        final_results = []
        for idx in range(len(calls)):
            if idx in rejected_indices:
                final_results.append(rejected_indices[idx])
            elif idx in results_map:
                final_results.append(results_map[idx])
            else:
                final_results.append(self._missing_tool_result(calls[idx]))
        return final_results

    def _shell_blocked_result(self) -> Dict[str, Any]:
        err_msg = (
            f"Tool 'run_shell_command' is not permitted for active role '{self._specialist_name}'. "
            f"Switch roles via /agent <name> (e.g. coder, researcher, sysadmin, generalist)."
        )
        logger.warning(
            "ScopedToolExecutor: blocked unauthorized shell execution for role '%s'",
            self._specialist_name,
        )
        return {
            "status": "failed",
            "stdout": "",
            "stderr": err_msg,
            "error": err_msg,
            "code": -1,
        }

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        if not self.is_tool_allowed("run_shell_command"):
            return self._shell_blocked_result()
        if hasattr(self._inner, "execute"):
            return self._inner.execute(*args, **kwargs)
        raise NotImplementedError("Inner executor lacks execute()")

    async def execute_async(self, *args: Any, **kwargs: Any) -> Any:
        if not self.is_tool_allowed("run_shell_command"):
            return self._shell_blocked_result()
        if hasattr(self._inner, "execute_async"):
            return await self._inner.execute_async(*args, **kwargs)
        if hasattr(self._inner, "execute"):
            import asyncio

            return await asyncio.to_thread(self._inner.execute, *args, **kwargs)
        raise NotImplementedError("Inner executor lacks execute_async()")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
