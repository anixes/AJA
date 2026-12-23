"""
test_vault_indexer_and_api.py - Unit test suite for Vault Indexer and /v1/embeddings API
"""

import os
import pytest
from pathlib import Path
from unittest.mock import MagicMock

from aja.memory.vault_indexer import MarkdownHeadingChunker, VaultIndexer


def test_markdown_heading_chunker_basic():
    text = "# Title\n\nIntroduction paragraph.\n\n## Section 1\n\nContent for section 1.\n\n## Section 2\n\nContent for section 2."
    chunks = MarkdownHeadingChunker.chunk_markdown(
        text=text,
        note_id="test_note",
        file_path="test_note.md",
        frontmatter_tags=["ai", "architecture"],
        frontmatter_meta={"type": "spec"},
    )
    assert len(chunks) >= 1
    assert chunks[0]["tags"] == ["ai", "architecture"]
    assert chunks[0]["metadata"]["type"] == "spec"
    assert chunks[0]["total_chunks"] == len(chunks)


def test_vault_indexer_incremental(tmp_path):
    vault_dir = tmp_path / "PersonalVault"
    vault_dir.mkdir()
    
    note1 = vault_dir / "note1.md"
    note1.write_text("# Note 1\n\nThis is a test note about BGE-M3 and AJA.", encoding="utf-8")
    
    mock_mm = MagicMock()
    mock_mm.table_name = "vault_multimodal_memory"
    mock_mm.DEFAULT_BGE_DIM = 1024
    mock_mm.DEFAULT_GEMMA_DIM = 768
    
    mock_db = MagicMock()
    mock_tbl = MagicMock()
    mock_db.open_table.return_value = mock_tbl
    mock_db.create_table.return_value = mock_tbl
    mock_mm.db = mock_db
    
    mock_emb = MagicMock()
    mock_emb.embed_many.return_value = [[0.1] * 1024]
    
    indexer = VaultIndexer(vault_path=vault_dir, multimodal_memory=mock_mm, embedding_service=mock_emb)
    stats = indexer.index_vault(force=False)
    
    assert stats["total_vault_notes"] == 1
    assert stats["indexed_files"] == 1
    assert stats["indexed_chunks"] >= 1
    assert mock_tbl.add.called


def test_v1_embeddings_schema(monkeypatch):
    from fastapi.testclient import TestClient
    import aja.api.bridge as bridge

    token = "test-v1-token"
    monkeypatch.setattr(bridge, "API_TOKEN", token)
    headers = {"Authorization": f"Bearer {token}"}

    client = TestClient(bridge.app)

    # Anonymous access must stay rejected
    assert client.get("/v1/models").status_code == 401
    assert client.post("/v1/embeddings", json={"input": [], "model": "bge-m3"}).status_code == 401

    # Test GET /v1/models
    res_models = client.get("/v1/models", headers=headers)
    assert res_models.status_code == 200
    models_data = res_models.json()
    model_ids = [m["id"] for m in models_data["data"]]
    assert "bge-m3" in model_ids
    assert "embeddinggemma-2" in model_ids

    # Test POST /v1/embeddings with dummy payload
    # Note: We test empty input fast path to verify schema without loading weights in unit test
    res_embed = client.post("/v1/embeddings", json={"input": [], "model": "bge-m3"}, headers=headers)
    assert res_embed.status_code == 200
    assert res_embed.json()["object"] == "list"
    assert res_embed.json()["data"] == []
