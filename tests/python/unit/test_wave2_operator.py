"""Wave 2 operator regression tests: scheduler leak fix, workflow wiring,
Telegram persistence/streaming, VisionBridge payload, webhook deprecation,
run_direct_loop settings wiring, and optional packaging extras."""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# 1. CronScheduler _running_jobs leak fix & workflow dispatch
# ---------------------------------------------------------------------------


class _InMemoryTaskStore:
    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self._seq = 0

    def create_task(self, data: dict) -> dict:
        tid = data.get("task_id") or f"JOB-{self._seq}"
        self._seq += 1
        rec = {
            "task_id": tid,
            "title": data.get("title", ""),
            "context": data.get("context", ""),
            "owner": data.get("owner", "scheduler"),
            "status": data.get("status", "scheduled"),
            "metadata_json": json.dumps(data.get("metadata", {})),
        }
        self.tasks[tid] = rec
        return dict(rec)

    def get_task(self, task_id: str) -> dict | None:
        rec = self.tasks.get(task_id)
        return dict(rec) if rec else None

    def update_task(self, task_id: str, updates: dict) -> None:
        if task_id in self.tasks:
            self.tasks[task_id].update(updates)

    def list_tasks(self, status=None, statuses=None, limit=100):
        allowed = set(statuses or ([status] if status else []))
        rows = [
            dict(t)
            for t in self.tasks.values()
            if not allowed or t.get("status") in allowed
        ]
        return rows[:limit]


class _RecordingSink:
    def __init__(self):
        self.events: list[dict] = []

    def emit(self, payload: dict) -> None:
        self.events.append(payload)


def test_briefing_job_clears_running_jobs_and_allows_second_run(monkeypatch):
    from aja.scheduler.cron_scheduler import CronScheduler

    store = _InMemoryTaskStore()
    sink = _RecordingSink()
    sched = CronScheduler(store=store, event_sink=sink)
    job = sched.add_job("Daily briefing", "0 7 * * *", briefing=True, slot="morning")
    job_id = job["task_id"]

    calls = {"n": 0}

    def fake_send_briefing():
        calls["n"] += 1
        return "briefing text"

    monkeypatch.setattr("aja.assistant.briefing.send_briefing", fake_send_briefing)

    async def scenario():
        sched._running_jobs.add(job_id)
        sched._execution_tasks[job_id] = MagicMock()
        await sched._execute_job(job_id, "Daily briefing", "run-1", "trace-1")
        assert job_id not in sched._running_jobs
        assert job_id not in sched._execution_tasks

        # Simulate a second tick: must execute instead of hitting overlap skip.
        sched._running_jobs.add(job_id)
        await sched._execute_job(job_id, "Daily briefing", "run-2", "trace-2")
        assert job_id not in sched._running_jobs

    asyncio.run(scenario())
    assert calls["n"] == 2
    assert not any(e["event_type"] == "SCHEDULER_JOB_SKIPPED_OVERLAP" for e in sink.events)


def test_briefing_job_error_still_clears_running_jobs(monkeypatch):
    from aja.scheduler.cron_scheduler import CronScheduler

    store = _InMemoryTaskStore()
    sink = _RecordingSink()
    sched = CronScheduler(store=store, event_sink=sink)
    job = sched.add_job("Daily briefing", "0 7 * * *", briefing=True, slot="evening")
    job_id = job["task_id"]

    def failing_briefing():
        raise RuntimeError("boom")

    monkeypatch.setattr("aja.assistant.briefing.send_briefing", failing_briefing)

    async def scenario():
        sched._running_jobs.add(job_id)
        await sched._execute_job(job_id, "Daily briefing", "run-1", "trace-1")

    asyncio.run(scenario())
    assert job_id not in sched._running_jobs
    assert any(e["event_type"] == "SCHEDULER_JOB_ERROR" for e in sink.events)


