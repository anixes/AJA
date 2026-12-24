"""Tests for Triad Council remediation plan (Phases 1-5)."""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import platformdirs
import pytest
from rich.console import Console

from aja.cli.commands.help_cmd import show_help
from aja.config import _get_data_dir, PROJECT_ROOT
from aja.utils.startup_checks import PROVIDER_KEY_ENVS
from aja.orchestration.errors import AuthenticationError, GatewayError, classify_gateway_error
from aja.orchestration.gateway import LLMGateway
from aja.interface.tui_app import AJATuiApp


def _run_coro(coro):
    """Drive pure coroutines without requiring platform socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as e:
        return e.value


# ===========================================================================
# Phase 1: Help Markup & Data Dir O(1)
# ===========================================================================

def test_phase1_help_markup_no_rich_error():
    """Verify that show_help() renders without Rich MarkupError."""
    test_console = Console(record=True)
    with patch("aja.cli.commands.help_cmd.console", test_console):
        show_help()
    rendered = test_console.export_text()
    assert "AJA Command Suite" in rendered
    assert "Migrations (removed aliases):" in rendered


def test_phase1_config_data_dir_o1(monkeypatch, tmp_path):
    """Verify _get_data_dir() is strictly O(1) and workspace-local."""
    # 1. When AJA_DATA_DIR env is set
    custom_dir = tmp_path / "custom_data"
    monkeypatch.setenv("AJA_DATA_DIR", str(custom_dir))
    assert _get_data_dir() == custom_dir.resolve()

    # 2. When AJA_DATA_DIR is unset and local .aja exists
    monkeypatch.delenv("AJA_DATA_DIR", raising=False)
    local_aja = PROJECT_ROOT / ".aja"
    if local_aja.exists():
        assert _get_data_dir() == local_aja.resolve()


def test_phase1_config_data_dir_fallback_platformdirs(monkeypatch):
    """Verify _get_data_dir() falls back to platformdirs when neither env nor .aja exists."""
    monkeypatch.delenv("AJA_DATA_DIR", raising=False)
    with patch("aja.config.PROJECT_ROOT", Path("/nonexistent/workspace")):
        resolved = _get_data_dir()
        assert resolved == Path(platformdirs.user_data_dir("AJA", "Anixes"))


# ===========================================================================
# Phase 2: Provider Recognition & AuthenticationError Fallback
# ===========================================================================

def test_phase2_provider_key_envs_expanded():
    """Verify that PROVIDER_KEY_ENVS recognizes all new providers."""
    for provider in ("gate", "constellation", "gemini", "groq", "together", "nvidia"):
        assert provider in PROVIDER_KEY_ENVS, f"Missing provider: {provider}"
        assert isinstance(PROVIDER_KEY_ENVS[provider], list)


def test_phase2_authentication_error_taxonomy():
    """Verify AuthenticationError is a fallback candidate and properly classified."""
    assert issubclass(AuthenticationError, GatewayError)
    assert AuthenticationError.is_fallback_candidate is True

    # 401 status code
    exc_401 = Exception("Unauthorized")
    exc_401.status_code = 401
    classified = classify_gateway_error(exc_401, model="test-model")
    assert isinstance(classified, AuthenticationError)
    assert classified.is_fallback_candidate is True

    # 403 status code
    exc_403 = Exception("Forbidden")
    exc_403.status_code = 403
    classified = classify_gateway_error(exc_403, model="test-model")
    assert isinstance(classified, AuthenticationError)
    assert classified.is_fallback_candidate is True

    # Pattern matching on message
    exc_pattern = Exception("Error: invalid_api_key provided")
    classified_pattern = classify_gateway_error(exc_pattern, model="test-model")
    assert isinstance(classified_pattern, AuthenticationError)
    assert classified_pattern.is_fallback_candidate is True


def test_phase2_gateway_raises_authentication_error_adapter():
    """Verify LLMGateway.chat raises AuthenticationError on 401 in adapter path."""
    gw = LLMGateway(provider="openai", api_key="invalid-key")

    mock_adapter = MagicMock()
    auth_err = Exception("Invalid API Key")
    auth_err.status_code = 401
    mock_adapter.chat = AsyncMock(side_effect=auth_err)

    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        with pytest.raises(AuthenticationError) as exc_info:
            _run_coro(gw.chat(model="gpt-4o", prompt="hello"))
        assert exc_info.value.status_code == 401


def test_phase2_gateway_raises_authentication_error_direct_client():
    """Verify LLMGateway.chat raises AuthenticationError on 401 in direct client path."""
    gw = LLMGateway(provider="openrouter", api_key="invalid-key", base_url="https://openrouter.ai/api/v1")

    mock_client = MagicMock()
    auth_err = Exception("Unauthorized")
    auth_err.status_code = 401
    mock_client.chat.completions.create = AsyncMock(side_effect=auth_err)

    with patch.object(gw, "_get_adapter", return_value=None):
        with patch.object(gw, "_get_openai_client", return_value=mock_client):
            with pytest.raises(AuthenticationError) as exc_info:
                _run_coro(gw.chat(model="qwen-2.5", prompt="hello", retries=1))
            assert exc_info.value.status_code == 401


def test_phase2_get_adapter_unregistered_custom_provider_returns_none():
    """Verify _get_adapter() returns None rather than raising ProviderUnavailableError for custom endpoints."""
    gw = LLMGateway(provider="custom_endpoint", base_url="http://localhost:8000/v1")
    assert gw._get_adapter() is None


# ===========================================================================
# Phase 3: TUI Interrupt & Windows Process Tree Termination
# ===========================================================================

def test_phase3_tui_app_bindings():
    """Verify ctrl+c (priority=True) and escape route through ctrl_c / escape_action interrupt handlers."""
    bindings = {b.key: b for b in AJATuiApp.BINDINGS}
    assert "ctrl+c" in bindings
    assert bindings["ctrl+c"].action == "ctrl_c"
    assert bindings["ctrl+c"].priority is True

    assert "escape" in bindings
    assert bindings["escape"].action == "escape_action"

    # Both handlers still delegate to action_interrupt when a turn is active.
    app = AJATuiApp()
    mock_worker = MagicMock()
    mock_worker.is_finished = False
    app._current_turn_worker = mock_worker
    app.action_interrupt = MagicMock()
    app.action_ctrl_c()
    app.action_escape_action()
    assert app.action_interrupt.call_count == 2


def test_phase3_tui_app_action_interrupt():
    """Verify action_interrupt cancels worker, increments epoch, and resets widgets."""
    app = AJATuiApp()
    initial_epoch = app._turn_epoch
    mock_worker = MagicMock()
    mock_worker.is_finished = False
    app._current_turn_worker = mock_worker

    app.action_interrupt()

    assert app._turn_epoch == initial_epoch + 1
    mock_worker.cancel.assert_called_once()


def test_phase3_governance_cancelled_error():
    """Verify run_governed_process terminates process tree, shields drain, and re-raises CancelledError."""
    from aja.runtime.execution.governance import run_governed_process

    mock_proc = MagicMock()
    mock_proc.pid = 99999

    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)):
        with patch("asyncio.wait_for", AsyncMock(side_effect=asyncio.CancelledError())):
            with patch("subprocess.run") as mock_taskkill:
                with pytest.raises(asyncio.CancelledError):
                    _run_coro(run_governed_process(["test"], timeout=10.0))
                if sys.platform == "win32":
                    mock_taskkill.assert_called()


# ===========================================================================
# Phase 4: Gateway chat_stream & Word Chunking Loop
# ===========================================================================

def test_phase4_gateway_chat_stream_adapter():
    """Verify LLMGateway.chat_stream delegates to adapter stream when available."""
    gw = LLMGateway(provider="openai", api_key="test-key")

    mock_adapter = MagicMock()
    async def mock_stream(*args, **kwargs):
        yield "Hello"
        yield " "
        yield "World"

    mock_adapter.stream = mock_stream

    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        chunks = []
        gen = gw.chat_stream(model="gpt-4o", prompt="hi")
        try:
            while True:
                chunks.append(_run_coro(gen.__anext__()))
        except StopAsyncIteration:
            pass

        assert chunks == ["Hello", " ", "World"]


def test_phase4_gateway_chat_stream_direct_client():
    """Verify LLMGateway.chat_stream falls back to AsyncOpenAI client when adapter has no stream."""
    gw = LLMGateway(provider="openrouter", api_key="test-key", base_url="https://openrouter.ai/api/v1")

    mock_client = MagicMock()
    chunk1 = MagicMock()
    chunk1.choices = [MagicMock(delta=MagicMock(content="Token 1 "))]
    chunk2 = MagicMock()
    chunk2.choices = [MagicMock(delta=MagicMock(content="Token 2"))]

    async def fake_stream():
        yield chunk1
        yield chunk2

    mock_client.chat.completions.create = AsyncMock(return_value=fake_stream())

    with patch.object(gw, "_get_adapter", return_value=None):
        with patch.object(gw, "_get_openai_client", return_value=mock_client):
            chunks = []
            gen = gw.chat_stream(model="meta-llama/llama-3", prompt="hi")
            try:
                while True:
                    chunks.append(_run_coro(gen.__anext__()))
            except StopAsyncIteration:
                pass
            assert chunks == ["Token 1 ", "Token 2"]


def test_phase4_gateway_chat_stream_auth_error():
    """Verify LLMGateway.chat_stream raises AuthenticationError on 401."""
    gw = LLMGateway(provider="openai", api_key="invalid-key")

    mock_adapter = MagicMock()
    auth_err = Exception("Unauthorized")
    auth_err.status_code = 401

    async def failing_stream(*args, **kwargs):
        raise auth_err
        yield "dummy"

    mock_adapter.stream = failing_stream

    with patch.object(gw, "_get_adapter", return_value=mock_adapter):
        gen = gw.chat_stream(model="gpt-4o", prompt="hi")
        with pytest.raises(AuthenticationError) as exc_info:
            _run_coro(gen.__anext__())
        assert exc_info.value.status_code == 401


# ===========================================================================
# Phase 5: Conftest LanceDB Singletons Teardown Guard
# ===========================================================================

def test_phase5_conftest_guards(monkeypatch):
    """Verify conftest LanceDB session teardown guards unimported modules and stops LOOP."""
    import asyncio
    import importlib.util
    import threading
    import types
    from pathlib import Path

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    saved_env = dict(os.environ)
    saved_policy = asyncio.get_event_loop_policy()
    try:
        spec = importlib.util.spec_from_file_location("aja_test_conftest", conftest_path)
        assert spec and spec.loader
        conftest_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(conftest_mod)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        asyncio.set_event_loop_policy(saved_policy)

    monkeypatch.delitem(sys.modules, "aja.memory.secretary", raising=False)
    monkeypatch.delitem(sys.modules, "aja.memory.manager", raising=False)
    monkeypatch.delitem(sys.modules, "aja.memory.experience_store", raising=False)
    monkeypatch.delitem(sys.modules, "aja.memory.failure_memory", raising=False)
    monkeypatch.delitem(sys.modules, "lancedb.background_loop", raising=False)

    # 1. Run teardown with LanceDB modules absent: must not import them.
    fn = conftest_mod._reset_lancedb_singletons_session.__wrapped__
    gen = fn()
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)

    assert "aja.memory.secretary" not in sys.modules
    assert "aja.memory.manager" not in sys.modules
    assert "aja.memory.experience_store" not in sys.modules
    assert "aja.memory.failure_memory" not in sys.modules
    assert "lancedb.background_loop" not in sys.modules

    # 2. Exercise the real LOOP shutdown branch against a disposable fake loop/thread
    # so the live pytest session's lancedb.background_loop.LOOP stays open.
    fake_loop = asyncio.new_event_loop()
    started = threading.Event()

    def _run_fake_loop():
        asyncio.set_event_loop(fake_loop)
        fake_loop.call_soon(started.set)
        fake_loop.run_forever()

    fake_thread = threading.Thread(target=_run_fake_loop, daemon=True)
    fake_thread.start()
    assert started.wait(timeout=2.0)

    fake_bg_mod = types.ModuleType("lancedb.background_loop")
    fake_bg_mod.LOOP = types.SimpleNamespace(loop=fake_loop, thread=fake_thread)
    monkeypatch.setitem(sys.modules, "lancedb.background_loop", fake_bg_mod)

    gen2 = fn()
    next(gen2)
    with pytest.raises(StopIteration):
        next(gen2)

    assert not fake_thread.is_alive()
    assert fake_loop.is_closed()
