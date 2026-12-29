"""Regression tests for P3: Copilot extra_headers chain, honest /tui & /status, hygiene, and aja-copilot polish."""

from __future__ import annotations

import asyncio
import inspect
import json
import ssl
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# 1. Full 4-link extra_headers / Copilot-Vision-Request chain
# ---------------------------------------------------------------------------


def test_provider_gateway_cache_keys_on_extra_headers(monkeypatch):
    from aja import llm

    llm.clear_gateway_cache()
    created = []

    class FakeGateway:
        def __init__(self, provider, api_key, base_url=None, extra_headers=None):
            self.provider = provider
            self.api_key = api_key
            self.base_url = base_url
            self.extra_headers = dict(extra_headers or {})
            created.append(self)

    monkeypatch.setattr(llm, "LLMGateway", FakeGateway)

    headers_a = {"x-initiator": "user", "Copilot-Vision-Request": "true"}
    gw_text = llm._get_cached_provider_gateway("copilot", "key", "https://example.test")
    gw_vis_1 = llm._get_cached_provider_gateway(
        "copilot", "key", "https://example.test", extra_headers=headers_a
    )
    # Different insertion order must hit the same cache entry.
    gw_vis_2 = llm._get_cached_provider_gateway(
        "copilot",
        "key",
        "https://example.test",
        extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
    )
    # Mutating caller dict must not corrupt cached gateway headers.
    headers_a["Copilot-Vision-Request"] = "false"

    assert gw_text is not gw_vis_1
    assert gw_vis_1 is gw_vis_2
    assert gw_vis_1.extra_headers["Copilot-Vision-Request"] == "true"
    assert gw_text.extra_headers == {}
    assert len(created) == 2
    llm.clear_gateway_cache()


def test_client_factory_cache_keys_and_closes_all_header_variants():
    from aja.gateway.client_factory import (
        _CLIENT_CACHE,
        aclose_cached_client,
        clear_client_cache,
        get_async_openai_client,
    )

    async def _run():
        clear_client_cache()
        c_plain = get_async_openai_client("https://api.example.com/v1", "k1")
        c_vis1 = get_async_openai_client(
            "https://api.example.com/v1",
            "k1",
            extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
        )
        c_vis2 = get_async_openai_client(
            "https://api.example.com/v1",
            "k1",
            extra_headers={"x-initiator": "user", "Copilot-Vision-Request": "true"},
        )
        c_other_key = get_async_openai_client(
            "https://api.example.com/v1",
            "k2",
            extra_headers={"Copilot-Vision-Request": "true"},
        )

        assert c_plain is not c_vis1
        assert c_vis1 is c_vis2
        assert len(_CLIENT_CACHE) == 3

        # Closing one specific header variant leaves the others open.
        await aclose_cached_client(
            "https://api.example.com/v1",
            "k1",
            extra_headers={"x-initiator": "user", "Copilot-Vision-Request": "true"},
        )
        assert c_vis1.is_closed()
        assert not c_plain.is_closed()
        assert not c_other_key.is_closed()

        # Re-add a vision variant, then omit extra_headers to close ALL k1 entries.
        c_vis3 = get_async_openai_client(
            "https://api.example.com/v1",
            "k1",
            extra_headers={"Copilot-Vision-Request": "true"},
        )
        await aclose_cached_client("https://api.example.com/v1", "k1")
        assert c_plain.is_closed()
        assert c_vis3.is_closed()
        assert not c_other_key.is_closed()

        clear_client_cache()
        await asyncio.sleep(0)
        assert c_other_key.is_closed()

    asyncio.run(_run())