def test_workflow_job_dispatches_and_clears_running_jobs(monkeypatch, tmp_path):
    from aja.scheduler.cron_scheduler import CronScheduler
    import aja.config as config_mod

    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "ping.py").write_text(
        """
from aja.automation.workflow import Workflow

class PingWorkflow(Workflow):
    name = "ping_wf"
    description = "Test ping"
    schedule = "0 8 * * *"

    async def run(self, ctx):
        await ctx.deliver("pong-from-wf")
        return "ok"
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        "aja.llm.resolve_active_model_string", lambda *a, **kw: "openai:gpt-4o-mini"
    )
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: MagicMock())

    delivered: list[str] = []
    store = _InMemoryTaskStore()
    sink = _RecordingSink()
    sched = CronScheduler(
        store=store,
        event_sink=sink,
        deliver_fn=lambda text: delivered.append(text),
    )
    job = sched.add_job("[workflow] ping_wf", "0 8 * * *", workflow_name="ping_wf")
    job_id = job["task_id"]

    async def scenario():
        sched._running_jobs.add(job_id)
        await sched._execute_job(job_id, "[workflow] ping_wf", "run-1", "trace-1")

    asyncio.run(scenario())
    assert job_id not in sched._running_jobs
    assert "pong-from-wf" in delivered
    assert any(e["event_type"] == "SCHEDULER_JOB_SUCCESS" for e in sink.events)


def test_missing_workflow_logs_error_and_clears_running_jobs(monkeypatch, tmp_path):
    from aja.scheduler.cron_scheduler import CronScheduler
    import aja.config as config_mod

    (tmp_path / "workflows").mkdir()
    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)

    store = _InMemoryTaskStore()
    sink = _RecordingSink()
    sched = CronScheduler(store=store, event_sink=sink)
    job = sched.add_job("[workflow] ghost", "0 8 * * *", workflow_name="ghost")
    job_id = job["task_id"]

    async def scenario():
        sched._running_jobs.add(job_id)
        await sched._execute_job(job_id, "[workflow] ghost", "run-1", "trace-1")

    asyncio.run(scenario())
    assert job_id not in sched._running_jobs
    assert any(e["event_type"] == "SCHEDULER_JOB_ERROR" for e in sink.events)


# ---------------------------------------------------------------------------
# 2. serve.py idempotent workflow registration
# ---------------------------------------------------------------------------


def test_serve_workflow_registration_is_idempotent(monkeypatch, tmp_path):
    import aja.config as config_mod
    import aja.runtime.serve as serve_mod

    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "daily.py").write_text(
        """
from aja.automation.workflow import Workflow

class DailyWorkflow(Workflow):
    name = "daily_report"
    description = "Daily summary"
    schedule = "0 9 * * *"

    async def run(self, ctx):
        return "done"
""",
        encoding="utf-8",
    )

    store = _InMemoryTaskStore()
    created_jobs: list[dict] = []

    class FakeScheduler:
        def __init__(self, *a, **kw):
            self.store = store

        def add_job(self, goal, schedule_expr=None, **meta_kwargs):
            job = store.create_task(
                {
                    "context": goal,
                    "owner": "scheduler",
                    "status": "scheduled",
                    "metadata": {"schedule_expr": schedule_expr, **meta_kwargs},
                }
            )
            created_jobs.append(job)
            return job

        def start(self):
            return None

        async def stop_async(self):
            return None

    async def fast_gateway():
        await asyncio.sleep(3600)

    async def fast_autonomy(stop_event):
        await stop_event.wait()

    import uvicorn

    class FakeUvicornServer:
        def __init__(self, config):
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    import aja.assistant as assistant_pkg

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(serve_mod, "CronScheduler", FakeScheduler)
    monkeypatch.setattr(serve_mod, "run_gateway", fast_gateway)
    monkeypatch.setattr(serve_mod, "main_loop", fast_autonomy)
    monkeypatch.setattr(uvicorn, "Server", FakeUvicornServer)
    monkeypatch.setattr(assistant_pkg, "register_briefing_jobs", lambda *a, **kw: [])

    async def run_once():
        ev = asyncio.Event()
        ev.set()
        await asyncio.wait_for(serve_mod.serve(ev), timeout=5.0)

    # First boot registers once; second boot must not duplicate.
    asyncio.run(run_once())
    asyncio.run(run_once())
    assert len(created_jobs) == 1


# ---------------------------------------------------------------------------
# 3. WorkflowContext.tool() & deliver()
# ---------------------------------------------------------------------------


def test_workflow_context_tool_prefers_execute_async_and_falls_back():
    from aja.automation.context import WorkflowContext

    async_tools = SimpleNamespace(
        execute_async=AsyncMock(return_value="async-ok"),
        execute=MagicMock(return_value="sync-nope"),
    )
    ctx_async = WorkflowContext(tools_registry=async_tools)
    res_async = asyncio.run(ctx_async.tool("echo", msg="hi"))
    assert res_async == "async-ok"
    async_tools.execute_async.assert_awaited_once_with("echo", {"msg": "hi"})
    async_tools.execute.assert_not_called()

    sync_tools = SimpleNamespace(execute=MagicMock(return_value=123))
    ctx_sync = WorkflowContext(tools_registry=sync_tools)
    res_sync = asyncio.run(ctx_sync.tool("calc", x=1))
    assert res_sync == "123"
    sync_tools.execute.assert_called_once_with("calc", {"x": 1})


def test_workflow_context_deliver_invokes_sync_and_async_fn(monkeypatch):
    from aja.automation.context import WorkflowContext
    from aja.runtime.event_bus import bus, EVENTS

    published = []
    monkeypatch.setattr(bus, "publish", lambda ev, payload: published.append((ev, payload)))

    sync_seen = []
    ctx1 = WorkflowContext(deliver_fn=lambda text: sync_seen.append(text))
    asyncio.run(ctx1.deliver("hello sync"))
    assert sync_seen == ["hello sync"]

    async_seen = []

    async def async_deliver(text):
        async_seen.append(text)

    ctx2 = WorkflowContext(deliver_fn=async_deliver)
    asyncio.run(ctx2.deliver("hello async"))
    assert async_seen == ["hello async"]

    assert len(published) == 2
    assert published[0][0] == EVENTS["MISSION_COMPLETED"]
    assert published[1][1] == {"message": "hello async"}


# ---------------------------------------------------------------------------
# 4. Telegram FileSessionStore seeding, model switch refresh & no duplication
# ---------------------------------------------------------------------------


def test_orchestrator_conversation_core_uses_seeded_file_store_and_refreshes_model(
    monkeypatch, tmp_path
):
    import aja.config as config_mod
    from aja.gateway.orchestrator import UnifiedGateway
    from aja.interface.tui_widgets.sessions import FileSessionStore
    from aja.llm import ModelRouter

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)

    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw.vector_memory = MagicMock()
    gw.gateway_state = MagicMock()
    gw.gateway_state.get_session.return_value = {
        "history": [
            {"role": "user", "text": "legacy hello", "time": 1.0},
            {"role": "assistant", "text": "legacy reply", "time": 2.0},
        ]
    }

    router = ModelRouter(default_model="openai:gpt-4o-mini")
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: router)

    core = gw._get_conversation_core()
    assert isinstance(core._sessions, FileSessionStore)
    assert core._loop_overrides.get("settings") is config_mod.CONFIG.swarm_settings

    # First load seeds legacy "text" -> "content"
    loaded = asyncio.run(core._sessions.load("chat-seed"))
    assert loaded["history"] == [
        {"role": "user", "content": "legacy hello", "time": 1.0},
        {"role": "assistant", "content": "legacy reply", "time": 2.0},
    ]

    # Once saved (even empty, e.g. after /clear), legacy history must NOT re-seed.
    asyncio.run(core._sessions.save("chat-seed", {"history": []}))
    reloaded = asyncio.run(core._sessions.load("chat-seed"))
    assert reloaded["history"] == []

    # Switching model refreshes both _model and _gateway._default_model
    gw._explicit_model_id = "google:gemini-2.5-flash"
    gw._get_conversation_core()
    assert core._model == "google:gemini-2.5-flash"
    assert core._gateway._default_model == "google:gemini-2.5-flash"


def test_orchestrator_core_owned_turn_does_not_duplicate_gateway_state_history():
    from aja.gateway.base import MessageEvent, MessageType
    from aja.gateway.orchestrator import UnifiedGateway

    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw._open_gateway_warned = False
    gw._is_telegram_user_authorized = lambda e: True
    gw.gateway_state = MagicMock()
    gw.gateway_state.get_session.return_value = {"history": []}
    gw.telegram_adapter = MagicMock()
    gw.telegram_adapter.send_message = AsyncMock()
    gw.route_intent = AsyncMock(return_value="CHAT")
    gw._chat_via_core = AsyncMock(return_value="hello from core")

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-nodup",
        user_id="42",
        message_type=MessageType.TEXT,
        text="hello there friend",
        message_id="10",
    )
    asyncio.run(gw.handle_gateway_event(event))

    gw._chat_via_core.assert_awaited_once()
    gw.gateway_state.update_session.assert_not_called()


def test_chat_via_core_streams_tool_and_delta_to_status_bubble():
    from aja.core.events import Delta, Error, Final, ToolStarted
    from aja.gateway.base import MessageEvent, MessageType
    from aja.gateway.orchestrator import UnifiedGateway

    class FakeCore:
        async def handle(self, msg):
            yield ToolStarted(name="web_search", args_summary="q='aja'")
            yield Delta(text="Hello ")
            yield Delta(text="world!")
            yield Final(text="Hello world!")

    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._get_conversation_core = lambda: FakeCore()
    bubble = MagicMock()
    bubble.update = AsyncMock()

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-stream",
        user_id="42",
        message_type=MessageType.TEXT,
        text="hi",
    )
    out = asyncio.run(gw._chat_via_core(event, "hi", status_bubble=bubble))
    assert out == "Hello world!"
    updated_texts = [c.args[0] for c in bubble.update.await_args_list]
    assert "🔧 Running web_search…" in updated_texts
    assert "Hello world!" in updated_texts

    class ErrorCore:
        async def handle(self, msg):
            yield Error(code="BOOM", message="provider down")

    gw._get_conversation_core = lambda: ErrorCore()
    err_out = asyncio.run(gw._chat_via_core(event, "hi", status_bubble=bubble))
    assert "provider down" in err_out


# ---------------------------------------------------------------------------
# 5. StatusBubble throttling, RetryAfter backoff, >4096 splitting
# ---------------------------------------------------------------------------


class _FakeRetryAfterError(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"Retry after {retry_after}s")
        self.retry_after = retry_after


def test_status_bubble_throttles_truncates_and_backs_off(monkeypatch):
    import aja.gateway.tg_client as tg_client

    clock = {"now": 100.0}
    monkeypatch.setattr(tg_client.time, "monotonic", lambda: clock["now"])

    edits: list[str] = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=7)

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            if text == "trigger-retry":
                raise _FakeRetryAfterError(5.0)
            edits.append(text)

    async def scenario():
        bubble = tg_client.StatusBubble(Bot(), "42", min_interval_s=0.9)
        await bubble.start()

        # First edit runs immediately, truncated to 4096
        await bubble.update("x" * 5000)
        assert len(edits) == 1
        assert len(edits[0]) == tg_client.TELEGRAM_MESSAGE_LIMIT

        # Edit within throttle window is skipped
        clock["now"] = 100.4
        await bubble.update("too soon")
        assert len(edits) == 1

        # After interval, edit succeeds
        clock["now"] = 101.0
        await bubble.update("second")
        assert edits[-1] == "second"

        # RetryAfter blocks edits until backoff window passes
        clock["now"] = 102.0
        await bubble.update("trigger-retry")
        clock["now"] = 104.0
        await bubble.update("during backoff")
        assert edits[-1] == "second"

        clock["now"] = 107.1
        await bubble.update("after backoff")
        assert edits[-1] == "after backoff"

    asyncio.run(scenario())


def test_status_bubble_finalize_splits_over_4096_and_cleans_on_failure():
    import aja.gateway.tg_client as tg_client

    sent_chunks: list[str] = []
    edits: list[str] = []
    deletes: list[int] = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            if kwargs.get("disable_notification"):
                return SimpleNamespace(message_id=9)
            sent_chunks.append(text)
            return SimpleNamespace(message_id=10 + len(sent_chunks))

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            edits.append(text)

        async def delete_message(self, chat_id, message_id):
            deletes.append(message_id)

    long_text = ("word " * 1200).strip()  # > 5900 chars
    expected = tg_client.split_for_telegram(long_text, tg_client.TELEGRAM_MESSAGE_LIMIT)
    assert len(expected) >= 2

    bubble = tg_client.StatusBubble(Bot(), "42")

    async def scenario():
        await bubble.start()
        delivered = await bubble.finalize(long_text)
        assert delivered is True
        assert edits == [expected[0]]
        assert sent_chunks == expected[1:]
        assert deletes == []

    asyncio.run(scenario())

    # If chunk 0 edit fails permanently, bubble is deleted (no stale working msg).
    fail_deletes: list[int] = []

    class FailEditBot:
        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=12)

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            raise RuntimeError("edit broken")

        async def delete_message(self, chat_id, message_id):
            fail_deletes.append(message_id)

    async def fail_scenario():
        b = tg_client.StatusBubble(FailEditBot(), "42")
        await b.start()
        delivered = await b.finalize("hello")
        assert delivered is False
        assert fail_deletes == [12]

    asyncio.run(fail_scenario())


# ---------------------------------------------------------------------------
# 6. VisionBridge payload & orchestrator wiring
# ---------------------------------------------------------------------------


def test_vision_bridge_chat_fallback_emits_openai_image_url(tmp_path):
    from aja.gateway.vision import VisionBridge

    mock_gw = MagicMock(spec=["chat"])
    mock_gw.chat = AsyncMock(return_value="a cat")

    bridge = VisionBridge(cache_dir=str(tmp_path), gateway=mock_gw)
    out = asyncio.run(bridge.describe_image(b"PNGDATA", ext=".png"))
    assert out == "a cat"

    prompt = mock_gw.chat.await_args.kwargs["prompt"]
    img_block = prompt[0]["content"][1]
    assert img_block["type"] == "image_url"
    assert img_block["image_url"]["url"].startswith("data:image/png;base64,")


def test_unified_gateway_wires_vision_bridge_gateway(monkeypatch):
    from aja.gateway import orchestrator as orch_mod

    sentinel_gw = object()
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: sentinel_gw)
    monkeypatch.setattr(orch_mod, "MemoryTree", MagicMock)
    monkeypatch.setattr(orch_mod, "VectorMemory", MagicMock)
    monkeypatch.setattr(orch_mod, "BatonManager", MagicMock)
    monkeypatch.setattr(orch_mod, "GatewayState", MagicMock)
    monkeypatch.setattr("aja.memory.secretary.get_aja_memory", MagicMock)

    gw = orch_mod.UnifiedGateway()
    assert gw.vision_bridge.gateway is sentinel_gw


# ---------------------------------------------------------------------------
# 7. Legacy /telegram/webhook returns 410 Gone
# ---------------------------------------------------------------------------


def test_telegram_webhook_returns_410_gone():
    from fastapi.testclient import TestClient
    from aja.api.bridge import app

    client = TestClient(app)
    resp = client.post("/telegram/webhook", json={"update_id": 1})
    assert resp.status_code == 410
    assert "Deprecated" in resp.json().get("detail", "")


# ---------------------------------------------------------------------------
# 8. run_direct_loop() callers pass settings= while keeping conversation.py pure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "libs/aja-core/aja/orchestration/swarm.py",
        "libs/aja-core/aja/acp/server.py",
        "libs/aja-core/aja/gateway/remote_control.py",
        "libs/aja-core/aja/cli/commands/run.py",
        "libs/aja-core/aja/orchestration/roles.py",
    ],
)
def test_non_pure_run_direct_loop_callers_pass_settings(rel_path):
    source = (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_direct_loop"
    ]
    assert calls, f"no run_direct_loop() call found in {rel_path}"
    for call in calls:
        kw_names = {kw.arg for kw in call.keywords if kw.arg}
        assert "settings" in kw_names, f"{rel_path}:{call.lineno} missing settings="


def test_conversation_py_stays_module_level_pure():
    source = (PROJECT_ROOT / "libs/aja-core/aja/core/conversation.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("aja.config")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("aja.config")


# ---------------------------------------------------------------------------
# 9. Optional [calendar] and [watcher] packaging extras
# ---------------------------------------------------------------------------


def test_pyproject_optional_calendar_and_watcher_extras():
    data = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    extras = data["project"]["optional-dependencies"]

    assert not any(d.startswith("google-api-python-client") for d in deps)
    assert not any(d.startswith("google-auth-oauthlib") for d in deps)
    assert not any(d.startswith("watchdog") for d in deps)

    assert "calendar" in extras
    assert any(d.startswith("google-api-python-client") for d in extras["calendar"])
    assert any(d.startswith("google-auth-oauthlib") for d in extras["calendar"])

    assert "watcher" in extras
    assert any(d.startswith("watchdog") for d in extras["watcher"])

    assert not any("google-" in d or "watchdog" in d for d in extras["vps"])
    all_spec = " ".join(extras["all"])
    assert "calendar" in all_spec
    assert "watcher" in all_spec


def test_calendar_auth_import_error_hints_mention_extra(monkeypatch):
    import aja.calendar.auth as gcal_auth

    monkeypatch.setattr(gcal_auth, "GOOGLE_LIBS_AVAILABLE", False)
    with pytest.raises(ImportError, match=r"aja\[calendar\]"):
        gcal_auth.get_service()
    with pytest.raises(ImportError, match=r"aja\[calendar\]"):
        gcal_auth.connect()


# ---------------------------------------------------------------------------
# 10. Adversarial review regressions (Wave 2 follow-up)
# ---------------------------------------------------------------------------


def test_serve_workflow_dedup_handles_more_than_50_tasks(monkeypatch, tmp_path):
    import aja.assistant as assistant_pkg
    import aja.config as config_mod
    import aja.runtime.serve as serve_mod
    import uvicorn

    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "wf_late.py").write_text(
        """
from aja.automation.workflow import Workflow

class LateWorkflow(Workflow):
    name = "wf_55"
    description = "Late workflow"
    schedule = "0 9 * * *"

    async def run(self, ctx):
        return "done"
""",
        encoding="utf-8",
    )

    store = _InMemoryTaskStore()
    for i in range(60):
        meta = {"schedule_expr": "0 * * * *"}
        if i == 55:
            meta["workflow_name"] = "wf_55"
        store.create_task(
            {
                "task_id": f"JOB-{i:03d}",
                "context": f"job {i}",
                "owner": "scheduler",
                "status": "scheduled",
                "metadata": meta,
            }
        )

    created_jobs: list[dict] = []

    class FakeScheduler:
        def __init__(self, *a, **kw):
            self.store = store

        def add_job(self, goal, schedule_expr=None, **meta_kwargs):
            job = store.create_task(
                {
                    "context": goal,
                    "owner": "scheduler",
                    "status": "scheduled",
                    "metadata": {"schedule_expr": schedule_expr, **meta_kwargs},
                }
            )
            created_jobs.append(job)
            return job

        def start(self):
            return None

        async def stop_async(self):
            return None

    async def fast_gateway():
        await asyncio.sleep(3600)

    async def fast_autonomy(stop_event):
        await stop_event.wait()

    class FakeUvicornServer:
        def __init__(self, config):
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(serve_mod, "CronScheduler", FakeScheduler)
    monkeypatch.setattr(serve_mod, "run_gateway", fast_gateway)
    monkeypatch.setattr(serve_mod, "main_loop", fast_autonomy)
    monkeypatch.setattr(uvicorn, "Server", FakeUvicornServer)
    monkeypatch.setattr(assistant_pkg, "register_briefing_jobs", lambda *a, **kw: [])

    async def run_once():
        ev = asyncio.Event()
        ev.set()
        await asyncio.wait_for(serve_mod.serve(ev), timeout=5.0)

    asyncio.run(run_once())
    assert created_jobs == []


def test_status_bubble_finalize_whitespace_over_4096_deletes_bubble():
    import aja.gateway.tg_client as tg_client

    deletes: list[int] = []
    edits: list[str] = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=21)

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            edits.append(text)

        async def delete_message(self, chat_id, message_id):
            deletes.append(message_id)

    async def scenario():
        b = tg_client.StatusBubble(Bot(), "42")
        await b.start()
        delivered = await b.finalize(" " * 5000)
        assert delivered is False
        assert edits == []
        assert deletes == [21]

    asyncio.run(scenario())


def test_status_bubble_finalize_followup_failure_logs_warning(caplog):
    import logging
    import aja.gateway.tg_client as tg_client

    edits: list[str] = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            if kwargs.get("disable_notification"):
                return SimpleNamespace(message_id=31)
            raise _FakeRetryAfterError(15.0)

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            edits.append(text)

    long_text = ("word " * 1200).strip()
    expected = tg_client.split_for_telegram(long_text, tg_client.TELEGRAM_MESSAGE_LIMIT)
    assert len(expected) == 2

    async def scenario():
        b = tg_client.StatusBubble(Bot(), "42")
        await b.start()
        with caplog.at_level(logging.WARNING, logger="aja.gateway.tg_client"):
            delivered = await b.finalize(long_text)
        assert delivered is True
        assert edits == [expected[0]]

    asyncio.run(scenario())
    assert any("chunk 2/2" in rec.message for rec in caplog.records)


def test_core_owned_turn_clears_last_image_url_with_merge_semantics():
    from aja.gateway.base import MessageEvent, MessageType
    from aja.gateway.orchestrator import UnifiedGateway

    class MergeGatewayState:
        def __init__(self):
            self.data = {
                "chat-img": {
                    "history": [],
                    "metadata": {},
                    "last_image_url": "https://example.com/old.jpg",
                }
            }

        def get_session(self, chat_id):
            return dict(self.data.get(chat_id, {"history": [], "metadata": {}}))

        def update_session(self, chat_id, update):
            cur = self.get_session(chat_id)
            cur.update(update)
            self.data[chat_id] = cur

    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw._open_gateway_warned = False
    gw._is_telegram_user_authorized = lambda e: True
    gw.gateway_state = MergeGatewayState()
    gw.telegram_adapter = MagicMock()
    gw.telegram_adapter.send_message = AsyncMock()
    gw.route_intent = AsyncMock(return_value="CHAT")
    gw._chat_via_core = AsyncMock(return_value="joke reply")

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-img",
        user_id="42",
        message_type=MessageType.TEXT,
        text="tell me a funny joke",
        message_id="11",
    )
    asyncio.run(gw.handle_gateway_event(event))
    assert not gw.gateway_state.get_session("chat-img").get("last_image_url")


def test_workflow_job_cancel_clears_running_jobs_and_metadata(monkeypatch, tmp_path):
    from aja.scheduler.cron_scheduler import CronScheduler
    import aja.config as config_mod

    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "slow.py").write_text(
        """
import asyncio
from aja.automation.workflow import Workflow

class SlowWorkflow(Workflow):
    name = "slow_wf"
    description = "Slow workflow"
    schedule = "0 8 * * *"

    async def run(self, ctx):
        await asyncio.sleep(60)
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        "aja.llm.resolve_active_model_string", lambda *a, **kw: "openai:gpt-4o-mini"
    )
    monkeypatch.setattr("aja.llm.get_gateway", lambda *a, **kw: MagicMock())

    store = _InMemoryTaskStore()
    sink = _RecordingSink()
    sched = CronScheduler(store=store, event_sink=sink)
    job = sched.add_job(
        "[workflow] slow_wf",
        "0 8 * * *",
        workflow_name="slow_wf",
        active_run_id="run-c",
        active_trace_id="trace-c",
    )
    job_id = job["task_id"]

    async def scenario():
        sched._running_jobs.add(job_id)
        task = asyncio.create_task(
            sched._execute_job(job_id, "[workflow] slow_wf", "run-c", "trace-c")
        )
        sched._execution_tasks[job_id] = task
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert job_id not in sched._running_jobs
    assert job_id not in sched._execution_tasks
    meta = json.loads(store.get_task(job_id)["metadata_json"])
    assert "active_run_id" not in meta
    assert "active_trace_id" not in meta
    assert any(e["event_type"] == "SCHEDULER_JOB_CANCELLED" for e in sink.events)


