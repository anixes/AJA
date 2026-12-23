"""Unit tests for `aja briefing` CLI, startup_checks active_model, and MCP missing-binary guard."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aja.api.mcp_client import MCPClientManager
from aja.cli.commands.briefing_cmd import cmd_briefing
from aja.cli.registry import CommandRegistry
from aja.config_schema import AJAConfig, MCPServerConfig, SwarmSettings
from aja.scheduler.cron_scheduler import CronScheduler
from aja.utils.startup_checks import check_model_api_keys, _resolve_model


class _InMemoryStore:
    def __init__(self) -> None:
        self.tasks: dict = {}

    def create_task(self, data):
        record = dict(data)
        if "metadata" in record:
            record["metadata_json"] = json.dumps(record.pop("metadata"))
        self.tasks[record["task_id"]] = record
        return dict(record)

    def get_task(self, task_id):
        task = self.tasks.get(task_id)
        return dict(task) if task else None

    def update_task(self, task_id, updates):
        if task_id not in self.tasks:
            raise KeyError(task_id)
        self.tasks[task_id].update(updates)
        return dict(self.tasks[task_id])

    def list_tasks(self, status=None, statuses=None, limit=50):
        allowed = statuses or ([status] if status else None)
        out = [
            dict(t)
            for t in self.tasks.values()
            if not allowed or t.get("status") in allowed
        ]
        return out[:limit]


class _FakeEventSink:
    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event):
        self.events.append(dict(event))
        return "evt"


@pytest.fixture()
def fake_scheduler(monkeypatch):
    store = _InMemoryStore()
    sched = CronScheduler(store=store, event_sink=_FakeEventSink())
    monkeypatch.setattr("aja.scheduler.cron_scheduler.CronScheduler", lambda *a, **kw: sched)
    return sched


def test_briefing_help_does_not_open_scheduler(capsys, monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("CronScheduler must not be constructed for --help")

    monkeypatch.setattr("aja.scheduler.cron_scheduler.CronScheduler", _boom)
    cmd_briefing(["--help"], agent_mode=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "briefing"
    assert {s["name"] for s in payload["subcommands"]} == {"status", "enable", "disable", "now"}


def test_briefing_status_empty_and_populated(fake_scheduler, capsys):
    cmd_briefing(["status"], agent_mode=True)
    data = json.loads(capsys.readouterr().out)
    assert data == {"jobs": []}

    cmd_briefing(["enable"], agent_mode=True)
    enable_data = json.loads(capsys.readouterr().out)
    assert enable_data["status"] == "ok"
    assert len(enable_data["jobs"]) == 2
    assert {j["slot"] for j in enable_data["jobs"]} == {"morning", "evening"}

    cmd_briefing(["status"], agent_mode=True)
    status_data = json.loads(capsys.readouterr().out)
    assert len(status_data["jobs"]) == 2
    assert all(not j["paused"] for j in status_data["jobs"])


def test_briefing_enable_at_and_slot_updates_existing_and_resumes(fake_scheduler, capsys):
    cmd_briefing(["enable", "--at", "0 7 * * *"], agent_mode=True)
    first = json.loads(capsys.readouterr().out)
    assert len(first["jobs"]) == 1
    assert first["jobs"][0]["slot"] == "morning"
    assert first["jobs"][0]["schedule_expr"] == "0 7 * * *"

    # Disable, then re-enable with a new cron expression via --at=
    cmd_briefing(["disable", "--slot", "morning"], agent_mode=True)
    dis = json.loads(capsys.readouterr().out)
    assert len(dis["disabled"]) == 1

    cmd_briefing(["enable", "--slot=morning", "--at=30 6 * * *"], agent_mode=True)
    second = json.loads(capsys.readouterr().out)
    assert len(second["jobs"]) == 1
    assert second["jobs"][0]["schedule_expr"] == "30 6 * * *"
    assert second["jobs"][0]["paused"] is False


def test_briefing_enable_evening_slot_and_disable_all(fake_scheduler, capsys):
    cmd_briefing(["enable", "--slot", "evening", "--at", "0 20 * * *"], agent_mode=True)
    out = json.loads(capsys.readouterr().out)
    assert len(out["jobs"]) == 1
    assert out["jobs"][0]["slot"] == "evening"
    assert out["jobs"][0]["schedule_expr"] == "0 20 * * *"

    cmd_briefing(["disable"], agent_mode=True)
    dis = json.loads(capsys.readouterr().out)
    assert len(dis["disabled"]) == 1

    cmd_briefing(["status"], agent_mode=True)
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["jobs"][0]["paused"] is True


def test_briefing_invalid_args_exit_2(fake_scheduler):
    with pytest.raises(SystemExit) as exc:
        cmd_briefing(["enable", "--at", "bad cron"])
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc2:
        cmd_briefing(["enable", "--slot", "noon"])
    assert exc2.value.code == 2

    with pytest.raises(SystemExit) as exc3:
        cmd_briefing(["bogus"])
    assert exc3.value.code == 2


def test_briefing_now_dispatches_send_briefing(capsys, monkeypatch):
    monkeypatch.setattr("aja.assistant.briefing.send_briefing", lambda: "Morning digest!")
    registry = CommandRegistry()
    registry.dispatch(["briefing", "now"], agent_mode=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"status": "ok", "action": "now", "briefing": "Morning digest!"}


def test_startup_checks_honors_swarm_active_model_and_env_override(monkeypatch):
    for var in (
        "AJA_PLANNER_MODEL",
        "AJA_WORKER_MODEL",
        "AJA_CRITIC_MODEL",
        "AJA_ACTIVE_MODEL",
        "AJA_MODEL",
        "GATE_API_KEY",
        "GATEWAY_KEY",
        "CONSTELLATION_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_dict = {"swarm_settings": {"active_model": "gate:qwen"}}
    assert _resolve_model("planner", "AJA_PLANNER_MODEL", cfg_dict) == "gate:qwen"
    res = check_model_api_keys(cfg_dict)
    assert any(r.severity == "error" and "GATE_API_KEY" in r.detail for r in res)

    cfg_obj = AJAConfig(swarm_settings=SwarmSettings(active_model="gate:qwen"))
    assert _resolve_model("worker", "AJA_WORKER_MODEL", cfg_obj) == "gate:qwen"

    monkeypatch.setenv("AJA_ACTIVE_MODEL", "copilot:gpt-4o")
    assert _resolve_model("planner", "AJA_PLANNER_MODEL", cfg_obj) == "copilot:gpt-4o"
    res_ok = check_model_api_keys(cfg_obj)
    assert not any(r.severity == "error" for r in res_ok)

    # active_model and AJA_ACTIVE_MODEL must override legacy swarm_settings.models.<role>
    legacy_and_active = {
        "swarm_settings": {
            "active_model": "copilot:gpt-4o",
            "models": {"planner": "gate:qwen", "worker": "gate:qwen"},
        }
    }
    monkeypatch.delenv("AJA_ACTIVE_MODEL", raising=False)
    assert _resolve_model("planner", "AJA_PLANNER_MODEL", legacy_and_active) == "copilot:gpt-4o"
    assert _resolve_model("critic", "AJA_CRITIC_MODEL", legacy_and_active) == "copilot:gpt-4o"

    monkeypatch.setenv("AJA_ACTIVE_MODEL", "openai:gpt-4o")
    assert _resolve_model("worker", "AJA_WORKER_MODEL", legacy_and_active) == "openai:gpt-4o"


def test_mcp_boot_from_config_skips_missing_stdio_binary(caplog):
    manager = MCPClientManager()
    servers = [
        MCPServerConfig(server_id="sqlite", transport="stdio", enabled=True, command="npx", args=["-y", "pkg"]),
    ]

    with (
        patch("aja.api.mcp_client.shutil.which", return_value=None),
        caplog.at_level(logging.WARNING),
    ):
        asyncio.run(manager.boot_from_config(SimpleNamespace(mcp_servers=servers)))

    assert "sqlite" not in manager.sessions
    assert "sqlite" in manager.server_configs
    assert any("not found on PATH" in rec.message for rec in caplog.records)

    with (
        patch("aja.api.mcp_client.shutil.which", return_value=None),
        pytest.raises(FileNotFoundError, match="npx"),
    ):
        asyncio.run(manager.connect_stdio("sqlite", "npx", ["-y", "pkg"]))
