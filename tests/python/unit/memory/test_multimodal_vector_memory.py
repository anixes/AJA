"""
test_multimodal_vector_memory.py - Unit test for MultimodalVectorMemory & Pattern A+ RRF Search
"""

import pytest
import os
import shutil
import tempfile
from unittest.mock import patch

from aja.memory.vector import MultimodalVectorMemory


@pytest.fixture
def temp_lancedb(tmp_path):
    db_path = tmp_path / "test_multimodal_lance"
    os.environ["LANCE_DB_PATH"] = str(db_path)
    # Reset memory manager singleton
    import aja.memory.manager as mm
    mm._MEMORY_MANAGER = None
    yield str(db_path)
    mm._MEMORY_MANAGER = None
    if os.path.exists(db_path):
        shutil.rmtree(db_path, ignore_errors=True)


def test_multimodal_vector_memory_schema_and_add(temp_lancedb):
    mem = MultimodalVectorMemory(table_name="test_vault_multimodal")

    # Add text note
    bge_vec = [0.1] * 1024
    gemma_vec = [0.0] * 768
    mem.add(
        content="System architecture overview of AJA OS",
        bge_vector=bge_vec,
        gemma_vector=gemma_vec,
        content_type="note",
        file_path="Projects/AJA_OS.md",
        metadata={"tags": ["arch", "core"]},
    )

    # Add image note
    bge_vec_img = [0.0] * 1024
    gemma_vec_img = [0.2] * 768
    mem.add(
        content="Architecture diagram showing LanceDB and Obsidian",
        bge_vector=bge_vec_img,
        gemma_vector=gemma_vec_img,
        content_type="screenshot",
        file_path="Attachments/arch_diagram.png",
        metadata={"tags": ["diagram", "ui"]},
    )

    # Search column bge_vector (text)
    res_bge = mem.search_column(query_vector=bge_vec, vector_column_name="bge_vector", limit=2)
    assert len(res_bge) >= 1
    assert res_bge[0]["file_path"] == "Projects/AJA_OS.md"

    # Search column gemma_vector (media)
    res_gemma = mem.search_column(query_vector=gemma_vec_img, vector_column_name="gemma_vector", limit=2)
    assert len(res_gemma) >= 1
    assert res_gemma[0]["file_path"] == "Attachments/arch_diagram.png"


def test_pattern_a_plus_rrf_fallback(temp_lancedb):
    mem = MultimodalVectorMemory(table_name="test_pattern_a_plus")

    # Seed table with items
    for i in range(5):
        mem.add(
            content=f"Item {i}",
            bge_vector=[0.05 * i] * 1024,
            gemma_vector=[0.02 * i] * 768,
            file_path=f"Doc_{i}.md",
        )

    # Test fast path (>= min_confidence_hits)
    q_bge = [0.05] * 1024
    results_fast = mem.search_pattern_a_plus(
        primary_vector=q_bge,
        primary_column="bge_vector",
        limit=5,
        min_confidence_hits=2,
    )
    assert len(results_fast) >= 2

    # Test fallback to RRF fusion when primary yields few hits
    q_gemma = [0.08] * 768
    results_fused = mem.search_pattern_a_plus(
        primary_vector=q_bge,
        secondary_vector=q_gemma,
        primary_column="bge_vector",
        secondary_column="gemma_vector",
        limit=5,
        min_confidence_hits=10,  # forces RRF fallback
    )
    assert len(results_fused) > 0
    assert "rrf_score" in results_fused[0]
