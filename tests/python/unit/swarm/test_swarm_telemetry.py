"""
tests/python/unit/swarm/test_swarm_telemetry.py
================================================
Unit tests for Swarm EventBus Telemetry Bridge & TUI App Alignment (Milestone 5 Target 3).
Verifies the canonical 12 SWARM_* event taxonomy, payload isolation,
exception containment, and TUI SwarmMissionCard alignment.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aja.interface.tui_app import AJATuiApp, SwarmMissionCard, SwarmTelemetryMessage
from aja.orchestration.goal_session import GoalSwarmSession
from aja.orchestration.telemetry import publish_swarm_event
from aja.runtime.event_bus import bus, EVENTS


EXPECTED_12_EVENTS = [
    "SWARM_MISSION_STARTED",
    "SWARM_ITERATION_STARTED",
    "SWARM_PLANNER_STARTED",
    "SWARM_PLAN_GENERATED",
    "SWARM_DAG_WAVE_DISPATCHED",
    "SWARM_WORKER_DISPATCHED",
    "SWARM_WORKER_PROGRESS",
    "SWARM_WORKER_COMPLETED",
    "SWARM_CRITIC_STARTED",
    "SWARM_CRITIC_VERDICT",
    "SWARM_CONVERGED",
    "SWARM_FAILED",
]


def test_canonical_12_swarm_events_defined():
    """Verify that all 12 canonical SWARM_* events are registered in event_bus.EVENTS."""
    for event_name in EXPECTED_12_EVENTS:
        assert event_name in EVENTS, f"Missing event constant: {event_name}"
        assert EVENTS[event_name] == event_name


def test_publish_swarm_event_non_blocking_and_isolated():
    """
    Verify that publish_swarm_event isolates payloads with deepcopy,
    injects timestamps, and protects caller from failing subscribers.
    """
    received_payloads = []

    def failing_subscriber(p):
        raise RuntimeError("Subscriber crashed unexpectedly")

    def normal_subscriber(p):
        received_payloads.append(p)

    bus.subscribe("SWARM_TEST_ISOLATION", failing_subscriber)
    bus.subscribe("SWARM_TEST_ISOLATION", normal_subscriber)

    payload = {"mission_id": "m-123", "data": {"step": 1}}

    # Calling publish_swarm_event must not raise even though a subscriber raises
    publish_swarm_event("SWARM_TEST_ISOLATION", payload, bus=bus)

    assert len(received_payloads) == 1
    rx = received_payloads[0]
    assert rx["mission_id"] == "m-123"
    assert "timestamp" in rx

    # Mutation test: modifying original payload must not affect received payload
    payload["data"]["step"] = 999
    assert rx["data"]["step"] == 1


@pytest.mark.anyio
async def test_tui_swarm_telemetry_message_dispatch():
    """
    Verify that AJATuiApp receives SwarmTelemetryMessage and updates
    SwarmMissionCard widgets safely on the Textual loop.
    """
    app = AJATuiApp()
    async with app.run_test() as pilot:
        # 1. Dispatch mission started
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_MISSION_STARTED",
                {"mission_id": "test-m1", "objective": "Build multi-agent OS"},
            )
        )
        await pilot.pause()

        card = app._active_swarm_cards.get("test-m1")
        assert card is not None
        assert isinstance(card, SwarmMissionCard)
        assert card.mission_id == "test-m1"

        # 2. Dispatch plan generated
        tasks = [
            {"id": "1", "task": "Scaffold models"},
            {"id": "2", "task": "Write routes"},
        ]
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_PLAN_GENERATED",
                {"mission_id": "test-m1", "tasks": tasks},
            )
        )
        await pilot.pause()
        assert len(card.tasks) == 2

        # 3. Dispatch wave dispatched
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_DAG_WAVE_DISPATCHED",
                {"mission_id": "test-m1", "wave_index": 1, "total_waves": 1, "task_ids": ["1", "2"]},
            )
        )
        await pilot.pause()

        # 4. Dispatch worker progress & completed
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_WORKER_PROGRESS",
                {"mission_id": "test-m1", "log_line": "Compiling typescript files..."},
            )
        )
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_WORKER_COMPLETED",
                {"mission_id": "test-m1", "task_id": "1", "worker_id": "worker-1", "status": "completed", "duration_ms": 120.0},
            )
        )
        await pilot.pause()
        assert "1" in card.worker_statuses
        assert card.worker_statuses["1"]["status"] == "completed"

        # 5. Dispatch critic verdict
        app.post_message(
            SwarmTelemetryMessage(
                "SWARM_CRITIC_VERDICT",
                {
                    "mission_id": "test-m1",
                    "verdict": {
                        "status": "COMPLETE",
                        "confidence": 0.95,
                        "summary": "Goal satisfied completely.",
                        "unmet_criteria": [],
                    },
                },
            )
        )
        await pilot.pause()
        assert card.critic_verdict is not None
        assert card.critic_verdict["status"] == "COMPLETE"


@pytest.mark.anyio
async def test_goal_session_emits_telemetry_events():
    """
    Verify that GoalSwarmSession.run_events emits the expected swarm
    lifecycle events to EventBus during mission execution.
    """
    emitted_events = []

    def capture_event(payload, event_type):
        emitted_events.append(event_type)

    for ev in EXPECTED_12_EVENTS:
        bus.subscribe(ev, lambda p, et=ev: capture_event(p, et))

    mock_engine = MagicMock()
    mock_engine.plan_and_execute_batons = AsyncMock(
        return_value={
            "plan": [{"id": "1", "task": "Mock task"}],
            "results": [{"id": "1", "status": "completed"}],
            "subtasks": [{"id": "1", "task": "Mock task", "status": "completed"}],
            "final_report": "All tasks completed.",
        }
    )

    session = GoalSwarmSession(
        planner_engine=mock_engine,
        critic_engine=mock_engine,
        max_iterations=1,
    )

    mock_critic_reply = (
        '{"status": "COMPLETE", "confidence": 1.0, "summary": "Goal satisfied", '
        '"unmet_criteria": [], "recommended_actions": []}'
    )

    with patch.object(session, "_run_critic", new=AsyncMock(return_value=mock_critic_reply)):
        events = [ev async for ev in session.run_events("Test swarm mission")]

    assert len(events) > 0
    # Assert key events were emitted to the bus
    assert "SWARM_MISSION_STARTED" in emitted_events
    assert "SWARM_ITERATION_STARTED" in emitted_events
    assert "SWARM_CRITIC_STARTED" in emitted_events
    assert "SWARM_CRITIC_VERDICT" in emitted_events
    assert "SWARM_CONVERGED" in emitted_events