# ---------------------------------------------------------------------------
# 11. Adversarial review fixes (vision history, merge patch, single read,
#     whitespace bubble update, ConversationCore settings wiring)
# ---------------------------------------------------------------------------


def test_vision_turn_does_not_overwrite_prior_user_message():
    from aja.gateway.base import MessageEvent, MessageType
    from aja.gateway.orchestrator import UnifiedGateway

    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw._open_gateway_warned = False
    gw._is_telegram_user_authorized = lambda e: True
    gw.gateway_state = MagicMock()
    gw.gateway_state.get_session.return_value = {
        "history": [{"role": "user", "text": "prior unanswered question", "time": 1.0}]
    }
    gw.telegram_adapter = MagicMock()
    gw.telegram_adapter.send_message = AsyncMock()
    gw.route_intent = AsyncMock(return_value="CHAT")

    captured = {}

    async def fake_chat(user_input, chat_history=None, image_url=None):
        captured["user_input"] = user_input
        captured["chat_history"] = list(chat_history or [])
        captured["image_url"] = image_url
        return "saw a diagram"

    gw.chat = fake_chat

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-vision-hist",
        user_id="42",
        message_type=MessageType.PHOTO,
        text="what is in this diagram?",
        media_urls=["data:image/png;base64,AAAA"],
        message_id="12",
    )
    asyncio.run(gw.handle_gateway_event(event))

    assert len(captured["chat_history"]) == 2
    assert captured["chat_history"][0]["text"] == "prior unanswered question"
    assert captured["chat_history"][1]["text"] == "what is in this diagram?"


