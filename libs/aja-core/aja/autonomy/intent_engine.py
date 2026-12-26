import asyncio
import json
import logging
import time
from typing import Any, Dict, List

from aja.goals.goal_engine import goal_engine
from aja.memory.experience_store import experience_store
from aja.memory.failure_memory import failure_memory
from aja.core.exceptions import CapabilityUnavailableError

logger = logging.getLogger(__name__)

INTENT_SOURCES = [
    "scheduled_tasks",
    "recent_failures",
    "user_patterns",
    "system_state_changes",
]

SAFE_GOALS = ["retry", "optimize", "monitor", "cleanup", "notify"]

DANGEROUS_GOALS = ["delete_files", "system_modification", "external_actions"]


class Intent:
    def __init__(
        self,
        objective: str,
        category: str,
        benefit: float = 0.5,
        risk: float = 0.1,
        cost: float = 0.1,
        confidence: float = 0.8,
    ):
        self.objective = objective
        self.category = category
        self.benefit = benefit
        self.risk = risk
        self.cost = cost
        self.confidence = confidence


class IntentEngine:
    def __init__(
        self,
        goal_engine_instance=None,
        experience_store_instance=None,
        failure_memory_instance=None,
    ):
        self.goal_engine = goal_engine_instance if goal_engine_instance is not None else goal_engine
        self.experience_store = experience_store_instance if experience_store_instance is not None else experience_store
        self.failure_memory = failure_memory_instance if failure_memory_instance is not None else failure_memory

        self.THRESHOLD = 0.5
        self.MAX_AUTONOMOUS_ACTIONS = 3
        self.MAX_AUTONOMOUS_TIME = 300  # 5 minutes
        self.autonomy_enabled = True

        self.intent_last_run: Dict[str, float] = {}
        self.intent_failures: Dict[str, int] = {}
        self.COOLDOWN = 3600  # 1 hour
        self._running = False
        self._thread = None
        self.total_count = 0
        self.success_count = 0
        self.recent_actions = []

        from aja.config import DATA_DIR, PROJECT_ROOT

        self.COOLDOWN_FILE = DATA_DIR / "intent_cooldowns.json"
        self.load_cooldowns()

    def generate_intents(self, state: Dict[str, Any]) -> List[Intent]:
        """
        Generate candidate intents based on system state and history.
        """
        intents = []

        # 1. Recent Failures
        for goal in self.goal_engine.goals:
            if goal.status == "FAILED":
                intents.append(
                    Intent(
                        f"Retry failed task: {goal.objective}",
                        "retry",
                        benefit=0.8,
                        risk=0.2,
                    )
                )

        # 2. Maintenance / Health (Only if cooldown passed)
        candidates = [
            Intent("Check system health", "monitor", benefit=0.9, risk=0.05, cost=0.1),
            Intent("Clean temp files", "cleanup", benefit=0.4, risk=0.1, cost=0.2),
            Intent(
                "Optimize database performance",
                "optimize",
                benefit=0.7,
                risk=0.2,
                cost=0.3,
            ),
        ]

        for i in candidates:
            last_run = self.intent_last_run.get(i.objective, 0)
            if time.time() - last_run >= self.COOLDOWN:
                intents.append(i)

        return intents

    def score_intent(self, intent: Intent) -> float:
        failures = self.intent_failures.get(intent.objective, 0)
        penalty = failures * 0.2
        return (
            (intent.benefit * intent.confidence) - intent.risk - intent.cost - penalty
        )

    def rank(self, intents: List[Intent]) -> List[Intent]:
        scored = [(self.score_intent(i), i) for i in intents]
        valid = [
            i
            for s, i in scored
            if s >= self.THRESHOLD
            and i.category in SAFE_GOALS
            and not any(d in i.objective.lower() for d in DANGEROUS_GOALS)
        ]
        return sorted(valid, key=lambda i: self.score_intent(i), reverse=True)

    def safe(self, intent: Intent) -> bool:
        return not (intent.risk > 0.5 or intent.confidence < 0.6)

    def execute(self, intent: Intent):
        print(f"[IntentEngine] Executing autonomous intent: {intent.objective}")
        # Mark start time and last run
        self.intent_last_run[intent.objective] = time.time()

        # Add to goal engine to leverage execution and planning
        goal_id = self.goal_engine.add_goal(intent.objective, priority=2)

        if hasattr(self.goal_engine, "execute_goal"):
            res = self.goal_engine.execute_goal(goal_id)
            result = res if isinstance(res, dict) else {"success": bool(res), "result": res}
        elif hasattr(self.goal_engine, "execute"):
            res = self.goal_engine.execute(goal_id)
            result = res if isinstance(res, dict) else {"success": bool(res), "result": res}
        else:
            raise CapabilityUnavailableError(
                f"Goal engine does not implement execute_goal for goal '{goal_id}'.",
                component="IntentEngine",
            )

        if "success" not in result:
            result["success"] = True

        # Part F - Memory Feedback Loop
        self.experience_store.save(intent.objective, None, result, {})
        if not result["success"]:
            self.failure_memory.update(
                intent.objective, "root", result.get("error", "Failed"), {}, None
            )
            self.intent_failures[intent.objective] = (
                self.intent_failures.get(intent.objective, 0) + 1
            )

        # Part H - Telegram Reporting
        try:
            from aja.scheduler.telegram import _send_telegram_report

            action_desc = intent.objective.lower()
            if "retry" in action_desc:
                action = "retried deployment"
            elif "clean" in action_desc:
                action = "cleaned temp files"
            elif "health" in action_desc:
                action = "checked system health"
            else:
                action = action_desc

            _send_telegram_report(f"I automatically:\n- {action}")
        except Exception:
            pass

        # Tracking for Drift Control
        self.total_count += 1
        if result["success"]:
            self.success_count += 1
        self.recent_actions.append(intent.objective)
        if len(self.recent_actions) > 10:
            self.recent_actions.pop(0)

        self.save_cooldowns()
        return result

    def check_drift_control(self):
        # Part J - Drift Control
        if self.total_count >= 5:
            success_rate = self.success_count / self.total_count
            if success_rate < 0.8:  # Drop of 20% from ideal 1.0
                print(
                    "[IntentEngine] Success rate dropped significantly. Disabling autonomy."
                )
                self.autonomy_enabled = False

        # Repeated actions
        if len(self.recent_actions) >= 5 and len(set(self.recent_actions[-5:])) == 1:
            logger.warning("[IntentEngine] Repeated actions detected. Stopping loop.")
            self.autonomy_enabled = False

    async def loop(self):
        while self._running:
            if not self.autonomy_enabled:
                await asyncio.sleep(5)
                continue

            cycle_start = time.time()
            state = {"status": "idle"}

            intents = self.generate_intents(state)
            ranked = self.rank(intents)

            actions_taken = 0
            for intent in ranked:
                if actions_taken >= self.MAX_AUTONOMOUS_ACTIONS:
                    break

                if time.time() - cycle_start > self.MAX_AUTONOMOUS_TIME:
                    logger.warning("[IntentEngine] Autonomous budget exceeded.")
                    break

                # Part K - Cooldown System
                last_run = self.intent_last_run.get(intent.objective, 0)
                if time.time() - last_run < self.COOLDOWN:
                    continue

                if self.safe(intent):
                    # execute() performs blocking IO on-loop (LanceDB mission
                    # write, experience save, cooldown file write, report
                    # sink emit) — offload the whole sync body to a worker.
                    try:
                        await asyncio.to_thread(self.execute, intent)
                        actions_taken += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "[IntentEngine] Failed executing intent '%s'; backing off.",
                            intent.objective,
                        )
                        self.intent_failures[intent.objective] = (
                            self.intent_failures.get(intent.objective, 0) + 1
                        )
                        await asyncio.sleep(float(getattr(self, "error_backoff_s", 5.0)))
                else:
                    logger.info(
                        "[IntentEngine] Intent unsafe, escalating: %s", intent.objective
                    )
                    from aja.scheduler.telegram import _send_telegram_report

                    await asyncio.to_thread(
                        _send_telegram_report,
                        f"Proposed unsafe action required approval: {intent.objective}",
                    )

            self.check_drift_control()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                break

    def start(self):
        if not self._running:
            self._running = True
            try:
                loop = asyncio.get_running_loop()
                self._task = loop.create_task(self.loop())
            except RuntimeError:
                pass

    def stop(self):
        self._running = False
        if hasattr(self, "_task") and self._task:
            self._task.cancel()

    def load_cooldowns(self):
        if self.COOLDOWN_FILE.exists():
            try:
                with self.COOLDOWN_FILE.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.intent_last_run = data.get("last_run", {})
                    self.intent_failures = data.get("failures", {})
            except Exception:
                logger.warning("Cooldown state load failed: intent rate-limit/failure memory reset", exc_info=True)

    def save_cooldowns(self):
        try:
            self.COOLDOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self.COOLDOWN_FILE.open("w", encoding="utf-8") as f:
                json.dump(
                    {
                        "last_run": self.intent_last_run,
                        "failures": self.intent_failures,
                    },
                    f,
                )
        except Exception:
            logger.warning("Cooldown state save failed: intents may re-fire before cooldown expires", exc_info=True)


intent_engine = IntentEngine()
