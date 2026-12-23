"""
Regression tests for security remediations:
- Baton code path traversal (runtime/handover.py)
- Skill compiler code injection + AST danger gate (cognitive/skill_compiler.py)
- CommandGuard strict-deny whitelist holes (security/command_guard.py)
"""

import ast
import hmac

import pytest

from aja.runtime.handover import BatonManager
from aja.security.command_guard import classify_command, is_known_safe


# ---------------------------------------------------------------------------
# Baton code validation
# ---------------------------------------------------------------------------


class TestBatonCodeValidation:
    def test_pickup_rejects_traversal_code(self, tmp_path):
        manager = BatonManager()
        with pytest.raises(ValueError):
            manager.pickup("../../evil")

    def test_pickup_rejects_absolute_path_code(self, tmp_path):
        manager = BatonManager()
        with pytest.raises(ValueError):
            manager.pickup("C:/Windows/system32")

    def test_transmit_rejects_invalid_code(self):
        manager = BatonManager()
        with pytest.raises(ValueError):
            manager.transmit_baton("../escape", "http://localhost/x")

    def test_receive_rejects_traversal_code(self):
        manager = BatonManager()
        with pytest.raises(ValueError):
            manager.receive_baton(
                {"code": "../../evil", "meta": {}, "arrow_data_b64": ""}
            )

    def test_receive_rejects_oversized_payload(self):
        manager = BatonManager()
        big = "A" * (4 * 11 * 1024 * 1024)  # > 10MB decoded
        with pytest.raises(ValueError):
            manager.receive_baton(
                {"code": "ABC123", "meta": {}, "arrow_data_b64": big}
            )

    def test_valid_roundtrip_code_accepted(self):
        from aja.runtime.handover import _validate_code
        assert _validate_code("ABC123") == "ABC123"
        assert _validate_code("ABCDEF") == "ABCDEF"

    def test_arrow_ref_escape_rejected(self, tmp_path, monkeypatch):
        import json as _json
        manager = BatonManager()
        evil_target = tmp_path / "outside.arrow"
        evil_target.write_bytes(b"fake")
        code = "AAA111"
        baton_path = manager.baton_dir / f"baton_{code}.json"
        baton_path.write_text(_json.dumps({"code": code, "arrow_ref": str(evil_target)}))
        state = manager.pickup(code)
        assert state is None or state == {}


# ---------------------------------------------------------------------------
# CommandGuard strict-deny hardening
# ---------------------------------------------------------------------------


class TestCommandGuardStrictDeny:
    def test_git_config_injection_not_known_safe(self):
        assert is_known_safe("git -c core.fsmonitor=pwned status", "git", ["-c", "core.fsmonitor=pwned", "status"]) is False

    def test_git_readonly_subcommand_still_safe(self):
        assert is_known_safe("git status", "git", ["status"]) is True
        assert is_known_safe("git log --oneline", "git", ["log", "--oneline"]) is True

    def test_git_arbitrary_subcommand_denied(self):
        assert is_known_safe("git pwned", "git", ["pwned"]) is False

    def test_redirect_disqualifies_known_safe(self):
        assert is_known_safe("get-content seed.txt > out.txt", "powershell", []) is False
        assert is_known_safe("type a.txt >> b.txt", "cmd", []) is False

    def test_start_process_no_longer_whitelisted(self):
        assert is_known_safe("Start-Process calc.exe", "powershell", []) is False

    def test_invoke_webrequest_no_longer_whitelisted(self):
        assert is_known_safe("Invoke-WebRequest http://evil", "powershell", []) is False

    def test_readonly_pwsh_cmdlet_still_safe(self):
        assert is_known_safe("Get-Process", "powershell", []) is True

    def test_rm_requires_all_operands_safe(self):
        assert is_known_safe("rm -rf /srv/deployment/temporal-data", "rm", ["-rf", "/srv/deployment/temporal-data"]) is False
        assert is_known_safe("rm -rf build/cache_tmp", "rm", ["-rf", "build/cache_tmp"]) is True

    def test_classify_git_config_injection_asks(self):
        res = classify_command("git -c alias.x='!rm -rf ~/' x")
        assert res["decision"] in {"ask", "deny"}

    def test_quoted_posix_root_remove_item_denied(self):
        res = classify_command('powershell -c "Remove-Item -Recurse -Force /"')
        assert res["decision"] == "deny"

    def test_quoted_windows_root_remove_item_denied(self):
        res = classify_command('powershell -c "Remove-Item -Recurse -Force C:\\*"')
        assert res["decision"] == "deny"

    def test_deep_path_remove_item_still_asks(self):
        res = classify_command(
            'powershell -NoProfile -Command \\"Remove-Item -Recurse -Force C:\\tmp\\old\\"'
        )
        assert res["decision"] == "ask"

    def test_blocked_env_var_denied_with_actionable_hint(self):
        res = classify_command("PYTHONPATH=. pytest tests/python/unit/test_clean_code_smoke.py")
        assert res["decision"] == "deny"
        assert any("Blocked environment variables detected: PYTHONPATH" in r for r in res["reasons"])
        assert any("without inline environment variable prefixes" in r for r in res["reasons"])


