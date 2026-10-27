# tests/python/unit/core/test_ports.py
from aja.core.ports import VectorBackend, BM25Backend, ToolExecutor, SearchHit
from aja.testing.fakes import FakeVectorBackend, FakeBM25Backend, FakeToolExecutor

def test_fakes_satisfy_protocols():
    hit = SearchHit(doc_id="doc1", score=0.92, content="Test content", metadata={})
    vec = FakeVectorBackend(hits=[hit])
    bm25 = FakeBM25Backend(hits=[hit])
    tool = FakeToolExecutor(tools={"terminal.exec", "file.read"})

    assert isinstance(vec, VectorBackend)
    assert isinstance(bm25, BM25Backend)
    assert isinstance(tool, ToolExecutor)

def test_fake_backends_return_expected_hits():
    hit = SearchHit(doc_id="doc1", score=0.92, content="Test content", metadata={})
    vec = FakeVectorBackend(hits=[hit])
    bm25 = FakeBM25Backend(hits=[hit])

    v_hits = vec.search([0.1, 0.2], k=1)
    k_hits = bm25.search("query", k=1)

    assert len(v_hits) == 1
    assert v_hits[0].doc_id == "doc1"
    assert len(k_hits) == 1
    assert k_hits[0].doc_id == "doc1"
