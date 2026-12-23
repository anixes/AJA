from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import lancedb
import pandas as pd
import pyarrow as pa
from aja.embeddings.service import get_embedding_service
from aja.memory.manager import (
    get_lancedb_connection,
    get_memory_manager,
    list_tables_defensive,
)

logger = logging.getLogger(__name__)

# Tables already warned about for embedding-model mismatches (once per process).
_WARNED_TABLES: set[str] = set()


class VectorMemory:
    """
    High-performance Semantic Memory powered by LanceDB and Apache Arrow.
    Provides O(1) retrieval and zero-copy data handling to keep hardware costs low.
    """

    def __init__(
        self,
        table_name: str,
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[Any] = None,
    ):
        if db is not None:
            self.db = db
        elif db_path is not None:
            self.db = get_lancedb_connection(db_path)
        else:
            mgr = get_memory_manager()
            self.db = mgr.db
        self.table_name = table_name
        self.init_table()

    def get_dimension(self) -> int:
        """Returns the vector dimension of the table, or the active model dimension."""
        try:
            if self.table_name in list_tables_defensive(self.db):
                table = self.db.open_table(self.table_name)
                vec_type = table.schema.field("vector").type
                dim = getattr(vec_type, "list_size", getattr(vec_type, "value_length", None))
                if dim is not None:
                    return int(dim)
        except Exception:
            pass
        return get_embedding_service().get_dimension()

    def count(self) -> int:
        """Returns the number of rows stored in the memory table."""
        try:
            if self.table_name in list_tables_defensive(self.db):
                table = self.db.open_table(self.table_name)
                if hasattr(table, "count_rows"):
                    return int(table.count_rows())
                return len(table)
        except Exception:
            pass
        return 0

    def init_table(self):
        """Ensures the memory table exists with the correct schema."""
        existing = list_tables_defensive(self.db)
        dim = get_embedding_service().get_dimension()

        if self.table_name not in existing:
            # Define schema using Arrow
            schema = pa.schema([
                pa.field("vector", pa.list_(pa.float32(), dim)),
                pa.field("text", pa.string()),
                pa.field("metadata", pa.string()),  # JSON-encoded metadata
                pa.field("timestamp", pa.float64()),
            ])
            self.db.create_table(self.table_name, schema=schema)
        else:
            # Validate schema dimension for compatibility without data loss
            try:
                table = self.db.open_table(self.table_name)
                current_schema = table.schema
                vec_type = current_schema.field("vector").type
                current_dim = getattr(vec_type, "list_size", getattr(vec_type, "value_length", None))

                is_versioned_archive = bool(re.search(r"_v\d+$", self.table_name))

                if not is_versioned_archive and current_dim is not None and current_dim != dim:
                    logger.warning(
                        "[VectorMemory] Table '%s' dimension mismatch: expected %d, found %d. "
                        "Executing zero-data-loss schema migration...",
                        self.table_name,
                        dim,
                        current_dim,
                    )
                    self._migrate_dimension(table, current_dim, dim)
            except Exception as e:
                logger.debug("[VectorMemory] Schema dimension check for '%s': %s", self.table_name, e)

    def _migrate_dimension(self, table, old_dim: int, new_dim: int) -> None:
        """
        Migrates a vector table to a new dimension without data loss:
        1. Archives existing table data into `{table_name}_v{old_dim}` (preserving original vectors).
        2. Transfers all existing records (text, metadata, timestamp) into the table with new_dim.
        3. Computes new embeddings if service is available, or sets provisional zero vectors
           tagged with `needs_reindex=True` so search remains safe until reindexing.
        """
        try:
            old_rows = table.to_arrow().to_pylist()
        except Exception as e:
            logger.error("[VectorMemory] Failed reading rows for migration on '%s': %s", self.table_name, e)
            return

        schema_new = pa.schema([
            pa.field("vector", pa.list_(pa.float32(), new_dim)),
            pa.field("text", pa.string()),
            pa.field("metadata", pa.string()),
            pa.field("timestamp", pa.float64()),
        ])

        if not old_rows:
            self.db.drop_table(self.table_name)
            self.db.create_table(self.table_name, schema=schema_new)
            logger.info("[VectorMemory] Recreated empty table '%s' with dimension %d.", self.table_name, new_dim)
            return

        # 1. Archive original table to {table_name}_v{old_dim}
        archive_name = f"{self.table_name}_v{old_dim}"
        existing = list_tables_defensive(self.db)
        if archive_name not in existing:
            try:
                self.db.create_table(archive_name, schema=table.schema)
                archive_table = self.db.open_table(archive_name)
                batch_size = 500
                for start in range(0, len(old_rows), batch_size):
                    archive_table.add(old_rows[start : start + batch_size])
                logger.info(
                    "[VectorMemory] Archived %d records from '%s' to '%s'.",
                    len(old_rows),
                    self.table_name,
                    archive_name,
                )
            except Exception as e:
                logger.error("[VectorMemory] Failed creating archive table '%s': %s", archive_name, e)
                return

        # 2. Attempt batch embedding with active service
        service = get_embedding_service()
        model_name = service.get_model_name()
        texts = [r.get("text") or "" for r in old_rows]
        computed_vectors = None
        try:
            new_vecs = service.embed_many(texts)
            if len(new_vecs) == len(old_rows) and len(new_vecs[0]) == new_dim:
                computed_vectors = new_vecs
        except Exception as e:
            logger.info(
                "[VectorMemory] Embedding service unavailable during migration (%s). "
                "Writing placeholder vectors tagged for reindexing.",
                e,
            )

        # 3. Construct migrated rows
        migrated_rows = []
        for idx, row in enumerate(old_rows):
            raw_meta = row.get("metadata")
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta.strip() else {}
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}

            meta["migrated_from_dim"] = old_dim
            meta["migrated_to_dim"] = new_dim
            meta["migrated_at"] = time.time()

            if computed_vectors is not None:
                vec = computed_vectors[idx]
                meta["embedding_model"] = model_name
            else:
                vec = [0.0] * new_dim
                meta["embedding_model"] = f"migrated_v{old_dim}_pending_reindex"
                meta["needs_reindex"] = True

            migrated_rows.append({
                "vector": vec,
                "text": row.get("text", ""),
                "metadata": json.dumps(meta),
                "timestamp": row.get("timestamp") or 0.0,
            })

        # 4. Recreate canonical table and populate with migrated data
        self.db.drop_table(self.table_name)
        self.db.create_table(self.table_name, schema=schema_new)
        target = self.db.open_table(self.table_name)
        batch_size = 500
        for start in range(0, len(migrated_rows), batch_size):
            target.add(migrated_rows[start : start + batch_size])

        logger.info(
            "[VectorMemory] Zero data loss migration complete for '%s': "
            "%d records preserved with %d-dim schema (archive: '%s').",
            self.table_name,
            len(migrated_rows),
            new_dim,
            archive_name,
        )

    def add(self, text: str, vector: List[float], metadata: Dict[str, Any] = None):
        """Adds a new semantic record to the memory."""
        model_name = get_embedding_service().get_model_name()

        full_metadata = metadata or {}
        full_metadata["embedding_model"] = model_name

        table = self.db.open_table(self.table_name)
        data = [{
            "vector": vector,
            "text": text,
            "metadata": json.dumps(full_metadata),
            "timestamp": time.time(),
        }]
        # LanceDB uses Arrow internally for high-speed insertion
        table.add(data)

    def search(
        self,
        query_vector: List[float],
        limit: int = 5,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Performs a semantic search using vector similarity and optional metadata pre-filtering."""
        if not query_vector or len(query_vector) != self.get_dimension():
            return []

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
                "score": row.get("_distance", 0),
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

    def __init__(
        self,
        table_name: str = "vault_multimodal_memory",
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[Any] = None,
    ):
        if db is not None:
            self.db = db
        elif db_path is not None:
            self.db = get_lancedb_connection(db_path)
        else:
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
                pa.field("metadata", pa.string()),  # JSON-encoded metadata
                pa.field("timestamp", pa.float64()),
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

        def _rrf_key(item: Dict[str, Any]) -> str:
            if item.get("id") is not None:
                return f"id:{item['id']}"
            fp = item.get("file_path") or ""
            content = item.get("content", "")
            chunk = item.get("chunk_index") or item.get("heading") or ""
            if fp:
                return f"{fp}::{chunk}::{content[:64]}"
            return content

        for rank, item in enumerate(primary_results):
            key = _rrf_key(item)
            items_map[key] = item
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / (self.RRF_K + rank + 1))

        for rank, item in enumerate(secondary_results):
            key = _rrf_key(item)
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