# ---------------------------------------------------------------------------
# Baton HMAC authentication + HTTPS enforcement
# ---------------------------------------------------------------------------


class TestBatonAuth:
    def test_receive_with_valid_signature_accepted(self, monkeypatch):
        import json as _json
        import hashlib
        from aja.runtime import handover as handover_mod

        monkeypatch.setenv("AJA_BATON_SECRET", "test-secret")
        manager = BatonManager()
        payload = {"code": "BBB222", "meta": {}, "arrow_data_b64": ""}
        body = _json.dumps(payload).encode("utf-8")
        sig = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        assert manager.receive_baton(payload, signature=sig, raw_body=body) == "BBB222"

    def test_receive_with_invalid_signature_rejected(self, monkeypatch):
        monkeypatch.setenv("AJA_BATON_SECRET", "test-secret")
        manager = BatonManager()
        payload = {"code": "CCC333", "meta": {}, "arrow_data_b64": ""}
        with pytest.raises(ValueError, match="signature"):
            manager.receive_baton(payload, signature="deadbeef")

    def test_receive_without_signature_when_required_rejected(self, monkeypatch):
        monkeypatch.setenv("AJA_BATON_SECRET", "test-secret")
        manager = BatonManager()
        payload = {"code": "DDD444", "meta": {}, "arrow_data_b64": ""}
        with pytest.raises(ValueError, match="signature"):
            manager.receive_baton(payload)

    def test_transmit_refuses_insecure_nonlocal_endpoint(self):
        manager = BatonManager()
        assert manager.transmit_baton("EEE555", "http://remote-worker:8000/rx") is False


# ---------------------------------------------------------------------------
# AJAGuard structured result contract
# ---------------------------------------------------------------------------


class TestAJAGuardContract:
    def _guard(self, input_fn=None):
        from unittest.mock import MagicMock
        from aja.utils.aja_guard import AJAGuard
        return AJAGuard(gateway=MagicMock(), input_fn=input_fn or (lambda _: "n"))

    def test_denied_command_reports_denied_status(self):
        guard = self._guard()
        result = guard.check_and_execute("rm -rf /")
        assert result["status"] == "denied"
        assert result["error"] is not None
        assert result["classification"]["decision"] == "deny"

    def test_cancelled_command_reports_cancelled_status(self):
        guard = self._guard(input_fn=lambda _prompt: "n")
        result = guard.check_and_execute("shutdown /s")
        assert result["status"] == "cancelled"

    def test_executed_command_reports_executed_status(self, monkeypatch):
        from aja.utils import aja_guard as guard_mod
        monkeypatch.setattr(
            guard_mod,
            "execute_command",
            lambda cmd, allow_network=False: {
                "success": True, "stdout": "ok", "stderr": "", "exit_code": 0,
            },
        )
        guard = self._guard()
        result = guard.check_and_execute("echo hello")
        assert result["status"] == "executed"
        assert result["exit_code"] == 0


