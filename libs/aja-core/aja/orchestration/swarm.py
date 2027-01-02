import os
import json
import asyncio
import logging
import sys
import time
import subprocess
import concurrent.futures
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict
from aja.config import PROJECT_ROOT, DATA_DIR
from aja.utils.redact import redact_secrets

logger = logging.getLogger(__name__)

from aja.orchestration.gateway import LLMGateway
from aja.orchestration.registry import WorkerRegistry
from aja.orchestration.verification_engine import run_verification
from aja.runtime.handover import read_baton_ipc
from aja.utils.health_check import get_resource_telemetry

PYTHON = sys.executable

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def append_baton_history(baton_data, stage, message):
    baton_data.setdefault("history", []).append({
        "stage": stage,
        "message": message,
        "timestamp": now_iso(),
    })
    baton_data["updated_at"] = now_iso()

def write_baton(path: Path, baton_data):
    from aja.runtime.baton_state import atomic_write_json, build_baton_dict

    if hasattr(baton_data, "to_state"):
        envelope = baton_data.envelope if hasattr(baton_data, "envelope") else {}
        doc = build_baton_dict(baton_data.to_state(), extra=envelope)
    else:
        doc = build_baton_dict(dict(baton_data))
    atomic_write_json(path, doc)

    code = doc.get("code")
    if isinstance(code, str) and code:
        try:
            from aja.runtime.handover import _cache_baton
            _cache_baton(code, json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        except Exception:
            pass

def read_baton(path: Path):
    return read_baton_ipc(path, mmap=False)


class SwarmEngine:
    """
    Unified Swarm Engine for AJA.
    Orchestrates workers, manages batons, and enforces Phase 6 verification logic.
    """
    def __init__(self, provider: str = "nvidia", key: str = "", model: str = "llama-3", dry_run: bool = False, presenter=None):
        import os
        from aja.config import AJA_PLANNER_MODEL
        from aja.gateway.client_factory import PLACEHOLDER_API_KEY
        
        model_resolved = model if model != "llama-3" else (AJA_PLANNER_MODEL or "google:gemini-2.5-flash")
        
        if ":" in model_resolved:
            parts = model_resolved.split(":", 1)
            self.provider = parts[0]
            self.model = parts[1]
        else:
            self.model = model_resolved
            if "gemini" in model_resolved.lower():
                self.provider = "google"
            elif any(k in model_resolved.lower() for k in ("gemma", "llama", "qwen", "deepseek", "mistral", "phi-", "phi3", "phi4", "phi_")):
                self.provider = "llama_cpp"
            elif "copilot" in model_resolved.lower():
                self.provider = "copilot"
            else:
                self.provider = provider if provider != "nvidia" else os.getenv("AI_PROVIDER", "google")
                
        self.api_key = key if (key and key not in (PLACEHOLDER_API_KEY, "dummy")) else (os.getenv(f"{self.provider.upper()}_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or PLACEHOLDER_API_KEY)
        self.dry_run = dry_run

        from aja.llm import get_gateway_for_model
        model_query = f"{self.provider}:{self.model}" if ":" not in self.model else self.model
        self.gateway, self.model = get_gateway_for_model(model_query)
        self.provider = self.gateway.provider
        self.workers = {}
        self.registry = WorkerRegistry()
        if presenter is None:
            from aja.gateway.presenter import AJAPresenter
            presenter = AJAPresenter()
        self.presenter = presenter
        # Using the unified BatonManager location
        from aja.runtime.handover import BatonManager
        self.baton_manager = BatonManager()
        self.baton_dir = self.baton_manager.baton_dir
        self.baton_dir.mkdir(parents=True, exist_ok=True)
        
    async def execute_direct(self, objective: str, session_history: list = None, interactive: bool = True, output_contract: dict = None):
        """
        Direct Tooling and In-Process Execution (Interactive Pairing Assistant).
        Executes commands synchronously in-process using ToolExecutor.
        Bypasses planning graphs, Arrow batons, and subprocesses entirely.
        """
        from aja.interface.modern import console
        console.print(f"\n[bold cyan]🔧 [Direct Mode] Starting In-Process Execution for:[/] [italic]{objective}[/]")
        
        # 1. Initialize Direct Tool Executor
        from aja.runtime.execution.activity import ActivityContext, set_activity_context
        from aja.runtime.execution.sequencer import TelemetryEmitter, EventSequencer
        import aja.config as _aja_config

        direct_root = _aja_config.DATA_DIR / "executions" / "direct"
        sequencer = EventSequencer("direct")
        emitter = TelemetryEmitter(direct_root, sequencer)
        
        from aja.runtime.replay_guards import derive_run_id
        run_id = derive_run_id(objective, 0)
        ctx = ActivityContext(is_replay=False, emitter=emitter, run_id=run_id)
        set_activity_context(ctx)

        from aja.orchestration.tools.executor import ToolExecutor
        executor = ToolExecutor()
        
        from aja.orchestration.tools.native import NativeToolRegistry
        native_registry = NativeToolRegistry(engine=None)
        
        # 2. Build client-specific prompt through the presenter boundary.
        system_prompt = self.presenter.direct_system_prompt

        # Delegate the core tool-calling loop to the library-grade harness in
        # direct_loop.py. The adapter owns all OS machinery (telemetry journal,
        # activity context, executor/registry construction) — the loop itself
        # constructs nothing and touches no disk.
        from aja.config import CONFIG
        from aja.orchestration.direct_loop import run_direct_loop

        outcome = await run_direct_loop(
            objective,
            gateway=self.gateway,
            tools_registry=native_registry,
            executor=executor,
            system_prompt=system_prompt,
            session_history=session_history,
            output_contract=output_contract,
            max_turns=10,  # legacy runaway-loop guard preserved
            model=self.model,
            provider=self.provider,
            dry_run=self.dry_run,
            interactive=interactive,
            presenter=self.presenter,
            console=console,
            settings=CONFIG.swarm_settings,
        )

        # Preserve the exact legacy return contract: structured dict only when
        # an output_contract synthesis succeeded; otherwise None.
        if output_contract and outcome and outcome.get("status") == "completed":
            return {"status": "completed", "result": outcome["result"]}
        return None
        
    # --- MODE 1: BACKGROUND TERRITORY MONITORING (Swarm Controller) ---
    def load_config(self):
        config_path = PROJECT_ROOT / "aja.json"
        if not config_path.exists():
            return {"territories": []}
        with open(config_path, "r") as f:
            return json.load(f)

    def deploy_background_swarm(self):
        logger.info("--- AJA BACKGROUND SWARM DEPLOYMENT ---")
        config = self.load_config()
        territories = config.get("territories", [])
        env = os.environ.copy()
        env["PYTHONPATH"] = os.getcwd()

        for entry in territories:
            territory = entry["path"]
            if os.path.exists(territory):
                logger.info("Dispatching Healing Worker to territory: %s", territory)
                process = subprocess.Popen(
                    [PYTHON, "-m", "aja.utils.self_healer", territory],
                    env=env
                )
                self.workers[territory] = process

        logger.info("Swarm Active: %d agents monitoring the system.", len(self.workers))
        logger.info("Press Ctrl+C to recall the swarm.")
        try:
            while True:
                time.sleep(5)
        except KeyboardInterrupt:
            logger.warning("Recalling the swarm. Terminating all agents...")
            for _territory, process in self.workers.items():
                process.terminate()
            logger.info("Swarm offline.")

    # --- MODE 2: PARALLEL TASK LAUNCHER (Swarm Launcher) ---
    def _run_agent_sync(self, agent_id: int, task: str, target_provider: str):
        logger.info("Agent %d starting task on %s...", agent_id, target_provider.upper())
        cmd = [
            PYTHON, "-m", "aja.orchestration.gateway",
            "--provider", target_provider,
            "--key", self.gateway.api_key,
            "--model", self.model,
            "--prompt", task
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            return {"agent_id": agent_id, "provider": target_provider, "status": "success", "output": result.stdout.strip()}
        except subprocess.CalledProcessError as e:
            return {"agent_id": agent_id, "provider": target_provider, "status": "failed", "error": e.stderr}

    def launch_parallel_swarm(self, objective: str, sub_tasks: list, providers: list):
        logger.info("Launching Parallel Swarm with %d agents...", len(sub_tasks))
        results = []
        # Cap workers at CPU count to prevent resource exhaustion (PERF-04)
        max_w = min(len(sub_tasks), os.cpu_count() or 2)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as executor:
            future_to_agent = {
                executor.submit(
                    self._run_agent_sync, i, sub_tasks[i], providers[i % len(providers)]
                ): i for i in range(len(sub_tasks))
            }
            for future in concurrent.futures.as_completed(future_to_agent):
                results.append(future.result())
        return results

    # --- MODE 3: BATON ORCHESTRATOR (Autonomous Tool Loop - Power 2 & 4) ---
    async def plan_and_execute_batons(self, objective: str, run_id: str = None, worker_id: str = "swarm-maintenance"):
        logger.info("Orchestrating Autonomous Objective: %s", redact_secrets(objective))
        
        # ── Power 4: Deep Territory RAG ──
        try:
            from aja.memory.territory import get_text_embedding
            from aja.runtime.lance_stores import LanceRuntimeStore
            mem = LanceRuntimeStore()
            # Real semantic query vector (falls back to deterministic
            # placeholder when the embedder is unavailable/mocked).
            query_vec = get_text_embedding(objective)
            knowledge = mem.query_territory(query_vec, limit=5)
            rag_context = "\n".join([f"File: {k['path']}\nContent: {k['content']}" for k in knowledge]) or "No additional codebase context available."
        except Exception as e:
            logger.warning("RAG Lookup failed: %s", e)
            rag_context = "No additional codebase context available."

        # ── Power 5: Hot-Swapping Skills (Synthetic Library) ──
        try:
            from aja.skills.skill_store import SkillStore
            sk_store = SkillStore()
            relevant_skills = sk_store.search_skills(objective, limit=3)
            skills_context = "\n".join([f"Skill: {s['name']}\nDescription: {s['description']}\nTools: {s['tool_sequence_json']}" for s in relevant_skills])
        except Exception as e:
            logger.warning("Skill search failed: %s", e)
            skills_context = "No relevant synthetic skills found."

        planning_prompt = (
            f"Objective: '{objective}'\n\n"
            f"CODEBASE CONTEXT (RAG):\n{rag_context}\n\n"
            f"AVAILABLE SKILLS:\n{skills_context}\n\n"
            "Plan the steps to achieve this objective. Break it into 2-4 sub-tasks if needed. "
            "Specify explicit dependencies (prerequisite task IDs) and target file paths touched by each task.\n"
            "Return ONLY a JSON list with 'id', 'task', 'dependencies', and 'target_files' keys."
        )
        
        from aja.llm_structured import structured_completion, StructuredOutputError

        PLAN_SCHEMA = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": ["integer", "string"]},
                    "task": {"type": "string"},
                    "dependencies": {
                        "type": "array",
                        "items": {"type": ["integer", "string"]},
                        "description": "IDs of prerequisite sub-tasks that must complete before this task starts.",
                    },
                    "target_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Relative or absolute paths of files or directories touched by this sub-task.",
                    },
                },
                "required": ["id", "task"],
            },
        }

        plan = None
        try:
            plan = await structured_completion(
                self.gateway,
                planning_prompt,
                PLAN_SCHEMA,
                model=self.model,
            )
        except StructuredOutputError as e:
            logger.warning("Structured planning returned invalid JSON (%s).", e)
            plan = await self._planning_recovery_ladder(planning_prompt, PLAN_SCHEMA)
        except Exception as e:
            if self.dry_run:
                logger.warning("[DRY-RUN] LLM Planning failed or is unauthenticated (%s). Simulating a default safe plan.", e)
            else:
                raise e

        if not plan:
            if self.dry_run:
                logger.info("[DRY-RUN] Structured planning unavailable. Simulating a default safe plan.")
                plan = [
                    {"id": 1, "task": f"Mock analysis: {objective}"}
                ]
            else:
                logger.warning("Planning failed. Defaulting to single-step execution.")
                plan = [{"id": 1, "task": objective}]

        # ── Power 2: Autonomous Tool Loop ──
        if self.dry_run:
            logger.info("[DRY-RUN] Simulating tool planning and verification. No physical system changes will be made.")

        import hashlib
        if not run_id:
            h = hashlib.sha256(objective.encode("utf-8")).hexdigest()[:16]
            run_id = f"run-{h}"

        from aja.orchestration.concurrency import execute_baton_dag
        from aja.orchestration.telemetry import publish_swarm_event
        from aja.runtime.event_bus import bus

        publish_swarm_event(
            "SWARM_PLAN_GENERATED",
            {"mission_id": run_id, "tasks": plan, "total_tasks": len(plan)},
            bus=bus,
        )

        async def _execute_subtask(task: Dict[str, Any]) -> Dict[str, Any]:
            task_id = str(task["id"])
            task_worker_id = f"worker-{task_id}"
            logger.info("Dispatching Worker %s: %s", task_worker_id, redact_secrets(str(task['task'])))
            baton_id = f"baton_{task_worker_id}_{task_id}.json"
            baton_path = self.baton_dir / baton_id
            
            from aja.runtime.replay_guards import derive_session_id, derive_trace_id
            session_id = derive_session_id(run_id, str(task_id))
            trace_id = derive_trace_id(run_id)
            task_run_id = f"{run_id}-{task_id}"
            
            baton_data = {
                "id": str(task_id),
                "task": task["task"],
                "objective": task["task"],
                "status": "pending",
                "stage": "init",
                "delegated_worker": task_worker_id,
                "run_id": task_run_id,
                "parent_run_id": run_id,
                "dependencies": task.get("dependencies", []),
                "target_files": task.get("target_files", []),
                "artifacts": {},
                "metadata": {
                    "session_id": session_id,
                    "trace_id": trace_id,
                    "run_id": task_run_id,
                    "parent_run_id": run_id,
                }
            }
            baton_code = self.baton_manager.capture_task(baton_path, baton_data, run_id=task_run_id, trace_id=trace_id)

            publish_swarm_event(
                "SWARM_WORKER_DISPATCHED",
                {
                    "mission_id": run_id,
                    "task_id": str(task_id),
                    "worker_id": task_worker_id,
                    "task_description": str(task["task"]),
                    "worktree_path": f".aja/worktrees/worker-{task_id}",
                    "baton_code": baton_code,
                },
                bus=bus,
            )

            result_data = await self._execute_baton_worker(baton_path)

            publish_swarm_event(
                "SWARM_WORKER_COMPLETED",
                {
                    "mission_id": run_id,
                    "task_id": str(task_id),
                    "worker_id": task_worker_id,
                    "status": result_data.get("status", "unknown"),
                    "verification_passed": result_data.get("verification", {}).get("passed", True),
                    "duration_ms": result_data.get("duration_ms", 0.0),
                    "error": result_data.get("error", ""),
                },
                bus=bus,
            )

            return {
                "id": task["id"],
                "task": task["task"],
                "status": result_data.get("status"),
                "baton_code": baton_code,
                "baton_path": str(baton_path),
                "worker_stdout": result_data.get("worker_stdout", ""),
                "worker_stderr": result_data.get("worker_stderr", ""),
                "verification": result_data.get("verification", {}),
                "error": result_data.get("error", ""),
            }

        max_w = min(len(plan), os.cpu_count() or 4)
        dag_result = await execute_baton_dag(
            tasks=plan,
            executor_fn=_execute_subtask,
            max_concurrency=max_w,
            run_id=run_id,
            event_bus=bus,
        )

        results = dag_result.results
        subtask_details = dag_result.subtasks
        results_str = json.dumps(results, indent=2)
        
        # MEMORY CHECK: If the results are too large, summarize them first to stay under the 'Latency Wall'
        if len(results_str) > 5000: # Aggressive 5k limit for 4GB VRAM stability
            logger.info("Context threshold reached. Summarizing task history to maintain reasoning speed...")
            results_str = await self.gateway.chat(model=self.model, prompt=f"Summarize these task results concisely: {results_str}")
            
        synthesis_prompt = f"Objective: {objective}\nSub-task results: {results_str}\nSynthesize these results into a final report."
        final_report = await self.gateway.chat(model=self.model, prompt=synthesis_prompt)

        logger.info("Final Synthesis Complete:\n%s", redact_secrets(str(final_report)))
        return {
            "plan": plan,
            "run_id": run_id,
            "results": results,
            "subtasks": subtask_details,
            "final_report": str(final_report),
        }

    async def _planning_recovery_ladder(self, planning_prompt: str, full_schema: dict):
        """Recovery rungs between full-schema planning failure and single-step fallback.

        Rung 1: retry with a JSON-only system hint (forces the Strategy-B
        extraction path in llm_structured).
        Rung 2: retry with a simplified task-only schema; missing ids are
        synthesized by enumeration.
        Rung 3 (implicit): return None so the caller degrades to single-step.
        """
        from aja.llm_structured import structured_completion

        # ── Rung 1: JSON-only system hint ──
        try:
            plan = await structured_completion(
                self.gateway,
                planning_prompt,
                full_schema,
                system="Respond ONLY with a JSON array. No prose.",
                model=self.model,
            )
            logger.warning("[Planning] recovered via rung 1 (JSON-only system hint).")
            return plan
        except Exception as e:
            logger.warning("[Planning] rung 1 failed (%s).", e)

        # ── Rung 2: simplified schema, synthesize ids ──
        simple_schema = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"task": {"type": "string"}},
                "required": ["task"],
            },
        }
        try:
            raw_plan = await structured_completion(
                self.gateway,
                planning_prompt,
                simple_schema,
                model=self.model,
            )
            plan = []
            for i, item in enumerate(raw_plan):
                if isinstance(item, dict) and item.get("task"):
                    plan.append({
                        "id": item.get("id", i + 1),
                        "task": str(item["task"]),
                        "dependencies": item.get("dependencies", []),
                        "target_files": item.get("target_files", []),
                    })
                elif isinstance(item, str) and item.strip():
                    plan.append({
                        "id": i + 1,
                        "task": item.strip(),
                        "dependencies": [],
                        "target_files": [],
                    })
            if plan:
                logger.warning("[Planning] recovered via rung 2 (simplified schema).")
                return plan
            logger.warning("[Planning] rung 2 returned an empty plan.")
        except Exception as e:
            logger.warning("[Planning] rung 2 failed (%s).", e)

        logger.warning("[Planning] recovery ladder exhausted; degrading to single-step execution.")
        return None

    async def _execute_baton_worker(self, baton_path: Path):
        baton_data = read_baton(baton_path)
        baton_data["status"] = "executing"
        baton_data["stage"] = "dispatching"
        append_baton_history(baton_data, "dispatching", f"Agent worker dispatched to {baton_path.name}")
        write_baton(baton_path, baton_data)

        if self.dry_run:
            logger.info("[DRY-RUN SIMULATION] Simulating worker execution for baton: '%s'", baton_path.name)
            latency = 0.05
            baton_data = read_baton(baton_path)
            baton_data["worker_stdout"] = f"[DRY-RUN MOCK STDOUT] Swarm worker successfully processed objective: {baton_data['objective']}"
            baton_data["worker_stderr"] = ""
            baton_data["status"] = "completed"
            baton_data["stage"] = "done"
            append_baton_history(baton_data, "done", "[DRY-RUN] Simulated worker completed successfully.")
            telemetry = get_resource_telemetry()
            self.registry.update_metrics(baton_data.get("delegated_worker", "unknown"), True, latency, telemetry)
            write_baton(baton_path, baton_data)
            return baton_data

        start_time = time.time()
        from aja.runtime.execution import ExecutionRequest, get_default_execution_manager
        from aja.observability.telemetry import get_trace_id

        # Phase 2: Plumb session_id and trace_id to ensure worker receives correct ActivityContext
        metadata = baton_data.get("metadata", {})
        trace_id = metadata.get("trace_id") or get_trace_id()
        session_id = metadata.get("session_id")
        run_id = metadata.get("run_id") or baton_data.get("run_id")

        env = {}
        if trace_id:
            env["AJA_TRACE_ID"] = trace_id
        if session_id:
            env["AJA_EXECUTION_SESSION_ID"] = session_id
        if run_id:
            env["AJA_RUN_ID"] = run_id

        # Propagate credentials and configurations from parent environment
        for k, v in os.environ.items():
            if k.startswith("COPILOT_") or k.startswith("AJA_"):
                env.setdefault(k, v)

        worker_cmd = f'"{PYTHON}" -m aja.agents.worker "{baton_path}"'
        # Multi-turn LLM workers (planning + tool calls + web fetches) routinely
        # exceed 180s; default raised and env-overridable.
        worker_timeout = int(os.getenv("AJA_WORKER_TIMEOUT_S", "600"))
        process = await get_default_execution_manager().run(
            ExecutionRequest(
                command=worker_cmd,
                timeout=worker_timeout,
                workspace_mode="direct",
                env=env,
                metadata={
                    "legacy_api": "SwarmEngine._execute_baton_worker",
                    "session_id": session_id,
                },
            )
        )
        latency = time.time() - start_time

        self.baton_manager.clear_memory_cache()
        baton_data = read_baton(baton_path)
        baton_data["worker_stdout"] = process.stdout.strip()
        baton_data["worker_stderr"] = process.stderr.strip()

        if process.exit_code != 0:
            baton_data["status"] = "failed"
            baton_data["stage"] = "dispatch_failed"
            baton_data["error"] = process.stderr.strip() or "Worker process non-zero exit code."
            append_baton_history(baton_data, "dispatch_failed", "Agent worker encountered a process error.")
            telemetry = get_resource_telemetry()
            self.registry.update_metrics(baton_data.get("delegated_worker", "unknown"), False, latency, telemetry)
            write_baton(baton_path, baton_data)
            return {"status": "failed", "error": process.stderr, "worker_stdout": process.stdout.strip(), "worker_stderr": process.stderr.strip()}

        # --- Phase 6: Verification Hook ---
        baton_data["stage"] = "verifying"
        verification = run_verification(baton_data, str(PROJECT_ROOT))
        baton_data["verification"] = verification

        telemetry = get_resource_telemetry()
        if not verification["passed"]:
            baton_data["status"] = "failed"
            baton_data["stage"] = "verification_failed"
            msg = f"Verification failed: {[c['message'] for c in verification['checks'] if not c['passed']]}"
            append_baton_history(baton_data, "verification_failed", msg)
            self.registry.update_metrics(baton_data.get("delegated_worker", "unknown"), False, latency, telemetry)
        else:
            baton_data["status"] = "completed"
            baton_data["stage"] = "done"
            append_baton_history(baton_data, "done", "Assistant accepted the worker result after verification.")
            self.registry.update_metrics(baton_data.get("delegated_worker", "unknown"), True, latency, telemetry)

        write_baton(baton_path, baton_data)
        return baton_data

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Unified Swarm Engine")
    parser.add_argument("--mode", choices=["background", "parallel", "baton"], required=True)
    parser.add_argument("--task", type=str, help="Main task description (for parallel/baton)")
    parser.add_argument("--objective", type=str, help="Alias for task")
    parser.add_argument("--items", type=str, help="Comma-separated items (for parallel)")
    parser.add_argument("--providers", type=str, default="nvidia,groq", help="Comma-separated providers (for parallel)")
    parser.add_argument("--worker", type=str, help="Assigned worker ID", default="swarm-maintenance")
    parser.add_argument("--run-id", type=str, help="Run ID for idempotency")
    parser.add_argument("--dry-run", action="store_true", help="Simulate execution without real system changes")
    args = parser.parse_args()

    task_input = args.task or args.objective

    from aja.gateway.client_factory import PLACEHOLDER_API_KEY

    provider = os.getenv("AI_PROVIDER", "nvidia")
    key = os.getenv("AI_KEY", PLACEHOLDER_API_KEY)
    model = os.getenv("AI_MODEL", "llama-3")

    engine = SwarmEngine(provider, key, model, dry_run=args.dry_run)

    if args.mode == "background":
        engine.deploy_background_swarm()
    elif args.mode == "parallel":
        if not task_input or not args.items:
            print("Error: --task and --items required for parallel mode.")
            sys.exit(1)
        items = args.items.split(",")
        providers = args.providers.split(",")
        sub_tasks = [f"{task_input} for item: {item}" for item in items]
        engine.launch_parallel_swarm(task_input, sub_tasks, providers)
    elif args.mode == "baton":
        if not task_input:
            print("Error: --task or --objective required for baton mode.")
            sys.exit(1)
        asyncio.run(engine.plan_and_execute_batons(task_input, run_id=args.run_id, worker_id=args.worker))
