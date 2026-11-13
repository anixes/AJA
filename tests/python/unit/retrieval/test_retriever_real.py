# tests/python/unit/retrieval/test_retriever_real.py
import pytest
from aja.retrieval.retriever import HybridRetriever, retrieve
from aja.testing.fakes import FakeVectorBackend, FakeBM25Backend, SearchHit
from aja.core.exceptions import IndexNotBuiltError

def test_uninitialized_retriever_raises_loudly():
    r = HybridRetriever(vector_backend=None, bm25_backend=None)
    with pytest.raises(IndexNotBuiltError, match="Vault index not initialized"):
        r.retrieve("test query")

def test_hybrid_search_combines_real_hits_no_mock_scores():
    vec = FakeVectorBackend([SearchHit("doc1", 0.95, "Vector hit content", {})])
    bm25 = FakeBM25Backend([SearchHit("doc2", 0.88, "Keyword hit content", {})])
    r = HybridRetriever(vector_backend=vec, bm25_backend=bm25)
    hits = r.retrieve("test query", top_k=5)

    assert len(hits) == 2
    contents = [h["content"] for h in hits]
    assert "Vector hit content" in contents
    assert "Keyword hit content" in contents
    # Ensure no fabricated mock scores from the old stub (0.85 and 0.9)
    assert not any(h.get("score") == 0.85 for h in hits)

def test_backward_compatible_retrieve_function(monkeypatch):
    from aja.retrieval import retriever
    vec = FakeVectorBackend([SearchHit("doc1", 0.95, "Vector hit", {})])
    bm25 = FakeBM25Backend([SearchHit("doc2", 0.88, "Keyword hit", {})])
    custom_retriever = HybridRetriever(vector_backend=vec, bm25_backend=bm25)
    monkeypatch.setattr(retriever, "_GLOBAL_RETRIEVER", custom_retriever)

    hits = retrieve("test query")
    assert len(hits) == 2


def test_vector_search_passes_real_embedding_vector(monkeypatch):
    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    captured_embeddings = []

    class InspectableVectorBackend:
        def search(self, embedding, k=5):
            captured_embeddings.append(list(embedding))
            return [SearchHit("doc1", 0.99, "Real vector content", {})]

    vec = InspectableVectorBackend()
    r = HybridRetriever(vector_backend=vec, bm25_backend=None)
    hits = r.vector_search("find my documents", top_k=3)

    assert len(hits) == 1
    assert len(captured_embeddings) == 1
    assert len(captured_embeddings[0]) == 384
    assert any(val != 0.0 for val in captured_embeddings[0])


def test_vector_search_empty_query_returns_empty():
    vec = FakeVectorBackend([SearchHit("doc1", 0.99, "Content", {})])
    r = HybridRetriever(vector_backend=vec, bm25_backend=None)
    assert r.vector_search("") == []
    assert r.vector_search("   ") == []

