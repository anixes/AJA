"""
Unit and integration tests for the AJA Agent Swap System.
Tests:
- Specialist resolution and role contracts (Generalist, Coder, Researcher, SysAdmin)
- Base SubAgent definitions and execution delegation
- ScopedToolRegistry schema filtering and alias expansion
- ScopedToolExecutor permission enforcement and safe rejection
- ConversationCore dynamic in-flight agent swapping without history/memory loss
- Slash command /agent handling across core and session persistence
"""

from types import SimpleNamespace
from typing import Any, Dict, List, Optional
import pytest

from aja.agents.base import (
    AGENT_CLASSES,
    CodingAgent,
    GeneralistAgent,
    ResearchAgent,
    SysAdminAgent,
)
from aja.cognitive.prompts import build_system_prompt
from aja.cognitive.specialists import (
    CANONICAL_ROLES,
    CodeEngineerSpecialist,
    GeneralistSpecialist,
    SysAdminSpecialist,
    WebResearchSpecialist,
    get_specialist,
    list_specialists,
)
from aja.core.conversation import ConversationCore, InMemorySessionStore
from aja.core.events import Error, Final
from aja.core.exceptions import ToolNotAvailableError
from aja.messaging.envelope import InboundMessage
from aja.orchestration.tools.scoped import (
    ScopedToolExecutor,
    ScopedToolRegistry,
    expand_allowed_tools,
    is_tool_in_scope,
)


def _run_coro(coro):
    """Drive pure coroutines without requiring platform socketpair on Windows."""
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        return e.value


def _drain_sync(gen):
    """Drive pure async generators synchronously."""
    items = []
    try:
        while True:
            items.append(_run_coro(gen.__anext__()))
    except StopAsyncIteration:
        pass
    return items


# ============================================================================
# 1. Specialist Contracts & Registry Tests
# ============================================================================


def test_specialist_contracts():
    """Verify all canonical specialist roles satisfy BaseSpecialist contract."""
    roles = {
        "generalist": GeneralistSpecialist,
        "coder": CodeEngineerSpecialist,
        "researcher": WebResearchSpecialist,
        "sysadmin": SysAdminSpecialist,
    }
    for alias, cls in roles.items():
        spec = cls()
        assert spec.name
        assert spec.description
        instructions = spec.get_system_instructions()
        assert isinstance(instructions, str) and len(instructions) > 20
        tools = spec.get_available_tools()
        assert isinstance(tools, list) and len(tools) > 0


def test_specialist_resolution_and_aliases():
    """Test get_specialist resolves canonical names, aliases, and agent prefixes."""
    assert isinstance(get_specialist("coder"), CodeEngineerSpecialist)
    assert isinstance(get_specialist("code"), CodeEngineerSpecialist)
    assert isinstance(get_specialist("coding"), CodeEngineerSpecialist)
    assert isinstance(get_specialist("code_engineer_specialist"), CodeEngineerSpecialist)
    assert isinstance(get_specialist("agent.coder"), CodeEngineerSpecialist)

    assert isinstance(get_specialist("researcher"), WebResearchSpecialist)
    assert isinstance(get_specialist("research"), WebResearchSpecialist)
    assert isinstance(get_specialist("web_research"), WebResearchSpecialist)
    assert isinstance(get_specialist("agent.researcher"), WebResearchSpecialist)

    assert isinstance(get_specialist("sysadmin"), SysAdminSpecialist)
    assert isinstance(get_specialist("sys"), SysAdminSpecialist)
    assert isinstance(get_specialist("admin"), SysAdminSpecialist)
    assert isinstance(get_specialist("agent.sysadmin"), SysAdminSpecialist)

    assert isinstance(get_specialist("generalist"), GeneralistSpecialist)
    assert isinstance(get_specialist("general"), GeneralistSpecialist)
    assert isinstance(get_specialist("default"), GeneralistSpecialist)
    assert isinstance(get_specialist("agent.generalist"), GeneralistSpecialist)


def test_specialist_resolution_invalid():
    """Verify unknown roles raise ValueError with listing of valid roles."""
    with pytest.raises(ValueError) as excinfo:
        get_specialist("unknown_wizard")
    assert "Unknown agent specialist 'unknown_wizard'" in str(excinfo.value)
    assert "coder" in str(excinfo.value)
    assert "researcher" in str(excinfo.value)


