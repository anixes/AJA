"""
Unit tests for Structured Critic, Grounded Audit, and Oscillation Guard (Milestone 4 Targets #3, #4, #5).
Verifies:
1. parse_critic_verdict robustly handles JSON, markdown fences, and legacy signals.
2. compute_criteria_fingerprint produces deterministic canonical SHA-256 hashes.
3. build_grounded_critic_prompt injects execution artifacts into audit prompt.
4. GoalSwarmSession enforces maximum 5-iteration cap.
5. Swarm Oscillation & Stagnation Guard triggers Meta-Replanning at 2 repetitions and halts at 3 repetitions.
"""

from unittest.mock import AsyncMock, MagicMock
import pytest

from aja.core.events import Delta, Error, Final, ToolFinished, ToolStarted
from aja.orchestration.goal_session import (
    CriticStatus,
    CriticVerdict,
    GoalSwarmSession,
    _parse_signal,
    build_grounded_critic_prompt,
    compute_criteria_fingerprint,
    parse_critic_verdict,
)


def test_parse_critic_verdict_json():
    """Verify parse_critic_verdict parses JSON and markdown-fenced JSON."""
    raw_json = (
        '{"status": "COMPLETE", "confidence": 0.95, "summary": "All tests pass", '
        '"unmet_criteria": [], "recommended_actions": []}'
    )
    v1 = parse_critic_verdict(raw_json)
    assert v1.status == CriticStatus.COMPLETE
    assert v1.confidence == 0.95
    assert v1.summary == "All tests pass"

    markdown_json = f"Here is my audit report:\n```json\n{raw_json}\n```\nLet me know if you need more info."
    v2 = parse_critic_verdict(markdown_json)
    assert v2.status == CriticStatus.COMPLETE
    assert v2.confidence == 0.95

    failed_json = '{"status": "FAILED", "confidence": 0.8, "summary": "Unresolvable circular dependency", "unmet_criteria": ["dep A", "dep B"]}'
    v3 = parse_critic_verdict(failed_json)
    assert v3.status == CriticStatus.FAILED
    assert len(v3.unmet_criteria) == 2


def test_parse_critic_verdict_legacy_signals():
    """Verify parse_critic_verdict supports legacy XML-like signals outside code blocks."""
    legacy_complete = "Audit finished.\n<signal>GOAL_COMPLETE</signal>"
    v1 = parse_critic_verdict(legacy_complete)
    assert v1.status == CriticStatus.COMPLETE

    legacy_failed = "Blocked:\n<signal>GOAL_FAILED: Network unavailable</signal>"
    v2 = parse_critic_verdict(legacy_failed)
    assert v2.status == CriticStatus.FAILED
    assert v2.summary == "Network unavailable"
    assert v2.unmet_criteria == ["Network unavailable"]

    # Fenced signals should NOT trigger complete
    fenced = "Review this snippet:\n```\n<signal>GOAL_COMPLETE</signal>\n```\nStill working on it."
    v3 = parse_critic_verdict(fenced)
    assert v3.status == CriticStatus.CONTINUE

    # Backward-compatible _parse_signal adapter
    assert _parse_signal(legacy_complete) == ("complete", "")
    assert _parse_signal(legacy_failed) == ("failed", "Network unavailable")
    assert _parse_signal(fenced) == ("continue", "")


def test_compute_criteria_fingerprint():
    """Verify criteria fingerprinting is canonical, normalized, and order-independent."""
    c1 = ["missing unit tests", "Syntax error in foo.py"]
    c2 = ["syntax error in foo.py", "  Missing unit tests  "]

    fp1 = compute_criteria_fingerprint(c1)
    fp2 = compute_criteria_fingerprint(c2)

    assert fp1 != ""
    assert fp1 == fp2  # Normalized case, trimmed, and sorted order match

    # Empty returns empty string
    assert compute_criteria_fingerprint([]) == ""
    assert compute_criteria_fingerprint(["", "  "]) == ""


def test_build_grounded_critic_prompt():
    """Verify prompt builder formats plan, worker logs, git diffs, and verification."""
    plan = [{"id": 1, "task": "Create DB model"}, {"id": 2, "task": "Write migration"}]
    subtasks = [
        {
            "id": 1,
            "task": "Create DB model",
            "status": "completed",
            "worker_stdout": "Created model.py",
            "worker_stderr": "",
        },
        {
            "id": 2,
            "task": "Write migration",
            "status": "failed",
            "worker_stdout": "",
            "worker_stderr": "Migration syntax error",
        },
    ]
    git_diff = "diff --git a/model.py b/model.py\n+class User: pass"
    test_output = "Task 2 verification failed: syntax error"

    prompt = build_grounded_critic_prompt(
        objective="Implement DB migration",
        iteration=2,
        plan=plan,
        subtasks=subtasks,
        git_diff=git_diff,
        test_output=test_output,
    )

    assert "Implement DB migration" in prompt
    assert "Create DB model" in prompt
    assert "Created model.py" in prompt
    assert "Migration syntax error" in prompt
    assert "diff --git a/model.py" in prompt
    assert "Task 2 verification failed" in prompt
    assert '"status": "COMPLETE" | "CONTINUE" | "FAILED"' in prompt


def test_goal_swarm_session_iteration_cap():
    """Verify GoalSwarmSession strictly caps maximum iterations at 5."""
    session = GoalSwarmSession(max_iterations=10)
    assert session.max_iterations == 5

    session_small = GoalSwarmSession(max_iterations=3)
    assert session_small.max_iterations == 3


def test_oscillation_guard_triggers_meta_replan_then_stagnation():
    """Verify Oscillation Guard triggers Meta-Replanning at repetition 2 and halts at repetition 3."""
    import asyncio

    async def _test():
        planner = MagicMock()
        planner.plan_and_execute_batons = AsyncMock(
            return_value={"plan": [{"id": 1, "task": "Fix bug"}], "subtasks": []}
        )

        critic = MagicMock()
        # Critic returns identical unmet criteria every turn
        stagnant_verdict = (
            '{"status": "CONTINUE", "confidence": 0.8, "summary": "Missing import", '
            '"unmet_criteria": ["missing import os in foo.py"], "recommended_actions": ["Add import os"]}'
        )

        async def critic_direct(prompt, session_history, interactive=False):
            session_history.append({"role": "assistant", "content": stagnant_verdict})

        critic.execute_direct = AsyncMock(side_effect=critic_direct)

        session = GoalSwarmSession(
            planner_engine=planner,
            critic_engine=critic,
            max_iterations=5,
            mission_id="M-STAGNANT",
        )

        events = []
        async for ev in session.run_events("Fix import bug"):
            events.append(ev)

        # Repetition 2 should trigger Meta-Replanning delta notice
        meta_replan_deltas = [
            ev for ev in events
            if isinstance(ev, Delta) and "Swarm Stagnation Detected" in ev.text
        ]
        assert len(meta_replan_deltas) >= 1

        # Repetition 3 should halt loop with SWARM_STAGNATION_DETECTED error
        errors = [ev for ev in events if isinstance(ev, Error) and ev.code == "SWARM_STAGNATION_DETECTED"]
        assert len(errors) == 1

        finals = [ev for ev in events if isinstance(ev, Final)]
        assert len(finals) == 1
        assert finals[0].artifacts["status"] == "stagnated"

        # Planner should have stopped at iteration 3 without running all 5 iterations
        assert planner.plan_and_execute_batons.call_count == 3

    asyncio.run(_test())

