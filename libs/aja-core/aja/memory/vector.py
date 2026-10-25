import lancedb
import pyarrow as pa
import pandas as pd
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional
from aja.memory.manager import list_tables_defensive, get_memory_manager
from aja.embeddings.service import get_embedding_service

logger = logging.getLogger(__name__)

# Tables already warned about for embedding-model mismatches (once per process).
_WARNED_TABLES: set[str] = set()

class VectorMemory:
    """
    High-performance Semantic Memory powered by LanceDB and Apache Arrow.
    Provides O(1) retrieval and zero-copy data handling to keep hardware costs low.
    """
    def __init__(self, table_name: str):
        mgr = get_memory_manager()
        self.db = mgr.db
        self.table_name = table_name
        self.init_table()

    def init_table(self):
        """Ensures the memory table exists with the correct schema."""
        existing = list_tables_defensive(self.db)
        dim = get_embedding_service().get_dimension()
            
        if self.table_name not in existing:
            # Define schema using Arrow
            schema = pa.schema([
                pa.field("vector", pa.list_(pa.float32(), dim)),
                pa.field("text", pa.string()),
                pa.field("metadata", pa.string()), # JSON-encoded metadata
                pa.field("timestamp", pa.float64())
            ])
            self.db.create_table(self.table_name, schema=schema)
        else:
            # Validate schema dimension for compatibility
            try:
                table = self.db.open_table(self.table_name)
                current_schema = table.schema
                vec_type = current_schema.field("vector").type
                current_dim = getattr(vec_type, "list_size", None)
                if current_dim is not None and current_dim != dim:
                    logger.warning(
                        "[VectorMemory] Table '%s' dimension mismatch: expected %d, found %d. "
                        "Recreating table with updated dimension %d.",
                        self.table_name, dim, current_dim, dim
                    )
                    self.db.drop_table(self.table_name)
                    schema = pa.schema([
                        pa.field("vector", pa.list_(pa.float32(), dim)),
                        pa.field("text", pa.string()),
                        pa.field("metadata", pa.string()),
                        pa.field("timestamp", pa.float64())
                    ])
                    self.db.create_table(self.table_name, schema=schema)
            except Exception as e:
                logger.debug("[VectorMemory] Schema dimension check for '%s': %s", self.table_name, e)

    def add(self, text: str, vector: List[float], metadata: Dict[str, Any] = None):
        """Adds a new semantic record to the memory."""
        import time
        import json
        
        model_name = get_embedding_service().get_model_name()

        full_metadata = metadata or {}
        full_metadata["embedding_model"] = model_name
        
        table = self.db.open_table(self.table_name)
        data = [{
            "vector": vector,
            "text": text,
            "metadata": json.dumps(full_metadata),
            "timestamp": time.time()
        }]
        # LanceDB uses Arrow internally for high-speed insertion
        table.add(data)

    def search(self, query_vector: List[float], limit: int = 5, filter_str: Optional[str] = None) -> List[Dict[str, Any]]:
        """Performs a semantic search using vector similarity and optional metadata pre-filtering."""
        import json
        table = self.db.open_table(self.table_name)
        
        query = table.search(query_vector)
        if filter_str:
            query = query.where(filter_str)
            
        results = query.limit(limit).to_arrow()
        
        model_name = get_embedding_service().get_model_name()

        mismatched_models: set[str] = set()
        processed = []
        for row in results.to_pylist():
            # Legacy/pre-stamped rows can carry null or malformed metadata
            # cells — one bad row must not kill the whole search.
            raw_metadata = row.get("metadata")
            try:
                rec_metadata = (
                    json.loads(raw_metadata)
                    if isinstance(raw_metadata, str) and raw_metadata.strip()
                    else {}
                )
                if not isinstance(rec_metadata, dict):
                    rec_metadata = {}
            except (ValueError, TypeError):
                rec_metadata = {}
            rec_model = rec_metadata.get("embedding_model")
            # Rows indexed under a different embedding model live in a
            # different vector space — their distances are meaningless, so
            # they are filtered out (reindex with 'aja reindex-embeddings').
            if rec_model:
                clean_rec = rec_model.replace("fastembed/", "")
                clean_curr = model_name.replace("fastembed/", "")
                if clean_rec != clean_curr:
                    mismatched_models.add(rec_model)
                    continue
            if not rec_model:
                # Legacy rows written before model stamping existed.
                rec_metadata["embedding_model"] = "unknown"

            processed.append({
                "text": row["text"],
                "metadata": rec_metadata,
                "score": row.get("_distance", 0)
            })

        if mismatched_models and self.table_name not in _WARNED_TABLES:
            logger.warning(
                "[VectorMemory] Embedding model mismatch on table '%s': rows "
                "indexed with [%s] vs current '%s'. Results might be inaccurate.",
                self.table_name,
                ", ".join(sorted(mismatched_models)),
                model_name,
            )
            _WARNED_TABLES.add(self.table_name)
        return processed

    def clear(self):
        """Wipes the memory table."""
        existing = list_tables_defensive(self.db)
            
        if self.table_name in existing:
            self.db.drop_table(self.table_name)
            self.init_table()


