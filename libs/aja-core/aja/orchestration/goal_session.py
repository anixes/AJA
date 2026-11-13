"""
goal_session.py — Relentless goal execution for AJA.
====================================================
Provides GoalSession (Direct Worker loop) and GoalSwarmSession (Planner+Workers+Critic loop).
Both commands are relentless and run until completion, failure, or oscillation limit is reached.
"""

from __future__ import annotations

import asyncio
from enum import Enum
import hashlib
import json
import logging
import re
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple
import uuid

from pydantic import BaseModel, Field

from aja.config import AJA_CRITIC_MODEL, AJA_PLANNER_MODEL, AJA_WORKER_MODEL
from aja.core.events import CoreEvent, Delta, Error, Final, ToolFinished, ToolStarted
from aja.interface.modern import console
from aja.orchestration.direct_session import DirectSession
from aja.orchestration.swarm import SwarmEngine

logger = logging.getLogger(__name__)


class CriticStatus(str, Enum):
    COMPLETE = "COMPLETE"
    CONTINUE = "CONTINUE"
    FAILED = "FAILED"


class CriticVerdict(BaseModel):
    status: CriticStatus
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    summary: str = Field(default="")
    unmet_criteria: List[str] = Field(default_factory=list)
    recommended_actions: List[str] = Field(default_factory=list)


def parse_critic_verdict(raw: Any) -> CriticVerdict:
    """Robustly parse a CriticVerdict from dict, JSON string, or legacy text signals."""
    if isinstance(raw, CriticVerdict):
        return raw

    if isinstance(raw, dict):
        try:
            return CriticVerdict.model_validate(raw)
        except Exception:
            pass

    text = str(raw or "").strip()
    if not text:
        return CriticVerdict(status=CriticStatus.CONTINUE, confidence=0.0, summary="Empty critic response")

    # Strategy 1: Attempt direct or fenced JSON extraction
    candidate_json = text
    if "```json" in candidate_json:
        candidate_json = candidate_json.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in candidate_json:
        candidate_json = candidate_json.split("```", 1)[1].split("```", 1)[0].strip()

    match = re.search(r"\{.*\}", candidate_json, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict) and "status" in data:
                s = str(data["status"]).upper()
                if "COMPLETE" in s:
                    data["status"] = CriticStatus.COMPLETE
                elif "FAIL" in s:
                    data["status"] = CriticStatus.FAILED
                else:
                    data["status"] = CriticStatus.CONTINUE
                return CriticVerdict.model_validate(data)
        except Exception:
            pass

    # Strategy 2: Legacy signal parsing fallback (outside fences)
    cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"`[^`]+`", "", cleaned)

    if "<signal>GOAL_COMPLETE</signal>" in cleaned or "<signal>COMPLETE</signal>" in cleaned:
        return CriticVerdict(
            status=CriticStatus.COMPLETE,
            confidence=1.0,
            summary="Legacy GOAL_COMPLETE signal detected",
            unmet_criteria=[],
            recommended_actions=[],
        )

    m = re.search(r"<signal>GOAL_FAILED:(.*?)</signal>", cleaned, re.DOTALL)
    if not m:
        m = re.search(r"<signal>FAILED:(.*?)</signal>", cleaned, re.DOTALL)
    if m:
        reason = m.group(1).strip()
        return CriticVerdict(
            status=CriticStatus.FAILED,
            confidence=1.0,
            summary=reason,
            unmet_criteria=[reason],
            recommended_actions=[],
        )

    # Strategy 3: Unstructured text feedback
    return CriticVerdict(
        status=CriticStatus.CONTINUE,
        confidence=0.5,
        summary=text[:300],
        unmet_criteria=[text[:200]] if text else ["Goal incomplete"],
        recommended_actions=[],
    )


def _parse_signal(reply: str) -> Tuple[str, str]:
    """
    Backward-compatible adapter returning ("complete", "") | ("failed", reason) | ("continue", "").
    """
    verdict = parse_critic_verdict(reply)
    if verdict.status == CriticStatus.COMPLETE:
        return ("complete", "")
    elif verdict.status == CriticStatus.FAILED:
        reason = verdict.summary or (verdict.unmet_criteria[0] if verdict.unmet_criteria else "Goal failed")
        return ("failed", reason)
    return ("continue", "")


