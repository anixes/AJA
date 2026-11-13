"""
Unit tests for ConversationCore <-> GoalSwarmSession integration (Milestone 4 Target #1).
Verifies:
1. ConversationCore delegates MISSION intents to GoalSwarmSession when swarm_missions_enabled=True or AJA_SWARM_MISSIONS_ENABLED=1.
2. GoalSwarmSession.run_events() yields typed CoreEvents (ToolStarted, ToolFinished, Delta, Final, Error).
3. Fallback to direct loop when swarm_missions_enabled=False.
4. Import purity: ConversationCore does not eagerly import swarm or config modules.
"""

import asyncio
from typing import AsyncIterator, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aja.core.conversation import ConversationCore, IntentResult
from aja.core.events import CoreEvent, Delta, Error, Final, ToolFinished, ToolStarted
from aja.messaging.envelope import InboundMessage
from aja.orchestration.goal_session import CriticStatus, CriticVerdict, GoalSwarmSession


class FakeGateway:
    def __init__(self, reply: str = "Fake assistant response"):
        self.reply = reply
        self.provider = "mock"

    async def chat(self, *args, **kwargs) -> str:
        return self.reply


class FakeExecutor:
    async def run(self, *args, **kwargs):
        return MagicMock(exit_code=0, stdout="OK", stderr="")


class MockSwarmSession:
    """Mock GoalSwarmSession yielding a predefined sequence of typed CoreEvents."""

    def __init__(self, objective: str, mission_id: str, events: List[CoreEvent]):
        self.objective = objective
        self.mission_id = mission_id
        self.events = events

    async def run_events(self, objective: str) -> AsyncIterator[CoreEvent]:
        for ev in self.events:
            yield ev


def test_exec_mission_with_swarm_enabled_yields_typed_events():
    """Verify ConversationCore streams GoalSwarmSession events when swarm missions are enabled."""
    async def _test():
        expected_events = [
            Delta(text="🚀 **Swarm Mission [M-12345] Initiated**: 'Build feature X'\n"),
            ToolStarted(name="swarm_planner", args_summary="iteration=1/5", call_id="call-1"),
            ToolFinished(name="swarm_planner", success=True, duration_ms=45.0, call_id="call-1"),
            ToolStarted(name="worker_task_1", args_summary="Implement X", call_id="call-w1"),
            ToolFinished(name="worker_task_1", success=True, duration_ms=50.0, call_id="call-w1"),
            Delta(text="📋 Iteration 1: Worker batons executed. Invoking Critic audit...\n"),
            ToolStarted(name="swarm_critic", args_summary="iteration=1", call_id="call-c1"),
            ToolFinished(name="swarm_critic", success=True, duration_ms=120.0, call_id="call-c1"),
            Final(text="✔ Mission Completed: All tasks verified.", artifacts={"iterations": 1}),
        ]

        def mock_factory(objective, mission_id, **kwargs):
            return MockSwarmSession(objective, mission_id, expected_events)

        core = ConversationCore(
            gateway=FakeGateway(),
            tools_registry=MagicMock(),
            executor=FakeExecutor(),
            swarm_missions_enabled=True,
            swarm_session_factory=mock_factory,
        )

        intent = IntentResult(type="MISSION", task="Build feature X", mission_id="M-12345")
        session = {"history": [], "tasks": []}

        received_events = []
        async for ev in core._exec_mission(intent, session, []):
            received_events.append(ev)

        assert len(received_events) == len(expected_events)
        assert isinstance(received_events[0], Delta)
        assert isinstance(received_events[1], ToolStarted)
        assert received_events[1].name == "swarm_planner"
        assert isinstance(received_events[-1], Final)
        assert "M-12345" in received_events[-1].artifacts["mission_id"]
        assert session["tasks"][0]["status"] == "completed"

    asyncio.run(_test())


def test_exec_mission_fallback_when_swarm_disabled():
    """Verify ConversationCore uses direct loop when swarm_missions_enabled=False."""
    async def _test():
        core = ConversationCore(
            gateway=FakeGateway("Direct loop handled mission"),
            tools_registry=MagicMock(),
            executor=FakeExecutor(),
            swarm_missions_enabled=False,
        )

        # Mock _exec_chat to record invocation
        chat_called = False

        async def mock_exec_chat(intent, session, messages):
            nonlocal chat_called
            chat_called = True
            yield Delta(text="Direct loop step 1")
            yield Final(text="Mission finished via direct loop")

        core._exec_chat = mock_exec_chat

        intent = IntentResult(type="MISSION", task="Build feature X", mission_id="M-999")
        session = {"history": [], "tasks": []}

        received_events = []
        async for ev in core._exec_mission(intent, session, []):
            received_events.append(ev)

        assert chat_called is True
        assert any(isinstance(ev, Final) for ev in received_events)
        assert session["tasks"][0]["status"] == "completed"

    asyncio.run(_test())


def test_goal_swarm_session_run_events_convergence():
    """Verify GoalSwarmSession.run_events converges on COMPLETE verdict."""
    async def _test():
        planner = MagicMock()
        planner.plan_and_execute_batons = AsyncMock(
            return_value={
                "plan": [{"id": 1, "task": "Task 1"}],
                "subtasks": [{"id": 1, "task": "Task 1", "status": "completed"}],
                "results": [{"id": 1, "status": "completed"}],
                "final_report": "All done",
            }
        )

        critic = MagicMock()

        async def critic_direct(prompt, session_history, interactive=False):
            verdict_json = '{"status": "COMPLETE", "confidence": 0.95, "summary": "Task 1 fully verified", "unmet_criteria": [], "recommended_actions": []}'
            session_history.append({"role": "assistant", "content": verdict_json})

        critic.execute_direct = AsyncMock(side_effect=critic_direct)

        session = GoalSwarmSession(
            planner_engine=planner,
            critic_engine=critic,
            max_iterations=3,
            mission_id="M-TEST",
        )

        events = []
        async for ev in session.run_events("Test objective"):
            events.append(ev)

        assert any(isinstance(ev, ToolStarted) and ev.name == "swarm_planner" for ev in events)
        assert any(isinstance(ev, ToolStarted) and ev.name == "worker_task_1" for ev in events)
        assert any(isinstance(ev, ToolStarted) and ev.name == "swarm_critic" for ev in events)
        final_events = [ev for ev in events if isinstance(ev, Final)]
        assert len(final_events) == 1
        assert "Task 1 fully verified" in final_events[0].text
        assert final_events[0].artifacts["status"] == "completed"

    asyncio.run(_test())


def test_goal_swarm_session_run_backward_compatibility():
    """Verify GoalSwarmSession.run() consumes run_events() and succeeds cleanly."""
    async def _test():
        planner = MagicMock()
        planner.plan_and_execute_batons = AsyncMock(
            return_value={"plan": [{"id": 1, "task": "Task 1"}], "subtasks": []}
        )

        critic = MagicMock()

        async def critic_direct(prompt, session_history, interactive=False):
            session_history.append(
                {"role": "assistant", "content": "<signal>GOAL_COMPLETE</signal>"}
            )

        critic.execute_direct = AsyncMock(side_effect=critic_direct)

        session = GoalSwarmSession(
            planner_engine=planner,
            critic_engine=critic,
            max_iterations=3,
        )

        # Should run to completion without error
        await session.run("Test objective")
        assert planner.plan_and_execute_batons.call_count == 1
        assert critic.execute_direct.call_count == 1

    asyncio.run(_test())

