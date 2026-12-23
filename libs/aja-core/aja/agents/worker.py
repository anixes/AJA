import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from aja.config import PROJECT_ROOT

try:
    from aja import aja_native
except ImportError:
    aja_native = None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def append_baton_history(baton, stage, message):
    baton.setdefault("history", []).append(
        {
            "stage": stage,
            "message": message,
            "timestamp": now_iso(),
        }
    )
    baton["updated_at"] = now_iso()


def save_baton(path: Path, baton):
    if str(path).endswith(".arrow"):
        from aja.runtime.baton_state import write_baton_v2
        from aja.runtime.handover import write_baton_ipc
        try:
            state = baton.to_state() if hasattr(baton, "to_state") else dict(baton)
            write_baton_v2(path, state)
        except Exception:
            write_baton_ipc(path, baton)
    else:
        path.write_text(json.dumps(baton, indent=2), encoding="utf-8")


async def work(baton_path: str):
    """
    The worker entry point.
    Reads a baton file, executes the assigned task, and updates the baton.
    """
    path = Path(baton_path)
    if not path.exists():
        print(f"Error: Baton file {baton_path} not found.")
        return

    if str(path).endswith(".arrow"):
        from aja.runtime.baton_state import read_baton
        from aja.runtime.handover import read_baton_ipc
        try:
            raw_state = read_baton(path, mmap=False)
            if hasattr(raw_state, "to_state"):
                baton = dict(raw_state.to_state())
                baton.update(raw_state.metadata)
            else:
                baton = dict(raw_state)
        except Exception:
            try:
                baton = read_baton_ipc(path, use_native=False, mmap=False)
            except Exception:
                if aja_native is None:
                    raise
                baton = json.loads(aja_native.read_baton_ipc(str(path)))
    else:
        baton = json.loads(path.read_text(encoding="utf-8"))
    print(f"Worker {baton['id']} started. Task: {baton['task']}")

    # Phase 2: Initialize ActivityContext inside worker subprocess if environment variables exist
    import os
    session_id = os.environ.get("AJA_EXECUTION_SESSION_ID")
    run_id = os.environ.get("AJA_RUN_ID")
    if session_id:
        from aja.config import DATA_DIR
        from aja.runtime.execution.activity import ActivityContext, set_activity_context
        from aja.runtime.execution.sequencer import TelemetryEmitter, EventSequencer
        session_root = DATA_DIR / "executions" / session_id
        trace_id = os.environ.get("AJA_TRACE_ID")
        emitter = TelemetryEmitter(session_root, EventSequencer(session_id, trace_id))
        ctx = ActivityContext(is_replay=False, emitter=emitter, run_id=run_id)
        set_activity_context(ctx)

    from aja.orchestration.adapters import dispatch_worker

    try:
        baton["status"] = "executing"
        baton["stage"] = "working"
        append_baton_history(baton, "working", f"Worker {baton.get('delegated_worker', 'unknown')} started execution.")
        save_baton(path, baton)

        workspace_dir = str(PROJECT_ROOT)
        worker_id = baton.get("delegated_worker", "swarm-maintenance")
        
        # Execute via specialized dispatch adapter
        adapter_result = await dispatch_worker(worker_id, baton, workspace_dir)
        
        baton["stage"] = "verifying"
        append_baton_history(baton, "verifying", "Worker completed execution. Gathering validation and diffs.")
        save_baton(path, baton)

        if adapter_result.get("status") == "completed":
            baton["output"] = adapter_result.get("output", "")
            baton["diff"] = adapter_result.get("diff", "")
            baton["tests_output"] = adapter_result.get("tests", "")
            baton["rollback_path"] = adapter_result.get("rollback_path", "")
            
            from aja.orchestration.verification_engine import run_verification
            verif = run_verification(baton, workspace_dir)
            baton["verification"] = verif
            
            if not verif["passed"]:
                baton["status"] = "verification_failed"
                baton["stage"] = "verification_failed"
                append_baton_history(baton, "verification_failed", "Worker completed but independent verification failed.")
            else:
                baton["status"] = "completed"
                baton["stage"] = "worker_complete"
                append_baton_history(baton, "worker_complete", "Worker finished and passed verification.")
        else:
            baton["status"] = "failed"
            baton["stage"] = "worker_failed"
            baton["error"] = adapter_result.get("error", "Unknown error in adapter")
            baton["output"] = adapter_result.get("output", "")
            baton["rollback_path"] = adapter_result.get("rollback_path", "")
            append_baton_history(baton, "worker_failed", f"Worker failed: {baton['error']}")

        save_baton(path, baton)
        print(f"DONE: Worker {baton['id']} finished with status: {baton['status']}.")

    except Exception as e:
        baton["status"] = "failed"
        baton["stage"] = "worker_failed"
        baton["error"] = str(e)
        append_baton_history(baton, "worker_failed", f"Worker raised an exception: {e}")
        save_baton(path, baton)
        print(f"ERROR: Worker {baton['id']} failed: {e}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m aja.agents.worker <baton_path>")
        sys.exit(1)

    asyncio.run(work(sys.argv[1]))