def test_list_specialists():
    """Verify list_specialists returns canonical list with tools and descriptions."""
    specs = list_specialists()
    assert len(specs) == len(CANONICAL_ROLES)
    roles = [s["role"] for s in specs]
    assert "generalist" in roles
    assert "coder" in roles
    assert "researcher" in roles
    assert "sysadmin" in roles
    for s in specs:
        assert "name" in s
        assert "description" in s
        assert "tools" in s


# ============================================================================
# 2. SubAgent Definitions in aja.agents.base
# ============================================================================


def test_subagent_registry_and_classes():
    """Test SubAgent subclasses and registration."""
    assert AGENT_CLASSES["coder"] is CodingAgent
    assert AGENT_CLASSES["sysadmin"] is SysAdminAgent
    assert AGENT_CLASSES["researcher"] is ResearchAgent
    assert AGENT_CLASSES["generalist"] is GeneralistAgent


def test_sysadmin_agent_excludes_unregistered_sys_tools():
    """SysAdminAgent.allowed_tools must match TOOL_GROUPS['sys_tools'] cleanup."""
    from aja.orchestration.tools.scoped import TOOL_GROUPS

    unregistered = {
        "get_system_specs",
        "get_service_status",
        "inspect_docker_containers",
        "get_disk_usage",
        "get_active_ports",
    }
    assert not (set(SysAdminAgent.allowed_tools) & unregistered)
    assert not (TOOL_GROUPS["sys_tools"] & unregistered)
    assert set(SysAdminAgent.allowed_tools) == {
        "terminal.exec",
        "file.read",
        "file.write",
        "inspect_host_hardware",
    }


def test_subagents_fail_without_executor():
    """SubAgents must fail loud when executor or browser capability is uninitialized."""
    with pytest.raises(ToolNotAvailableError):
        SysAdminAgent(executor=None).run("uptime", {}, {})

    with pytest.raises(ToolNotAvailableError):
        ResearchAgent(executor=None).run("python 3.12 docs", {}, {})

    with pytest.raises(ToolNotAvailableError):
        GeneralistAgent(executor=None).run("summarize status", {}, {})


def test_subagents_run_with_executor():
    """SubAgents properly delegate to injected executor."""
    class FakeExecutor:
        def execute(self, tool, payload):
            return {"tool": tool, "payload": payload, "status": "success"}

    executor = FakeExecutor()
    sys_agent = SysAdminAgent(executor=executor)
    res = sys_agent.run("systemctl status", {}, {"timeout": 10})
    assert res["status"] == "success"
    assert res["tool"] == "terminal.exec"
    assert res["payload"]["command"] == "systemctl status"

    res_agent = ResearchAgent(executor=executor)
    res = res_agent.run("latest rust version", {}, {})
    assert res["status"] == "success"
    assert res["tool"] == "search_web"
    assert res["payload"]["query"] == "latest rust version"


# ============================================================================
# 3. ScopedToolRegistry & ScopedToolExecutor
# ============================================================================


class FakeToolRegistry:
    def __init__(self, schemas: List[Dict[str, Any]]):
        self._schemas = schemas

    def get_schemas(self, interactive: bool = True, profile: Optional[str] = None):
        return list(self._schemas)


class FakeExecutor:
    def __init__(self):
        self.dispatched = []

    async def dispatch_tool_calls(self, tool_calls=None, **kw):
        calls = tool_calls or []
        self.dispatched.extend(calls)
        results = []
        for c in calls:
            t = c.get("tool") or c.get("name")
            results.append(SimpleNamespace(name=t, tool=t, success=True, output=f"executed {t}"))
        return results

    def execute(self, command, **kw):
        return {"command": command, "status": "success"}