def test_core_owned_turn_image_clear_preserves_concurrent_history():
    from aja.gateway.base import MessageEvent, MessageType
    from aja.gateway.orchestrator import UnifiedGateway

    class ConcurrentMergeGatewayState:
        def __init__(self):
            self.updates: list[dict] = []
            self.data = {
                "chat-conc": {
                    "history": [{"role": "system", "text": "old note", "time": 1.0}],
                    "metadata": {},
                    "last_image_url": "https://example.com/old.jpg",
                }
            }

        def get_session(self, chat_id):
            return dict(self.data[chat_id])

        def update_session(self, chat_id, update):
            self.updates.append(dict(update))
            cur = dict(self.data[chat_id])
            cur.update(update)
            self.data[chat_id] = cur

    state = ConcurrentMergeGatewayState()
    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw._open_gateway_warned = False
    gw._is_telegram_user_authorized = lambda e: True
    gw.gateway_state = state
    gw.telegram_adapter = MagicMock()
    gw.telegram_adapter.send_message = AsyncMock()
    gw.route_intent = AsyncMock(return_value="CHAT")

    async def core_with_concurrent_note(event, text, status_bubble=None):
        state.data["chat-conc"]["history"] = [
            *state.data["chat-conc"]["history"],
            {"role": "system", "text": "concurrent note", "time": 2.0},
        ]
        return "joke reply"

    gw._chat_via_core = core_with_concurrent_note

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-conc",
        user_id="42",
        message_type=MessageType.TEXT,
        text="tell me a funny joke",
        message_id="13",
    )
    asyncio.run(gw.handle_gateway_event(event))

    assert state.updates == [{"last_image_url": None}]
    assert state.data["chat-conc"]["last_image_url"] is None
    assert len(state.data["chat-conc"]["history"]) == 2
    assert state.data["chat-conc"]["history"][-1]["text"] == "concurrent note"


