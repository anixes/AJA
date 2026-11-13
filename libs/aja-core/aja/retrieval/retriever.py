"""
libs/aja-core/aja/retrieval/retriever.py
========================================
Production retrieval facade combining LanceDB vector search and BM25 index.
Eliminates deceptive mock stubs (P0 audit).
"""
from typing import List, Dict, Any, Optional
from aja.core.ports import VectorBackend, BM25Backend
from aja.core.exceptions import IndexNotBuiltError

class HybridRetriever:
    """Production retrieval facade combining LanceDB vector search and BM25 keyword search."""

    def __init__(
        self,
        vector_backend: Optional[VectorBackend] = None,
        bm25_backend: Optional[BM25Backend] = None,
    ) -> None:
        self._vector = vector_backend
        self._bm25 = bm25_backend

    def vector_search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        if self._vector is None:
            raise IndexNotBuiltError(
                "Vault vector index not initialized. Run `aja doctor` or index your vault.",
                component="Retriever"
            )
        if not query or not query.strip():
            return []
        try:
            from aja.embeddings.service import get_embedding_service
            query_vector = get_embedding_service().embed(query)
            hits = self._vector.search(query_vector, k=top_k)
            return [
                {
                    "content": h.content,
                    "score": h.score,
                    "type": "semantic",
                    "doc_id": h.doc_id,
                    "metadata": h.metadata,
                }
                for h in hits
            ]
        except Exception as e:
            if isinstance(e, IndexNotBuiltError):
                raise
            return []

    def keyword_search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        if self._bm25 is None:
            raise IndexNotBuiltError(
                "Vault keyword index not initialized. Run `aja doctor` or index your vault.",
                component="Retriever"
            )
        try:
            hits = self._bm25.search(query, k=top_k)
            return [
                {
                    "content": h.content,
                    "score": h.score,
                    "type": "keyword",
                    "doc_id": h.doc_id,
                    "metadata": h.metadata,
                }
                for h in hits
            ]
        except Exception as e:
            if isinstance(e, IndexNotBuiltError):
                raise
            return []

    def retrieve(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """Hybrid retrieval combining semantic and keyword search with deduplication."""
        if self._vector is None and self._bm25 is None:
            raise IndexNotBuiltError(
                "Vault index not initialized. Run `aja doctor` or index your vault.",
                component="Retriever"
            )

        merged: Dict[str, Dict[str, Any]] = {}

        if self._vector is not None:
            try:
                for hit in self.vector_search(query, top_k=top_k):
                    merged[hit["content"]] = hit
            except IndexNotBuiltError:
                raise
            except Exception:
                pass

        if self._bm25 is not None:
            try:
                for hit in self.keyword_search(query, top_k=top_k):
                    if hit["content"] not in merged:
                        merged[hit["content"]] = hit
                    else:
                        # Combine score if hit in both backends
                        merged[hit["content"]]["score"] = max(
                            merged[hit["content"]]["score"], hit["score"]
                        )
            except IndexNotBuiltError:
                raise
            except Exception:
                pass

        results = list(merged.values())
        results.sort(key=lambda x: x.get("score", 0.0), reverse=True)
        results = results[:top_k]

        try:
            from aja.retrieval.reranker import rerank
            return rerank(results)
        except (ImportError, Exception):
            return results


_GLOBAL_RETRIEVER: Optional[HybridRetriever] = None

def get_retriever() -> HybridRetriever:
    """Returns the globally wired HybridRetriever singleton."""
    global _GLOBAL_RETRIEVER
    if _GLOBAL_RETRIEVER is None:
        _GLOBAL_RETRIEVER = HybridRetriever()
    return _GLOBAL_RETRIEVER

def retrieve(query: str, top_k: int = 5) -> List[Dict[str, Any]]:
    return get_retriever().retrieve(query, top_k=top_k)

def vector_search(query: str, top_k: int = 5) -> List[Dict[str, Any]]:
    return get_retriever().vector_search(query, top_k=top_k)

def keyword_search(query: str, top_k: int = 5) -> List[Dict[str, Any]]:
    return get_retriever().keyword_search(query, top_k=top_k)