def test_scoped_tool_registry_filtering():
    sample_schemas = [
        {"type": "function", "function": {"name": "read_file"}},
        {"type": "function", "function": {"name": "write_file"}},
        {"type": "function", "function": {"name": "run_shell_command"}},
        {"type": "function", "function": {"name": "search_web"}},
        {"type": "function", "function": {"name": "fetch_url"}},
        {"type": "function", "function": {"name": "git_status"}},
        {"type": "function", "function": {"name": "inspect_docker_containers"}},
        {"type": "function", "function": {"name": "ask_user"}},
    ]
    raw_reg = FakeToolRegistry(sample_schemas)

    # Generalist: sees all schemas
    generalist_reg = ScopedToolRegistry(raw_reg, ["*"])
    schemas = generalist_reg.get_schemas()
    assert len(schemas) == len(sample_schemas)

    # Web Researcher: sees web search, fetch, and ask_user, but NOT shell or git
    researcher_spec = WebResearchSpecialist()
    researcher_reg = ScopedToolRegistry(raw_reg, researcher_spec.get_available_tools())
    res_names = [s["function"]["name"] for s in researcher_reg.get_schemas()]
    assert "search_web" in res_names
    assert "fetch_url" in res_names
    assert "read_file" in res_names
    assert "ask_user" in res_names
    assert "run_shell_command" not in res_names
    assert "git_status" not in res_names
    assert "inspect_docker_containers" not in res_names

    # Coder: sees file tools, git tools, shell, but NOT web search or docker
    coder_spec = CodeEngineerSpecialist()
    coder_reg = ScopedToolRegistry(raw_reg, coder_spec.get_available_tools())
    coder_names = [s["function"]["name"] for s in coder_reg.get_schemas()]
    assert "read_file" in coder_names
    assert "write_file" in coder_names
    assert "run_shell_command" in coder_names
    assert "git_status" in coder_names
    assert "search_web" not in coder_names
    assert "inspect_docker_containers" not in coder_names


def test_scoped_tool_executor_enforcement():
    fake_exec = FakeExecutor()
    # Researcher specialist only allows search_web, fetch_url, read_file, write_file
    scoped_exec = ScopedToolExecutor(
        fake_exec,
        ["search_web", "fetch_url", "read_file", "write_file"],
        specialist_name="web_research_specialist",
    )

    calls = [
        {"tool": "search_web", "args": {"query": "python"}},
        {"tool": "run_shell_command", "args": {"command": "rm -rf /"}},
    ]
    results = _run_coro(scoped_exec.dispatch_tool_calls(calls))

    assert len(results) == 2
    # First call succeeded
    assert results[0].success is True
    assert results[0].name == "search_web"

    # Second call was blocked by ScopedToolExecutor
    assert results[1].success is False
    assert results[1].name == "run_shell_command"
    assert "not permitted for active role 'web_research_specialist'" in results[1].error

    # Only permitted call reached inner executor
    assert len(fake_exec.dispatched) == 1
    assert fake_exec.dispatched[0]["tool"] == "search_web"


# ============================================================================
# 4. ConversationCore Mid-Conversation Agent Swap
# ============================================================================


def test_conversation_core_set_active_agent_preserves_history():
    """Verify switching agents directly mutates active agent without touching history."""
    store = InMemorySessionStore()
    core = ConversationCore(
        gateway=None,
        tools_registry=FakeToolRegistry([]),
        executor=FakeExecutor(),
        sessions=store,
        active_agent="generalist",
        recall_enabled=False,
    )

    assert core.active_agent == "generalist"
    assert isinstance(core.active_specialist, GeneralistSpecialist)

    # Seed session with turn history
    chat_id = "test-chat-swap"
    _run_coro(store.save(chat_id, {
        "history": [
            {"role": "user", "content": "Initial prompt"},
            {"role": "assistant", "content": "Initial response"},
        ],
        "tasks": [{"title": "Important ongoing task"}],
        "active_agent": "generalist",
    }))

    # Switch agent
    spec = core.set_active_agent("coder")
    assert spec.name == "code_engineer_specialist"
    assert core.active_agent == "code_engineer_specialist"
    assert isinstance(core.active_specialist, CodeEngineerSpecialist)

    # Session data is untouched
    snapshot = _run_coro(store.load(chat_id))
    assert len(snapshot["history"]) == 2
    assert snapshot["history"][0]["content"] == "Initial prompt"
    assert len(snapshot["tasks"]) == 1


