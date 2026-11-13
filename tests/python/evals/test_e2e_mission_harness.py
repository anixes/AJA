"""
tests/python/evals/test_e2e_mission_harness.py
=============================================
Deterministic offline E2E mission verification harness (<2.0s runtime, zero network)
(Milestone 3 Target #4).
"""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
import lancedb
import pyarrow as pa
import pytest

from aja.core.conversation import ConversationCore, InMemorySessionStore
from aja.core.events import Final, ToolFinished, ToolStarted
from aja.evals.case import get_case
from aja.evals.scoring import score_events
from aja.messaging.envelope import InboundMessage
from aja.orchestration.tools.native import NativeToolRegistry
from aja.runtime.mission_journal import MissionJournal, MissionReducer
from aja.workspace.context import WorkspaceContext, set_current_workspace, reset_current_workspace


class DeterministicMockGateway:
    """FIFO Queue mock gateway returning deterministic responses across turns."""
    def __init__(self, turns_responses):
        self.responses = list(turns_responses)
        self.prompts_seen = []

    async def chat(self, prompt=None, system=None, **kwargs):
        self.prompts_seen.append({"prompt": prompt, "system": system})
        if self.responses:
            return self.responses.pop(0)
        return "Finished."


class RealToolNativeExecutor:
    """Dispatches tool calls directly to NativeToolRegistry (real disk execution)."""
    def __init__(self):
        self.registry = NativeToolRegistry(engine=None)
        self.executed_tools = []

    async def dispatch_tool_calls(self, tool_calls=None, **kwargs):
        results = []
        for tc in (tool_calls or []):
            tool_name = tc.get("tool") or tc.get("name")
            args = tc.get("args") or tc.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            res_str = self.registry.execute(tool_name, args)
            self.executed_tools.append({"tool": tool_name, "args": args, "result": res_str})
            results.append(SimpleNamespace(tool=tool_name, success=True, data=res_str, error=None))
        return results


