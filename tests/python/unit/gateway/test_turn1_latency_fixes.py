"""Regression tests for Turn-1 latency, caching, .env fallback, recall skip, Copilot auth, and TUI phases."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1. LocalModelManager refused-TCP negative probe caching
# ---------------------------------------------------------------------------


def test_local_manager_vision_probe_negative_cache(monkeypatch):
    from aja.models.local_manager import LocalModelManager

    LocalModelManager.clear_probe_cache()
    monkeypatch.setattr(
        LocalModelManager,
        "get_active_model",
        classmethod(lambda cls: {"active_model": "openai:text-embedding-3-small"}),
    )

    calls = []

    def fake_fetch(cls, url, timeout=1.0):
        calls.append(url)
        return None  # simulate refused TCP

    monkeypatch.setattr(LocalModelManager, "_fetch_json", classmethod(fake_fetch))

    assert LocalModelManager.get_active_vision_model() is None
    assert LocalModelManager.get_active_vision_model() is None
    assert LocalModelManager.get_active_vision_model() is None
    assert len(calls) == 1

    # Clearing cache forces a fresh probe
    LocalModelManager.clear_probe_cache()
    assert LocalModelManager.get_active_vision_model() is None
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 2. .env fallback resolution from outside the repo
# ---------------------------------------------------------------------------


def test_load_env_files_fallback_without_clobber(tmp_path, monkeypatch):
    from aja.config import _load_env_files

    repo_dir = tmp_path / "repo"
    outside_dir = tmp_path / "outside"
    repo_dir.mkdir()
    outside_dir.mkdir()

    (repo_dir / ".env").write_text(
        "AJA_TEST_FROM_REPO=repo_val\nAJA_TEST_SHARED=from_repo\nAJA_TEST_EXPLICIT=from_repo\n",
        encoding="utf-8",
    )
    (outside_dir / ".env").write_text(
        "AJA_TEST_SHARED=from_cwd\nAJA_TEST_FROM_CWD=cwd_val\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(outside_dir)
    monkeypatch.delenv("AJA_TEST_FROM_REPO", raising=False)
    monkeypatch.delenv("AJA_TEST_SHARED", raising=False)
    monkeypatch.delenv("AJA_TEST_FROM_CWD", raising=False)
    monkeypatch.setenv("AJA_TEST_EXPLICIT", "explicit_process_val")

    _load_env_files(repo_dir)

    assert os.environ["AJA_TEST_FROM_REPO"] == "repo_val"
    assert os.environ["AJA_TEST_FROM_CWD"] == "cwd_val"
    assert os.environ["AJA_TEST_SHARED"] == "from_cwd"
    assert os.environ["AJA_TEST_EXPLICIT"] == "explicit_process_val"


# ---------------------------------------------------------------------------
# 3. Embedding service: probe caching, AJAPaths cache lookup, single backend resolve, thread lock
# ---------------------------------------------------------------------------


def test_llama_cpp_probe_negative_cache(monkeypatch):
    from aja.embeddings import service as emb

    emb._reset_for_tests()
    calls = []

    def fail_urlopen(*args, **kwargs):
        calls.append(1)
        raise OSError("connection refused")

    monkeypatch.setattr(emb.urllib.request, "urlopen", fail_urlopen)

    assert emb._llama_cpp_available() is False
    assert emb._llama_cpp_available() is False
    assert emb._llama_cpp_available() is False
    assert len(calls) == 1

    emb._reset_for_tests()
    assert emb._llama_cpp_available() is False
    assert len(calls) == 2


def test_check_fastembed_cache_uses_aja_models_dir(tmp_path, monkeypatch):
    from aja.embeddings import service as emb
    from aja.paths import AJAPaths

    models_dir = tmp_path / "custom_models"
    cache_dir = models_dir / "fastembed_cache" / "models--qdrant--all-MiniLM-L6-v2-onnx"
    cache_dir.mkdir(parents=True)
    (cache_dir / "model.onnx").write_bytes(b"fake")

    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setattr(AJAPaths, "get_models_dir", classmethod(lambda cls: models_dir))

    assert emb._check_fastembed_cache("sentence-transformers/all-MiniLM-L6-v2") is True


def test_embedding_service_load_model_is_thread_safe(monkeypatch):
    from aja.embeddings import service as emb

    emb._reset_for_tests()
    monkeypatch.delenv("AJA_MOCK_EMBEDDINGS", raising=False)
    monkeypatch.setenv("AJA_EMBEDDING_BACKEND", "sentence_transformers")
    monkeypatch.setattr(emb, "is_model_cached", lambda *a, **kw: True)

    init_count = 0
    init_lock = threading.Lock()
    barrier = threading.Barrier(4)

    class SlowFakeST:
        def __init__(self, name, **kwargs):
            nonlocal init_count
            time.sleep(0.05)
            with init_lock:
                init_count += 1

        def encode(self, text):
            return [0.1] * 384

    import types

    fake_mod = types.ModuleType("sentence_transformers")
    fake_mod.SentenceTransformer = SlowFakeST
    monkeypatch.setitem(__import__("sys").modules, "sentence_transformers", fake_mod)

    errors = []

    def worker():
        try:
            barrier.wait()
            emb.EmbeddingService()._load_model(backend="sentence_transformers")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert init_count == 1
    emb._reset_for_tests()


def test_embedding_compute_resolves_backend_once(monkeypatch):
    from aja.embeddings import service as emb

    emb._reset_for_tests()
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    svc = emb.EmbeddingService()
    calls = []
    real_get = emb.get_active_backend

    def spy_get():
        calls.append(1)
        return real_get()

    monkeypatch.setattr(emb, "get_active_backend", spy_get)
    svc._compute_embed("test phrase")
    assert len(calls) == 1
    emb._reset_for_tests()


# ---------------------------------------------------------------------------
# 4. Greeting recall skip & stale LanceDB skip in time_recall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["hi", "HI!", "hello", "Hey...", "yo", "good morning", "thanks!", "thank you", "ok", "bye", "ping"],
)
def test_is_trivial_greeting_positive(text):
    from aja.gateway.recall import is_trivial_greeting

    assert is_trivial_greeting(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "hi can you debug auth.py",
        "hello world in python",
        "thanks for fixing the bug yesterday",
        "test the database migration",
    ],
)
def test_is_trivial_greeting_negative(text):
    from aja.gateway.recall import is_trivial_greeting

    assert is_trivial_greeting(text) is False


def test_hybrid_recall_skips_trivial_greeting(monkeypatch):
    from aja.gateway import recall as rec

    monkeypatch.setattr(rec, "semantic_recall", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should skip")))
    monkeypatch.setattr(rec, "keyword_recall", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should skip")))
    monkeypatch.setattr(rec, "time_recall", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should skip")))

    assert rec.hybrid_recall("hi") == ([], [])
    assert rec.hybrid_recall("Hello!") == ([], [])


def test_time_recall_skips_stale_lancedb(tmp_path, monkeypatch):
    from aja.gateway import recall as rec
    import aja.config as cfg

    lancedb_dir = tmp_path / "lancedb"
    table_dir = lancedb_dir / "aja_runtime_events.lance"
    table_dir.mkdir(parents=True)

    # Set mtime to 10 days ago
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
    os.utime(table_dir, (old_ts, old_ts))

    # Write a fresh JSONL journal event
    missions_dir = tmp_path / "missions"
    missions_dir.mkdir()
    now_iso = datetime.now(timezone.utc).isoformat()
    (missions_dir / "mission_fresh.jsonl").write_text(
        json.dumps({"event_type": "MISSION_COMPLETED", "timestamp": now_iso, "result_summary": "fresh job"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    import sys
    sec = sys.modules.get("aja.memory.secretary")
    if sec is not None:
        monkeypatch.setattr(sec, "_instance", None, raising=False)

    monkeypatch.setattr(
        rec,
        "_time_recall_lancedb",
        lambda cutoff: (_ for _ in ()).throw(AssertionError("stale LanceDB should not be opened")),
    )

    hits = rec.time_recall(hours_back=24)
    assert len(hits) == 1
    assert hits[0]["summary"] == "fresh job"


# ---------------------------------------------------------------------------
# 5. Copilot auth negative caching, no duplicate exchange, non-swallowed errors
# ---------------------------------------------------------------------------


def test_copilot_exchange_negative_cache_and_invalidation(monkeypatch):
    import aja_copilot.auth as auth

    monkeypatch.delenv("AJA_OFFLINE", raising=False)
    auth.invalidate_copilot_cache()
    calls = []

    def fail_403(*args, **kwargs):
        calls.append(1)
        raise urllib.error.HTTPError(
            url=auth._TOKEN_EXCHANGE_URL,
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr("urllib.request.urlopen", fail_403)

    with pytest.raises(ValueError, match="failed"):
        auth.exchange_copilot_token("ghu_test_token_403")
    with pytest.raises(ValueError, match="cached failure"):
        auth.exchange_copilot_token("ghu_test_token_403")
    assert len(calls) == 1

    auth.invalidate_copilot_cache()
    with pytest.raises(ValueError, match="failed"):
        auth.exchange_copilot_token("ghu_test_token_403")
    assert len(calls) == 2
    auth.invalidate_copilot_cache()


def test_copilot_api_token_short_circuits_reexchange(monkeypatch):
    import aja_copilot.auth as auth

    auth.invalidate_copilot_cache()
    jwt_like = "tid=abc123;exp=9999999999;sku=monthly_subscriber;proxy-ep=proxy.individual.githubcopilot.com"
    assert auth.is_copilot_api_token(jwt_like) is True
    assert auth.is_copilot_api_token("ghu_raw_token") is False

    monkeypatch.setattr(
        auth,
        "exchange_copilot_token",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not re-exchange")),
    )
    assert auth.get_copilot_api_token(jwt_like) == jwt_like


def test_gateway_and_copilot_adapter_do_not_duplicate_exchange(monkeypatch):
    import aja_copilot.auth as auth
    from aja.orchestration.gateway import LLMGateway

    calls = []
    monkeypatch.setattr(auth, "resolve_copilot_token", lambda: ("ghu_raw", "test"))
    monkeypatch.setattr(
        auth,
        "get_copilot_api_token",
        lambda raw: (calls.append(raw), "tid=exchanged;exp=9999999999;sku=pro")[1],
    )
    monkeypatch.setattr(auth, "copilot_request_headers", lambda is_agent_turn=True: {})

    gw = LLMGateway(provider="copilot", api_key="ghu_raw")
    adapter = gw._get_adapter()
    assert adapter is not None
    assert len(calls) == 1


@pytest.mark.parametrize("err_cls_name", ["TOSAcknowledgmentRequiredError", "CircuitBreakerOpenError"])
def test_gateway_reraises_copilot_tos_and_circuit_breaker(monkeypatch, err_cls_name):
    from aja.orchestration.gateway import LLMGateway

    err_cls = type(err_cls_name, (Exception,), {})

    class FakeAdapter:
        async def chat(self, **kwargs):
            raise err_cls("blocked")

        async def stream(self, **kwargs):
            raise err_cls("blocked")
            yield  # pragma: no cover

    async def scenario():
        gw = LLMGateway(provider="openrouter", api_key="k")
        gw.provider = "copilot"
        gw._adapters["copilot"] = FakeAdapter()
        monkeypatch.setattr(
            gw,
            "_get_openai_client",
            lambda: (_ for _ in ()).throw(AssertionError("must not fall back to raw AsyncOpenAI")),
        )

        with pytest.raises(err_cls):
            await gw.chat(model="gpt-4o-mini", prompt="hi")

        with pytest.raises(err_cls):
            async for _ in gw.chat_stream(model="gpt-4o-mini", prompt="hi"):
                pass

        await gw.close()

    asyncio.run(scenario())


def test_gateway_raises_auth_error_on_copilot_403(monkeypatch):
    from aja.orchestration.gateway import AuthenticationError, LLMGateway

    class Err403(Exception):
        status_code = 403

    class FakeAdapter:
        async def chat(self, **kwargs):
            raise Err403("forbidden")

    async def scenario():
        gw = LLMGateway(provider="openrouter", api_key="k")
        gw.provider = "copilot"
        gw._adapters["copilot"] = FakeAdapter()
        monkeypatch.setattr(
            gw,
            "_get_openai_client",
            lambda: (_ for _ in ()).throw(AssertionError("must not fall back to raw AsyncOpenAI")),
        )

        with pytest.raises(AuthenticationError):
            await gw.chat(model="gpt-4o-mini", prompt="hi")

        await gw.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. TUI spinner labels & ConversationCore status_callback phases
# ---------------------------------------------------------------------------


def test_spinner_custom_label_and_set_label():
    from aja.interface.sharks import BrailleThinkingSpinner

    spinner = BrailleThinkingSpinner(label="Loading core...")
    spinner.update = MagicMock()
    spinner._tick()
    assert "Loading core..." in spinner.update.call_args[0][0]

    t0_before = spinner._t0
    spinner.set_label("Recalling memory...")
    assert spinner._label == "Recalling memory..."
    assert spinner._t0 == t0_before


def test_conversation_core_status_phases_and_greeting_skip():
    from aja.core.conversation import ConversationCore
    from aja.core.events import Final
    from aja.messaging.envelope import InboundMessage

    recall_calls = []
    phases_hi = []
    phases_real = []

    core = ConversationCore(
        gateway=MagicMock(),
        tools_registry=MagicMock(),
        executor=MagicMock(),
        recall_fn=lambda q: (recall_calls.append(q), ([], []))[1],
    )

    async def fake_exec(intent, session, messages):
        yield Final(text="done")

    core._stage_execute = fake_exec

    async def scenario():
        async for _ in core.handle(
            InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="hi"),
            status_callback=phases_hi.append,
        ):
            pass

        async for _ in core.handle(
            InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="explain the deployment pipeline"),
            status_callback=phases_real.append,
        ):
            pass

    asyncio.run(scenario())

    assert recall_calls == ["explain the deployment pipeline"]
    assert "Recalling memory..." not in phases_hi
    assert "Calling model..." in phases_hi
    assert phases_real == ["Recalling memory...", "Calling model..."]


def test_stage_persist_skips_greeting_and_failed_empty_reply():
    from aja.core.conversation import ConversationCore
    from aja.core.events import Error, Final
    from aja.messaging.envelope import InboundMessage

    indexed = []

    core = ConversationCore(
        gateway=MagicMock(),
        tools_registry=MagicMock(),
        executor=MagicMock(),
        vector_grounding_enabled=True,
        sync_indexing=True,
    )

    async def fake_index(**kwargs):
        indexed.append(kwargs)

    core._index_turn_to_vector_memory = fake_index

    async def fake_exec_ok(intent, session, messages):
        yield Final(text="Hello there!")

    async def fake_exec_fail(intent, session, messages):
        yield Error(code="EXECUTE_FAILED", message="blocked")

    async def scenario():
        # Trivial greeting with Final reply -> still skip indexing
        core._stage_execute = fake_exec_ok
        async for _ in core.handle(InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="hi")):
            pass

        # Non-trivial prompt that errored (empty assistant_text) -> skip indexing
        core._stage_execute = fake_exec_fail
        async for _ in core.handle(
            InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="explain the deployment pipeline")
        ):
            pass

        # Non-trivial prompt with Final reply -> index
        core._stage_execute = fake_exec_ok
        async for _ in core.handle(
            InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="explain the deployment pipeline")
        ):
            pass

    asyncio.run(scenario())

    assert len(indexed) == 1
    assert indexed[0]["user_text"] == "explain the deployment pipeline"
    assert indexed[0]["assistant_text"] == "Hello there!"


def test_copilot_exchange_does_not_misclassify_arbitrary_401_403_substrings(monkeypatch):
    import aja_copilot.auth as auth

    monkeypatch.delenv("AJA_OFFLINE", raising=False)
    auth.invalidate_copilot_cache()

    def fail_port_error(*args, **kwargs):
        raise OSError("connection refused on port 4030 (request 4012)")

    monkeypatch.setattr("urllib.request.urlopen", fail_port_error)

    before = time.monotonic()
    with pytest.raises(ValueError, match="failed"):
        auth.exchange_copilot_token("ghu_test_transient_port")

    fp = auth._token_fingerprint("ghu_test_transient_port")
    fail_until, _ = auth._exchange_failure_cache[fp]
    ttl_used = fail_until - before
    # Must use transient TTL (15s), NOT auth-denied TTL (60s).
    assert ttl_used < 30.0
    auth.invalidate_copilot_cache()


def test_gateway_direct_fallback_raises_auth_error_on_copilot_403(monkeypatch):
    from aja.orchestration.gateway import AuthenticationError, LLMGateway

    class Err403(Exception):
        status_code = 403

    class FakeCompletions:
        async def create(self, **kwargs):
            raise Err403("forbidden sk-secret-1234567890")

    class FakeClient:
        chat = MagicMock(completions=FakeCompletions())

    async def scenario():
        gw = LLMGateway(provider="openrouter", api_key="k")
        gw.provider = "copilot"
        monkeypatch.setattr(gw, "_get_adapter", lambda: None)
        monkeypatch.setattr(gw, "_get_openai_client", lambda: FakeClient())

        with pytest.raises(AuthenticationError):
            await gw.chat(model="gpt-4o-mini", prompt="hi")

        with pytest.raises(AuthenticationError):
            async for _ in gw.chat_stream(model="gpt-4o-mini", prompt="hi"):
                pass

        await gw.close()

    asyncio.run(scenario())


def test_aja_main_does_not_call_load_dotenv_override():
    main_path = Path(__file__).resolve().parents[4] / "libs" / "aja-core" / "aja" / "main.py"
    source = main_path.read_text(encoding="utf-8")
    assert "load_dotenv(override=True)" not in source