def test_conversation_core_agent_slash_command():
    """Test /agent command yields available agents or performs the swap."""
    store = InMemorySessionStore()
    core = ConversationCore(
        gateway=None,
        tools_registry=FakeToolRegistry([]),
        executor=FakeExecutor(),
        sessions=store,
        active_agent="generalist",
        recall_enabled=False,
    )

    # 1. Query /agent with no argument
    msg = InboundMessage(surface="cli", chat_id="chat-1", user_id="user1", text="/agent")
    events = _drain_sync(core.handle(msg))
    assert len(events) == 1
    assert isinstance(events[0], Final)
    assert "Available Specialist Roles" in events[0].text
    assert "coder" in events[0].text
    assert "researcher" in events[0].text

    # 2. Swap to coder via /agent coder
    msg_swap = InboundMessage(surface="cli", chat_id="chat-1", user_id="user1", text="/agent coder")
    swap_events = _drain_sync(core.handle(msg_swap))
    assert len(swap_events) == 1
    assert isinstance(swap_events[0], Final)
    assert "Switched active agent to" in swap_events[0].text
    assert "code_engineer_specialist" in swap_events[0].text
    assert "Working memory and conversation history preserved" in swap_events[0].text

    # Verify session recorded the new active agent
    snapshot = _run_coro(store.load("chat-1"))
    assert snapshot.get("active_agent") == "code_engineer_specialist"

    # 3. Swap to invalid agent returns Error
    msg_bad = InboundMessage(surface="cli", chat_id="chat-1", user_id="user1", text="/agent nonexistent")
    bad_events = _drain_sync(core.handle(msg_bad))
    assert len(bad_events) == 1
    assert isinstance(bad_events[0], Error)
    assert bad_events[0].code == "INVALID_AGENT"


def test_conversation_core_specialist_prompt_and_tool_scoping():
    """Verify specialist dynamic re-scoping of system instructions and tool registry."""
    store = InMemorySessionStore()
    sample_tools = [
        {"type": "function", "function": {"name": "read_file"}},
        {"type": "function", "function": {"name": "search_web"}},
        {"type": "function", "function": {"name": "run_shell_command"}},
    ]
    tools_reg = FakeToolRegistry(sample_tools)
    executor = FakeExecutor()

    core = ConversationCore(
        gateway=None,
        tools_registry=tools_reg,
        executor=executor,
        sessions=store,
        active_agent="generalist",
        recall_enabled=False,
    )

    # Verify default generalist tools and prompt
    gen_spec = core.active_specialist
    assert isinstance(gen_spec, GeneralistSpecialist)
    gen_reg = ScopedToolRegistry(core._tools_registry, gen_spec.get_available_tools())
    assert len(gen_reg.get_schemas()) == 3

    # Switch to coder
    coder_spec = core.set_active_agent("coder")
    assert isinstance(coder_spec, CodeEngineerSpecialist)
    coder_reg = ScopedToolRegistry(core._tools_registry, coder_spec.get_available_tools())
    coder_tools = [s["function"]["name"] for s in coder_reg.get_schemas()]
    assert "read_file" in coder_tools
    assert "run_shell_command" in coder_tools
    assert "search_web" not in coder_tools

    # Test prompt generation for active coder role
    prompt = build_system_prompt(
        goal="Fix compiler error",
        specialist_name=coder_spec.name,
        specialist_instructions=coder_spec.get_system_instructions(),
    )
    assert "CODE_ENGINEER_SPECIALIST" in prompt
    assert "Active Role" in prompt

    # Switch to researcher
    res_spec = core.set_active_agent("researcher")
    assert isinstance(res_spec, WebResearchSpecialist)
    res_reg = ScopedToolRegistry(core._tools_registry, res_spec.get_available_tools())
    res_tools = [s["function"]["name"] for s in res_reg.get_schemas()]
    assert "search_web" in res_tools
    assert "run_shell_command" not in res_tools

    res_prompt = build_system_prompt(
        goal="Find paper",
        specialist_name=res_spec.name,
        specialist_instructions=res_spec.get_system_instructions(),
    )
    assert "WEB_RESEARCH_SPECIALIST" in res_prompt
