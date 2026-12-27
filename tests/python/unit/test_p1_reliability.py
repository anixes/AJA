"""Unit tests verifying all P1 reliability fixes.

Covers:
- BatonManager.cleanup_expired() (close-before-unlink, malformed JSON, path traversal guard,
  orphan .arrow sweep, _IN_MEMORY_BATONS eviction)
- maintenance.py (no import-time logging.basicConfig, reflection-before-cleanup order,
  aja_territory_knowledge compaction, BatonManager + HandoverManager cleanup)
- serve.py (managed maintenance daemon thread, gated periodic Google Calendar sync)
- obsidian_store.py & vault_indexer.py (dot-dir vault, excluded dirs inside vault, lazy
  EntityRegistry, no bge-m3/table-create when table absent, warning on vector error,
  AJAPaths delegation, PyYAML frontmatter parsing, lazy default vault path)
- experience_store.py (post-restart retrieve_similar merges LanceDB + memory, sync_from_db
  parses metadata_json and merges/dedupes, fastembed/ prefix strip, future timestamp clamp,
  empty store immediately after __init__, logger.warning instead of print)
- graph_sync.py (calendar_ids forwarded to list_events)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# 1. BatonManager.cleanup_expired()
# ---------------------------------------------------------------------------


def test_baton_cleanup_handles_malformed_traversal_orphans_and_cache(tmp_path, monkeypatch, caplog):
    import aja.runtime.handover as handover_mod

    baton_dir = tmp_path / "batons"
    baton_dir.mkdir()
    outside_arrow = tmp_path / "outside_secret.arrow"
    outside_arrow.write_bytes(b"DO_NOT_DELETE")

    monkeypatch.setattr(handover_mod, "DATA_DIR", tmp_path)
    mgr = handover_mod.BatonManager()
    mgr.clear_memory_cache()

    now = time.time()

    # 1. Expired valid baton with companion arrow inside baton_dir -> both deleted + cache evicted
    exp_arrow = baton_dir / "baton_EXP001.arrow"
    exp_arrow.write_bytes(b"expired")
    exp_json = baton_dir / "baton_EXP001.json"
    exp_json.write_text(
        json.dumps({"code": "EXP001", "timestamp": now - 7200, "ttl": 3600, "arrow_ref": str(exp_arrow)}),
        encoding="utf-8",
    )

    # 2. Expired baton with arrow_ref attempting path traversal -> json deleted, outside file preserved!
    trav_json = baton_dir / "baton_TRV001.json"
    trav_json.write_text(
        json.dumps({"code": "TRV001", "timestamp": now - 7200, "ttl": 3600, "arrow_ref": str(outside_arrow)}),
        encoding="utf-8",
    )

    # 3. Malformed JSON -> skipped with warning, no crash
    bad_json = baton_dir / "baton_BAD001.json"
    bad_json.write_text("{not valid json", encoding="utf-8")

    # 4. Live baton referencing a non-expired arrow -> both preserved
    live_arrow = baton_dir / "baton_LIV001.arrow"
    live_arrow.write_bytes(b"live")
    live_json = baton_dir / "baton_LIV001.json"
    live_json.write_text(
        json.dumps({"code": "LIV001", "timestamp": now, "ttl": 3600, "arrow_ref": str(live_arrow)}),
        encoding="utf-8",
    )

    # 5. Orphaned .arrow past TTL (no .json) -> swept
    old_orphan = baton_dir / "orphan_old.arrow"
    old_orphan.write_bytes(b"old-orphan")
    os.utime(old_orphan, (now - 7200, now - 7200))

    # 6. Recent orphaned .arrow within TTL -> preserved
    new_orphan = baton_dir / "orphan_new.arrow"
    new_orphan.write_bytes(b"new-orphan")
    os.utime(new_orphan, (now, now))

    # Populate in-memory cache: one expired by TTL, one referenced by EXP001, one fresh
    with handover_mod._BATON_LOCK:
        handover_mod._IN_MEMORY_BATONS["EXP001"] = (now, b"exp")
        handover_mod._IN_MEMORY_BATONS["STALE1"] = (now - 7200, b"stale")
        handover_mod._IN_MEMORY_BATONS["LIV001"] = (now, b"live")

    with caplog.at_level(logging.WARNING, logger="aja.runtime.handover"):
        mgr.cleanup_expired()

    assert not exp_json.exists()
    assert not exp_arrow.exists()
    assert not trav_json.exists()
    assert outside_arrow.exists(), "Path traversal arrow_ref MUST NOT be deleted!"
    assert bad_json.exists()
    assert live_json.exists()
    assert live_arrow.exists()
    assert not old_orphan.exists()
    assert new_orphan.exists()

    with handover_mod._BATON_LOCK:
        assert "EXP001" not in handover_mod._IN_MEMORY_BATONS
        assert "STALE1" not in handover_mod._IN_MEMORY_BATONS
        assert "LIV001" in handover_mod._IN_MEMORY_BATONS

    assert any("malformed" in r.getMessage().lower() or "unreadable" in r.getMessage().lower() for r in caplog.records)
    assert any("escapes baton directory" in r.getMessage().lower() for r in caplog.records)
    mgr.clear_memory_cache()


def test_baton_cleanup_empty_ref_unhashable_code_and_live_cross_ref(tmp_path, monkeypatch, caplog):
    import aja.runtime.handover as handover_mod

    baton_dir = tmp_path / "batons"
    baton_dir.mkdir()
    monkeypatch.setattr(handover_mod, "DATA_DIR", tmp_path)
    mgr = handover_mod.BatonManager()
    mgr.clear_memory_cache()

    now = time.time()

    # Non-empty RAM cache so dict.pop(unhashable, None) actually raises TypeError if unguarded
    with handover_mod._BATON_LOCK:
        handover_mod._IN_MEMORY_BATONS["LIV002"] = (now, b"live")

    # 1. Expired baton with empty string arrow_ref must NOT try to unlink baton_dir
    empty_json = baton_dir / "baton_EMP001.json"
    empty_json.write_text(
        json.dumps({"code": "EMP001", "timestamp": now - 7200, "ttl": 3600, "arrow_ref": ""}),
        encoding="utf-8",
    )

    # 2. Expired baton with unhashable list code must NOT crash cleanup
    list_json = baton_dir / "baton_LST001.json"
    list_json.write_text(
        json.dumps({"code": ["BAD"], "timestamp": now - 7200, "ttl": 3600}),
        encoding="utf-8",
    )

    # 3. Expired baton pointing at a live baton's arrow inside baton_dir must NOT delete it
    live_arrow = baton_dir / "baton_LIV002.arrow"
    live_arrow.write_bytes(b"live-arrow")
    live_json = baton_dir / "baton_LIV002.json"
    live_json.write_text(
        json.dumps({"code": "LIV002", "timestamp": now, "ttl": 3600, "arrow_ref": str(live_arrow)}),
        encoding="utf-8",
    )
    evil_json = baton_dir / "baton_EVL001.json"
    evil_json.write_text(
        json.dumps({"code": "EVL001", "timestamp": now - 7200, "ttl": 3600, "arrow_ref": str(live_arrow)}),
        encoding="utf-8",
    )

    # 4. Subsequent expired baton after unhashable code must still be deleted
    after_json = baton_dir / "baton_AFT001.json"
    after_json.write_text(
        json.dumps({"code": "AFT001", "timestamp": now - 7200, "ttl": 3600}),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="aja.runtime.handover"):
        mgr.cleanup_expired()

    assert not empty_json.exists()
    assert not list_json.exists()
    assert not evil_json.exists()
    assert not after_json.exists()
    assert live_json.exists()
    assert live_arrow.exists(), "Live baton arrow referenced by an expired baton MUST survive!"
    assert baton_dir.exists()
    assert not any("access is denied" in r.getMessage().lower() for r in caplog.records)
    mgr.clear_memory_cache()


# ---------------------------------------------------------------------------
# 2. maintenance.py
# ---------------------------------------------------------------------------


def test_maintenance_import_does_not_call_basicconfig():
    code = (
        "import logging, sys; "
        "before = len(logging.getLogger().handlers); "
        "import aja.utils.maintenance; "
        "after = len(logging.getLogger().handlers); "
        "assert before == 0 and after == 0, f'before={before}, after={after}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_maintenance_cycle_order_and_tables(monkeypatch):
    import aja.utils.maintenance as maint_mod
    import aja.autonomy.reflection as refl_mod
    import aja.runtime.handover as rt_handover_mod
    import aja.orchestration.handover as orch_handover_mod
    import aja.memory.territory as territory_mod

    call_order = []
    compacted_tables = []

    fake_mem = SimpleNamespace(
        prune_events=lambda **kw: None,
        cleanup_old_tasks=lambda **kw: None,
        cleanup_old_approvals=lambda **kw: None,
    )

    class FakeMgr:
        def compact_table(self, name):
            compacted_tables.append(name)
            return True

    async def fake_run_reflection():
        call_order.append("reflection")

    class FakeBatonMgr:
        def cleanup_expired(self):
            call_order.append("baton_cleanup")

    class FakeOrchHandover:
        def cleanup_expired(self):
            call_order.append("handover_cleanup")

    class FakeScanner:
        async def scan_all(self):
            call_order.append("territory_scan")

    monkeypatch.setattr(maint_mod, "get_memory_manager", lambda: FakeMgr())
    monkeypatch.setattr(maint_mod, "cleanup_core_tasks", lambda **kw: None)
    monkeypatch.setattr(maint_mod, "cleanup_old_entries", lambda **kw: None)
    monkeypatch.setattr(maint_mod, "cleanup_old_decisions", lambda **kw: None)
    monkeypatch.setattr(maint_mod, "cleanup_old_failures", lambda **kw: None)
    monkeypatch.setattr(refl_mod, "run_reflection", fake_run_reflection)
    monkeypatch.setattr(rt_handover_mod, "BatonManager", FakeBatonMgr)
    monkeypatch.setattr(orch_handover_mod, "HandoverManager", FakeOrchHandover)
    monkeypatch.setattr(territory_mod, "TerritoryScanner", FakeScanner)

    maint_mod.run_maintenance_cycle(mem=fake_mem)

    assert "aja_territory_knowledge" in compacted_tables
    assert call_order.index("reflection") < call_order.index("baton_cleanup")
    assert "handover_cleanup" in call_order
    assert "territory_scan" in call_order


# ---------------------------------------------------------------------------
# 3. serve.py
# ---------------------------------------------------------------------------


@pytest.fixture()
def _minimal_serve_fakes(monkeypatch):
    import aja.runtime.serve as serve_mod
    import uvicorn
    import aja.assistant as assistant_pkg

    async def fake_gateway():
        await asyncio.sleep(3600)

    async def fake_autonomy(stop_event=None):
        while not (stop_event and stop_event.is_set()):
            await asyncio.sleep(0.01)

    class FakeScheduler:
        def start(self):
            pass

        async def stop_async(self):
            pass

    class FakeUvicornServer:
        def __init__(self, config):
            self.should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(serve_mod, "run_gateway", fake_gateway)
    monkeypatch.setattr(serve_mod, "main_loop", fake_autonomy)
    monkeypatch.setattr(serve_mod, "CronScheduler", FakeScheduler)
    monkeypatch.setattr(uvicorn, "Server", FakeUvicornServer)
    monkeypatch.setattr(assistant_pkg, "register_briefing_jobs", lambda s, **kw: [], raising=False)
    return serve_mod


@pytest.mark.anyio
async def test_serve_starts_and_stops_maintenance_thread(_minimal_serve_fakes, monkeypatch):
    import aja.utils.maintenance as maint_mod
    import aja.config as config_mod

    serve_mod = _minimal_serve_fakes
    started = threading.Event()
    stopped = threading.Event()

    def fake_run_maintenance(stop_event=None):
        started.set()
        if stop_event is not None:
            stop_event.wait(5.0)
        stopped.set()

    monkeypatch.setattr(serve_mod, "_MAINTENANCE_STARTUP_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(maint_mod, "run_maintenance", fake_run_maintenance)
    monkeypatch.setattr(config_mod.CONFIG, "google_calendar", None)

    stop_event = asyncio.Event()

    async def stop_later():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(stop_later())
    try:
        await asyncio.wait_for(serve_mod.serve(stop_event), timeout=5.0)
    finally:
        stopper.cancel()

    assert started.is_set()
    assert stopped.is_set()


@pytest.mark.anyio
async def test_serve_calendar_sync_gated_and_handles_errors(_minimal_serve_fakes, monkeypatch, caplog):
    import aja.utils.maintenance as maint_mod
    import aja.config as config_mod
    import aja.calendar.graph_sync as graph_sync_mod
    from aja.config_schema import GoogleCalendarSettings

    serve_mod = _minimal_serve_fakes
    monkeypatch.setattr(maint_mod, "run_maintenance", lambda stop_event=None: stop_event.wait(5.0))

    calls = []

    def fake_sync(graph=None, days_ahead=7, calendar_ids=None):
        calls.append(calendar_ids)
        raise RuntimeError("Google Calendar not connected")

    monkeypatch.setattr(graph_sync_mod, "sync_to_graph", fake_sync)

    # Disabled -> must NOT call sync_to_graph
    monkeypatch.setattr(
        config_mod.CONFIG,
        "google_calendar",
        GoogleCalendarSettings(enabled=False, calendar_ids=["work@example.com"], sync_interval_minutes=15),
    )
    stop1 = asyncio.Event()
    t1 = asyncio.create_task(asyncio.sleep(0.05))
    async def _set1():
        await t1
        stop1.set()
    s1 = asyncio.create_task(_set1())
    await asyncio.wait_for(serve_mod.serve(stop1), timeout=5.0)
    await s1
    assert calls == []

    # Enabled + RuntimeError -> caught cleanly, logged at INFO, forwards calendar_ids
    monkeypatch.setattr(
        config_mod.CONFIG,
        "google_calendar",
        GoogleCalendarSettings(enabled=True, calendar_ids=["primary", "work@example.com"], sync_interval_minutes=15),
    )
    stop2 = asyncio.Event()
    async def _set2():
        await asyncio.sleep(0.08)
        stop2.set()
    s2 = asyncio.create_task(_set2())
    with caplog.at_level(logging.INFO, logger="aja.runtime.serve"):
        await asyncio.wait_for(serve_mod.serve(stop2), timeout=5.0)
    await s2

    assert calls == [["primary", "work@example.com"]]
    assert any("Google Calendar sync skipped" in r.getMessage() for r in caplog.records)

    # Enabled + ImportError -> also caught cleanly without crashing
    def fake_sync_import_err(graph=None, days_ahead=7, calendar_ids=None):
        raise ImportError("Install aja[calendar]")

    monkeypatch.setattr(graph_sync_mod, "sync_to_graph", fake_sync_import_err)
    caplog.clear()
    stop3 = asyncio.Event()
    async def _set3():
        await asyncio.sleep(0.08)
        stop3.set()
    s3 = asyncio.create_task(_set3())
    with caplog.at_level(logging.INFO, logger="aja.runtime.serve"):
        await asyncio.wait_for(serve_mod.serve(stop3), timeout=5.0)
    await s3
    assert any("Google Calendar sync skipped" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 4. obsidian_store.py & vault_indexer.py
# ---------------------------------------------------------------------------


def test_obsidian_store_dot_dir_vault_and_lazy_entity_registry(tmp_path, monkeypatch):
    from aja.memory.obsidian_store import ObsidianVaultStore
    import aja.memory.manager as manager_mod
    import aja.embeddings.service as emb_mod

    dot_vault = tmp_path / ".aja" / "vault"
    store = ObsidianVaultStore(vault_path=dot_vault)

    # EntityRegistry must be lazy — Knowledge/ must NOT exist yet
    assert not (dot_vault / "Knowledge").exists()
    reg = store.entity_registry
    assert reg is not None

    # Create a real note under the dot-dir vault and excluded notes inside .obsidian / Templates
    note_id = store.record_memory(content="Quantum lattice architecture design note", tags=["quantum"])
    (dot_vault / ".obsidian").mkdir(exist_ok=True)
    (dot_vault / ".obsidian" / "ignored.md").write_text("Quantum lattice ignored", encoding="utf-8")
    (dot_vault / "Templates").mkdir(exist_ok=True)
    (dot_vault / "Templates" / "tmpl.md").write_text("Quantum lattice template", encoding="utf-8")

    # Point memory manager at an empty temp DB so vault_multimodal_memory is absent
    empty_db = MagicMock()
    empty_db.list_tables.return_value = SimpleNamespace(tables=[])
    fake_mgr = SimpleNamespace(db=empty_db)
    monkeypatch.setattr(manager_mod, "get_memory_manager", lambda: fake_mgr)

    # Ensure bge-m3 embedding service is NEVER called when table is absent
    called_emb = []
    monkeypatch.setattr(emb_mod, "get_embedding_service", lambda **kw: called_emb.append(kw))

    hits = store.search_vault("Quantum lattice")
    assert [h.id for h in hits] == [note_id]
    assert called_emb == [], "bge-m3 must not be invoked when vault_multimodal_memory table is absent!"
    empty_db.create_table.assert_not_called()

    # _rebuild_index_cache should also find the note in dot-dir vault and skip excluded dirs
    store._rebuild_index_cache()
    assert note_id in store._id_to_path_cache
    assert "ignored" not in store._id_to_path_cache
    assert "tmpl" not in store._id_to_path_cache


def test_obsidian_store_search_logs_warning_on_vector_error(tmp_path, monkeypatch, caplog):
    from aja.memory.obsidian_store import ObsidianVaultStore
    import aja.memory.manager as manager_mod

    store = ObsidianVaultStore(vault_path=tmp_path / "vault")
    store.record_memory(content="Fallback lexical note", tags=["resilience"])

    monkeypatch.setattr(manager_mod, "get_memory_manager", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    with caplog.at_level(logging.WARNING, logger="aja.memory.obsidian_store"):
        hits = store.search_vault("Fallback lexical")

    assert len(hits) == 1
    assert any("semantic vector search failed" in r.getMessage().lower() for r in caplog.records)


def test_obsidian_store_populated_vector_search_and_category_parent_dir(tmp_path, monkeypatch):
    from aja.memory.obsidian_store import ObsidianVaultStore
    from aja.memory.vector import MultimodalVectorMemory
    import aja.memory.manager as manager_mod
    import aja.embeddings.service as emb_mod

    # Vault inside a parent directory named 'facts' must still find loose notes
    vdir = tmp_path / "facts" / "vault"
    store = ObsidianVaultStore(vault_path=vdir)
    (vdir / "loose.md").write_text("Loose note about zeppelin dirigibles", encoding="utf-8")
    nid = store.record_memory(content="Unrelated baking recipe", tags=["baking"])

    fake_tbl = MagicMock()
    fake_tbl.count_rows.return_value = 1
    fake_db = MagicMock()
    fake_db.list_tables.return_value = SimpleNamespace(tables=["vault_multimodal_memory"])
    fake_db.open_table.return_value = fake_tbl
    monkeypatch.setattr(manager_mod, "get_memory_manager", lambda: SimpleNamespace(db=fake_db))
    fake_emb = MagicMock()
    fake_emb.embed_query.return_value = [0.1] * 1024
    monkeypatch.setattr(emb_mod, "get_embedding_service", lambda **kw: fake_emb)
    monkeypatch.setattr(
        MultimodalVectorMemory,
        "search_column",
        lambda self, **kw: [{"file_path": f"{nid}.md", "score": 0.1}],
    )

    lex_hits = store.search_vault("zeppelin dirigibles")
    assert any(h.id == "loose" for h in lex_hits)

    vec_hits = store.search_vault("query with zero lexical overlap")
    assert [h.id for h in vec_hits] == [nid]
    fake_emb.embed_query.assert_called()


def test_obsidian_store_delegates_default_to_ajapaths(tmp_path, monkeypatch):
    from aja.memory.obsidian_store import ObsidianVaultStore
    from aja.paths import AJAPaths

    target = tmp_path / "ajapaths_vault"
    monkeypatch.delenv("AJA_VAULT_PATH", raising=False)
    monkeypatch.delenv("OBSIDIAN_VAULT_PATH", raising=False)
    monkeypatch.setattr(AJAPaths, "get_vault_path", classmethod(lambda cls: target))

    store = ObsidianVaultStore()
    assert store.get_vault_path() == target.resolve()


def test_vault_indexer_yaml_frontmatter_and_lazy_default(tmp_path, monkeypatch, caplog):
    from aja.memory import vault_indexer as vi_mod
    from aja.paths import AJAPaths

    assert not hasattr(vi_mod, "DEFAULT_VAULT_PATH")

    raw = (
        "---\r\n"
        "title: Multi-line test\r\n"
        "published: true\r\n"
        "tags:\r\n"
        "  - alpha\r\n"
        "  - beta\r\n"
        "nested:\r\n"
        "  key: value\r\n"
        "---\r\n"
        "# Heading\r\n\r\nBody text.\r\n"
    )
    meta, tags, body = vi_mod.VaultIndexer._parse_frontmatter(raw)
    assert tags == ["alpha", "beta"]
    assert meta["title"] == "Multi-line test"
    assert meta["published"] is True
    assert meta["nested"] == {"key": "value"}
    assert body.startswith("# Heading")

    # Malformed YAML logs warning and does not crash
    bad_raw = "---\ntags: [unclosed\n---\nSafe body"
    with caplog.at_level(logging.WARNING, logger="aja.memory.vault_indexer"):
        b_meta, b_tags, b_body = vi_mod.VaultIndexer._parse_frontmatter(bad_raw)
    assert b_meta == {}
    assert b_tags == []
    assert b_body == "Safe body"
    assert any("invalid yaml frontmatter" in r.getMessage().lower() for r in caplog.records)

    # Edge cases: empty frontmatter (LF/CRLF), non-delimiter ---prefix, null tag entries
    e_meta, e_tags, e_body = vi_mod.VaultIndexer._parse_frontmatter("---\n---\nBody text")
    assert (e_meta, e_tags, e_body) == ({}, [], "Body text")
    c_meta, c_tags, c_body = vi_mod.VaultIndexer._parse_frontmatter("---\r\n---\r\nCRLF body")
    assert (c_meta, c_tags, c_body) == ({}, [], "CRLF body")
    p_text = "---\ntitle: hi\n---not-a-fence\nBody"
    assert vi_mod.VaultIndexer._parse_frontmatter(p_text) == ({}, [], p_text)
    n_meta, n_tags, n_body = vi_mod.VaultIndexer._parse_frontmatter(
        '---\ntags:\n  - alpha\n  - null\n  - ""\n---\nBody'
    )
    assert n_meta == {}
    assert n_tags == ["alpha"]
    assert n_body == "Body"

    # Lazy default path resolved dynamically
    target = tmp_path / "dynamic_vault"
    monkeypatch.setattr(AJAPaths, "get_vault_path", classmethod(lambda cls: target))
    mock_mm = MagicMock()
    mock_mm.db.list_tables.return_value = SimpleNamespace(tables=["vault_index_metadata"])
    indexer = vi_mod.VaultIndexer(multimodal_memory=mock_mm, embedding_service=MagicMock())
    assert indexer.vault_path == target.resolve()


# ---------------------------------------------------------------------------
# 5. experience_store.py
# ---------------------------------------------------------------------------


def test_experience_store_post_restart_merge_and_metadata(tmp_path):
    from aja.memory.experience_store import ExperienceStore
    from aja.memory.manager import reset_lancedb_connections

    db_dir = tmp_path / "exp_p1_db"
    try:
        s1 = ExperienceStore(db_path=db_dir)
        id1 = s1.save(
            goal="configure nginx reverse proxy",
            plan={"steps": ["install", "config"]},
            result={"success": False, "error": "SyntaxError in nginx.conf"},
            metrics={"latency": 2.75},
            reward=0.1,
            reflection="Always run nginx -t before reload.",
        )

        # Simulate restart
        s2 = ExperienceStore(db_path=db_dir)
        assert s2.store == []  # Preserved contract: empty immediately after __init__()

        # Save a new unrelated experience so s2.store is non-empty!
        id2 = s2.save(
            goal="rotate tls certificates",
            plan={"steps": ["certbot renew"]},
            result={"success": True},
            metrics={"latency": 0.5},
            reward=1.0,
        )

        # retrieve_similar MUST still find persisted id1 even though s2.store is non-empty
        hits = s2.retrieve_similar("configure nginx reverse proxy", top_k=2)
        hit_ids = [h["experience_id"] for h in hits]
        assert id1 in hit_ids
        assert hit_ids[0] == id1

        # sync_from_db must preserve metadata_json fields AND merge/dedupe without clobbering
        unpersisted = {
            "experience_id": "exp_local_only",
            "goal": "local only",
            "timestamp": time.time(),
            "embedding_model": s2.embedding_service.get_model_name(),
        }
        s2.store.append(unpersisted)
        total = s2.sync_from_db()
        ids_in_mem = [r["experience_id"] for r in s2.store]
        assert total == 3
        assert len(ids_in_mem) == 3
        assert set(ids_in_mem) == {id1, id2, "exp_local_only"}

        rec1 = next(r for r in s2.store if r["experience_id"] == id1)
        assert rec1["fail_reason"] == "SyntaxError in nginx.conf"
        assert rec1["reflection"] == "Always run nginx -t before reload."
        assert rec1["latency"] == pytest.approx(2.75)
        assert rec1["plan_type"] == "dict"
        assert rec1["metrics"] == {"latency": 2.75}
    finally:
        reset_lancedb_connections()


def test_experience_store_fastembed_strip_and_future_timestamp_clamp(tmp_path):
    from aja.memory.experience_store import ExperienceStore
    from aja.memory.manager import reset_lancedb_connections

    db_dir = tmp_path / "exp_p1_norm"
    try:
        store = ExperienceStore(db_path=db_dir)
        emb = store.embedding_service.embed("hello world")
        curr_model = store.embedding_service.get_model_name()
        store.store.append(
            {
                "experience_id": "exp_future",
                "goal": "hello world",
                "goal_embedding": emb,
                "embedding_model": f"fastembed/{curr_model}",
                "timestamp": time.time() + 36000.0,  # 10 hours in the future
                "success": True,
            }
        )
        scored = store._score_memory_candidates("hello world")
        assert len(scored) == 1
        score, rec = scored[0]
        assert rec["experience_id"] == "exp_future"
        assert score <= 1.0001, "Future timestamp must be clamped to elapsed_hours >= 0 (no >1 decay boost)"
    finally:
        reset_lancedb_connections()


def test_experience_store_numpy_embedding_top_k_zero_and_bad_latency(tmp_path):
    import numpy as np
    from aja.memory.experience_store import ExperienceStore
    from aja.memory.manager import reset_lancedb_connections

    db_dir = tmp_path / "exp_p1_edge"
    try:
        store = ExperienceStore(db_path=db_dir)
        emb = np.array(store.embedding_service.embed("numpy vector"), dtype=np.float32)
        store.store.append(
            {
                "experience_id": "exp_np",
                "goal": "numpy vector",
                "goal_embedding": emb,
                "embedding_model": store.embedding_service.get_model_name(),
                "timestamp": time.time(),
                "success": True,
            }
        )
        scored = store._score_memory_candidates("numpy vector")
        assert len(scored) == 1
        assert store.retrieve_similar("numpy vector", top_k=0) == []

        rec = store._row_to_record(
            {"experience_id": "exp_bad_lat", "metadata_json": json.dumps({"latency": "bad"})}
        )
        assert rec["latency"] == 0.0
    finally:
        reset_lancedb_connections()


def test_experience_store_stability_guard_logs_warning(tmp_path, caplog):
    from aja.memory.experience_store import ExperienceStore
    from aja.memory.manager import reset_lancedb_connections

    db_dir = tmp_path / "exp_p1_stab"
    try:
        store = ExperienceStore(db_path=db_dir)
        with caplog.at_level(logging.WARNING, logger="aja.memory.experience_store"):
            for i in range(10):
                store.save(
                    goal=f"fail {i}",
                    plan=[],
                    result={"success": False, "error": "boom"},
                    metrics={"latency": 0.1},
                )
        assert store.learning_enabled is False
        assert any("STABILITY GUARD" in r.getMessage() for r in caplog.records)
    finally:
        reset_lancedb_connections()


# ---------------------------------------------------------------------------
# 6. graph_sync.py
# ---------------------------------------------------------------------------


def test_graph_sync_forwards_calendar_ids(monkeypatch, tmp_path):
    import aja.calendar.graph_sync as graph_sync_mod
    from aja.cognitive.temporal_graph import BiTemporalEntityGraph

    received = {}
    now = datetime.now(timezone.utc)

    def fake_list(time_min, time_max, calendar_ids=None):
        received["calendar_ids"] = calendar_ids
        return [
            {
                "id": "e1",
                "title": "Team Review",
                "start_iso": (now + timedelta(hours=1)).isoformat(),
                "end_iso": (now + timedelta(hours=2)).isoformat(),
                "location": "",
                "description": "",
                "html_link": "",
            }
        ]

    monkeypatch.setattr(graph_sync_mod, "list_events", fake_list)
    graph = BiTemporalEntityGraph(db_path=tmp_path / "graph.db")

    synced = graph_sync_mod.sync_to_graph(graph=graph, days_ahead=3, calendar_ids=["primary", "team@example.com"])
    assert synced == ["[cal] Team Review"]
    assert received["calendar_ids"] == ["primary", "team@example.com"]