def test_legacy_seeded_store_single_read_and_content_normalization(monkeypatch, tmp_path):
    import aja.config as config_mod
    from aja.gateway.orchestrator import UnifiedGateway
    from aja.llm import ModelRouter

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)

    multimodal_block = [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
    gw = UnifiedGateway.__new__(UnifiedGateway)
    gw._explicit_model_id = "openai:gpt-4o-mini"
    gw.vector_memory = MagicMock()
    gw.gateway_state = MagicMock()
    gw.gateway_state.get_session.return_value = {
        "history": [
            {"role": "user", "content": "", "text": "fallback text"},
            {"role": "user", "content": multimodal_block},
        ]
    }
    monkeypatch.setattr(
        "aja.llm.get_gateway", lambda *a, **kw: ModelRouter(default_model="openai:gpt-4o-mini")
    )

    core = gw._get_conversation_core()
    store = core._sessions

    loaded = asyncio.run(store.load("chat-norm"))
    assert loaded["history"] == [
        {"role": "user", "content": "fallback text"},
        {"role": "user", "content": multimodal_block},
    ]

    asyncio.run(store.save("chat-norm", {"history": [{"role": "user", "content": "saved"}]}))

    read_calls = {"n": 0}
    orig_read = store._read_raw

    def counting_read(cid):
        read_calls["n"] += 1
        return orig_read(cid)

    store._read_raw = counting_read
    reloaded = asyncio.run(store.load("chat-norm"))
    assert reloaded["history"] == [{"role": "user", "content": "saved"}]
    assert read_calls["n"] == 1


def test_status_bubble_update_ignores_whitespace_only():
    import aja.gateway.tg_client as tg_client

    edits: list[str] = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=41)

        async def edit_message_text(self, chat_id, message_id, text, **kwargs):
            edits.append(text)

    async def scenario():
        b = tg_client.StatusBubble(Bot(), "42")
        await b.start()
        await b.update("   \n\t  ")
        assert edits == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "rel_path",
    [
        "libs/aja-core/aja/interface/repl.py",
        "libs/aja-core/aja/runtime/serve.py",
        "libs/aja-core/aja/tui/dashboard.py",
        "libs/aja-core/aja/gateway/orchestrator.py",
    ],
)
def test_conversation_core_constructors_inject_settings_override(rel_path):
    source = (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "ConversationCore"
    ]
    assert calls, f"no ConversationCore() call found in {rel_path}"
    for call in calls:
        kw_names = {kw.arg for kw in call.keywords if kw.arg}
        assert "loop_overrides" in kw_names, f"{rel_path}:{call.lineno} missing loop_overrides="