class MultimodalVectorMemory:
    """
    Multimodal Semantic Memory implementing Pattern A+ with RRF Fallback on LanceDB.

    Architecture (Triad-Validated):
    - bge_vector: 1024-dim dense representation (BGE-M3) for deep text, code, exact entities.
    - gemma_vector: 768-dim multimodal representation (EmbeddingGemma 2) for images/audio.
    - Pattern A+ Retrieval:
      1. Primary Path (Fast): Targeted modality routing (text -> bge_vector, media -> gemma_vector).
      2. Confidence Guard: If primary path yields < min_confidence_hits or low confidence,
         triggers Reciprocal Rank Fusion (RRF with k=60) across both vector columns.
    """
    DEFAULT_BGE_DIM = 1024
    DEFAULT_GEMMA_DIM = 768
    RRF_K = 60

    def __init__(self, table_name: str = "vault_multimodal_memory"):
        mgr = get_memory_manager()
        self.db = mgr.db
        self.table_name = table_name
        self.init_table()

    def init_table(self):
        """Ensures the multimodal table exists with dual vector columns."""
        existing = list_tables_defensive(self.db)
        if self.table_name not in existing:
            schema = pa.schema([
                pa.field("bge_vector", pa.list_(pa.float32(), self.DEFAULT_BGE_DIM)),
                pa.field("gemma_vector", pa.list_(pa.float32(), self.DEFAULT_GEMMA_DIM)),
                pa.field("content", pa.string()),
                pa.field("content_type", pa.string()),  # 'note' | 'code' | 'screenshot' | 'photo' | 'audio'
                pa.field("file_path", pa.string()),
                pa.field("metadata", pa.string()),       # JSON-encoded metadata
                pa.field("timestamp", pa.float64())
            ])
            self.db.create_table(self.table_name, schema=schema)

    def add(
        self,
        content: str,
        bge_vector: Optional[List[float]] = None,
        gemma_vector: Optional[List[float]] = None,
        content_type: str = "note",
        file_path: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """Adds a multimodal semantic record with dual vectors."""
        import time
        import json

        table = self.db.open_table(self.table_name)
        bge_vec = bge_vector if bge_vector is not None else [0.0] * self.DEFAULT_BGE_DIM
        gemma_vec = gemma_vector if gemma_vector is not None else [0.0] * self.DEFAULT_GEMMA_DIM

        row = {
            "bge_vector": bge_vec,
            "gemma_vector": gemma_vec,
            "content": content,
            "content_type": content_type,
            "file_path": file_path,
            "metadata": json.dumps(metadata or {}),
            "timestamp": time.time(),
        }
        table.add([row])

    def search_column(
        self,
        query_vector: List[float],
        vector_column_name: str = "bge_vector",
        limit: int = 5,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Searches a specific vector column (bge_vector or gemma_vector)."""
        import json
        table = self.db.open_table(self.table_name)
        query = table.search(query_vector, vector_column_name=vector_column_name)
        if filter_str:
            query = query.where(filter_str)

        arrow_res = query.limit(limit).to_arrow()
        results = []
        for row in arrow_res.to_pylist():
            raw_meta = row.get("metadata")
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta.strip() else {}
            except Exception:
                meta = {}
            results.append({
                "content": row.get("content", ""),
                "content_type": row.get("content_type", "note"),
                "file_path": row.get("file_path", ""),
                "metadata": meta,
                "score": row.get("_distance", 0.0),
            })
        return results

    def search_pattern_a_plus(
        self,
        primary_vector: List[float],
        secondary_vector: Optional[List[float]] = None,
        primary_column: str = "bge_vector",
        secondary_column: str = "gemma_vector",
        limit: int = 5,
        min_confidence_hits: int = 3,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Pattern A+ Search:
        1. Fast Path (Pattern A): Query primary_column (e.g. bge_vector for text).
        2. Confidence Check: If >= min_confidence_hits return immediately.
        3. Fallback (Pattern B / RRF): If results are sparse/ambiguous and secondary_vector is
           provided, query secondary_column and fuse rankings using Reciprocal Rank Fusion.
        """
        primary_results = self.search_column(
            query_vector=primary_vector,
            vector_column_name=primary_column,
            limit=limit,
            filter_str=filter_str,
        )

        # Fast-path exit if primary results are strong
        if len(primary_results) >= min_confidence_hits or secondary_vector is None:
            return primary_results

        # Fallback to secondary column & RRF fusion
        secondary_results = self.search_column(
            query_vector=secondary_vector,
            vector_column_name=secondary_column,
            limit=limit,
            filter_str=filter_str,
        )

        # Apply Reciprocal Rank Fusion (k=60)
        rrf_scores: Dict[str, float] = {}
        items_map: Dict[str, Dict[str, Any]] = {}

        for rank, item in enumerate(primary_results):
            key = item.get("file_path") or item.get("content", "")
            items_map[key] = item
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / (self.RRF_K + rank + 1))

        for rank, item in enumerate(secondary_results):
            key = item.get("file_path") or item.get("content", "")
            if key not in items_map:
                items_map[key] = item
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / (self.RRF_K + rank + 1))

        # Sort by highest fused RRF score
        sorted_keys = sorted(rrf_scores.keys(), key=lambda k: rrf_scores[k], reverse=True)
        fused_results = []
        for key in sorted_keys[:limit]:
            item = items_map[key]
            item["rrf_score"] = rrf_scores[key]
            fused_results.append(item)

        return fused_results