# ---------------------------------------------------------------------------
# ExecutionManager fail-closed workspace handling
# ---------------------------------------------------------------------------


def test_execution_fails_closed_when_sandbox_creation_fails(tmp_path):
    import asyncio
    from unittest.mock import MagicMock

    from aja.runtime.execution.manager import ExecutionManager
    from aja.runtime.execution.contracts import ExecutionRequest

    async def scenario():
        broken_ws = MagicMock()
        broken_ws.create.side_effect = RuntimeError("sandbox exploded")
        broken_ws.cleanup_stale.return_value = []

        manager = ExecutionManager(project_root=tmp_path)
        manager.workspace_manager = broken_ws

        req = ExecutionRequest(command="echo hi", shell=True, timeout=10)
        result = await manager.run(req)

        assert result.success is False
        assert "refusing to execute without isolation" in (result.error or "")

    asyncio.run(scenario())


class TestCommandGuardHardeningRegressions:
    def test_env_split_string_and_caret_wrapper_not_allowed(self):
        from aja.security.command_guard import classify_command

        for cmd in (
            'env -S "sh -c id"',
            'env --split-string="sh -c id"',
            'e^nv BASH_ENV=/tmp/x.sh bash -c id',
        ):
            res = classify_command(cmd)
            assert res["decision"] != "allow", f"Expected non-allow for {cmd!r}, got {res}"

    def test_powershell_destructive_aliases_subexpr_and_abbreviated_flags(self):
        from aja.security.command_guard import classify_command

        for cmd in (
            'powershell -Command "Get-Process | Out-File x.txt"',
            'powershell -Command "Get-Process | iwr http://example.com"',
            'powershell -Command "Get-Process | spps"',
            'powershell -Command "Get-Process | rm foo"',
            'powershell -Command "Get-Process $(whoami)"',
            'powershell -fi get-process.ps1',
            'powershell -ec ZABpAHIA',
        ):
            res = classify_command(cmd)
            assert res["decision"] != "allow", f"Expected non-allow for {cmd!r}, got {res}"
            assert res.get("known_safe") is not True, f"Expected known_safe=False for {cmd!r}"

        safe = classify_command('powershell -Command "Get-Process | Select-Object -First 5"')
        assert safe["decision"] == "allow"

    def test_full_path_cmd_inline_script_expanded(self):
        from aja.security.command_guard import classify_command

        res = classify_command(r'C:\Windows\System32\cmd.exe /c "rm -rf /"')
        assert res["decision"] == "deny"
        assert res["level"] == "CRITICAL"

    def test_toolguard_fail_escapes_quotes(self):
        from unittest.mock import MagicMock, patch
        from aja.persistence import tools as tools_mod

        fake_table = MagicMock()
        fake_mgr = MagicMock()
        fake_mgr.get_table.return_value = fake_table
        guard = tools_mod.ToolGuard(run_id="r'1", tool_name="t", args={})
        with patch.object(tools_mod, "_manager", fake_mgr):
            guard.fail("boom")
        where_clause = fake_table.update.call_args.kwargs["where"]
        assert "r''1" in where_clause

    def test_stream_line_reducers_registered(self):
        from aja.runtime.event_schema import EVENT_SCHEMAS, REDUCERS

        assert "EXECUTION_STDOUT_LINE" in EVENT_SCHEMAS
        assert "EXECUTION_STDERR_LINE" in EVENT_SCHEMAS
        assert ("EXECUTION_STDOUT_LINE", "1.0") in REDUCERS
        assert ("EXECUTION_STDERR_LINE", "1.0") in REDUCERS
