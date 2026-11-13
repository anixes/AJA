"""
Unit tests for Zero Data Loss Vector Schema Migration in VectorMemory.
Verifies that changing embedding model dimension:
1. Archives existing table data into {table_name}_v{old_dim} without data loss.
2. Preserves all rows (text, metadata, timestamp).
3. Updates the active table dimension and sets provisional vectors/re-indexes cleanly.
4. Does not recursively archive already-versioned tables.
"""

import json
import pytest
import pyarrow as pa
from aja.memory.vector import VectorMemory
from aja.memory import manager as mm
import aja.memory.vector as vmod
from aja.embeddings import service as emb


@pytest.fixture(autouse=True)
def clean_state():
    mm.reset_memory_managers()
    yield
    mm.reset_memory_managers()


@pytest.fixture
def temp_memory_mgr(tmp_path, monkeypatch):
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    mgr = mm.MemoryManager(db_path=tmp_path / "lancedb")
    monkeypatch.setattr(mm, "_instance", mgr)
    monkeypatch.setattr(vmod, "get_memory_manager", lambda: mgr)
    return mgr


def test_vector_migration_preserves_all_data(temp_memory_mgr, monkeypatch):
    # 1. Start with 384D
    monkeypatch.setattr(emb, "get_model_dimension", lambda model_key=None: 384)
    service_mock = emb.get_embedding_service()
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 384)
    monkeypatch.setattr(vmod, "get_embedding_service", lambda: service_mock)

    vm384 = VectorMemory(table_name="test_preserve", db=temp_memory_mgr.db)
    for i in range(5):
        vm384.add(f"Message {i}", [0.1 * i] * 384, {"idx": i})
    assert vm384.count() == 5
    assert vm384.get_dimension() == 384

    # 2. Switch dimension to 1024D
    monkeypatch.setattr(emb, "get_model_dimension", lambda model_key=None: 1024)
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 1024)
    monkeypatch.setattr(service_mock, "embed_many", lambda texts: [[0.5] * 1024 for _ in texts])

    vm1024 = VectorMemory(table_name="test_preserve", db=temp_memory_mgr.db)

    # 3. Verify zero data loss in active table
    assert vm1024.count() == 5
    assert vm1024.get_dimension() == 1024

    # 4. Verify archive table was created with original 384D vectors
    archive_tbl = temp_memory_mgr.db.open_table("test_preserve_v384")
    assert archive_tbl.count_rows() == 5
    vec_type = archive_tbl.schema.field("vector").type
    archive_dim = getattr(vec_type, "list_size", getattr(vec_type, "value_length", None))
    assert archive_dim == 384

    # 5. Verify records in active table preserved texts and metadata
    active_rows = temp_memory_mgr.db.open_table("test_preserve").to_arrow().to_pylist()
    texts = [r["text"] for r in active_rows]
    assert texts == [f"Message {i}" for i in range(5)]
    for r in active_rows:
        meta = json.loads(r["metadata"])
        assert meta.get("migrated_from_dim") == 384
        assert meta.get("migrated_to_dim") == 1024


def test_vector_migration_fallback_placeholder_when_embedding_fails(temp_memory_mgr, monkeypatch):
    # 1. Start with 384D
    service_mock = emb.get_embedding_service()
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 384)
    monkeypatch.setattr(vmod, "get_embedding_service", lambda: service_mock)

    vm384 = VectorMemory(table_name="test_fallback", db=temp_memory_mgr.db)
    vm384.add("Critical data", [0.2] * 384, {"priority": "high"})
    assert vm384.count() == 1

    # 2. Switch dimension to 768D but embedding service throws an error
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 768)

    def fail_embed_many(texts):
        raise RuntimeError("Model weights offline")

    monkeypatch.setattr(service_mock, "embed_many", fail_embed_many)

    vm768 = VectorMemory(table_name="test_fallback", db=temp_memory_mgr.db)
    assert vm768.count() == 1
    assert vm768.get_dimension() == 768

    # 3. Check that placeholder vector was written and tagged with needs_reindex
    active_rows = temp_memory_mgr.db.open_table("test_fallback").to_arrow().to_pylist()
    meta = json.loads(active_rows[0]["metadata"])
    assert meta.get("needs_reindex") is True
    assert meta.get("migrated_from_dim") == 384
    assert meta.get("migrated_to_dim") == 768
    assert len(active_rows[0]["vector"]) == 768
    assert all(v == 0.0 for v in active_rows[0]["vector"])


def test_search_on_migrated_table_does_not_crash(temp_memory_mgr, monkeypatch):
    service_mock = emb.get_embedding_service()
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 384)
    monkeypatch.setattr(vmod, "get_embedding_service", lambda: service_mock)

    vm = VectorMemory(table_name="test_search_mig", db=temp_memory_mgr.db)
    vm.add("Hello world", [0.5] * 384)

    # Migrate to 768D
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 768)
    monkeypatch.setattr(service_mock, "embed_many", lambda texts: [[0.1] * 768 for _ in texts])
    vm_migrated = VectorMemory(table_name="test_search_mig", db=temp_memory_mgr.db)

    # Search with 768D query vector
    results = vm_migrated.search([0.1] * 768, limit=2)
    assert isinstance(results, list)

    # Search with wrong dimension returns [] safely without crashing
    assert vm_migrated.search([0.1] * 384, limit=2) == []


def test_empty_table_dimension_update_creates_no_orphan_archive(temp_memory_mgr, monkeypatch):
    service_mock = emb.get_embedding_service()
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 384)
    monkeypatch.setattr(vmod, "get_embedding_service", lambda: service_mock)

    vm = VectorMemory(table_name="test_empty", db=temp_memory_mgr.db)
    assert vm.count() == 0

    monkeypatch.setattr(service_mock, "get_dimension", lambda: 1024)
    vm2 = VectorMemory(table_name="test_empty", db=temp_memory_mgr.db)
    assert vm2.get_dimension() == 1024
    assert "test_empty_v384" not in mm.list_tables_defensive(temp_memory_mgr.db)


def test_archive_tables_are_not_recursively_archived(temp_memory_mgr, monkeypatch):
    service_mock = emb.get_embedding_service()
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 384)
    monkeypatch.setattr(vmod, "get_embedding_service", lambda: service_mock)

    # Create archive table directly
    vm_arch = VectorMemory(table_name="test_archive_v384", db=temp_memory_mgr.db)
    vm_arch.add("Historical entry", [0.3] * 384)

    # If dimension changes, versioned archive should not spawn another archive
    monkeypatch.setattr(service_mock, "get_dimension", lambda: 1024)
    vm_arch_reopen = VectorMemory(table_name="test_archive_v384", db=temp_memory_mgr.db)
    assert vm_arch_reopen.count() == 1
    assert "test_archive_v384_v384" not in mm.list_tables_defensive(temp_memory_mgr.db)