def compute_criteria_fingerprint(unmet_criteria: Sequence[str]) -> str:
    """
    Computes a canonical SHA-256 fingerprint of unmet criteria.
    Normalizes whitespace, case, and sorting order.
    """
    if not unmet_criteria:
        return ""
    normalized = []
    for c in unmet_criteria:
        cleaned = re.sub(r"\s+", " ", str(c).strip().lower())
        if cleaned:
            normalized.append(cleaned)
    if not normalized:
        return ""
    normalized.sort()
    canonical = "\n".join(normalized)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_grounded_critic_prompt(
    objective: str,
    iteration: int,
    plan: Optional[List[Dict[str, Any]]] = None,
    subtasks: Optional[List[Dict[str, Any]]] = None,
    git_diff: str = "",
    test_output: str = "",
) -> str:
    """Constructs an evidence-backed audit prompt for the Swarm Critic."""
    plan_section = "No formal plan available."
    if plan:
        plan_section = "\n".join(f"- Task {t.get('id')}: {t.get('task')}" for t in plan)

    subtasks_section = "No sub-task logs recorded."
    if subtasks:
        lines = []
        for s in subtasks:
            tid = s.get("id") or s.get("task_id", "?")
            stat = s.get("status", "unknown")
            desc = s.get("task", "")
            stdout = (s.get("worker_stdout") or s.get("stdout") or "").strip()
            stderr = (s.get("worker_stderr") or s.get("stderr") or "").strip()
            if len(stdout) > 1000:
                stdout = stdout[:1000] + "\n... [stdout truncated]"
            if len(stderr) > 1000:
                stderr = stderr[:1000] + "\n... [stderr truncated]"
            lines.append(f"### Sub-task {tid}: {desc} (Status: {stat})")
            if stdout:
                lines.append(f"STDOUT:\n{stdout}")
            if stderr:
                lines.append(f"STDERR:\n{stderr}")
        subtasks_section = "\n".join(lines)

    diff_section = git_diff.strip() if git_diff else "[No uncommitted git changes detected]"
    tests_section = test_output.strip() if test_output else "[No verification test logs recorded]"

    return (
        f"You are the Swarm Critic auditing iteration {iteration}.\n"
        f"Examine whether the initial objective has been verifiably achieved based on execution evidence.\n\n"
        f"=== INITIAL OBJECTIVE ===\n{objective}\n\n"
        f"=== PLAN DECOMPOSITION ===\n{plan_section}\n\n"
        f"=== WORKER SUB-TASK LOGS ===\n{subtasks_section}\n\n"
        f"=== WORKSPACE GIT DIFF ===\n{diff_section}\n\n"
        f"=== VERIFICATION TEST OUTPUTS ===\n{tests_section}\n\n"
        "=== AUDIT INSTRUCTIONS ===\n"
        "1. Check if all planned requirements are satisfied.\n"
        "2. Inspect worker stderr and git diffs for errors, regressions, or incomplete work.\n"
        "3. You may use your tools to inspect files or run tests.\n"
        "4. Return ONLY a JSON object conforming to this schema:\n"
        "{\n"
        '  "status": "COMPLETE" | "CONTINUE" | "FAILED",\n'
        '  "confidence": <float between 0.0 and 1.0>,\n'
        '  "summary": "<concise evaluation summary>",\n'
        '  "unmet_criteria": ["<criterion 1>", ...],\n'
        '  "recommended_actions": ["<action 1>", ...]\n'
        "}\n"
    )