def test_gateway_aclose_and_adapter_close_preserve_sibling_header_variants():
    from aja.gateway.client_factory import _CLIENT_CACHE, clear_client_cache
    from aja.orchestration.gateway import LLMGateway
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter

    async def _run():
        clear_client_cache()
        gw_text = LLMGateway(
            provider="openai",
            api_key="sk-same",
            base_url="https://api.example.com/v1",
            extra_headers={"x-initiator": "agent"},
        )
        gw_vis = LLMGateway(
            provider="openai",
            api_key="sk-same",
            base_url="https://api.example.com/v1",
            extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
        )
        c_text = gw_text._get_openai_client()
        c_vis = gw_vis._get_openai_client()
        assert len(_CLIENT_CACHE) == 2

        await gw_vis.aclose()
        assert c_vis.is_closed()
        assert not c_text.is_closed()
        assert len(_CLIENT_CACHE) == 1
        await gw_text.aclose()
        assert c_text.is_closed()
        assert len(_CLIENT_CACHE) == 0

        a1 = OpenAICompatAdapter(
            provider="openai",
            api_key="sk-same",
            base_url="https://api.example.com/v1",
            extra_headers={"x-initiator": "agent"},
        )
        a2 = OpenAICompatAdapter(
            provider="openai",
            api_key="sk-same",
            base_url="https://api.example.com/v1",
            extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
        )
        ac1 = a1._get_client()
        ac2 = a2._get_client()
        assert len(_CLIENT_CACHE) == 2

        await a2.close()
        assert ac2.is_closed()
        assert not ac1.is_closed()
        assert len(_CLIENT_CACHE) == 1
        await a1.close()
        assert ac1.is_closed()
        assert len(_CLIENT_CACHE) == 0

    asyncio.run(_run())


def test_openai_compat_sets_extra_headers_before_resolve_api_key():
    from aja.orchestration.providers.openai_compat import OpenAICompatAdapter

    seen_during_resolve = {}

    class SpyAdapter(OpenAICompatAdapter):
        def _resolve_api_key(self, api_key: str) -> str:
            seen_during_resolve["headers"] = dict(self.extra_headers)
            return api_key or "tok"

    adapter = SpyAdapter(
        provider="openai",
        api_key="tok",
        base_url="https://api.example.com/v1",
        extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
    )
    assert seen_during_resolve["headers"] == {
        "Copilot-Vision-Request": "true",
        "x-initiator": "user",
    }
    assert adapter.extra_headers["Copilot-Vision-Request"] == "true"


def test_gateway_propagates_vision_header_to_copilot_responses_api(monkeypatch):
    import aja_copilot.auth as copilot_auth
    from aja.orchestration.gateway import LLMGateway

    monkeypatch.setenv("AJA_COPILOT_TOS_ACKNOWLEDGED", "1")
    monkeypatch.setattr(copilot_auth, "resolve_copilot_token", lambda: ("raw-tok", "test"))
    monkeypatch.setattr(copilot_auth, "get_copilot_api_token", lambda raw: "api-tok")
    monkeypatch.setattr(
        copilot_auth,
        "copilot_request_headers",
        lambda is_agent_turn=True: {"x-initiator": "agent", "Editor-Version": "vscode/test"},
    )

    captured = {}

    class FakeResp:
        status = 200

        async def json(self):
            return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}

        async def text(self):
            return "{}"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        closed = False

        def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return FakeResp()

    gw = LLMGateway(
        provider="copilot",
        api_key="raw-tok",
        extra_headers={"Copilot-Vision-Request": "true", "x-initiator": "user"},
    )
    monkeypatch.setattr(gw, "_get_session", lambda: FakeSession())

    async def _run():
        res = await gw.chat(
            model="gpt-4o-mini",
            prompt=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                    ],
                }
            ],
        )
        assert res == "ok"

    asyncio.run(_run())
    assert captured["url"].endswith("/v1/responses")
    assert captured["headers"].get("Copilot-Vision-Request") == "true"
    assert captured["headers"].get("x-initiator") == "user"
    assert captured["headers"].get("Editor-Version") == "vscode/test"


# ---------------------------------------------------------------------------
# 2. curses_tui.py honest default & loop guards
# ---------------------------------------------------------------------------


def test_terminal_dashboard_disables_fake_activity_by_default():
    from aja.tui.curses_tui import TerminalDashboard

    db = TerminalDashboard()
    assert db.simulate is False
    assert db.nodes == []
    assert db.logs == []

    for _ in range(25):
        db.generate_simulated_activity()
        layout = db.generate_layout()
        assert layout is not None

    assert db.nodes == []
    assert db.logs == []
    ctrl_panel = db.render_control_panel()
    assert "aja tui" in str(ctrl_panel.title)

    # Explicit opt-in preserves demo/test behavior.
    sim_db = TerminalDashboard(simulate=True)
    assert sim_db.simulate is True
    assert len(sim_db.nodes) > 0
    assert len(sim_db.logs) > 0