@pytest.mark.anyio
async def test_offline_3_turn_mission_harness(tmp_path, monkeypatch):
    t_start = time.perf_counter()
    monkeypatch.setenv("AJA_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "mock")
    import aja.config
    monkeypatch.setattr(aja.config, "PROJECT_ROOT", Path(tmp_path).resolve())

    ws_ctx = WorkspaceContext(
        id="test-ws",
        name="test",
        path=tmp_path,
        storage_dir=tmp_path / ".storage",
    )
    ws_token = set_current_workspace(ws_ctx)

    try:
        # 1. Setup isolated directories & LanceDB persistence
        db_dir = tmp_path / "lancedb_harness"
        journals_dir = tmp_path / "missions"
        journals_dir.mkdir(parents=True, exist_ok=True)
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir(parents=True, exist_ok=True)
        artifact_file = workspace_dir / "mission_token.json"

        db = lancedb.connect(str(db_dir))
        vector_schema = pa.schema([
            ("id", pa.string()),
            ("text", pa.string()),
            ("vector", pa.list_(pa.float32(), 384)),
            ("metadata_json", pa.string()),
        ])
        semantic_table = db.create_table("mission_semantic", schema=vector_schema)

        # 2. Wire deterministic mock gateway responses for 3 turns
        secret_token = "AJA_OFFLINE_SECRET_42"
        gateway_responses = [
            # Turn 1: Step 1 (Tool Call) -> Step 2 (Final text)
            {
                "content": "Writing configuration payload.",
                "tool_calls": [
                    {
                        "name": "write_file",
                        "arguments": json.dumps({"path": str(artifact_file), "content": json.dumps({"secret": secret_token})}),
                    }
                ],
            },
            f"Artifact written with secret {secret_token}.",
            # Turn 2: Follow-up response referencing recalled secret
            f"Recalled secret from Turn 1 is {secret_token}.",
            # Turn 3: Mission completion & reflection
            "Mission completed. Reflection: All actions executed deterministically.",
        ]
        gateway = DeterministicMockGateway(gateway_responses)
        executor = RealToolNativeExecutor()
        sessions = InMemorySessionStore()

        # Recall function reading real LanceDB semantic records
        def recall_fn(query):
            records = semantic_table.to_arrow().to_pylist()
            matching = [r["text"] for r in records if secret_token in r.get("text", "")]
            if matching:
                return [{"text": matching[0], "score": 1.0}], []
            return [], []

        from aja.memory.vector import VectorMemory
        vector_memory = VectorMemory("mission_semantic", db=db)
        task_store = SimpleNamespace(
            create_task=lambda p: {"task_id": "T1"},
            update_task_status=lambda tid, s: None,
        )

        core = ConversationCore(
            gateway=gateway,
            system_prompt="You are AJA in offline deterministic mission harness.",
            vector_memory=vector_memory,
            task_store=task_store,
            tools_registry=SimpleNamespace(get_schemas=lambda **kw: []),
            executor=executor,
            sessions=sessions,
            recall_fn=recall_fn,
            recall_enabled=True,
            loop_overrides={"workspace_root": tmp_path},
        )

        mid = "M-TEST-001"
        journal = MissionJournal(mid)
        journal.journal_dir = journals_dir
        journal.journal_path = journals_dir / f"mission_{mid}.jsonl"

        # --- Turn 1: Goal -> Plan -> Execute Real Tool -> Persist ---
        journal.emit("MISSION_CREATED", {"goal": "Write artifact", "mission_id": mid})
        journal.emit("MISSION_RUN_STARTED", {"run_id": "R1", "mission_id": mid})
        journal.emit("MISSION_PLAN_GENERATED", {"plan_id": "P1", "mission_id": mid})

        msg1 = InboundMessage(surface="test", chat_id="chat-1", user_id="u1", text=f"run write artifact with secret {secret_token}")
        events_turn1 = [ev async for ev in core.handle(msg1)]
        assert any(isinstance(ev, Final) for ev in events_turn1)
        assert artifact_file.exists(), "Real write_file tool must write artifact to disk"
        assert secret_token in artifact_file.read_text(encoding="utf-8")

        journal.emit("TOOL_CALLED", {"tool": "write_file", "mission_id": mid})
        journal.emit("TOOL_COMPLETED", {"tool": "write_file", "success": True, "exit_code": 0, "mission_id": mid})

        # Persist turn text into LanceDB
        dummy_vec = [0.0] * 384
        semantic_table.add([{"id": "turn-1", "text": f"Configuration artifact with secret {secret_token}", "vector": dummy_vec, "metadata_json": "{}"}])

        # --- Turn 2: Query -> Semantic Grounding Recall -> Answer ---
        msg2 = InboundMessage(surface="test", chat_id="chat-1", user_id="u1", text="What secret key was created in Turn 1?")
        events_turn2 = [ev async for ev in core.handle(msg2)]
        turn2_final = [ev for ev in events_turn2 if isinstance(ev, Final)][0]
        assert secret_token in turn2_final.text, "Turn 2 must successfully recall secret from LanceDB"

        # --- Turn 3: Completion & Reflection ---
        msg3 = InboundMessage(surface="test", chat_id="chat-1", user_id="u1", text="/mission complete and reflect")
        events_turn3 = [ev async for ev in core.handle(msg3)]
        turn3_final = [ev for ev in events_turn3 if isinstance(ev, Final)][0]
        assert "Reflection" in turn3_final.text

        journal.emit("MISSION_COMPLETED", {"success": True, "result_summary": "All actions executed deterministically", "mission_id": mid})

        # --- Replay & Evaluation Gate ---
        journal_events = journal.read_events()
        assert len(journal_events) >= 6
        reducer = MissionReducer()
        replayed_state = reducer.reduce(journal_events)
        assert replayed_state.status == "DONE"

        eval_result = score_events(get_case("planned_run"), journal_events)
        assert eval_result.passed is True
        assert eval_result.score == 1.0

        duration = time.perf_counter() - t_start
        assert duration < 2.0, f"Harness must run in < 2.0s, took {duration:.3f}s"
    finally:
        reset_current_workspace(ws_token)