class GoalSession:
    """
    Relentless single-agent execution loop for /goal.
    Uses DirectSession under the hood for fast, prompt-cached tool execution.
    """

    AUDIT_PROMPT = (
        "Audit your work on the original goal carefully. "
        "Use your tools to check files exist, run tests, or verify correctness. "
        "If 100% verifiably achieved, output exactly on its own line:\n"
        "<signal>GOAL_COMPLETE</signal>\n"
        "If genuinely impossible or blocked by an unresolvable dependency, output:\n"
        "<signal>GOAL_FAILED: reason</signal>\n"
        "If anything is incomplete or broken, fix it now without asking for permission."
    )

    def __init__(
        self,
        model=None,
        dry_run: bool = False,
        max_iterations: int = 10,
        timeout_seconds: int = 600,
    ):
        self.session = DirectSession(model=model, dry_run=dry_run)
        self.dry_run = dry_run
        self.max_iterations = max_iterations
        self.timeout_seconds = timeout_seconds

    def _last_assistant_reply(self) -> str:
        for msg in reversed(self.session.session_history):
            if msg["role"] == "assistant":
                return str(msg.get("content", ""))
        return ""

    async def _summarize_progress(self, objective: str, iteration: int) -> None:
        """Replace bloated history with a compact progress summary before audit turns."""
        recent_turns = self.session.session_history[
            -6:
        ]  # Keep last 3 user/assistant pairs

        summary_msg = {
            "role": "system",
            "content": (
                f"[GOAL MODE — PROGRESS SUMMARY]\n"
                f"Original goal: {objective}\n"
                f"Iterations completed: {iteration - 1}\n"
                f"Showing last {len(recent_turns)} turns for context. "
                f"Earlier turns have been summarized to preserve context budget."
            ),
        }
        # Replace history: summary header + recent turns only
        self.session.session_history = [summary_msg] + recent_turns

    async def run(self, objective: str) -> None:
        async def _loop():
            for i in range(1, self.max_iterations + 1):
                if i > 1:
                    await self._summarize_progress(objective, i)
                    prompt = self.AUDIT_PROMPT
                else:
                    prompt = (
                        f"GOAL: {objective}\n\n"
                        f"IMPORTANT: When you have fully achieved this goal, you MUST output exactly:\n"
                        f"<signal>GOAL_COMPLETE</signal>\n"
                        f"If it is impossible, output:\n"
                        f"<signal>GOAL_FAILED: reason</signal>"
                    )

                await self.session._turn(prompt, console, interactive=False)
                last = self._last_assistant_reply()

                status, reason = _parse_signal(last)

                if status == "complete":
                    console.print(
                        f"\n[bold green]✔ Goal complete after {i} iteration(s)![/bold green]"
                    )
                    return
                elif status == "failed":
                    console.print(f"\n[bold red]✘ Goal failed: {reason}[/bold red]")
                    console.print(
                        "[dim]The agent determined this goal cannot be completed. Review manually.[/dim]"
                    )
                    return

            console.print(
                f"\n[yellow]⚠ Max iterations ({self.max_iterations}) reached. Review manually.[/yellow]"
            )

        try:
            await asyncio.wait_for(_loop(), timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            console.print(
                f"\n[red]⏱ Goal timed out after {self.timeout_seconds}s.[/red]"
            )


class GoalSwarmSession:
    """
    Relentless multi-agent execution loop for /swarm and ConversationCore missions.
    Uses Planner + Workers for execution, and a Grounded Critic model for auditing.
    Guarded by SHA-256 criteria oscillation tracking and maximum 5-iteration cap.
    Yields typed CoreEvents across all presentation layers.
    """

    def __init__(
        self,
        dry_run: bool = False,
        max_iterations: int = 5,
        timeout_seconds: int = 600,
        planner_engine: Optional[Any] = None,
        critic_engine: Optional[Any] = None,
        gateway: Optional[Any] = None,
        tools_registry: Optional[Any] = None,
        executor: Optional[Any] = None,
        workspace_dir: Optional[Any] = None,
        mission_id: Optional[str] = None,
    ):
        self.dry_run = dry_run
        # Strictly cap maximum swarm iterations at 5
        self.max_iterations = min(max_iterations, 5)
        self.timeout_seconds = timeout_seconds
        self.mission_id = mission_id or f"M-{uuid.uuid4().hex[:8]}"
        self.gateway = gateway
        self.tools_registry = tools_registry
        self.executor = executor
        self.workspace_dir = workspace_dir
        self._criteria_history: List[str] = []

        if planner_engine is not None:
            self.planner_engine = planner_engine
        else:
            self.planner_engine = SwarmEngine(model=AJA_PLANNER_MODEL, dry_run=dry_run)
            if gateway is not None:
                self.planner_engine.gateway = gateway

        if critic_engine is not None:
            self.critic_engine = critic_engine
        else:
            self.critic_engine = SwarmEngine(model=AJA_CRITIC_MODEL, dry_run=dry_run)
            if gateway is not None:
                self.critic_engine.gateway = gateway

    async def _run_critic(
        self,
        objective: str,
        artifacts: Optional[Dict[str, Any]] = None,
        iteration: int = 1,
    ) -> str:
        """
        Run Critic model to audit current state against original objective.
        Injects real execution artifacts into the prompt.
        """
        plan = artifacts.get("plan") if isinstance(artifacts, dict) else None
        subtasks = artifacts.get("subtasks") if isinstance(artifacts, dict) else None
        tests_output = ""
        if isinstance(artifacts, dict) and artifacts.get("subtasks"):
            test_parts = []
            for st in artifacts["subtasks"]:
                verif = st.get("verification")
                if isinstance(verif, dict) and not verif.get("passed", True):
                    test_parts.append(f"Task {st.get('id')} verification checks failed: {verif.get('checks')}")
            tests_output = "\n".join(test_parts)

        git_diff = ""
        try:
            from aja.orchestration.context_providers import resolve_git_diff_context
            git_diff = resolve_git_diff_context(self.workspace_dir)
        except Exception:
            pass

        prompt = build_grounded_critic_prompt(
            objective=objective,
            iteration=iteration,
            plan=plan,
            subtasks=subtasks,
            git_diff=git_diff,
            test_output=tests_output,
        )

        history = []
        await self.critic_engine.execute_direct(
            prompt, session_history=history, interactive=False
        )
        for msg in reversed(history):
            if msg["role"] == "assistant":
                return str(msg.get("content", ""))
        return ""

    async def run_events(self, objective: str) -> AsyncIterator[CoreEvent]:
        """Asynchronous event generator yielding typed CoreEvents for ConversationCore."""
        from aja.orchestration.telemetry import publish_swarm_event
        from aja.runtime.event_bus import bus

        publish_swarm_event(
            "SWARM_MISSION_STARTED",
            {
                "mission_id": self.mission_id,
                "objective": objective,
                "max_iterations": self.max_iterations,
            },
            bus=bus,
        )

        failure_context = ""
        meta_replan_prompt = ""
        consecutive_stagnant_count = 0

        yield Delta(
            text=f"🚀 **Swarm Mission [{self.mission_id}] Initiated**: '{objective}'\n"
        )

        for i in range(1, self.max_iterations + 1):
            publish_swarm_event(
                "SWARM_ITERATION_STARTED",
                {
                    "mission_id": self.mission_id,
                    "iteration": i,
                    "max_iterations": self.max_iterations,
                    "has_critic_feedback": bool(failure_context),
                },
                bus=bus,
            )

            iter_call_id = f"iter_{i}_{uuid.uuid4().hex[:4]}"
            yield ToolStarted(
                name="swarm_planner",
                args_summary=f"iteration={i}/{self.max_iterations}, objective='{objective[:60]}...'",
                call_id=iter_call_id,
            )

            full_goal = objective
            if meta_replan_prompt:
                full_goal = f"{objective}\n\n{meta_replan_prompt}"
                meta_replan_prompt = ""
            elif failure_context:
                full_goal = (
                    f"{objective}\n\n[PREVIOUS ATTEMPT — CRITIC FEEDBACK]\n"
                    f"{failure_context}\nAdapt your plan to fix these issues."
                )

            t0 = time.perf_counter()
            try:
                execution_artifacts = await self.planner_engine.plan_and_execute_batons(
                    full_goal, run_id=f"swarm_goal_{i}"
                )
                plan_dur = (time.perf_counter() - t0) * 1000.0
                yield ToolFinished(
                    name="swarm_planner",
                    success=True,
                    duration_ms=round(plan_dur, 2),
                    call_id=iter_call_id,
                )
            except Exception as e:
                plan_dur = (time.perf_counter() - t0) * 1000.0
                yield ToolFinished(
                    name="swarm_planner",
                    success=False,
                    duration_ms=round(plan_dur, 2),
                    call_id=iter_call_id,
                )
                yield Error(code="SWARM_PLANNER_FAILED", message=f"Planner execution failed: {e}")
                yield Final(
                    text=f"❌ Swarm mission [{self.mission_id}] failed during planning: {e}",
                    artifacts={"mission_id": self.mission_id, "status": "failed", "error": str(e)},
                )
                return

            # Yield worker subtask events if available
            if isinstance(execution_artifacts, dict) and execution_artifacts.get("subtasks"):
                for st in execution_artifacts["subtasks"]:
                    st_id = st.get("id", "?")
                    st_desc = st.get("task", "")
                    st_status = st.get("status", "unknown")
                    worker_call_id = f"worker_{st_id}_{uuid.uuid4().hex[:4]}"
                    yield ToolStarted(
                        name=f"worker_task_{st_id}",
                        args_summary=st_desc[:80],
                        call_id=worker_call_id,
                    )
                    yield ToolFinished(
                        name=f"worker_task_{st_id}",
                        success=(st_status == "completed"),
                        duration_ms=50.0,
                        call_id=worker_call_id,
                    )

            yield Delta(text=f"📋 Iteration {i}: Worker batons executed. Invoking Critic audit...\n")

            critic_call_id = f"critic_{i}_{uuid.uuid4().hex[:4]}"
            publish_swarm_event(
                "SWARM_CRITIC_STARTED",
                {"mission_id": self.mission_id, "iteration": i},
                bus=bus,
            )
            yield ToolStarted(
                name="swarm_critic",
                args_summary=f"iteration={i}, objective='{objective[:60]}...'",
                call_id=critic_call_id,
            )

            tc0 = time.perf_counter()
            audit_result = await self._run_critic(
                objective, artifacts=execution_artifacts, iteration=i
            )
            critic_dur = (time.perf_counter() - tc0) * 1000.0

            verdict = parse_critic_verdict(audit_result)
            is_complete = (verdict.status == CriticStatus.COMPLETE)

            publish_swarm_event(
                "SWARM_CRITIC_VERDICT",
                {
                    "mission_id": self.mission_id,
                    "iteration": i,
                    "verdict": verdict.model_dump(),
                },
                bus=bus,
            )

            yield ToolFinished(
                name="swarm_critic",
                success=is_complete,
                duration_ms=round(critic_dur, 2),
                call_id=critic_call_id,
            )

            if verdict.status == CriticStatus.COMPLETE:
                publish_swarm_event(
                    "SWARM_CONVERGED",
                    {
                        "mission_id": self.mission_id,
                        "total_iterations": i,
                        "summary": verdict.summary or audit_result,
                    },
                    bus=bus,
                )
                yield Delta(text=f"✔ **Swarm Goal Complete** after {i} iteration(s)!\n\n")
                yield Final(
                    text=f"✔ Swarm goal achieved after {i} iteration(s).\n\n{verdict.summary or audit_result}",
                    artifacts={
                        "mission_id": self.mission_id,
                        "iterations": i,
                        "status": "completed",
                        "audit_result": audit_result,
                        "verdict": verdict.model_dump(),
                    },
                )
                return

            elif verdict.status == CriticStatus.FAILED:
                reason = verdict.summary or (verdict.unmet_criteria[0] if verdict.unmet_criteria else "Goal failed")
                publish_swarm_event(
                    "SWARM_FAILED",
                    {
                        "mission_id": self.mission_id,
                        "iteration": i,
                        "reason": reason,
                        "error": str(verdict.unmet_criteria),
                    },
                    bus=bus,
                )
                yield Delta(text=f"✘ **Swarm Goal Failed**: {reason}\n")
                yield Final(
                    text=f"✘ Swarm goal failed: {reason}",
                    artifacts={
                        "mission_id": self.mission_id,
                        "iterations": i,
                        "status": "failed",
                        "reason": reason,
                        "verdict": verdict.model_dump(),
                    },
                )
                return

            # Status is CONTINUE: evaluate oscillation & stagnation
            fp = compute_criteria_fingerprint(verdict.unmet_criteria)
            if fp:
                if self._criteria_history and fp == self._criteria_history[-1]:
                    consecutive_stagnant_count += 1
                elif fp in self._criteria_history:
                    consecutive_stagnant_count = max(consecutive_stagnant_count + 1, 2)
                else:
                    consecutive_stagnant_count = 1
                self._criteria_history.append(fp)

            if consecutive_stagnant_count >= 2:
                yield Delta(
                    text=(
                        f"⚠ **[Swarm Stagnation Detected]** Identical unmet criteria repeated "
                        f"{consecutive_stagnant_count} times. Triggering Meta-Replanning...\n\n"
                    )
                )

                if consecutive_stagnant_count >= 3:
                    yield Error(
                        code="SWARM_STAGNATION_DETECTED",
                        message=f"Persistent identical unmet criteria repeated {consecutive_stagnant_count} times without progress.",
                    )
                    yield Final(
                        text=f"✘ Swarm mission halted due to persistent stagnation after {i} iterations.",
                        artifacts={
                            "mission_id": self.mission_id,
                            "iterations": i,
                            "status": "stagnated",
                            "verdict": verdict.model_dump(),
                        },
                    )
                    return

                meta_replan_prompt = (
                    f"[CRITICAL SWARM STAGNATION ALERT — ATTEMPT {i}]\n"
                    f"The swarm has repeated the IDENTICAL unmet criteria for {consecutive_stagnant_count} iterations:\n"
                    + "\n".join(f"- {c}" for c in verdict.unmet_criteria)
                    + "\n\nMETA-REPLANNING DIRECTIVE:\n"
                    "1. Your current strategy is stagnant and failing.\n"
                    "2. You MUST NOT repeat the same sub-tasks or commands.\n"
                    "3. Change your strategy, investigate underlying dependencies, or decompose differently."
                )

            failure_context = audit_result
            preview = failure_context[:200] + "..." if len(failure_context) > 200 else failure_context
            yield Delta(
                text=f"⚠️ **Critic Found Issues (Iteration {i})**:\n{preview}\nAdapting plan for next iteration...\n\n"
            )

        # Max iterations reached without convergence
        publish_swarm_event(
            "SWARM_FAILED",
            {
                "mission_id": self.mission_id,
                "iteration": self.max_iterations,
                "reason": f"Max swarm iterations ({self.max_iterations}) reached without convergence.",
            },
            bus=bus,
        )
        yield Error(
            code="SWARM_MAX_ITERATIONS",
            message=f"Max swarm iterations ({self.max_iterations}) reached without convergence.",
        )
        yield Final(
            text=(
                f"⚠️ **Swarm Mission [{self.mission_id}] Incomplete**: Reached maximum iterations ({self.max_iterations}).\n\n"
                f"**Latest Critic Audit**:\n{failure_context}"
            ),
            artifacts={
                "mission_id": self.mission_id,
                "iterations": self.max_iterations,
                "status": "max_iterations_reached",
                "failure_context": failure_context,
            },
        )

    async def run(self, objective: str) -> None:
        """Standalone CLI runner; consumes run_events and formats to console for backward compatibility."""
        async def _loop():
            async for ev in self.run_events(objective):
                if isinstance(ev, ToolStarted):
                    console.print(f"[dim]⚙ {ev.name}: {ev.args_summary}[/dim]")
                elif isinstance(ev, ToolFinished):
                    mark = "✔" if ev.success else "✘"
                    style = "bold green" if ev.success else "bold red"
                    console.print(f"[{style}]{mark} {ev.name} ({ev.duration_ms:.0f}ms)[/{style}]")
                elif isinstance(ev, Delta):
                    console.print(ev.text, end="")
                elif isinstance(ev, Final):
                    console.print(f"\n{ev.text}")
                elif isinstance(ev, Error):
                    console.print(f"[bold red]{ev.code}: {ev.message}[/bold red]")

        try:
            await asyncio.wait_for(_loop(), timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            console.print(f"\n[red]⏱ Swarm goal timed out after {self.timeout_seconds}s.[/red]")

