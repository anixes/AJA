"""Regression tests for Phase 3 (Wave 2: Quick Medium & Low hardcode fixes)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 1. Shared PLACEHOLDER_API_KEY consolidation
# ---------------------------------------------------------------------------


def test_placeholder_api_key_shared_across_modules(monkeypatch):
    from aja.gateway.client_factory import PLACEHOLDER_API_KEY
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter
    from aja.utils.self_healer import SelfHealer
    from aja.core.exceptions import ExecutionFailedError

    assert PLACEHOLDER_API_KEY == "no-key-required"

    # OpenAICompatAdapter falls back to PLACEHOLDER_API_KEY when no env key exists
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    adapter = OpenAICompatAdapter(provider="openai")
    assert adapter.api_key == PLACEHOLDER_API_KEY

    # SelfHealer rejects both PLACEHOLDER_API_KEY and legacy "dummy"
    with pytest.raises(ExecutionFailedError):
        SelfHealer(ai_key=PLACEHOLDER_API_KEY).heal("x = 1")
    with pytest.raises(ExecutionFailedError):
        SelfHealer(ai_key="dummy").heal("x = 1")

    # .env.example matches the canonical placeholder string
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"LLAMA_CPP_API_KEY={PLACEHOLDER_API_KEY}" in env_example
    assert "no-key-needed" not in env_example

    # Copilot adapter uses the exact same placeholder sentinel
    from aja_copilot import adapter as copilot_adapter

    assert copilot_adapter.PLACEHOLDER_API_KEY == PLACEHOLDER_API_KEY


def test_placeholder_api_key_no_legacy_literals_in_production_files():
    targets = [
        REPO_ROOT / "libs/aja-core/aja/config.py",
        REPO_ROOT / "libs/aja-core/aja/llm.py",
        REPO_ROOT / "libs/aja-core/aja/orchestration/gateway.py",
        REPO_ROOT / "libs/aja-core/aja/orchestration/providers/openai_compat.py",
        REPO_ROOT / "libs/aja-core/aja/gateway/client_factory.py",
    ]
    banned = ("local-secret", "no-key-needed", "dummy-local-key")
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for literal in banned:
            assert literal not in text, f"{literal!r} still present in {path}"


# ---------------------------------------------------------------------------
# 2. LLAMA_CPP_EMBED_URL derivation from LLAMA_CPP_URL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("embed_env", "base_env", "expected"),
    [
        (None, None, "http://localhost:8080/v1/embeddings"),
        ("http://embed:9999/custom", "http://llm:8080/v1", "http://embed:9999/custom"),
        ("   ", "http://gpu:9090/v1", "http://gpu:9090/v1/embeddings"),
        (None, "http://gpu:9090/v1/", "http://gpu:9090/v1/embeddings"),
        (None, "http://gpu:9090/V1/", "http://gpu:9090/V1/embeddings"),
        (None, "http://gpu:9090", "http://gpu:9090/v1/embeddings"),
        (None, "http://gpu:9090/", "http://gpu:9090/v1/embeddings"),
    ],
)
def test_llama_cpp_embed_url_derivation(monkeypatch, embed_env, base_env, expected):
    from aja.embeddings.service import _resolve_llama_cpp_embed_url

    if embed_env is None:
        monkeypatch.delenv("LLAMA_CPP_EMBED_URL", raising=False)
    else:
        monkeypatch.setenv("LLAMA_CPP_EMBED_URL", embed_env)

    if base_env is None:
        monkeypatch.delenv("LLAMA_CPP_URL", raising=False)
    else:
        monkeypatch.setenv("LLAMA_CPP_URL", base_env)

    resolved = _resolve_llama_cpp_embed_url()
    assert resolved == expected
    assert "/v1/v1/" not in resolved


# ---------------------------------------------------------------------------
# 3. providers.json alignment & env overrides winning over providers.json
# ---------------------------------------------------------------------------


def test_providers_json_aligned_and_copied_in_dockerfile():
    from aja.orchestration.providers.anthropic_adapter import ANTHROPIC_BASE_URL

    data = json.loads((REPO_ROOT / "providers.json").read_text(encoding="utf-8"))
    assert data["anthropic"] == ANTHROPIC_BASE_URL
    assert not data["anthropic"].endswith("/v1")
    assert "ollama" in data
    assert "lm_studio" in data

    dockerfile = (REPO_ROOT / "docker/Dockerfile").read_text(encoding="utf-8")
    assert "providers.json /app/providers.json" in dockerfile


def test_env_overrides_win_over_providers_json(monkeypatch):
    from aja.orchestration import gateway as gw_mod
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter

    monkeypatch.setenv("LLAMA_CPP_URL", "http://custom-llama:7777/v1")
    monkeypatch.setenv("OLLAMA_URL", "http://custom-ollama:8888/v1")
    monkeypatch.setenv("LM_STUDIO_URL", "http://custom-lm:9999/v1")

    providers = gw_mod.load_providers()
    assert not any(k.startswith("_comment") for k in providers)
    assert providers["llama_cpp"] == "http://custom-llama:7777/v1"
    assert providers["ollama"] == "http://custom-ollama:8888/v1"
    assert providers["lm_studio"] == "http://custom-lm:9999/v1"

    with pytest.warns(DeprecationWarning):
        gw = gw_mod.LLMGateway(provider="llama_cpp")
    assert gw.base_url == "http://custom-llama:7777/v1"

    adapter_ollama = OpenAICompatAdapter(provider="ollama")
    assert adapter_ollama.base_url == "http://custom-ollama:8888/v1"

    adapter_lm = OpenAICompatAdapter(provider="lm_studio")
    assert adapter_lm.base_url == "http://custom-lm:9999/v1"

    # ANTHROPIC_BASE_URL must also override providers.json's anthropic URL
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.anthropic.example")
    with pytest.warns(DeprecationWarning):
        gw_anthropic = gw_mod.LLMGateway(provider="anthropic")
    assert gw_anthropic.base_url == "https://proxy.anthropic.example"

    # Blank OPENAI_API_KEY falls back to PLACEHOLDER_API_KEY instead of ""
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.warns(DeprecationWarning):
        gw_openai = gw_mod.LLMGateway(provider="openai")
    from aja.gateway.client_factory import PLACEHOLDER_API_KEY

    assert gw_openai.api_key == PLACEHOLDER_API_KEY


def test_openai_compat_does_not_bake_stale_import_time_env_url():
    import os
    import sys

    env = os.environ.copy()
    env["LLAMA_CPP_URL"] = "http://stale-import-host:8080/v1"
    code = (
        "import os; "
        "from aja.orchestration.providers.openai_compat import OpenAICompatAdapter, PROVIDER_BASE_URLS; "
        "assert PROVIDER_BASE_URLS['llama_cpp'] == 'http://localhost:8080/v1'; "
        "os.environ.pop('LLAMA_CPP_URL', None); "
        "adapter = OpenAICompatAdapter(provider='llama_cpp'); "
        "assert adapter.base_url == 'http://localhost:8080/v1', adapter.base_url"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------------------
# 4. bridge.py CORS override, dead code removal, token print removal
# ---------------------------------------------------------------------------


def test_bridge_allowed_origins_override(monkeypatch):
    from aja.api import bridge

    monkeypatch.delenv("AJA_ALLOWED_ORIGINS", raising=False)
    defaults = bridge._resolve_allowed_origins()
    assert "http://localhost:3000" in defaults
    assert "http://127.0.0.1:5173" in defaults

    monkeypatch.setenv("AJA_ALLOWED_ORIGINS", "  ")
    assert bridge._resolve_allowed_origins() == defaults

    monkeypatch.setenv(
        "AJA_ALLOWED_ORIGINS",
        "https://app.example.com/, https://admin.example.com , ",
    )
    assert bridge._resolve_allowed_origins() == [
        "https://app.example.com",
        "https://admin.example.com",
    ]


def test_bridge_dead_function_and_token_prefix_print_removed():
    from aja.api import bridge

    assert not hasattr(bridge, "run_runtime_action")
    assert not hasattr(bridge, "resolve_npx_executable")
    source = (REPO_ROOT / "libs/aja-core/aja/api/bridge.py").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN[:10]" not in source


# ---------------------------------------------------------------------------
# 5. native.py resolved-path shell guard (no false positives)
# ---------------------------------------------------------------------------


def test_native_shell_guard_blocks_resolved_paths_without_false_positives(
    tmp_path, monkeypatch
):
    import aja.config as aja_config
    from aja.orchestration.tools.native import NativeToolRegistry
    from aja.paths import AJAPaths

    data_dir = tmp_path / "custom_data"
    vault_dir = tmp_path / "my_notes"
    data_dir.mkdir()
    vault_dir.mkdir()

    monkeypatch.setattr(aja_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(AJAPaths, "get_vault_path", classmethod(lambda cls: vault_dir))
    # Isolate the memory-path guard from workspace OOB policy (CI sets allow_out_of_bounds_paths=False)
    monkeypatch.setattr(aja_config.CONFIG.swarm_settings, "allow_out_of_bounds_paths", True)

    from aja.workspace.context import WorkspaceContext, workspace_scope

    ws = WorkspaceContext(
        id="test-wave2-shell-guard",
        name="test-wave2-shell-guard",
        path=tmp_path,
        config_overrides={"allow_out_of_bounds_paths": True},
    )
    with workspace_scope(ws):
        registry = NativeToolRegistry()

        # Actual resolved DATA_DIR and vault_dir must be blocked (both slash styles)
        res_data = registry.run_shell_command(f"cat {data_dir}/secret.json")
        assert "restricted" in res_data.lower()

        res_vault_fwd = registry.run_shell_command(
            f"ls {str(vault_dir).replace(chr(92), '/')}/daily"
        )
        assert "restricted" in res_vault_fwd.lower()

        res_vault_bs = registry.run_shell_command(
            f"dir {str(vault_dir).replace('/', chr(92))}\\daily"
        )
        assert "restricted" in res_vault_bs.lower()

        # Unrelated repo and directory names must NOT be blocked by the memory guard
        mock_run = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="ok", stderr=""))
        with patch("subprocess.run", mock_run):
            res_repo = registry.run_shell_command("echo https://github.com/anixes/AJA.git")
            assert "restricted" not in res_repo.lower()
            assert res_repo == "ok"

            res_other_vault = registry.run_shell_command("echo my-service/vault/config")
            assert "restricted" not in res_other_vault.lower()
            assert res_other_vault == "ok"

            # Sibling directory sharing the same prefix must NOT be blocked
            res_sibling = registry.run_shell_command(
                f"echo {str(vault_dir).replace(chr(92), '/')}_backup/note.md"
            )
            assert "restricted" not in res_sibling.lower()
            assert res_sibling == "ok"

            # Different root ending in the same suffix must NOT be blocked
            res_nested_other = registry.run_shell_command(
                f"echo /other_prefix{str(vault_dir).replace(chr(92), '/')}/note.md"
            )
            assert "restricted" not in res_nested_other.lower()
            assert res_nested_other == "ok"


# ---------------------------------------------------------------------------
# 6. notifier.py plural TELEGRAM_ALLOWED_USER_IDS fallback
# ---------------------------------------------------------------------------


def test_notifier_falls_back_to_plural_telegram_allowlist(monkeypatch):
    from aja.presence import notifier

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "   ")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "12345, 67890")
    monkeypatch.setattr(notifier, "TELEGRAM_CHAT_ID", "")

    mock_resp = MagicMock(status_code=200)
    mock_post = MagicMock(return_value=mock_resp)
    monkeypatch.setattr(notifier.requests, "post", mock_post)

    notifier._send_telegram("hello")
    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["json"]["chat_id"] == "12345"

    # Comma-only singular and leading-comma plural still resolve cleanly
    mock_post.reset_mock()
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", ", ")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", " , 54321, 99999")
    notifier._send_telegram("hello again")
    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["json"]["chat_id"] == "54321"


# ---------------------------------------------------------------------------
# 7. tg_client.py dynamic dashboard URL
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tg_client_handle_app_uses_dynamic_bridge_bind(monkeypatch):
    from aja.gateway.tg_client import TelegramAdapter

    monkeypatch.delenv("AJA_WEBAPP_URL", raising=False)
    monkeypatch.delenv("WEBAPP_URL", raising=False)

    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter.send_message = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(chat_id=99))

    # Custom host/port from resolve_bridge_bind
    with patch("aja.api.bridge.resolve_bridge_bind", return_value=("10.0.0.5", 9123)):
        await adapter._handle_app(update, None)
    assert "http://10.0.0.5:9123/app" in adapter.send_message.call_args.args[1]

    # Wildcard bind displays localhost
    adapter.send_message.reset_mock()
    with patch("aja.api.bridge.resolve_bridge_bind", return_value=("0.0.0.0", 8088)):
        await adapter._handle_app(update, None)
    assert "http://localhost:8088/app" in adapter.send_message.call_args.args[1]

    # Falls back to env if resolve_bridge_bind raises SystemExit
    adapter.send_message.reset_mock()
    monkeypatch.setenv("AJA_BRIDGE_HOST", "127.0.0.1")
    monkeypatch.setenv("AJA_BRIDGE_PORT", "8123")
    with patch("aja.api.bridge.resolve_bridge_bind", side_effect=SystemExit("refused")):
        await adapter._handle_app(update, None)
    assert "http://localhost:8123/app" in adapter.send_message.call_args.args[1]

    # IPv6 literal is bracketed
    adapter.send_message.reset_mock()
    with patch("aja.api.bridge.resolve_bridge_bind", return_value=("2001:db8::1", 8000)):
        await adapter._handle_app(update, None)
    assert "http://[2001:db8::1]:8000/app" in adapter.send_message.call_args.args[1]

    # Empty/whitespace bridge host falls back cleanly to localhost
    adapter.send_message.reset_mock()
    monkeypatch.setenv("AJA_BRIDGE_HOST", "   ")
    monkeypatch.setenv("AJA_BRIDGE_PORT", "8000")
    with patch("aja.api.bridge.resolve_bridge_bind", return_value=("   ", 8000)):
        await adapter._handle_app(update, None)
    assert "http://localhost:8000/app" in adapter.send_message.call_args.args[1]


# ---------------------------------------------------------------------------
# 8. workspace.py neutral git identity & obsolete ignore removal
# ---------------------------------------------------------------------------


def test_workspace_copy_uses_neutral_git_identity(tmp_path):
    from aja.runtime.execution.workspace import WorkspaceManager

    src = tmp_path / "repo"
    dst = tmp_path / "copy"
    src.mkdir()
    (src / "hello.txt").write_text("hi", encoding="utf-8")

    wm = WorkspaceManager(project_root=src)
    wm._copy_workspace(dst)

    if shutil.which("git"):
        email = subprocess.run(
            ["git", "config", "user.email"], cwd=str(dst), capture_output=True, text=True
        ).stdout.strip()
        name = subprocess.run(
            ["git", "config", "user.name"], cwd=str(dst), capture_output=True, text=True
        ).stdout.strip()
        assert email == "aja@local"
        assert name == "AJA Runtime"

    ws_source = (REPO_ROOT / "libs/aja-core/aja/runtime/execution/workspace.py").read_text(
        encoding="utf-8"
    )
    assert ".pytest-agentx" not in ws_source
    assert "test@example.com" not in ws_source


# ---------------------------------------------------------------------------
# 9. Dynamic models dir hints & misc cleanup checks
# ---------------------------------------------------------------------------


def test_local_model_hints_use_ajapaths_models_dir(tmp_path, monkeypatch):
    from aja.cli.commands import local_cmd
    from aja.gateway import telegram_local
    from aja.paths import AJAPaths

    custom_models = tmp_path / "my_models"
    monkeypatch.setattr(AJAPaths, "get_models_dir", classmethod(lambda cls: custom_models))

    # telegram_local card
    monkeypatch.setattr(
        telegram_local.LocalModelManager,
        "get_hardware_profile",
        lambda: SimpleNamespace(
            os_name="Linux",
            os_release="6.0",
            cpu_cores=4,
            ram_total_gb=16.0,
            ram_available_gb=8.0,
            gpu_name="",
            vram_total_mb=0,
            vram_free_mb=0,
            driver_version="",
        ),
    )
    monkeypatch.setattr(telegram_local.LocalModelManager, "probe_engines", lambda *a, **kw: {})
    monkeypatch.setattr(
        telegram_local.LocalModelManager,
        "get_active_model",
        lambda: {"mode": "hybrid", "active_model": "copilot:gpt-4.1"},
    )
    monkeypatch.setattr(
        telegram_local.LocalModelManager, "get_active_vision_model", lambda: None
    )
    monkeypatch.setattr(
        telegram_local.LocalModelManager, "scan_disk_gguf_models", lambda: []
    )
    monkeypatch.setattr(
        telegram_local.LocalModelManager, "find_llama_server_binary", lambda: None
    )

    text, _markup = telegram_local.build_local_models_card()
    assert str(custom_models) in text
    assert "E:\\Models" not in text

    # local_cmd Panel output
    printed = []
    fake_console = MagicMock()
    fake_console.print.side_effect = lambda obj, *a, **kw: printed.append(str(getattr(obj, "renderable", obj)))
    monkeypatch.setattr(local_cmd.LocalModelManager, "discover_models", lambda *a, **kw: [])
    local_cmd.cmd_local(console=fake_console)
    joined = "\n".join(printed)
    assert str(custom_models) in joined
    assert "E:\\Models" not in joined

    # Bracketed model directory path is escaped for Rich markup
    bracket_models = tmp_path / "models[dev]"
    monkeypatch.setattr(AJAPaths, "get_models_dir", classmethod(lambda cls: bracket_models))
    printed.clear()
    local_cmd.cmd_local(console=fake_console)
    assert "models\\[dev]" in "\n".join(printed)


def test_misc_wave2_hardcode_cleanups():
    prompts = (REPO_ROOT / "libs/aja-core/aja/cognitive/prompts.py").read_text(encoding="utf-8")
    assert "titanic.csv" not in prompts
    assert "./data/input.csv" in prompts

    vps_env = (REPO_ROOT / "docker/.env.vps.example").read_text(encoding="utf-8")
    assert "\n# AJA_COPILOT_TOS_ACKNOWLEDGED=1" in vps_env
    assert "\nAJA_COPILOT_TOS_ACKNOWLEDGED=1" not in vps_env

    for rel in (
        "libs/aja-core/aja/gateway/client_factory.py",
        "libs/aja-core/aja/orchestration/providers/openai_compat.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert '"HTTP-Referer": "https://github.com/anixes/AJA"' in text
        assert '"HTTP-Referer": "https://github.com/aja"' not in text

    for rel in (
        "libs/aja-core/aja/orchestration/plan_gate.py",
        "libs/aja-core/aja/orchestration/swarm.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "gemini-2.0-flash" not in text
        assert "gemini-2.5-flash" in text

    # SelfHealer defaults to repo root & configurable extensions
    import inspect
    from aja.utils.self_healer import heal_system

    sig = inspect.signature(heal_system)
    assert sig.parameters["territory"].default == "."
    sh_source = (REPO_ROOT / "libs/aja-core/aja/utils/self_healer.py").read_text(encoding="utf-8")
    assert '"src/prod"' not in sh_source

    # Centralized platformdirs helper
    from aja.paths import AJAPaths
    import platformdirs

    assert AJAPaths.get_data_dir() == Path(platformdirs.user_data_dir("AJA", "Anixes"))