def test_async_keyboard_input_closed_loop_guard():
    from aja.tui.curses_tui import AsyncKeyboardInput

    loop = asyncio.new_event_loop()
    kb = AsyncKeyboardInput.__new__(AsyncKeyboardInput)
    kb.queue = asyncio.Queue()
    kb.loop = loop
    kb.running = True

    loop.close()
    # Must not raise RuntimeError when loop is already closed.
    kb._enqueue_key("q")


def test_async_keyboard_input_closes_owned_loop_on_stop(monkeypatch):
    from aja.tui.curses_tui import AsyncKeyboardInput

    class DummyThread:
        def __init__(self, target=None, daemon=None):
            self.target = target
            self.daemon = daemon

        def start(self):
            return None

    monkeypatch.setattr(threading, "Thread", DummyThread)

    # No running loop -> owns and closes created loop on stop().
    kb_owned = AsyncKeyboardInput()
    assert kb_owned._owns_loop is True
    assert not kb_owned.loop.is_closed()
    kb_owned.stop()
    assert kb_owned.loop.is_closed()

    # Caller-provided loop -> does not close on stop().
    external_loop = asyncio.new_event_loop()
    try:
        kb_ext = AsyncKeyboardInput(loop=external_loop)
        assert kb_ext._owns_loop is False
        kb_ext.stop()
        assert not external_loop.is_closed()
    finally:
        external_loop.close()


# ---------------------------------------------------------------------------
# 3. Dashboard /status honesty, app.js checks, priority_engine, learning stores
# ---------------------------------------------------------------------------


def test_build_status_payload_reports_real_metrics_without_synthetic_load(tmp_path, monkeypatch):
    import platform
    import aja.api.bridge as bridge

    monkeypatch.setattr(bridge, "AJA_MEMORY_DIR", tmp_path / "missing_lancedb")
    monkeypatch.setattr(bridge, "load_baton_state", lambda: [])

    payload = bridge.build_status_payload(runtime_state={"pendingApproval": None, "tokenStats": None})
    assert payload["os"] == f"{platform.system()} {platform.release()}".strip()
    assert payload["python"] == platform.python_version()
    assert isinstance(payload["cores"], int) and payload["cores"] >= 1
    assert payload["lancedb_fragments"] is None
    assert payload["territories"]
    for t in payload["territories"]:
        assert t["name"] not in ("src/prod", "src/vault", "src/tools")
        assert not t["load"].endswith("%") or t["load"].endswith("% CPU") or t["load"] == "N/A"


def test_build_status_payload_reports_recursive_territory_file_counts_without_double_count(
    tmp_path, monkeypatch
):
    import aja.api.bridge as bridge

    nested = tmp_path / "pkg" / "sub"
    nested.mkdir(parents=True)
    (nested / "a.py").write_text("x = 1", encoding="utf-8")
    (nested / "b.py").write_text("y = 2", encoding="utf-8")
    ignored = nested / "__pycache__"
    ignored.mkdir()
    (ignored / "a.cpython-312.pyc").write_bytes(b"")

    monkeypatch.setattr(bridge, "_status_monitored_paths", lambda: [tmp_path / "pkg", tmp_path / "pkg"])
    monkeypatch.setattr(bridge, "AJA_MEMORY_DIR", tmp_path / "missing_lancedb")
    monkeypatch.setattr(bridge, "load_baton_state", lambda: [])

    payload = bridge.build_status_payload(runtime_state={})
    assert payload["total_files"] == 2
    assert len(payload["territories"]) == 2
    assert [t["file_count"] for t in payload["territories"]] == [2, 2]


def test_build_status_payload_handles_missing_psutil(tmp_path, monkeypatch):
    import builtins
    import aja.api.bridge as bridge

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("no psutil")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(bridge, "AJA_MEMORY_DIR", tmp_path / "missing_lancedb")
    monkeypatch.setattr(bridge, "load_baton_state", lambda: [])

    payload = bridge.build_status_payload(runtime_state={})
    assert payload["cpu_percent"] is None
    assert payload["memory_mb"] is None
    assert all(t["load"] == "N/A" for t in payload["territories"])


