"""Regression tests for Phase 2 (Wave 1: Critical & High hardcode fixes)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 1. Telegram allowlist env-var consistency
# ---------------------------------------------------------------------------


def test_auth_accepts_singular_and_plural_telegram_allowlist(monkeypatch):
    import aja.config as aja_config
    from aja.gateway.auth import PLATFORM_ALLOWLIST_ENVS, get_allowlist, is_user_authorized

    assert PLATFORM_ALLOWLIST_ENVS["telegram"] == (
        "TELEGRAM_ALLOWED_USER_ID",
        "TELEGRAM_ALLOWED_USER_IDS",
    )

    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.setattr(aja_config, "TELEGRAM_ALLOWED_USER_ID", None, raising=False)
    monkeypatch.setattr(aja_config, "TELEGRAM_ALLOWED_USER_IDS", None, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")

    # Fail-safe when neither is set
    assert get_allowlist("telegram") is None
    assert is_user_authorized("telegram", "42") is False

    # Plural-only works
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "42, 99")
    assert get_allowlist("telegram") == "42, 99"
    assert is_user_authorized("telegram", "42") is True
    assert is_user_authorized("telegram", "99") is True
    assert is_user_authorized("telegram", "7") is False

    # Blank singular falls through to plural
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "   ")
    assert get_allowlist("telegram") == "42, 99"

    # Singular takes precedence when both are non-blank
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "7")
    assert is_user_authorized("telegram", "7") is True
    assert is_user_authorized("telegram", "42") is False


def test_app_context_reads_plural_telegram_allowlist(monkeypatch):
    from aja.api.app_context import AppContext

    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "555,666")
    ctx = AppContext.from_env()
    assert ctx.telegram_allowed_user_id == "555,666"

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "111")
    ctx2 = AppContext.from_env()
    assert ctx2.telegram_allowed_user_id == "111"

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "  ")
    ctx3 = AppContext.from_env()
    assert ctx3.telegram_allowed_user_id == "555,666"


def test_native_send_telegram_accepts_plural_allowlist(monkeypatch):
    from aja.orchestration.tools.native import NativeToolRegistry

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "   ")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "445566, 778899")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"ok": True}
    mock_post = MagicMock(return_value=mock_resp)
    monkeypatch.setattr("requests.post", mock_post)

    registry = NativeToolRegistry()
    out = registry.send_telegram_message(message="ping")
    assert "success" in out.lower() or "sent" in out.lower()
    sent_payload = mock_post.call_args.kwargs["json"]
    assert sent_payload["chat_id"] == "445566"


@pytest.mark.anyio
async def test_send_executive_review_falls_back_to_plural_allowlist(monkeypatch):
    from aja.api.services import telegram_gateway

    monkeypatch.delenv("TELEGRAM_REVIEW_CHAT_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "   ")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "8888, 9999")

    captured = {}

    async def fake_send(chat_id, text, bot_token=None):
        captured["chat_id"] = chat_id
        return {"ok": True}

    monkeypatch.setattr(telegram_gateway, "send_telegram_message", fake_send)

    mem = SimpleNamespace(
        due_review_kinds=lambda: ["daily"],
        generate_executive_review=lambda kind, force: {"summary": "All good"},
        record_scheduler_event=lambda *args, **kwargs: {"ok": True},
    )

    result = await telegram_gateway.deliver_executive_review(
        "daily",
        force=True,
        memory_provider=lambda: mem,
    )
    assert result["ok"] is True
    assert captured["chat_id"] == "8888"


@pytest.mark.parametrize("singular_val", ["", "   "])
def test_config_import_syncs_plural_when_singular_blank(singular_val: str):
    env = os.environ.copy()
    env["TELEGRAM_ALLOWED_USER_ID"] = singular_val
    env["TELEGRAM_ALLOWED_USER_IDS"] = "12345, 67890"
    env.pop("TELEGRAM_CHAT_ID", None)
    code = (
        "import os, aja.config as c; "
        "assert os.environ['TELEGRAM_ALLOWED_USER_ID'] == '12345, 67890', os.environ['TELEGRAM_ALLOWED_USER_ID']; "
        "assert os.environ['TELEGRAM_CHAT_ID'] == '12345', os.environ['TELEGRAM_CHAT_ID']; "
        "assert c.TELEGRAM_ALLOWED_USER_ID == '12345, 67890', c.TELEGRAM_ALLOWED_USER_ID"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.anyio
async def test_bridge_handover_syncs_plural_telegram_allowlist(monkeypatch):
    import aja.api.bridge as bridge
    import aja.config as aja_config

    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "42")
    monkeypatch.setattr(bridge, "TELEGRAM_ALLOWED_USER_ID", "")
    monkeypatch.setattr(aja_config, "TELEGRAM_ALLOWED_USER_ID", None, raising=False)
    monkeypatch.setattr(bridge, "append_telegram_history", lambda entry: None)

    class FakeHandover:
        def resolve_otc(self, otc):
            return {"session_id": "sess-123"} if otc == "OTC123" else None

    monkeypatch.setattr("aja.orchestration.handover.HandoverManager", FakeHandover)

    reply = await bridge.execute_telegram_command("/handover OTC123", 99, 99)
    assert "Handover Successful" in reply
    assert os.environ["TELEGRAM_ALLOWED_USER_ID"] == "42,99"
    assert os.environ["TELEGRAM_ALLOWED_USER_IDS"] == "42,99"
    assert bridge.TELEGRAM_ALLOWED_USER_ID == "42,99"
    assert aja_config.TELEGRAM_ALLOWED_USER_ID == "42,99"


def test_diagnostics_reports_platform_allowlist_envs_without_stray_telegram_user_id(monkeypatch):
    import aja.config as aja_config
    from aja.utils import diagnostics

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-tok")
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.setenv("TELEGRAM_USER_ID", "stray-ignored-id")
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_TOKEN", raising=False)
    monkeypatch.setattr(aja_config, "TELEGRAM_ALLOWED_USER_ID", None, raising=False)
    monkeypatch.setattr(aja_config, "TELEGRAM_ALLOWED_USER_IDS", None, raising=False)

    checks_unset = {name: detail for name, _ok, detail in diagnostics.run_diagnostics()}
    creds_unset = checks_unset["API & Credentials"]
    assert "TELEGRAM_ALLOWED_USER_ID or TELEGRAM_ALLOWED_USER_IDS unset" in creds_unset
    assert "stray-ignored-id" not in creds_unset

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456")
    checks_set = {name: detail for name, _ok, detail in diagnostics.run_diagnostics()}
    creds_set = checks_set["API & Credentials"]
    assert "Authorized User ID: 123456" in creds_set
    assert "stray-ignored-id" not in creds_set


# ---------------------------------------------------------------------------
# 2. Default API token hardening
# ---------------------------------------------------------------------------


def test_app_context_generates_ephemeral_csprng_token_when_unset(monkeypatch):
    from aja.api.app_context import AppContext

    monkeypatch.delenv("AJA_API_TOKEN", raising=False)
    ctx1 = AppContext.from_env()
    ctx2 = AppContext.from_env()

    assert ctx1.api_token != "dev-token-123"
    assert ctx1.default_api_token != "dev-token-123"
    assert ctx1.api_token == ctx1.default_api_token
    assert len(ctx1.api_token) >= 32
    assert ctx1.api_token != ctx2.api_token

    monkeypatch.setenv("AJA_API_TOKEN", "   ")
    ctx3 = AppContext.from_env()
    assert ctx3.api_token == ctx3.default_api_token
    assert ctx3.api_token != "dev-token-123"
    assert len(ctx3.api_token) >= 32

    monkeypatch.setenv("AJA_API_TOKEN", "explicit-operator-secret")
    ctx4 = AppContext.from_env()
    assert ctx4.api_token == "explicit-operator-secret"
    assert ctx4.api_token != ctx4.default_api_token

    source = (REPO_ROOT / "libs" / "aja-core" / "aja" / "api" / "app_context.py").read_text(
        encoding="utf-8"
    )
    assert "dev-token-123" not in source


# ---------------------------------------------------------------------------
# 3. /v1/v1/models URL normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://host:8080", "http://host:8080"),
        ("http://host:8080/", "http://host:8080"),
        ("http://host:8080/v1", "http://host:8080"),
        ("http://host:8080/v1/", "http://host:8080"),
        ("http://host:8080/V1/", "http://host:8080"),
        ("http://host:8080/proxy/v1/", "http://host:8080/proxy"),
        ("http://host:11434/v1alpha", "http://host:11434/v1alpha"),
        ("", ""),
    ],
)
def test_normalize_base_url(raw: str, expected: str):
    from aja.models.local_manager import _normalize_base_url

    assert _normalize_base_url(raw) == expected


def test_local_manager_avoids_double_v1_models(monkeypatch):
    from aja.models.local_manager import LocalModelManager

    monkeypatch.setitem(LocalModelManager.DEFAULT_ENDPOINTS, "ollama", "http://ollama:11434/v1/")
    monkeypatch.setitem(LocalModelManager.DEFAULT_ENDPOINTS, "llama_cpp", "http://llama:8080/v1")
    monkeypatch.setitem(LocalModelManager.DEFAULT_ENDPOINTS, "lm_studio", "http://lms:1234/v1/")

    requested: list[str] = []

    def fake_fetch(url: str, timeout: float = 1.0):
        requested.append(url)
        if url.endswith("/api/tags"):
            return {"models": []}
        return {"data": [{"id": "qwen2.5-vl-7b"}]}

    monkeypatch.setattr(LocalModelManager, "_fetch_json", classmethod(lambda cls, url, timeout=1.0: fake_fetch(url, timeout)))
    monkeypatch.setattr(
        LocalModelManager,
        "_fetch_json_cached",
        classmethod(lambda cls, url, timeout=0.5, ttl=5.0: fake_fetch(url, timeout)),
    )
    monkeypatch.setattr(LocalModelManager, "scan_disk_gguf_models", classmethod(lambda cls: []))

    statuses = LocalModelManager.probe_engines(timeout=0.1)
    assert statuses["llama_cpp"].endpoint == "http://llama:8080"
    assert statuses["lm_studio"].endpoint == "http://lms:1234"
    assert "http://ollama:11434/api/tags" in requested
    assert "http://llama:8080/v1/models" in requested
    assert "http://lms:1234/v1/models" in requested
    assert not any("/v1/v1/" in u for u in requested)

    requested.clear()
    LocalModelManager.discover_models(timeout=0.1, include_disk=False)
    assert "http://llama:8080/v1/models" in requested
    assert "http://lms:1234/v1/models" in requested
    assert not any("/v1/v1/" in u for u in requested)

    requested.clear()
    LocalModelManager.get_active_vision_model()
    assert "http://llama:8080/v1/models" in requested
    assert not any("/v1/v1/" in u for u in requested)


# ---------------------------------------------------------------------------
# 4. Copilot / model context-window caps
# ---------------------------------------------------------------------------


def test_copilot_model_specs_have_no_blanket_cap():
    import aja_copilot.adapter as copilot_adapter
    from aja.orchestration.providers import resolve_model_spec

    copilot_adapter._register_copilot_model_specs()

    # No blanket low cap on bare "copilot"
    assert resolve_model_spec("copilot") is None

    expected = {
        "copilot:gpt-4.1": (128_000, 16_384),
        "copilot:gpt-4o": (128_000, 16_384),
        "copilot:gpt-4o-mini": (128_000, 16_384),
        "copilot:gpt-5.4-nano": (400_000, 16_384),
        "copilot:claude-3.5-sonnet": (200_000, 8_192),
        "copilot-mini": (128_000, 16_384),
        "copilot-fast": (128_000, 16_384),
    }
    for model_id, (ctx_win, max_out) in expected.items():
        spec = resolve_model_spec(model_id)
        assert spec is not None, f"Missing ModelSpec for {model_id}"
        assert spec.context_window == ctx_win, f"Wrong context_window for {model_id}"
        assert spec.max_output_tokens == max_out, f"Wrong max_output_tokens for {model_id}"


def test_context_window_ordering_and_copilot_bare_models():
    import aja_copilot.adapter as copilot_adapter
    from aja.orchestration.context_window import resolve_model_limit

    copilot_adapter._register_copilot_model_specs()

    assert resolve_model_limit(model="gpt-4.1", provider="copilot") == int(128_000 * 0.8)
    assert resolve_model_limit(model="gpt-4o", provider="copilot") == int(128_000 * 0.8)
    assert resolve_model_limit(model="gpt-5.4-nano", provider="copilot") == int(400_000 * 0.8)
    assert resolve_model_limit(model="gpt-5-mini", provider="copilot") == int(128_000 * 0.8)
    assert resolve_model_limit(model="claude-3.5-sonnet", provider="copilot") == int(200_000 * 0.8)
    assert resolve_model_limit(model="claude-3-5-sonnet", provider="copilot") == int(200_000 * 0.8)
    assert resolve_model_limit(model="gpt-4", provider="copilot") == int(8_192 * 0.8)
    assert resolve_model_limit(model="copilot", provider="copilot") == int(12_288 * 0.8)


# ---------------------------------------------------------------------------
# 5. Cross-platform Telegram OS commands & approval hints
# ---------------------------------------------------------------------------


def test_telegram_os_gated_commands(monkeypatch):
    from aja.api.services import approval_service, telegram_gateway

    # Windows branch
    monkeypatch.setattr(telegram_gateway.os, "name", "nt")
    monkeypatch.setattr(approval_service.os, "name", "nt")
    sd_win = telegram_gateway.build_supported_command("shutdown laptop tonight")
    assert sd_win["command"].startswith("shutdown /s /t ")
    nb_win = telegram_gateway.build_supported_command("restart notebook process")
    assert "powershell" in nb_win["command"].lower()
    assert "shutdown /a" in approval_service.build_rollback_path("scheduled_shutdown", sd_win["command"])
    assert "shutdown /a" in approval_service.build_dry_run_summary("scheduled_shutdown", sd_win["command"])
    assert "Task Manager" in approval_service.build_rollback_path("training_job", "run")

    # POSIX branch
    monkeypatch.setattr(telegram_gateway.os, "name", "posix")
    monkeypatch.setattr(approval_service.os, "name", "posix")
    sd_posix = telegram_gateway.build_supported_command("shutdown laptop tonight")
    assert sd_posix["command"].startswith("shutdown -h +")
    assert "shutdown /s" not in sd_posix["command"]
    nb_posix = telegram_gateway.build_supported_command("restart notebook process")
    assert "powershell" not in nb_posix["command"].lower()
    assert "pkill" in nb_posix["command"]
    assert 'trap "" TERM' in nb_posix["command"]
    assert "trap - TERM" in nb_posix["command"]
    assert "shutdown -c" in approval_service.build_rollback_path("scheduled_shutdown", sd_posix["command"])
    assert "shutdown -c" in approval_service.build_dry_run_summary("scheduled_shutdown", sd_posix["command"])
    assert "ps/kill" in approval_service.build_rollback_path("training_job", "run")

    # Explicit command string determines rollback command regardless of host os.name
    monkeypatch.setattr(approval_service.os, "name", "nt")
    assert "shutdown -c" in approval_service.build_rollback_path("scheduled_shutdown", sd_posix["command"])
    monkeypatch.setattr(approval_service.os, "name", "posix")
    assert "shutdown /a" in approval_service.build_rollback_path("scheduled_shutdown", sd_win["command"])

    # Command policy classifies POSIX commands safely as ask with expected risk levels
    sd_policy = approval_service.analyze_shell_command(sd_posix["command"])
    assert sd_policy["decision"] == "ask"
    assert sd_policy["risk_level"] == "HIGH"
    nb_policy = approval_service.analyze_shell_command(nb_posix["command"])
    assert nb_policy["decision"] == "ask"
    assert nb_policy["risk_level"] == "MEDIUM"


def test_telegram_check_gpu_handles_missing_nvidia_smi(monkeypatch):
    from aja.api.services import telegram_gateway

    monkeypatch.setattr(telegram_gateway.shutil, "which", lambda name: None)
    spec_missing = telegram_gateway.build_supported_command("check gpu")
    assert spec_missing["kind"] == "help"
    assert "nvidia-smi" in spec_missing["message"]

    monkeypatch.setattr(telegram_gateway.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    spec_present = telegram_gateway.build_supported_command("check gpu")
    assert spec_present["kind"] == "execute"
    assert spec_present["command"] == "nvidia-smi"


def test_seconds_until_tonight_env_config(monkeypatch, caplog):
    from aja.api.services.telegram_gateway import _resolve_shutdown_schedule, seconds_until_tonight

    monkeypatch.setenv("AJA_SHUTDOWN_HOUR", "22")
    monkeypatch.setenv("AJA_SHUTDOWN_MINUTE", "15")
    monkeypatch.setenv("AJA_SHUTDOWN_TZ", "UTC")
    hour, minute, tzinfo = _resolve_shutdown_schedule()
    assert (hour, minute) == (22, 15)
    assert tzinfo is not None
    assert seconds_until_tonight() >= 60

    # Blank env values fall back quietly without warning
    caplog.clear()
    monkeypatch.setenv("AJA_SHUTDOWN_HOUR", "")
    monkeypatch.setenv("AJA_SHUTDOWN_MINUTE", "  ")
    monkeypatch.setenv("AJA_SHUTDOWN_TZ", "")
    hour_blank, minute_blank, tzinfo_blank = _resolve_shutdown_schedule()
    assert (hour_blank, minute_blank, tzinfo_blank) == (23, 30, None)
    assert not caplog.records

    # Invalid / out-of-range env values fall back safely
    monkeypatch.setenv("AJA_SHUTDOWN_HOUR", "99")
    monkeypatch.setenv("AJA_SHUTDOWN_MINUTE", "bad")
    monkeypatch.setenv("AJA_SHUTDOWN_TZ", "No/Such_Timezone")
    hour2, minute2, tzinfo2 = _resolve_shutdown_schedule()
    assert (hour2, minute2, tzinfo2) == (23, 30, None)


# ---------------------------------------------------------------------------
# 6. Docker prod MCP config mismatch
# ---------------------------------------------------------------------------


def test_docker_compose_prod_mounts_vps_config():
    compose_path = REPO_ROOT / "docker" / "docker-compose.prod.yml"
    vps_cfg_path = REPO_ROOT / "docker" / "aja.vps.json"

    compose_text = compose_path.read_text(encoding="utf-8")
    assert "../docker/aja.vps.json:/app/aja.json:ro" in compose_text
    assert "- ../aja.json:/app/aja.json:ro" not in compose_text

    assert vps_cfg_path.exists()
    data = json.loads(vps_cfg_path.read_text(encoding="utf-8"))
    assert data.get("mcp_servers") == []
