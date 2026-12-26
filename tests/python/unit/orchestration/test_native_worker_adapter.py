import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import os
from aja.orchestration.adapters import dispatch_worker, NativeWorkerAdapter

@pytest.mark.anyio
async def test_native_worker_adapter_routing():
    baton = {
        "id": "1",
        "task": "Build a custom TUI panel",
        "objective": "Build a custom TUI panel",
        "run_id": "test-run",
    }
    workspace = "."

    # Patch SwarmEngine to mock execute_direct: first call (contract path)
    # returns a structured summary; asserts the adapter captures it as output.
    with patch("aja.orchestration.swarm.SwarmEngine") as MockSwarmEngine:
        mock_engine = MagicMock()
        mock_engine.execute_direct = AsyncMock(
            return_value={"status": "completed", "result": {"summary": "Built the TUI panel"}}
        )
        MockSwarmEngine.return_value = mock_engine

        from aja.orchestration.worktree import WorktreeManager
        from pathlib import Path

        # Patch Git, WorktreeManager, and test utility methods
        with patch.object(WorktreeManager, "worktree_context") as mock_wt_ctx, \
             patch.object(NativeWorkerAdapter, "_get_diff", return_value="mock_diff") as mock_diff, \
             patch.object(NativeWorkerAdapter, "_run_tests", return_value="mock_tests") as mock_tests, \
             patch.dict(os.environ, {"AJA_WORKER_RUN_TESTS": "1"}):

            import contextlib
            @contextlib.contextmanager
            def _dummy_ctx(task_id, **kwargs):
                yield Path("/tmp/worker-1")

            mock_wt_ctx.side_effect = _dummy_ctx

            result = await dispatch_worker("worker-1", baton, workspace)

            # Assertions: WorktreeManager context used, contract-first execution
            mock_wt_ctx.assert_called_once_with("1")
            assert mock_engine.execute_direct.await_count == 1
            kwargs = mock_engine.execute_direct.await_args.kwargs
            assert kwargs.get("output_contract") is not None
            assert result["status"] == "completed"
            assert "Built the TUI panel" in result["output"]
            assert result["diff"] == "mock_diff"
            assert result["tests"] == "mock_tests"
            assert "rollback_path" in result


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("env_model", "cfg_payload", "expected"),
    [
        ("", None, "copilot:gpt-4.1"),
        ("env:worker", {"swarm_settings": {"active_model": "cfg:active"}}, "env:worker"),
        ("   ", {"swarm_settings": {"active_model": "cfg:active"}}, "cfg:active"),
        (
            "",
            {"swarm_settings": {"active_model": "cfg:active", "models": {"worker": "cfg:legacy"}}},
            "cfg:active",
        ),
        ("", {"swarm_settings": {"models": {"worker": "cfg:legacy"}}}, "cfg:legacy"),
        (
            "",
            {"swarm_settings": {"active_model": "   ", "models": {"worker": "cfg:legacy"}}},
            "cfg:legacy",
        ),
        ("", {"swarm_settings": {"active_model": "   "}}, "copilot:gpt-4.1"),
        ("", {"swarm_settings": None}, "copilot:gpt-4.1"),
        ("", {"swarm_settings": {"active_model": "", "models": None}}, "copilot:gpt-4.1"),
        ("", {"swarm_settings": {"active_model": "  trimmed:model  "}}, "trimmed:model"),
    ],
)
async def test_native_worker_adapter_model_resolution(tmp_path, env_model, cfg_payload, expected):
    import contextlib
    import json
    from aja.orchestration.worktree import WorktreeManager

    if cfg_payload is not None:
        (tmp_path / "aja.json").write_text(json.dumps(cfg_payload), encoding="utf-8")

    captured = {}

    class FakeSwarmEngine:
        def __init__(self, model=None, dry_run=False):
            captured["model"] = model
            self.presenter = MagicMock()
            self.execute_direct = AsyncMock(
                return_value={"status": "completed", "result": {"summary": "ok"}}
            )

    @contextlib.contextmanager
    def _dummy_ctx(task_id, **kwargs):
        yield tmp_path

    with patch("aja.orchestration.swarm.SwarmEngine", FakeSwarmEngine), \
         patch.object(WorktreeManager, "worktree_context", side_effect=_dummy_ctx), \
         patch.object(NativeWorkerAdapter, "_get_diff", return_value=""), \
         patch.object(NativeWorkerAdapter, "_run_tests", return_value=""), \
         patch.dict(os.environ, {"AJA_WORKER_MODEL": env_model}, clear=False):
        await NativeWorkerAdapter().run_async({"id": "1", "task": "t"}, str(tmp_path))

    assert captured["model"] == expected