def test_count_lancedb_fragments_handles_dict_and_object_stats(tmp_path, monkeypatch):
    import aja.api.bridge as bridge
    import aja.memory.manager as mem_mgr

    db_dir = tmp_path / "lancedb"
    db_dir.mkdir()
    monkeypatch.setattr(bridge, "AJA_MEMORY_DIR", db_dir)

    class DictTable:
        def stats(self):
            return {"fragment_stats": {"num_fragments": 3}}

    class ObjTable:
        def stats(self):
            return SimpleNamespace(fragment_stats=SimpleNamespace(num_fragments=4))

    class FakeDB:
        def open_table(self, name):
            return DictTable() if name == "t1" else ObjTable()

    monkeypatch.setattr(mem_mgr, "get_lancedb_connection", lambda _p: FakeDB())
    monkeypatch.setattr(mem_mgr, "list_tables_defensive", lambda _db: ["t1", "t2"])

    assert bridge._count_lancedb_fragments() == 7


def test_app_js_uses_null_checks_and_na_fallbacks():
    repo_root = Path(__file__).resolve().parents[3]
    static_dir = repo_root / "libs" / "aja-core" / "aja" / "api" / "static"
    assert not (static_dir / "app.js").exists()
    assert not (static_dir / "styles.css").exists()

    pwa_src = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((repo_root / "web" / "src").rglob("*.ts*"))
    )
    assert '"Optimal"' not in pwa_src
    assert '"Compact"' not in pwa_src
    assert '"3.11"' not in pwa_src


def test_priority_engine_days_until_preserves_timezone_offsets():
    from aja.api.services.priority_engine import _days_until

    future_utc = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
    days_utc = _days_until(future_utc)
    assert days_utc is not None and 1.9 < days_utc < 2.1

    future_utc_lower = future_utc[:-1] + "z"
    days_utc_lower = _days_until(future_utc_lower)
    assert days_utc_lower is not None and 1.9 < days_utc_lower < 2.1

    tz_plus = timezone(timedelta(hours=5, minutes=30))
    future_offset = (datetime.now(timezone.utc) + timedelta(hours=36)).astimezone(tz_plus).isoformat()
    days_offset = _days_until(future_offset)
    assert days_offset is not None and 1.4 < days_offset < 1.6

    naive_future = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    days_naive = _days_until(naive_future)
    assert days_naive is not None and 2.9 < days_naive < 3.1

    assert _days_until(None) is None
    assert _days_until("   ") is None
    assert _days_until("not-a-date") is None


def test_strategy_and_exploration_stores_dynamic_data_dir_and_no_prints(tmp_path, monkeypatch):
    import aja.config
    from aja.learning import exploration, strategy_store

    ss_src = inspect.getsource(strategy_store)
    ex_src = inspect.getsource(exploration)
    assert "import aja.config" in ss_src
    assert "print(" not in ss_src
    assert "print(" not in ex_src
    assert "from aja.config import DATA_DIR" not in ex_src

    assert "strategy_store = StrategyStore(lazy=True)" in ss_src
    assert "exploration_controller = ExplorationController(lazy=True)" in ex_src
    assert strategy_store.StrategyStore(lazy=True)._loaded is False
    assert exploration.ExplorationController(lazy=True)._loaded is False

    monkeypatch.setattr(aja.config, "DATA_DIR", tmp_path / "dir_one")
    ss = strategy_store.StrategyStore()
    ss.add({"strategy_type": "test-strat", "success_conditions": ["unit"]})
    assert (tmp_path / "dir_one" / "agent_strategies.json").exists()

    ec = exploration.ExplorationController()
    ec.track_usage("s1")
    assert (tmp_path / "dir_one" / "agent_exploration_state.json").exists()

    monkeypatch.setattr(aja.config, "DATA_DIR", tmp_path / "dir_two")
    ss2 = strategy_store.StrategyStore()
    assert ss2.strategies == []
    ss2.add({"strategy_type": "other"})
    assert (tmp_path / "dir_two" / "agent_strategies.json").exists()

    ec2 = exploration.ExplorationController()
    assert ec2.total_usages == 0
    ec2.track_usage("s2")
    assert (tmp_path / "dir_two" / "agent_exploration_state.json").exists()


