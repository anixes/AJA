"""Regression tests for Wave 2 fixes (gateway, embeddings, tools, security, CLI, hygiene)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aja.cli.commands import help_cmd
from aja.cli.commands import models as models_cmd
from aja.cli.registry import CommandRegistry
from aja.core.conversation import ConversationCore
from aja.core.events import Final
from aja.embeddings import service as emb
from aja.llm import ModelRouter, _gateway_cache, _provider_gateway_cache, clear_gateway_cache
from aja.messaging.envelope import Attachment, InboundMessage
from aja.orchestration import gateway as gw_mod
from aja.orchestration.gateway import LLMGateway
from aja.orchestration.tools.native import NativeToolRegistry
from aja.security.command_guard import classify_command
from aja.utils import diagnostics as diag_mod
from aja.workspace.context import WorkspaceContext, workspace_scope
from aja_copilot import auth as copilot_auth


# --------------------------------------------------------------------------- #
# 1. LLMGateway.chat() negative-cache wipe on transient errors
# --------------------------------------------------------------------------- #


def test_gateway_chat_500_preserves_copilot_negative_cache(monkeypatch):
    monkeypatch.setenv("AJA_COPILOT_TOS_ACKNOWLEDGED", "1")
    monkeypatch.setattr(gw_mod, "_backoff_sleep", AsyncMock())

    invalidated = []
    monkeypatch.setattr(
        copilot_auth, "invalidate_copilot_cache", lambda: invalidated.append(True)
    )
    monkeypatch.setattr(
        copilot_auth, "resolve_copilot_token", lambda: ("gho_dummy_token", "test")
    )
    monkeypatch.setattr(
        copilot_auth, "get_copilot_api_token", lambda raw: "api-token"
    )

    # Seed a negative-cache entry to prove transient 500 does not wipe it.
    copilot_auth._exchange_failure_cache["seed-fp"] = (
        time.monotonic() + 60.0,
        "HTTP 403",
    )
    try:
        err = RuntimeError("Internal server error")
        err.status_code = 500

        create_mock = AsyncMock(side_effect=err)
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        async def run():
            gw = LLMGateway(provider="copilot", api_key="api-token")
            monkeypatch.setattr(gw, "_get_adapter", lambda: None)
            monkeypatch.setattr(gw, "_get_openai_client", lambda: fake_client)
            try:
                return await gw.chat(model="gpt-4.1", prompt="hi", retries=2)
            finally:
                await gw.aclose()

        res = asyncio.run(run())
        assert res is None
        assert create_mock.await_count == 2
        assert invalidated == []
        assert "seed-fp" in copilot_auth._exchange_failure_cache
    finally:
        copilot_auth._exchange_failure_cache.pop("seed-fp", None)


# --------------------------------------------------------------------------- #
# 2. EmbeddingService._load_model() offline & cross-backend bugs
# --------------------------------------------------------------------------- #


@pytest.fixture
def clean_embeddings(monkeypatch):
    monkeypatch.delenv("AJA_MOCK_EMBEDDINGS", raising=False)
    monkeypatch.delenv("AJA_EMBEDDING_BACKEND", raising=False)
    monkeypatch.delenv("AJA_OFFLINE", raising=False)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    emb._reset_for_tests()
    yield
    emb._reset_for_tests()


def test_embedding_mock_then_onnx_switch_loads_onnx(clean_embeddings, monkeypatch):
    # First run under mock
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    mock_vec = emb.EmbeddingService().embed("switch test text")
    assert len(mock_vec) == 384

    # Switch to onnx without calling _reset_for_tests()
    monkeypatch.delenv("AJA_MOCK_EMBEDDINGS", raising=False)
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "onnx")
    monkeypatch.setattr(emb, "is_offline", lambda: False)

    calls = []

    class FakeTextEmbedding:
        def __init__(self, model_name, cache_dir=None, **kwargs):
            calls.append((model_name, cache_dir, kwargs))

        def embed(self, texts):
            return [[0.25] * 384 for _ in texts]

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)

    onnx_vec = emb.EmbeddingService().embed("switch test text 2")
    assert len(calls) == 1
    assert onnx_vec == [0.25] * 384

    # Same text cached under mock must NOT poison onnx lookup
    onnx_same = emb.EmbeddingService().embed("switch test text")
    assert onnx_same == [0.25] * 384
    assert onnx_same != mock_vec

    # Switching back to mock must return mock vectors, not ONNX vectors
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    mock_vec2 = emb.EmbeddingService().embed("switch test text 3")
    assert mock_vec2 != [0.25] * 384
    mock_same = emb.EmbeddingService().embed("switch test text 2")
    assert mock_same != [0.25] * 384


def test_embedding_model_name_uses_onnx_when_selected(clean_embeddings, monkeypatch):
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "onnx")
    monkeypatch.setattr(emb, "is_offline", lambda: False)

    loaded = []

    class FakeTextEmbedding:
        def __init__(self, model_name, cache_dir=None, **kwargs):
            loaded.append(model_name)

        def embed(self, texts):
            return [[0.75] * 384 for _ in texts]

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)

    svc = emb.EmbeddingService(model_name="bge-small-en-v1.5")
    vec = svc.embed("onnx custom model")
    assert loaded == ["BAAI/bge-small-en-v1.5"]
    assert vec == [0.75] * 384
    assert svc.get_model_name() == "fastembed/BAAI/bge-small-en-v1.5"

    batch = svc.embed_many(["onnx batch 1", "onnx batch 2"])
    assert batch == [[0.75] * 384, [0.75] * 384]


def test_embedding_offline_uncached_fails_fast(clean_embeddings, monkeypatch):
    monkeypatch.setenv("AJA_OFFLINE", "1")
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "onnx")
    monkeypatch.setattr(emb, "is_model_cached", lambda *a, **kw: False)

    calls = []

    class FakeTextEmbedding:
        def __init__(self, *a, **kw):
            calls.append((a, kw))

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)

    with pytest.raises(emb.OnnxBackendUnavailable, match="offline"):
        emb.EmbeddingService().embed("no network")
    assert calls == []


def test_embedding_sentence_transformer_offline_no_online_retry(
    clean_embeddings, monkeypatch
):
    monkeypatch.setenv("AJA_OFFLINE", "1")
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "sentence_transformers")
    monkeypatch.setattr(emb, "is_model_cached", lambda *a, **kw: True)

    calls = []

    class FakeST:
        def __init__(self, name, local_files_only=False):
            calls.append((name, local_files_only))
            if local_files_only:
                raise OSError("snapshot missing locally")

    fake_mod = types.ModuleType("sentence_transformers")
    fake_mod.SentenceTransformer = FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_mod)

    with pytest.raises(emb.OnnxBackendUnavailable, match="snapshot missing locally"):
        emb.EmbeddingService().embed("must not retry online")
    assert calls == [("all-MiniLM-L6-v2", True)]


def test_embedding_onnx_offline_passes_local_files_only_and_fails_fast(
    clean_embeddings, monkeypatch
):
    monkeypatch.setenv("AJA_OFFLINE", "1")
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "onnx")
    monkeypatch.setattr(emb, "is_model_cached", lambda *a, **kw: True)

    calls = []

    class FakeTextEmbedding:
        def __init__(self, model_name, cache_dir=None, local_files_only=False):
            calls.append((model_name, local_files_only))
            raise OSError("corrupt local onnx snapshot")

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)

    with pytest.raises(emb.OnnxBackendUnavailable, match="corrupt local onnx snapshot"):
        emb.EmbeddingService().embed("must fail fast offline")
    assert calls == [("sentence-transformers/all-MiniLM-L6-v2", True)]


# --------------------------------------------------------------------------- #
# 3. read_file() and grep_search() PROJECT_ROOT fallback
# --------------------------------------------------------------------------- #


def test_read_file_and_grep_search_fallback_to_project_root(tmp_path, monkeypatch):
    import aja.config as cfg

    ws_dir = tmp_path / "workspace"
    proj_dir = tmp_path / "project_root"
    ws_dir.mkdir()
    proj_dir.mkdir()
    shared = proj_dir / "shared.txt"
    shared.write_text("alpha line\nneedle target here\nomega line\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "PROJECT_ROOT", proj_dir)
    ctx = WorkspaceContext(
        id="ws1",
        path=ws_dir,
        config_overrides={"allow_out_of_bounds_paths": False},
    )
    with workspace_scope(ctx):
        reg = NativeToolRegistry()
        assert "needle target here" in reg.read_file("shared.txt")
        grep_out = reg.grep_search("needle", "shared.txt")
        assert "needle target here" in grep_out
        assert ":2:" in grep_out

        # Ensure write_file still targets active workspace, never PROJECT_ROOT.
        reg.write_file("shared.txt", "workspace copy")
        assert (ws_dir / "shared.txt").read_text(encoding="utf-8") == "workspace copy"
        assert "needle target here" in shared.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 4 & 7c. Windows root deletion guard & deduped reasons
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "cmd",
    [
        "rd /s /q C:\\",
        "rd /s /q C:/",
        "rmdir /s /q C:\\",
        r"del /s /q C:\*",
        r"del /f /s /q C:\*.*",
        "rd C:\\ /s /q",
        "rd /s/q C:\\",
        'del /q /s "C:\\"',
        'cmd /c "rd /s /q C:\\"',
        r"rd /s /q C:\&echo hi",
        r"rd /s /q C:\&&echo hi",
        r"del /f /s /q C:\&&dir",
        r"rd /s /q C:\|more",
        r"rd /s /q C:\;echo hi",
        "rd /s /q C:\\\\",
        "rd /s /q C:\\temp\\foo && rd /s /q C:\\\\",
        "del /s /q \\\\?\\C:\\",
        r"cmd /c rd /s /q C:\&whoami",
        r"rd /s /q C:) && echo hi",
    ],
)
def test_windows_root_deletion_is_denied_critical(cmd):
    res = classify_command(cmd)
    assert res["decision"] == "deny", f"{cmd!r} -> {res}"
    assert res["level"] == "CRITICAL"


@pytest.mark.parametrize(
    "cmd",
    [
        r"rd /s /q C:\temp\build",
        "rd /s /q C:\\temp\\foo && dir C:\\",
    ],
)
def test_windows_subdirectory_delete_not_falsely_denied(cmd):
    res = classify_command(cmd)
    assert res["decision"] == "ask"
    assert res["level"] == "HIGH"


def test_command_guard_deduplicates_format_reasons():
    res = classify_command("format C: /y")
    assert res["decision"] == "deny"
    assert res["level"] == "CRITICAL"
    assert res["reasons"].count("Filesystem formatting is blocked.") == 1


# --------------------------------------------------------------------------- #
# 5. Unknown CLI command exit code
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("agent_mode", [False, True])
def test_unknown_cli_command_exits_with_code_2(agent_mode):
    reg = CommandRegistry()
    with patch("aja.cli.commands.help_cmd.show_help"):
        with pytest.raises(SystemExit) as exc:
            reg.dispatch(["definitely-not-a-real-cmd"], agent_mode=agent_mode)
    assert exc.value.code == 2


# --------------------------------------------------------------------------- #
# 6a. Empty/whitespace ConversationCore.handle() short-circuit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", ["", "   ", "\n\t  "])
def test_conversation_core_empty_prompt_short_circuits(text):
    class BoomGateway:
        async def chat(self, **kw):
            raise AssertionError("LLM must not be called for empty prompt")

    store = MagicMock()
    store.load = AsyncMock(side_effect=AssertionError("store.load must not be called"))
    store.save = AsyncMock(side_effect=AssertionError("store.save must not be called"))

    core = ConversationCore(
        gateway=BoomGateway(),
        tools_registry=SimpleNamespace(),
        executor=SimpleNamespace(),
        sessions=store,
        recall_enabled=False,
    )

    async def run():
        return [
            ev
            async for ev in core.handle(
                InboundMessage(surface="cli", chat_id="c1", user_id="u1", text=text)
            )
        ]

    events = asyncio.run(run())
    assert events == [Final(text="")]
    store.load.assert_not_awaited()
    store.save.assert_not_awaited()


def test_conversation_core_empty_text_with_image_still_notifies():
    core = ConversationCore(
        gateway=SimpleNamespace(),
        tools_registry=SimpleNamespace(),
        executor=SimpleNamespace(),
        recall_enabled=False,
    )

    async def run():
        return [
            ev
            async for ev in core.handle(
                InboundMessage(
                    surface="cli",
                    chat_id="c1",
                    user_id="u1",
                    text="   ",
                    attachments=[Attachment(kind="image", name="shot.png")],
                )
            )
        ]

    events = asyncio.run(run())
    assert len(events) == 1
    assert isinstance(events[0], Final)
    assert "shot.png" in events[0].text


# --------------------------------------------------------------------------- #
# 6b. Honor AJA_OFFLINE=1 in exchange_copilot_token()
# --------------------------------------------------------------------------- #


def test_exchange_copilot_token_honors_aja_offline(monkeypatch):
    copilot_auth.invalidate_copilot_cache()
    monkeypatch.setenv("AJA_OFFLINE", "1")
    raw_token = "dummy_offline_test_token_123"
    fp = copilot_auth._token_fingerprint(raw_token)

    with patch("urllib.request.urlopen") as mock_open:
        with pytest.raises(ValueError, match="AJA_OFFLINE"):
            copilot_auth.exchange_copilot_token(raw_token)
    mock_open.assert_not_called()
    assert fp not in copilot_auth._exchange_failure_cache


def test_exchange_copilot_token_returns_valid_cached_jwt_when_offline(monkeypatch):
    copilot_auth.invalidate_copilot_cache()
    monkeypatch.setenv("AJA_OFFLINE", "1")
    raw_token = "dummy_offline_cached_token_456"
    fp = copilot_auth._token_fingerprint(raw_token)
    future_exp = time.time() + 3600
    copilot_auth._jwt_cache[fp] = ("tid=cached;exp=9999999999", future_exp)
    try:
        with patch("urllib.request.urlopen") as mock_open:
            tok, exp = copilot_auth.exchange_copilot_token(raw_token)
        assert tok == "tid=cached;exp=9999999999"
        assert exp == future_exp
        mock_open.assert_not_called()
    finally:
        copilot_auth.invalidate_copilot_cache()


# --------------------------------------------------------------------------- #
# 6c. aja models non-TTY guard and validation
# --------------------------------------------------------------------------- #


def test_models_command_non_tty_guard_skips_prompt(tmp_path, monkeypatch):
    cfg_path = tmp_path / "aja.json"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(models_cmd.sys.stdin, "isatty", lambda: False)
    prompt_mock = MagicMock(side_effect=AssertionError("Prompt.ask must not run without TTY"))
    monkeypatch.setattr(models_cmd.Prompt, "ask", prompt_mock)

    console = MagicMock()
    models_cmd.handle_models_command("", console=console)
    prompt_mock.assert_not_called()
    assert not cfg_path.exists()
    printed = " ".join(str(c) for c in console.print.call_args_list)
    assert "TTY" in printed


@pytest.mark.parametrize("bad_model", ["bogus_provider:gpt-4o", "copilot:", ":gpt-4.1"])
def test_models_command_rejects_invalid_model_arg(tmp_path, monkeypatch, bad_model):
    cfg_path = tmp_path / "aja.json"
    cfg_path.write_text(
        json.dumps({"swarm_settings": {"active_model": "copilot:gpt-4.1"}}),
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)

    console = MagicMock()
    models_cmd.handle_models_command(bad_model, console=console)

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["swarm_settings"]["active_model"] == "copilot:gpt-4.1"


def test_models_command_whitespace_args_uses_non_tty_guard(tmp_path, monkeypatch):
    cfg_path = tmp_path / "aja.json"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(models_cmd, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(models_cmd, "DATA_DIR", data_dir)
    monkeypatch.setattr(models_cmd.sys.stdin, "isatty", lambda: False)
    prompt_mock = MagicMock(side_effect=AssertionError("Prompt.ask must not run without TTY"))
    monkeypatch.setattr(models_cmd.Prompt, "ask", prompt_mock)

    console = MagicMock()
    models_cmd.handle_models_command("   ", console=console)
    prompt_mock.assert_not_called()
    assert not cfg_path.exists()
    printed = " ".join(str(c) for c in console.print.call_args_list)
    assert "TTY" in printed


# --------------------------------------------------------------------------- #
# 6d. Redact exception in LLMGateway.chat_stream_events debug log
# --------------------------------------------------------------------------- #


def test_chat_stream_events_redacts_debug_log_secret(monkeypatch, caplog):
    secret = "gh" + "o_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    class FailingAdapter:
        async def stream_events(self, **kwargs):
            raise RuntimeError(f"boom leaking token={secret}")
            yield  # pragma: no cover

    async def fake_stream(**kwargs):
        raise RuntimeError("direct fallback stopped")
        yield  # pragma: no cover

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("done"))))
    )

    async def run():
        gw = LLMGateway(provider="openai", api_key="sk-test")
        monkeypatch.setattr(gw, "_get_adapter", lambda: FailingAdapter())
        monkeypatch.setattr(gw, "_get_openai_client", lambda: fake_client)
        try:
            with caplog.at_level(logging.DEBUG, logger="aja.orchestration.gateway"):
                with pytest.raises(RuntimeError, match="done"):
                    async for _ in gw.chat_stream_events(
                        model="gpt-4o-mini",
                        messages=[{"role": "user", "content": "hi"}],
                    ):
                        pass
        finally:
            await gw.aclose()

    asyncio.run(run())
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Adapter stream_events failed" in combined
    assert secret not in combined


def test_chat_stream_redacts_debug_log_secret(monkeypatch, caplog):
    secret = "gh" + "o_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    class FailingAdapter:
        async def stream(self, **kwargs):
            raise RuntimeError(f"boom leaking token={secret}")
            yield  # pragma: no cover

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("done"))))
    )

    async def run():
        gw = LLMGateway(provider="openai", api_key="sk-test")
        monkeypatch.setattr(gw, "_get_adapter", lambda: FailingAdapter())
        monkeypatch.setattr(gw, "_get_openai_client", lambda: fake_client)
        try:
            with caplog.at_level(logging.DEBUG, logger="aja.orchestration.gateway"):
                with pytest.raises(RuntimeError, match="done"):
                    async for _ in gw.chat_stream(model="gpt-4o-mini", prompt="hi"):
                        pass
        finally:
            await gw.aclose()

    asyncio.run(run())
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Adapter stream failed" in combined
    assert secret not in combined


# --------------------------------------------------------------------------- #
# 6e. ModelRouter.aclose() closes cached gateways
# --------------------------------------------------------------------------- #


def test_model_router_aclose_closes_and_clears_cached_gateways():
    clear_gateway_cache()
    gw1 = MagicMock()
    gw1.aclose = AsyncMock(side_effect=RuntimeError("close error"))
    gw2 = MagicMock()
    gw2.aclose = AsyncMock()
    # Same instance placed in both caches must only be closed once.
    _gateway_cache["k1"] = gw1
    _gateway_cache["k2"] = gw2
    _provider_gateway_cache["p1"] = gw2

    router = ModelRouter(default_model="copilot:gpt-4.1")
    asyncio.run(router.aclose())

    gw1.aclose.assert_awaited_once()
    gw2.aclose.assert_awaited_once()
    assert not _gateway_cache
    assert not _provider_gateway_cache


# --------------------------------------------------------------------------- #
# 7a. doctor stale 'aja daemon start' text replaced with 'aja serve'
# --------------------------------------------------------------------------- #


def test_diagnostics_reports_aja_serve_not_daemon_start(monkeypatch):
    fake_mgr = MagicMock()
    fake_mgr.get_status.return_value = {"status": "stopped"}
    monkeypatch.setattr("aja.gateway.daemon_manager.DaemonManager", lambda: fake_mgr)
    orig_exists = diag_mod.Path.exists

    def fake_exists(self):
        if "aja.service" in str(self):
            return False
        return orig_exists(self)

    monkeypatch.setattr(diag_mod.Path, "exists", fake_exists)
    checks = diag_mod.run_diagnostics()
    vps_checks = [c for c in checks if c[0] == "VPS Daemon"]
    assert vps_checks
    msg = vps_checks[0][2]
    assert "aja serve" in msg
    assert "aja daemon start" not in msg


# --------------------------------------------------------------------------- #
# 7b. aja --help lists all 8 missing live commands
# --------------------------------------------------------------------------- #


EXPECTED_HELP_COMMANDS = (
    "models",
    "local",
    "tui",
    "mcp",
    "acp",
    "exec",
    "index-vault",
    "reindex-embeddings",
)


def test_help_agent_mode_lists_all_live_commands(capsys):
    help_cmd.show_help(agent_mode=True)
    data = json.loads(capsys.readouterr().out.strip())
    names = {entry["name"] for entry in data["commands"]}
    for cmd in EXPECTED_HELP_COMMANDS:
        assert cmd in names, f"Missing {cmd!r} in --agent help JSON"


def test_help_human_mode_lists_all_live_commands():
    import io
    from rich.console import Console

    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120)
    with patch.object(help_cmd, "console", test_console):
        help_cmd.show_help(agent_mode=False)
    rendered = buf.getvalue()
    for cmd in EXPECTED_HELP_COMMANDS:
        assert cmd in rendered, f"Missing {cmd!r} in rendered human help output"
    assert "[model]" in rendered, f"Rich stripped '[model]' in rendered help:\n{rendered}"
    assert "[subcmd]" in rendered, f"Rich stripped '[subcmd]' in rendered help:\n{rendered}"
