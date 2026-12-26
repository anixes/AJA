"""
test_cli_model_and_plan.py - Unit tests for CLI model flag, validation, and dynamic plan tasks.
"""

import asyncio
from unittest.mock import patch, AsyncMock
import pytest
from aja.cli.registry import CommandRegistry
from aja.cli.commands.run import (
    cmd_run,
    generate_initial_plan_tasks,
    FALLBACK_INITIAL_TASKS,
)
from aja.llm import resolve_active_model_string


def test_cli_registry_model_flag_parsing():
    """Test that --model and -m flags are parsed cleanly and not passed in objective."""
    registry = CommandRegistry()

    with patch("aja.cli.commands.run.cmd_run") as mock_run:
        registry.dispatch(["run", "build", "a", "widget", "--model", "gate:glm"])
        mock_run.assert_called_once_with(
            "build a widget",
            background=False,
            dry_run=False,
            swarm=False,
            no_plan=False,
            model="gate:glm",
        )

    with patch("aja.cli.commands.run.cmd_run") as mock_run:
        registry.dispatch(["run", "test", "feature", "-m=gate:qwen"])
        mock_run.assert_called_once_with(
            "test feature",
            background=False,
            dry_run=False,
            swarm=False,
            no_plan=False,
            model="gate:qwen",
        )


def test_cli_registry_invalid_model_fails_fast():
    """Test that an unknown provider in --model causes SystemExit(2)."""
    registry = CommandRegistry()

    with pytest.raises(SystemExit) as exc_info:
        registry.dispatch(["run", "do", "task", "--model", "nonexistent_provider:model"])

    assert exc_info.value.code == 2


def test_model_precedence(monkeypatch):
    """Test precedence: explicit CLI > ENV (AJA_ACTIVE_MODEL > AJA_MODEL) > config > default."""
    monkeypatch.delenv("AJA_ACTIVE_MODEL", raising=False)
    monkeypatch.setenv("AJA_MODEL", "gate:glm")

    # 1. Explicit CLI wins over everything
    assert resolve_active_model_string("gate:qwen") == "gate:qwen"

    # 2. AJA_MODEL wins over config when AJA_ACTIVE_MODEL unset
    assert resolve_active_model_string(None) == "gate:glm"

    # 2b. AJA_ACTIVE_MODEL wins over AJA_MODEL when both set
    monkeypatch.setenv("AJA_ACTIVE_MODEL", "gate:active")
    assert resolve_active_model_string(None) == "gate:active"

    # 2c. Whitespace-only AJA_ACTIVE_MODEL falls through to AJA_MODEL
    monkeypatch.setenv("AJA_ACTIVE_MODEL", "   ")
    assert resolve_active_model_string(None) == "gate:glm"

    # 3. Config wins when ENV unset
    monkeypatch.delenv("AJA_ACTIVE_MODEL", raising=False)
    monkeypatch.delenv("AJA_MODEL", raising=False)
    resolved = resolve_active_model_string(None)
    assert resolved in ("copilot:gpt-4.1", "google:gemini-2.5-flash")


def test_generate_initial_plan_tasks_success():
    """Test dynamic plan generation when LLM returns valid JSON array."""
    from tests.fixtures.mocks import BaseMockGateway

    gateway = BaseMockGateway(default_response='["Step 1: Setup", "Step 2: Build", "Step 3: Verify"]')

    async def _run():
        tasks = await generate_initial_plan_tasks("Build feature", gateway, "gate:qwen")
        assert len(tasks) == 3
        assert tasks == ["Step 1: Setup", "Step 2: Build", "Step 3: Verify"]

    asyncio.run(_run())


def test_generate_initial_plan_tasks_markdown_fences():
    """Test dynamic plan generation handles ```json code fences gracefully."""
    from tests.fixtures.mocks import BaseMockGateway

    gateway = BaseMockGateway(
        default_response='```json\n[\n  "Phase 1: Explore",\n  "Phase 2: Code",\n  "Phase 3: Test",\n  "Phase 4: Ship"\n]\n```'
    )

    async def _run():
        tasks = await generate_initial_plan_tasks("Build feature", gateway, "gate:qwen")
        assert len(tasks) == 4
        assert tasks[0] == "Phase 1: Explore"
        assert tasks[3] == "Phase 4: Ship"

    asyncio.run(_run())


def test_generate_initial_plan_tasks_fallback_on_invalid_schema():
    """Test fallback when LLM returns non-list or invalid length (< 3 or > 7)."""
    from tests.fixtures.mocks import BaseMockGateway

    gateway = BaseMockGateway(default_response='["Only one task"]')

    async def _run():
        tasks = await generate_initial_plan_tasks("Build feature", gateway, "gate:qwen")
        assert tasks == FALLBACK_INITIAL_TASKS

    asyncio.run(_run())


def test_generate_initial_plan_tasks_fallback_on_timeout():
    """Test fallback when LLM chat times out (> 10s)."""
    from tests.fixtures.mocks import BaseMockGateway

    gateway = BaseMockGateway(default_response='["Won\'t arrive"]')

    async def _run():
        tasks = await generate_initial_plan_tasks("Build feature", gateway, "gate:qwen")
        assert tasks == FALLBACK_INITIAL_TASKS

    async def mock_wait_for(fut, timeout=None):
        if hasattr(fut, "close"):
            fut.close()
        raise asyncio.TimeoutError()

    with patch("asyncio.wait_for", side_effect=mock_wait_for):
        asyncio.run(_run())


def test_cmd_run_background_propagates_model():
    """Test that cmd_run in background mode appends --model <model> to child process."""
    with patch("subprocess.Popen") as mock_popen:
        cmd_run("run something", background=True, model="gate:glm")
        args_passed = mock_popen.call_args[0][0]
        assert "--model" in args_passed
        idx = args_passed.index("--model")
        assert args_passed[idx + 1] == "gate:glm"


def test_cli_registry_run_dry_run_dispatches_and_executes(monkeypatch):
    """Verify `aja run --dry-run` dispatches through CommandRegistry and sets dry_run=True."""
    registry = CommandRegistry()

    with patch("aja.cli.commands.run.cmd_run") as mock_run:
        registry.dispatch(["run", "smoke", "test", "--dry-run", "--no-plan"])
        mock_run.assert_called_once_with(
            "smoke test",
            background=False,
            dry_run=True,
            swarm=False,
            no_plan=True,
            model=None,
        )

    captured = {}

    async def fake_direct_loop(**kwargs):
        captured.update(kwargs)
        return {"status": "completed"}

    class _NoopLock:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("aja.runtime.workspace_lock.WorkspaceLock", _NoopLock)
    monkeypatch.setattr("aja.llm.resolve_active_model_string", lambda m=None: m or "copilot:gpt-4o")
    monkeypatch.setattr("aja.llm.get_gateway", lambda m: object())
    monkeypatch.setattr("aja.orchestration.tools.native.NativeToolRegistry", lambda: object())
    monkeypatch.setattr("aja.orchestration.tools.executor.ToolExecutor", lambda: object())
    monkeypatch.setattr("aja.orchestration.direct_loop.run_direct_loop", fake_direct_loop)

    cmd_run("smoke test", dry_run=True, no_plan=True)
    assert captured["dry_run"] is True
    assert captured["objective"] == "smoke test"
    assert captured["use_plan"] is False
