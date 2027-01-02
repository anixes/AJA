"""Phase 2 verification tests: Approvals/Runs, Vault, and Schedule /api/v1/ routes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import aja.api.auth as aja_auth
import aja.api.bridge as bridge
import aja.memory.secretary as secretary_mod
from aja.api.pwa_ops_routes import register_pwa_ops_routes
from aja.memory.obsidian_store import ObsidianVaultStore
from aja.scheduler.cron_scheduler import CronScheduler

pytestmark = [pytest.mark.timeout(60)]

TEST_TOKEN = "phase2-pwa-token-xyz"
AUTH_HEADER = {"Authorization": f"Bearer {TEST_TOKEN}"}


class _FakeTable:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    def add(self, items: List[Dict[str, Any]]) -> None:
        self.rows.extend(dict(i) for i in items)


class _FakeDB:
    def __init__(self, tables: Dict[str, List[Dict[str, Any]]]) -> None:
        self._tables = tables

    def open_table(self, name: str) -> _FakeTable:
        return _FakeTable(self._tables.setdefault(name, []))

    def execute(self, sql: str, params=()) -> None:
        if "INTO aja_runtime_events" in sql and params and len(params) >= 8:
            self._tables.setdefault("aja_runtime_events", []).append(
                {
                    "event_id": params[0],
                    "kind": params[1],
                    "target": params[2],
                    "status": params[3],
                    "message": params[4],
                    "command": params[5],
                    "metadata_json": params[6],
                    "timestamp": params[7],
                }
            )


class FakeMemory:
    """In-memory stand-in for AJAMemory covering Phase 2 contracts."""

    def __init__(self) -> None:
        self.approvals: Dict[str, Dict[str, Any]] = {}
        self.missions: Dict[str, Dict[str, Any]] = {}
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.runtime_events: List[Dict[str, Any]] = []
        self.approval_audits: List[Dict[str, Any]] = []
        self.scheduler_config: Dict[str, Any] = {
            "enabled": True,
            "timezone": "UTC",
            "morning_hour": 8,
            "morning_minute": 0,
            "night_hour": 21,
            "night_minute": 0,
            "weekly_day": 6,
            "weekly_hour": 18,
            "weekly_minute": 0,
            "last_delivered": {},
        }
        self.db = _FakeDB({"aja_runtime_events": self.runtime_events})

    # --- Approvals ---
    def get_approval(self, approval_id: str) -> Optional[Dict[str, Any]]:
        row = self.approvals.get(approval_id)
        return dict(row) if row else None

    def list_approvals(self, statuses: Optional[List[str]] = None, limit: int = 10) -> List[Dict[str, Any]]:
        rows = list(self.approvals.values())
        if statuses:
            allowed = {s.lower() for s in statuses}
            rows = [r for r in rows if str(r.get("status") or "").lower() in allowed]
        return [dict(r) for r in rows[:limit]]

    def update_approval(self, approval_id: str, status: str, note: str = "") -> Optional[Dict[str, Any]]:
        row = self.approvals.get(approval_id)
        if not row:
            return None
        row["status"] = status
        row["resolution_note"] = note
        row["updated_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    def log_approval_audit(self, entry: Dict[str, Any]) -> None:
        self.approval_audits.append(dict(entry))

    def add_runtime_event(self, entry: Dict[str, Any]) -> None:
        self.runtime_events.append(
            {
                "event_id": f"ev-{len(self.runtime_events) + 1}",
                "kind": entry.get("event_type") or entry.get("kind") or "EVENT",
                "target": entry.get("target") or "",
                "status": entry.get("status") or entry.get("event_type") or "INFO",
                "message": entry.get("message") or "",
                "command": entry.get("command") or "",
                "metadata_json": json.dumps(entry.get("metadata") or {}),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    def get_runtime_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = [dict(r) for r in self.runtime_events]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        for r in rows:
            try:
                r["metadata"] = json.loads(r.get("metadata_json") or "{}")
            except Exception:
                r["metadata"] = {}
        return rows[:limit]

    # --- Missions ---
    def get_mission(self, mission_id: str) -> Optional[Dict[str, Any]]:
        row = self.missions.get(mission_id)
        return dict(row) if row else None

    def list_missions(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = list(self.missions.values())
        if status:
            rows = [r for r in rows if str(r.get("status") or "").upper() == status.upper()]
        return [dict(r) for r in rows]

    def update_mission(self, mission_id: str, updates: Dict[str, Any]) -> None:
        row = self.missions.get(mission_id)
        if not row:
            return
        row.update(updates)
        row["updated_at"] = datetime.now(timezone.utc).isoformat()

    # --- Tasks / Scheduler Store ---
    def create_task(self, task_data: Dict[str, Any]) -> Dict[str, Any]:
        tid = task_data["task_id"]
        now_iso = datetime.now(timezone.utc).isoformat()
        meta = task_data.get("metadata") or {}
        row = {
            "task_id": tid,
            "title": task_data.get("title") or tid,
            "context": task_data.get("context") or "",
            "owner": task_data.get("owner") or "operator",
            "status": task_data.get("status") or "open",
            "priority": task_data.get("priority") or "medium",
            "due_date": task_data.get("due_date") or "",
            "completion_note": "",
            "metadata_json": task_data.get("metadata_json") or json.dumps(meta),
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        self.tasks[tid] = row
        return dict(row)

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.tasks.get(task_id)
        return dict(row) if row else None

    def update_task(self, task_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        row = self.tasks.get(task_id)
        if not row:
            return None
        row.update(updates)
        row["updated_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    def list_tasks(
        self,
        status: Optional[str] = None,
        statuses: Optional[List[str]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        rows = list(self.tasks.values())
        if status:
            rows = [r for r in rows if r.get("status") == status]
        elif statuses:
            allowed = set(statuses)
            rows = [r for r in rows if r.get("status") in allowed]
        return [dict(r) for r in rows[:limit]]

    def snooze_task(self, task_id: str, until: str, reason: str = "") -> Optional[Dict[str, Any]]:
        return self.update_task(
            task_id, {"status": "snoozed", "due_date": until, "completion_note": reason}
        )

    def get_scheduler_config(self) -> Dict[str, Any]:
        return dict(self.scheduler_config)

    def due_review_kinds(self) -> List[str]:
        return ["morning"]


class _FakeEventSink:
    def __init__(self, mem: FakeMemory) -> None:
        self.mem = mem

    def emit(self, payload: Dict[str, Any]) -> None:
        self.mem.add_runtime_event(payload)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    mem = FakeMemory()
    vault = ObsidianVaultStore(vault_path=tmp_path / "vault")
    sched = CronScheduler(store=mem, event_sink=_FakeEventSink(mem))

    monkeypatch.setattr(bridge, "API_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setenv("AJA_COOKIE_SECURE", "0")
    monkeypatch.setenv("AJA_AUTH_MODE", "token")
    monkeypatch.setattr(
        bridge,
        "_cf_verifier",
        aja_auth.CloudflareAccessVerifier(team_domain="", audience=""),
    )
    monkeypatch.setattr(secretary_mod, "get_aja_memory", lambda: mem)
    monkeypatch.setattr(bridge, "get_aja_memory", lambda: mem)

    bridge.app.state.vault_store = vault
    bridge.app.state.scheduler = sched
    shell_calls: List[str] = []

    async def fake_guardian(cmd: str) -> Dict[str, Any]:
        if "BLOCK_ME" in cmd:
            return {"decision": "DENY", "level": "CRITICAL", "reasons": ["blocked by test"]}
        return {"decision": "ALLOW", "level": "MEDIUM", "reasons": []}

    async def fake_shell(cmd: str) -> Dict[str, Any]:
        shell_calls.append(cmd)
        return {"ok": True, "code": 0, "output": f"executed: {cmd}"}

    monkeypatch.setattr(bridge, "run_file_guardian_check", fake_guardian)
    monkeypatch.setattr(bridge, "run_shell_command", fake_shell)

    # Also ensure routes exist cleanly (already registered on bridge.app).
    assert callable(register_pwa_ops_routes)

    try:
        with TestClient(bridge.app) as client:
            yield {
                "client": client,
                "mem": mem,
                "vault": vault,
                "sched": sched,
                "shell_calls": shell_calls,
            }
    finally:
        bridge.app.state.vault_store = None
        bridge.app.state.scheduler = None


# ---------------------------------------------------------------------------
# Auth fail-closed
# ---------------------------------------------------------------------------


def test_phase2_routes_require_auth(env):
    client = env["client"]
    for path in (
        "/api/v1/approvals",
        "/api/v1/runs",
        "/api/v1/vault/notes",
        "/api/v1/vault/search?q=test",
        "/api/v1/vault/health",
        "/api/v1/schedule",
    ):
        assert client.get(path).status_code == 401


# ---------------------------------------------------------------------------
# Approvals (shell + mission)
# ---------------------------------------------------------------------------


def test_approvals_unified_list_and_shell_resolve(env):
    client, mem, shell_calls = env["client"], env["mem"], env["shell_calls"]
    future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

    mem.approvals["appr-live"] = {
        "approval_id": "appr-live",
        "kind": "shell_command",
        "status": "pending",
        "command": "echo hello-phase2",
        "risk_level": "medium",
        "level": "MEDIUM",
        "expires_at": future,
        "operator_reason": "Verify echo",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.approvals["appr-expired"] = {
        "approval_id": "appr-expired",
        "kind": "shell_command",
        "status": "pending",
        "command": "echo too-late",
        "risk_level": "high",
        "expires_at": past,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.approvals["appr-deny"] = {
        "approval_id": "appr-deny",
        "kind": "shell_command",
        "status": "pending",
        "command": "echo nope",
        "risk_level": "low",
        "expires_at": future,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.approvals["appr-blocked"] = {
        "approval_id": "appr-blocked",
        "kind": "shell_command",
        "status": "pending",
        "command": "echo BLOCK_ME",
        "risk_level": "high",
        "expires_at": future,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.missions["mis-wait"] = {
        "mission_id": "mis-wait",
        "goal": "Refactor worker pool",
        "status": "AWAITING_APPROVAL",
        "priority": 1,
        "metadata_json": json.dumps({"risk_level": "medium", "workspace": "/repo"}),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    listed = client.get("/api/v1/approvals", headers=AUTH_HEADER)
    assert listed.status_code == 200
    body = listed.json()
    assert body["pending_count"] == 5
    assert body["counts"] == {"shell": 4, "mission": 1, "total": 5}
    sources = {a["id"]: a["source"] for a in body["approvals"]}
    assert sources["appr-live"] == "shell"
    assert sources["mis-wait"] == "mission"

    # Expired shell approval fails closed with 409
    exp_res = client.post(
        "/api/v1/approvals/appr-expired/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve", "source": "shell"},
    )
    assert exp_res.status_code == 409
    assert mem.approvals["appr-expired"]["status"] == "expired"

    # Guardian-blocked approval returns 409
    blk_res = client.post(
        "/api/v1/approvals/appr-blocked/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve", "source": "shell"},
    )
    assert blk_res.status_code == 409
    assert mem.approvals["appr-blocked"]["status"] == "blocked"

    # Approve live shell command
    ok_res = client.post(
        "/api/v1/approvals/appr-live/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve", "source": "shell"},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["ok"] is True
    assert shell_calls == ["echo hello-phase2"]
    assert mem.approvals["appr-live"]["status"] == "resolved"

    # Double-approve returns 409
    dup_res = client.post(
        "/api/v1/approvals/appr-live/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve", "source": "shell"},
    )
    assert dup_res.status_code == 409

    # Deny with note
    deny_res = client.post(
        "/api/v1/approvals/appr-deny/resolve",
        headers=AUTH_HEADER,
        json={"action": "deny", "source": "shell", "note": "Not needed"},
    )
    assert deny_res.status_code == 200
    assert mem.approvals["appr-deny"]["status"] == "rejected"
    assert mem.approvals["appr-deny"]["resolution_note"] == "Not needed"


def test_approvals_mission_resolve_and_errors(env):
    client, mem = env["client"], env["mem"]
    future = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()

    mem.missions["mis-approve"] = {
        "mission_id": "mis-approve",
        "goal": "Deploy staging",
        "status": "AWAITING_APPROVAL",
        "metadata_json": json.dumps({"approval_expires_at": future}),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.missions["mis-reject"] = {
        "mission_id": "mis-reject",
        "goal": "Drop temp db",
        "status": "AWAITING_APPROVAL",
        "metadata_json": json.dumps({"approval_expires_at": future}),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    mem.missions["mis-exp"] = {
        "mission_id": "mis-exp",
        "goal": "Old plan",
        "status": "AWAITING_APPROVAL",
        "metadata_json": json.dumps({"approval_expires_at": past}),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    r_ok = client.post(
        "/api/v1/approvals/mis-approve/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve"},
    )
    assert r_ok.status_code == 200
    assert mem.missions["mis-approve"]["status"] == "ACTIVE"
    assert any(e["kind"] == "NODE_APPROVED" and e["target"] == "mis-approve" for e in mem.runtime_events)

    r_deny = client.post(
        "/api/v1/approvals/mis-reject/resolve",
        headers=AUTH_HEADER,
        json={"action": "deny", "source": "mission"},
    )
    assert r_deny.status_code == 200
    assert mem.missions["mis-reject"]["status"] == "REJECTED"
    assert any(e["kind"] == "NODE_REJECTED" and e["target"] == "mis-reject" for e in mem.runtime_events)

    r_exp = client.post(
        "/api/v1/approvals/mis-exp/resolve",
        headers=AUTH_HEADER,
        json={"action": "approve", "source": "mission"},
    )
    assert r_exp.status_code == 409

    # Missing / invalid
    assert client.post("/api/v1/approvals/missing-id/resolve", headers=AUTH_HEADER, json={"action": "approve"}).status_code == 404
    assert client.post("/api/v1/approvals/..bad/resolve", headers=AUTH_HEADER, json={"action": "approve"}).status_code == 400
    assert client.post("/api/v1/approvals/mis-approve/resolve", headers=AUTH_HEADER, json={"action": "yolo"}).status_code == 422


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def test_runs_list_detail_cancel_retry(env):
    client, mem = env["client"], env["mem"]
    now = datetime.now(timezone.utc).isoformat()
    mem.missions["run-active"] = {
        "mission_id": "run-active",
        "goal": "Index documentation",
        "status": "ACTIVE",
        "assigned_worker": "worker-1",
        "metadata_json": json.dumps({"stdout": "step 1 ok\nstep 2 running", "diff": "--- a/x\n+++ b/x\n-1\n+2\n"}),
        "created_at": now,
        "updated_at": now,
    }
    mem.missions["run-done"] = {
        "mission_id": "run-done",
        "goal": "Completed check",
        "status": "DONE",
        "metadata_json": "{}",
        "created_at": now,
        "updated_at": now,
    }
    mem.add_runtime_event({"event_type": "INFO", "target": "run-active", "message": "started indexing"})

    all_res = client.get("/api/v1/runs", headers=AUTH_HEADER)
    assert all_res.status_code == 200
    assert all_res.json()["total"] == 2

    filt_res = client.get("/api/v1/runs?status=DONE", headers=AUTH_HEADER)
    assert filt_res.status_code == 200
    assert [r["id"] for r in filt_res.json()["runs"]] == ["run-done"]

    detail = client.get("/api/v1/runs/run-active", headers=AUTH_HEADER)
    assert detail.status_code == 200
    d_json = detail.json()
    assert "step 2 running" in d_json["stdout_tail"]
    assert d_json["diff"] and "+2" in d_json["diff"]
    assert any(e["target"] == "run-active" for e in d_json["timeline"])

    assert client.get("/api/v1/runs/nonexistent", headers=AUTH_HEADER).status_code == 404

    # Cancel active run, reject cancelling done run
    assert client.post("/api/v1/runs/run-done/cancel", headers=AUTH_HEADER).status_code == 409
    c_res = client.post("/api/v1/runs/run-active/cancel", headers=AUTH_HEADER)
    assert c_res.status_code == 200
    assert c_res.json()["run"]["status"] == "CANCELLED"

    # Retry cancelled run, reject retrying done run
    assert client.post("/api/v1/runs/run-done/retry", headers=AUTH_HEADER).status_code == 409
    r_res = client.post("/api/v1/runs/run-active/retry", headers=AUTH_HEADER)
    assert r_res.status_code == 200
    assert r_res.json()["run"]["status"] == "PENDING"
    assert client.post("/api/v1/runs/unknown-run/retry", headers=AUTH_HEADER).status_code == 404


# ---------------------------------------------------------------------------
# Vault (CRUD, search, conflict safety, excluded-dir & traversal blocking)
# ---------------------------------------------------------------------------


def test_vault_crud_conflict_search_and_security(env):
    client, vault = env["client"], env["vault"]
    vault_root = vault.get_vault_path()

    # Seed excluded dot-dir markdown files that must NEVER leak.
    for hidden_dir in (".obsidian", ".trash", ".git"):
        d = vault_root / hidden_dir
        d.mkdir(parents=True, exist_ok=True)
        (d / f"secret_{hidden_dir.strip('.')}.md").write_text(
            "---\nid: secret_leak\ntags:\n  - hidden\n---\nDO NOT LEAK\n",
            encoding="utf-8",
        )
    # Seed a plain Obsidian note without YAML frontmatter.
    (vault_root / "Scratchpad.md").write_text("# Scratchpad\nQuick human note.\n", encoding="utf-8")

    # Create note with secrets in content, tags, and metadata.
    created = client.post(
        "/api/v1/vault/notes",
        headers=AUTH_HEADER,
        json={
            "title": "Runbook Alpha",
            "category": "facts",
            "tags": ["ops", "sk-1234567890abcdef123456"],
            "content": "Restart worker safely. token=ghp_123456789012345678901234567890",
            "metadata": {"note": "key sk-proj-abcdef1234567890"},
        },
    )
    assert created.status_code == 201
    c_body = created.json()
    note_id = c_body["id"]
    etag_v1 = c_body["etag"]
    assert "ghp_123456789012345678901234567890" not in c_body["content"]
    assert "sk-1234567890abcdef123456" not in " ".join(c_body["tags"])
    assert "sk-proj-abcdef1234567890" not in str(c_body["metadata"])

    # List notes — excluded dirs must not leak, plain Scratchpad is present.
    listed = client.get("/api/v1/vault/notes", headers=AUTH_HEADER)
    assert listed.status_code == 200
    ids = {n["id"] for n in listed.json()["notes"]}
    assert note_id in ids
    assert "Scratchpad" in ids
    assert "secret_leak" not in ids
    assert not any("secret_" in i for i in ids)

    # Vault health excludes dot-dirs
    health = client.get("/api/v1/vault/health", headers=AUTH_HEADER)
    assert health.status_code == 200
    assert health.json()["total_notes"] == 2
    assert health.json()["status"] == "healthy"

    # Direct read of excluded note returns 404
    assert client.get("/api/v1/vault/notes/secret_obsidian", headers=AUTH_HEADER).status_code == 404
    assert client.get("/api/v1/vault/notes/secret_leak", headers=AUTH_HEADER).status_code == 404

    # Store-level direct check
    assert vault.read_memory_note("secret_obsidian") is None
    assert all(n.id != "secret_leak" for n in vault.list_all_notes())

    # Traversal and excluded category blocking
    assert client.get("/api/v1/vault/notes/..escape", headers=AUTH_HEADER).status_code == 400
    assert client.get("/api/v1/vault/notes/.obsidian", headers=AUTH_HEADER).status_code == 400
    assert (
        client.post(
            "/api/v1/vault/notes",
            headers=AUTH_HEADER,
            json={"content": "hi", "category": ".obsidian"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/vault/notes",
            headers=AUTH_HEADER,
            json={"content": "hi", "category": "../outside"},
        ).status_code
        == 400
    )

    # Search is fast lexical by default and excludes dot-dirs
    search = client.get("/api/v1/vault/search?q=runbook", headers=AUTH_HEADER)
    assert search.status_code == 200
    s_body = search.json()
    assert s_body["mode"] == "lexical"
    assert any(n["id"] == note_id for n in s_body["results"])
    assert client.get("/api/v1/vault/search?q=DO+NOT+LEAK", headers=AUTH_HEADER).json()["results"] == []

    # Conflict-safe update
    upd = client.put(
        f"/api/v1/vault/notes/{note_id}",
        headers=AUTH_HEADER,
        json={"content": "Updated runbook content", "expected_etag": etag_v1},
    )
    assert upd.status_code == 200
    etag_v2 = upd.json()["etag"]
    assert etag_v2 != etag_v1

    conflict = client.put(
        f"/api/v1/vault/notes/{note_id}",
        headers=AUTH_HEADER,
        json={"content": "Stale overwrite", "expected_etag": etag_v1},
    )
    assert conflict.status_code == 409

    # Plain note update works without crashing
    plain_upd = client.put(
        "/api/v1/vault/notes/Scratchpad",
        headers=AUTH_HEADER,
        json={"content": "# Scratchpad\nUpdated plain note."},
    )
    assert plain_upd.status_code == 200
    assert "Updated plain note" in plain_upd.json()["content"]

    # Delete
    assert client.delete(f"/api/v1/vault/notes/{note_id}", headers=AUTH_HEADER).status_code == 200
    assert client.delete(f"/api/v1/vault/notes/{note_id}", headers=AUTH_HEADER).status_code == 404


# ---------------------------------------------------------------------------
# Schedule (reminders, cron jobs, pause/resume, snooze, run, delete)
# ---------------------------------------------------------------------------


def test_schedule_full_lifecycle(env, monkeypatch):
    client, mem, sched = env["client"], env["mem"], env["sched"]

    # Create reminder with natural language time
    rem_res = client.post(
        "/api/v1/schedule",
        headers=AUTH_HEADER,
        json={"kind": "reminder", "goal": "Check backups", "when": "in 45m"},
    )
    assert rem_res.status_code == 201
    rem = rem_res.json()
    assert rem["kind"] == "reminder"
    assert rem["one_shot"] is True
    rem_id = rem["id"]

    # Create cron job
    cron_res = client.post(
        "/api/v1/schedule",
        headers=AUTH_HEADER,
        json={"kind": "cron", "goal": "Morning health check", "schedule_expr": "0 9 * * *", "research": True},
    )
    assert cron_res.status_code == 201
    cron = cron_res.json()
    assert cron["kind"] == "cron"
    assert cron["research"] is True
    cron_id = cron["id"]

    # Validation failures
    assert (
        client.post(
            "/api/v1/schedule",
            headers=AUTH_HEADER,
            json={"kind": "reminder", "goal": "Bad time", "when": "not a real time xyz"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/schedule",
            headers=AUTH_HEADER,
            json={"kind": "cron", "goal": "Bad expr", "schedule_expr": "hourly-ish"},
        ).status_code
        == 400
    )

    # GET unified schedule
    sched_res = client.get("/api/v1/schedule", headers=AUTH_HEADER)
    assert sched_res.status_code == 200
    s_data = sched_res.json()
    assert len(s_data["reminders"]) == 1
    assert len(s_data["jobs"]) == 1
    assert s_data["briefings"]["due_kinds"] == ["morning"]

    # PATCH update
    patch_res = client.patch(
        f"/api/v1/schedule/{cron_id}",
        headers=AUTH_HEADER,
        json={"goal": "Updated health check", "schedule_expr": "every 2h"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["goal"] == "Updated health check"
    assert patch_res.json()["schedule_expr"] == "every 2h"

    # Pause & resume
    p_res = client.post(f"/api/v1/schedule/{cron_id}/pause", headers=AUTH_HEADER)
    assert p_res.status_code == 200
    assert p_res.json()["item"]["paused"] is True

    res_res = client.post(f"/api/v1/schedule/{cron_id}/resume", headers=AUTH_HEADER)
    assert res_res.status_code == 200
    assert res_res.json()["item"]["paused"] is False

    # Snooze reminder works; snoozing recurring cron returns 409
    snz_rem = client.post(
        f"/api/v1/schedule/{rem_id}/snooze",
        headers=AUTH_HEADER,
        json={"minutes": 30},
    )
    assert snz_rem.status_code == 200
    assert snz_rem.json()["kind"] == "scheduler_job"

    assert (
        client.post(
            f"/api/v1/schedule/{cron_id}/snooze",
            headers=AUTH_HEADER,
            json={"minutes": 30},
        ).status_code
        == 409
    )

    # Snooze non-scheduler task works too
    mem.create_task({"task_id": "TASK-1", "title": "Follow up", "owner": "operator", "status": "open"})
    snz_task = client.post(
        "/api/v1/schedule/TASK-1/snooze",
        headers=AUTH_HEADER,
        json={"minutes": 60, "reason": "Later"},
    )
    assert snz_task.status_code == 200
    assert snz_task.json()["kind"] == "task"
    assert mem.tasks["TASK-1"]["status"] == "snoozed"

    # Run reminder now
    run_rem = client.post(f"/api/v1/schedule/{rem_id}/run", headers=AUTH_HEADER)
    assert run_rem.status_code == 200
    assert run_rem.json()["status"] == "fired"

    # Run cron job now (stub _execute_job so no LLM runs)
    called = []

    async def fake_exec(job_id: str, goal: str, run_id: str, trace_id: str) -> None:
        called.append((job_id, goal, run_id))
        await asyncio.sleep(0)
        sched._running_jobs.discard(job_id)

    monkeypatch.setattr(sched, "_execute_job", fake_exec)
    run_cron = client.post(f"/api/v1/schedule/{cron_id}/run", headers=AUTH_HEADER)
    assert run_cron.status_code == 200
    assert run_cron.json()["status"] == "started"

    # Missing IDs return 404
    assert client.post("/api/v1/schedule/JOB-MISSING/pause", headers=AUTH_HEADER).status_code == 404
    assert client.post("/api/v1/schedule/JOB-MISSING/run", headers=AUTH_HEADER).status_code == 404
    assert client.post("/api/v1/schedule/JOB-MISSING/snooze", headers=AUTH_HEADER, json={"minutes": 15}).status_code == 404

    # Delete & confirm repeat delete / pause / resume are 404
    assert client.delete(f"/api/v1/schedule/{rem_id}", headers=AUTH_HEADER).status_code == 200
    assert client.delete(f"/api/v1/schedule/{rem_id}", headers=AUTH_HEADER).status_code == 404
    assert client.post(f"/api/v1/schedule/{rem_id}/pause", headers=AUTH_HEADER).status_code == 404
    assert client.post(f"/api/v1/schedule/{rem_id}/resume", headers=AUTH_HEADER).status_code == 404
    # Running archived job returns 409
    assert client.post(f"/api/v1/schedule/{rem_id}/run", headers=AUTH_HEADER).status_code == 409


# ---------------------------------------------------------------------------
# Regression tests for review findings + real LanceDB AJAMemory integration
# ---------------------------------------------------------------------------


def test_vault_dot_ancestor_spaces_weak_etag_and_duplicate_id(env, tmp_path, monkeypatch):
    client = env["client"]
    dot_parent = tmp_path / ".aja"
    vault_dir = dot_parent / "vault"
    vault_dir.mkdir(parents=True)

    monkeypatch.chdir(dot_parent)
    rel_store = ObsidianVaultStore(vault_path="vault")
    note_id = rel_store.record_memory("Important note under dot ancestor", tags=["ops"], category="facts")

    # Store-level and API-level must NOT falsely exclude notes when an ancestor dir starts with '.'
    assert len(rel_store.list_all_notes()) == 1
    assert rel_store.vault_health()["total_notes"] == 1
    assert not rel_store._is_excluded_path(rel_store.get_vault_path() / "facts" / f"{note_id}.md")

    bridge.app.state.vault_store = rel_store
    listed = client.get("/api/v1/vault/notes", headers=AUTH_HEADER)
    assert listed.status_code == 200
    assert any(n["id"] == note_id for n in listed.json()["notes"])

    # Note with spaces in filename: list, get, update (plain note stays plain), delete
    (rel_store.get_vault_path() / "Meeting Notes.md").write_text("# Meeting Notes\nInitial body.\n", encoding="utf-8")
    r_space_get = client.get("/api/v1/vault/notes/Meeting%20Notes", headers=AUTH_HEADER)
    assert r_space_get.status_code == 200
    assert r_space_get.json()["id"] == "Meeting Notes"
    space_etag = r_space_get.json()["etag"]

    r_space_put = client.put(
        "/api/v1/vault/notes/Meeting%20Notes",
        headers={**AUTH_HEADER, "If-Match": f'W/"{space_etag}"'},
        json={"content": "# Meeting Notes\nUpdated plain body."},
    )
    assert r_space_put.status_code == 200
    assert r_space_put.json()["has_frontmatter"] is False
    assert "Updated plain body." in r_space_put.json()["content"]

    # Weak ETag conflict returns 409
    r_space_stale = client.put(
        "/api/v1/vault/notes/Meeting%20Notes",
        headers={**AUTH_HEADER, "If-Match": f'W/"{space_etag}"'},
        json={"content": "Stale overwrite"},
    )
    assert r_space_stale.status_code == 409

    # Delete note with spaces works
    assert client.delete("/api/v1/vault/notes/Meeting%20Notes", headers=AUTH_HEADER).status_code == 200
    assert client.get("/api/v1/vault/notes/Meeting%20Notes", headers=AUTH_HEADER).status_code == 404

    # Duplicate explicit note_id returns 409 instead of clobbering
    dup1 = client.post("/api/v1/vault/notes", headers=AUTH_HEADER, json={"note_id": "unique-id-1", "content": "Keep me"})
    assert dup1.status_code == 201
    dup2 = client.post("/api/v1/vault/notes", headers=AUTH_HEADER, json={"note_id": "unique-id-1", "content": "Overwrite!"})
    assert dup2.status_code == 409
    assert client.get("/api/v1/vault/notes/unique-id-1", headers=AUTH_HEADER).json()["content"] == "Keep me"


def test_schedule_strict_validation_snooze_and_mission_deny_note(env):
    client, mem = env["client"], env["mem"]

    # Invalid cron & zero interval expressions must be rejected with 400
    for bad_expr in ("foo bar baz qux quux", "99 99 99 99 99", "0-99 * * * *", "*/0 * * * *", "every 0s"):
        res = client.post(
            "/api/v1/schedule",
            headers=AUTH_HEADER,
            json={"kind": "cron", "goal": "Bad job", "schedule_expr": bad_expr},
        )
        assert res.status_code == 400, f"Expected 400 for {bad_expr!r}, got {res.status_code}"

    # Valid complex cron is accepted
    ok_cron = client.post(
        "/api/v1/schedule",
        headers=AUTH_HEADER,
        json={"kind": "cron", "goal": "Valid cron", "schedule_expr": "*/15 9-17 * * 1-5"},
    )
    assert ok_cron.status_code == 201

    # Archived reminder snooze returns 404 (not 409)
    rem = client.post(
        "/api/v1/schedule",
        headers=AUTH_HEADER,
        json={"kind": "reminder", "goal": "Stand up", "when": "in 20m"},
    ).json()
    run_res = client.post(f"/api/v1/schedule/{rem['id']}/run", headers=AUTH_HEADER)
    assert run_res.status_code == 200
    sched_after_run = client.get("/api/v1/schedule", headers=AUTH_HEADER).json()
    fired_item = next(r for r in sched_after_run["reminders"] if r["id"] == rem["id"])
    assert fired_item["last_run"] is not None

    assert client.delete(f"/api/v1/schedule/{rem['id']}", headers=AUTH_HEADER).status_code == 200
    assert (
        client.post(f"/api/v1/schedule/{rem['id']}/snooze", headers=AUTH_HEADER, json={"minutes": 15}).status_code
        == 404
    )

    # Archived task snooze returns 409 (must not resurrect)
    mem.create_task({"task_id": "TASK-ARCH", "title": "Archived task", "owner": "operator", "status": "archived"})
    assert (
        client.post("/api/v1/schedule/TASK-ARCH/snooze", headers=AUTH_HEADER, json={"minutes": 15}).status_code
        == 409
    )
    assert mem.tasks["TASK-ARCH"]["status"] == "archived"

    # Task snooze resolves NL time to ISO datetime and omits embedding vector
    mem.create_task({"task_id": "TASK-NL", "title": "Check logs", "owner": "operator", "status": "open"})
    mem.tasks["TASK-NL"]["vector"] = [0.1] * 384
    snz_res = client.post(
        "/api/v1/schedule/TASK-NL/snooze",
        headers=AUTH_HEADER,
        json={"until": "tomorrow 9am"},
    )
    assert snz_res.status_code == 200
    task_out = snz_res.json()["task"]
    assert "vector" not in task_out
    assert task_out["due_date"] != "tomorrow 9am"
    assert "T09:00:00" in task_out["due_date"]

    # Mission deny persists operator note; expired mission appears under ?status=expired
    now_iso = datetime.now(timezone.utc).isoformat()
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    mem.missions["mis-note"] = {
        "mission_id": "mis-note",
        "goal": "Risky mission",
        "status": "AWAITING_APPROVAL",
        "metadata_json": "{}",
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    mem.missions["mis-past"] = {
        "mission_id": "mis-past",
        "goal": "Expired mission",
        "status": "AWAITING_APPROVAL",
        "metadata_json": json.dumps({"approval_expires_at": past_iso}),
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    deny_res = client.post(
        "/api/v1/approvals/mis-note/resolve",
        headers=AUTH_HEADER,
        json={"action": "deny", "source": "mission", "note": "Too risky right now"},
    )
    assert deny_res.status_code == 200
    assert "Too risky right now" in mem.missions["mis-note"]["result_summary"]

    exp_list = client.get("/api/v1/approvals?status=expired", headers=AUTH_HEADER)
    assert exp_list.status_code == 200
    assert any(a["id"] == "mis-past" for a in exp_list.json()["approvals"])


def test_phase2_real_lancedb_integration(tmp_path, monkeypatch):
    """Exercise Phase 2 endpoints against a real SQLite-backed AJAMemory."""
    monkeypatch.setattr("aja.runtime.mission_journal.DATA_DIR", tmp_path)
    monkeypatch.setattr("aja.runtime.scheduler_journal.DATA_DIR", tmp_path)
    monkeypatch.setattr(secretary_mod, "_embedded_vector", lambda text, meta: [0.0] * 384)
    real_mem = secretary_mod.AJAMemory(db_path=str(tmp_path / "aja.db"))
    real_vault = ObsidianVaultStore(vault_path=tmp_path / "real_vault")
    real_sched = CronScheduler(store=real_mem, event_sink=_FakeEventSink(real_mem))

    monkeypatch.setattr(bridge, "API_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("AJA_BRIDGE_BACKGROUND_DISABLED", "1")
    monkeypatch.setenv("AJA_COOKIE_SECURE", "0")
    monkeypatch.setenv("AJA_AUTH_MODE", "token")
    monkeypatch.setattr(
        bridge,
        "_cf_verifier",
        aja_auth.CloudflareAccessVerifier(team_domain="", audience=""),
    )
    monkeypatch.setattr(secretary_mod, "get_aja_memory", lambda: real_mem)
    monkeypatch.setattr(bridge, "get_aja_memory", lambda: real_mem)

    async def allow_guard(cmd: str) -> Dict[str, Any]:
        return {"decision": "ALLOW", "level": "LOW", "reasons": []}

    async def fake_shell(cmd: str) -> Dict[str, Any]:
        return {"ok": True, "code": 0, "output": f"ran {cmd}"}

    monkeypatch.setattr(bridge, "run_file_guardian_check", allow_guard)
    monkeypatch.setattr(bridge, "run_shell_command", fake_shell)

    now_iso = datetime.now(timezone.utc).isoformat()
    future_iso = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    real_mem.create_approval(
        {
            "approval_id": "real-appr-1",
            "command": "echo real-lancedb",
            "status": "pending",
            "risk_level": "low",
            "requester_source": "pwa",
            "expires_at": future_iso,
        }
    )
    real_mem.db.executemany(
        "INSERT INTO aja_missions (mission_id, goal, status, priority, assigned_worker, result_summary, metadata_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                f"M-{i:02d}",
                f"Real mission {i}",
                "AWAITING_APPROVAL" if i == 0 else "ACTIVE",
                i,
                "worker-real",
                "",
                json.dumps({"approval_expires_at": future_iso}),
                now_iso,
                now_iso,
            )
            for i in range(12)
        ],
    )

    bridge.app.state.vault_store = real_vault
    bridge.app.state.scheduler = real_sched
    try:
        with TestClient(bridge.app) as client:
            appr = client.get("/api/v1/approvals", headers=AUTH_HEADER)
            assert appr.status_code == 200
            assert appr.json()["pending_count"] == 2

            res_shell = client.post(
                "/api/v1/approvals/real-appr-1/resolve",
                headers=AUTH_HEADER,
                json={"action": "approve", "source": "shell"},
            )
            assert res_shell.status_code == 200
            assert real_mem.get_approval("real-appr-1")["status"] == "resolved"

            runs = client.get("/api/v1/runs", headers=AUTH_HEADER)
            assert runs.status_code == 200
            assert runs.json()["total"] == 12

            cancel = client.post("/api/v1/runs/M-01/cancel", headers=AUTH_HEADER)
            assert cancel.status_code == 200
            assert real_mem.get_mission("M-01")["status"] == "CANCELLED"

            retry = client.post("/api/v1/runs/M-01/retry", headers=AUTH_HEADER)
            assert retry.status_code == 200
            assert real_mem.get_mission("M-01")["status"] == "PENDING"

            rem = client.post(
                "/api/v1/schedule",
                headers=AUTH_HEADER,
                json={"kind": "reminder", "goal": "Real LanceDB reminder", "when": "in 30m"},
            )
            assert rem.status_code == 201
            sched_list = client.get("/api/v1/schedule", headers=AUTH_HEADER)
            assert sched_list.status_code == 200
            assert len(sched_list.json()["reminders"]) == 1
    finally:
        bridge.app.state.vault_store = None
        bridge.app.state.scheduler = None


def test_runs_sanitize_non_finite_floats_from_metadata_json(env):
    mem = env["mem"]
    client = env["client"]
    mem.missions["M-INF"] = {
        "mission_id": "M-INF",
        "goal": "Goal with inf deadline",
        "status": "DONE",
        "priority": 1,
        "workspace": "",
        "created_at": "2026-12-31T00:00:00+00:00",
        "updated_at": "2026-12-31T00:01:00+00:00",
        "metadata_json": '{"deadline": Infinity, "score": NaN, "nested": [-Infinity, 1.5]}',
    }

    res = client.get("/api/v1/runs", headers=AUTH_HEADER)
    assert res.status_code == 200
    run = next(r for r in res.json()["runs"] if r["id"] == "M-INF")
    assert run["metadata"]["deadline"] is None
    assert run["metadata"]["score"] is None
    assert run["metadata"]["nested"] == [None, 1.5]

    detail = client.get("/api/v1/runs/M-INF", headers=AUTH_HEADER)
    assert detail.status_code == 200
    assert detail.json()["metadata"]["deadline"] is None