# ---------------------------------------------------------------------------
# 4. packages/aja-copilot polish
# ---------------------------------------------------------------------------


def test_token_manager_per_loop_locks_and_acl(tmp_path):
    from aja_copilot.token_manager import TokenData, TokenManager
    import time

    tm = TokenManager(cache_dir=str(tmp_path))
    locks = []
    barrier = threading.Barrier(2)

    def worker():
        async def _inner():
            l1 = tm._get_lock()
            l2 = tm._get_lock()
            assert l1 is l2
            locks.append(l1)
            barrier.wait(timeout=5)
            await asyncio.sleep(0.05)

        asyncio.run(_inner())

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(locks) == 2
    assert locks[0] is not locks[1]

    # Next _get_lock() on a live loop prunes closed loop locks.
    async def _prune_check():
        tm._get_lock()
        assert len(tm._loop_locks) == 1

    asyncio.run(_prune_check())

    acl_calls = []
    with patch("aja_copilot.auth._restrict_file_acl", side_effect=lambda p: acl_calls.append(Path(p))):
        ok = tm._save_to_disk(TokenData(access_token="tok-123", expires_at=time.time() + 3600))
    assert ok is True
    assert len(acl_calls) == 1
    assert acl_calls[0].parent == tmp_path
    assert (tmp_path / "token_cache.json").exists()


def test_copilot_auth_uses_verifying_ssl_context_on_all_urlopen_calls(tmp_path, monkeypatch):
    import aja_copilot.auth as auth

    ctx = auth._build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    calls = []

    class FakeResp:
        def __init__(self, body: dict):
            self._body = body

        def read(self):
            return json.dumps(self._body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        calls.append((req.full_url, context))
        if "login/device/code" in req.full_url:
            return FakeResp({"device_code": "dc", "user_code": "UC", "interval": 1})
        if "oauth/access_token" in req.full_url:
            return FakeResp({"access_token": "ghu_fake_token"})
        if "copilot_internal/v2/token" in req.full_url:
            return FakeResp({"token": "tid=abc;exp=9999999999", "expires_at": 9999999999})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    auth.invalidate_copilot_cache()
    monkeypatch.delenv("AJA_OFFLINE", raising=False)
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setattr(auth, "_keyring_set", lambda _t: False)
    monkeypatch.setattr(auth, "_restrict_file_acl", lambda _p: None)
    monkeypatch.setattr("aja.config.PROJECT_ROOT", tmp_path)

    token = auth.copilot_device_code_login(host="github.com", timeout_seconds=30)
    assert token == "ghu_fake_token"

    api_tok, _ = auth.exchange_copilot_token("ghu_raw_for_exchange")
    assert api_tok.startswith("tid=")

    assert len(calls) == 3
    for url, passed_ctx in calls:
        assert isinstance(passed_ctx, ssl.SSLContext), f"Missing SSL context for {url}"
        assert passed_ctx.verify_mode == ssl.CERT_REQUIRED
        assert passed_ctx.check_hostname is True
    auth.invalidate_copilot_cache()


@pytest.mark.parametrize(
    "model,expected",
    [
        ("gpt-3.5-turbo", False),
        ("gpt-4-turbo", False),
        ("gpt-4.1", False),
        ("gpt-4.1-mini", False),
        ("gpt-4.1-nano", False),
        ("gpt-4o", False),
        ("gpt-4o-mini", False),
        ("gpt-4", False),
        ("gpt-5-mini", False),
        ("gpt-5.4-nano", True),
        ("openai/gpt-3.5-turbo", False),
        ("openai/gpt-4.1-mini", False),
    ],
)
def test_copilot_adapter_should_use_responses_api_routing(model, expected):
    from aja_copilot.adapter import CopilotAdapter

    adapter = CopilotAdapter.__new__(CopilotAdapter)
    assert adapter._should_use_responses_api(model, [{"role": "user", "content": "hi"}]) is expected


def test_copilot_adapter_image_forces_responses_api_for_chat_models():
    from aja_copilot.adapter import CopilotAdapter

    adapter = CopilotAdapter.__new__(CopilotAdapter)
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        }
    ]
    assert adapter._should_use_responses_api("gpt-3.5-turbo", msgs) is True
    assert adapter._should_use_responses_api("gpt-4.1-mini", msgs) is True
