from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from aja.embeddings.service import get_embedding_service
from aja.memory.manager import (
    get_memory_manager,
    list_tables_defensive,
)
from aja.memory.sqlite_store import (
    DEFAULT_BGE_DIM,
    DEFAULT_GEMMA_DIM,
    SQLiteStore,
    encode_vector,
    get_sqlite_store,
    validate_ident,
    vector_length,
)

logger = logging.getLogger(__name__)

# Tables already warned about for embedding-model mismatches (once per process).
_WARNED_TABLES: set[str] = set()


class VectorMemory:
    """Semantic vector memory backed by SQLite BLOB storage and numpy cosine search."""

    def __init__(
        self,
        table_name: str,
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[SQLiteStore] = None,
    ):
        if db is not None:
            self.db = db
        elif db_path is not None:
            self.db = get_sqlite_store(db_path)
        else:
            mgr = get_memory_manager()
            self.db = mgr.db
        self.table_name = validate_ident(table_name)
        self.init_table()

    def get_dimension(self) -> int:
        """Return the vector dimension of the table, or the active model dimension."""
        try:
            dim = self.db.get_table_vector_dim(self.table_name, "vector")
            if dim is not None:
                return int(dim)
        except Exception:
            pass
        return get_embedding_service().get_dimension()

    def count(self) -> int:
        """Return the number of rows stored in the memory table."""
        try:
            if self.table_name in list_tables_defensive(self.db):
                return self.db.count_rows(self.table_name)
        except Exception:
            pass
        return 0

    def _table_ddl(self, table_name: str, default_dim: int) -> str:
        tbl = validate_ident(table_name)
        return (
            f"CREATE TABLE IF NOT EXISTS {tbl} ("
            f"vector BLOB, "
            f"vector_dim INTEGER DEFAULT {int(default_dim)}, "
            f"text TEXT DEFAULT '', "
            f"metadata TEXT DEFAULT '{{}}', "
            f"timestamp REAL DEFAULT 0.0)"
        )

    def init_table(self) -> None:
        """Ensure the memory table exists and migrate dimensions without data loss."""
        dim = get_embedding_service().get_dimension()
        existed = self.db.table_exists(self.table_name)

        if not existed:
            self.db.ensure_table(
                self.table_name,
                ddl=self._table_ddl(self.table_name, dim),
                indexes=(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_ts "
                    f"ON {self.table_name}(timestamp)",
                ),
            )
            if self.table_name == "mission_semantic":
                self.db.ensure_fts(self.table_name, "mission_semantic_fts", ("text",))
            return

        if self.table_name == "mission_semantic":
            self.db.ensure_fts(self.table_name, "mission_semantic_fts", ("text",))

        # Validate vector dimension for compatibility without data loss
        try:
            current_dim = self.db.get_table_vector_dim(self.table_name, "vector")
            is_versioned_archive = bool(re.search(r"_v\d+$", self.table_name))
            if not is_versioned_archive and current_dim is not None and current_dim != dim:
                logger.warning(
                    "[VectorMemory] Table '%s' dimension mismatch: expected %d, found %d. "
                    "Executing zero-data-loss schema migration...",
                    self.table_name,
                    dim,
                    current_dim,
                )
                self._migrate_dimension(current_dim, dim)
        except Exception as exc:
            logger.debug("[VectorMemory] Schema dimension check for '%s': %s", self.table_name, exc)

    def _migrate_dimension(self, old_dim: int, new_dim: int) -> None:
        """Migrate a vector table to a new dimension without data loss.

        1. Archives existing rows into ``{table_name}_v{old_dim}`` with original BLOBs.
        2. Re-embeds texts with the active embedding service, or stores zero-vector
           placeholders tagged ``needs_reindex=True`` when unavailable.
        """
        tbl = self.table_name
        try:
            old_rows = self.db.fetchall(
                f"SELECT vector, vector_dim, text, metadata, timestamp FROM {tbl}"
            )
        except Exception as exc:
            logger.error("[VectorMemory] Failed reading rows for migration on '%s': %s", tbl, exc)
            return

        if not old_rows:
            self.db.drop_table(tbl)
            self.db.ensure_table(
                tbl,
                ddl=self._table_ddl(tbl, new_dim),
                indexes=(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl}(timestamp)",),
            )
            if tbl == "mission_semantic":
                self.db.ensure_fts(tbl, "mission_semantic_fts", ("text",))
            logger.info("[VectorMemory] Recreated empty table '%s' with dimension %d.", tbl, new_dim)
            return

        # 1. Archive original table to {table_name}_v{old_dim}
        archive_name = validate_ident(f"{tbl}_v{old_dim}")
        if not self.db.table_exists(archive_name):
            try:
                self.db.ensure_table(archive_name, ddl=self._table_ddl(archive_name, old_dim))
                archive_params = [
                    (
                        r["vector"],
                        int(r["vector_dim"] or old_dim),
                        r["text"] or "",
                        r["metadata"] or "{}",
                        float(r["timestamp"] or 0.0),
                    )
                    for r in old_rows
                ]
                with self.db.transaction() as conn:
                    conn.executemany(
                        f"INSERT INTO {archive_name} (vector, vector_dim, text, metadata, timestamp) "
                        "VALUES (?, ?, ?, ?, ?)",
                        archive_params,
                    )
                logger.info(
                    "[VectorMemory] Archived %d records from '%s' to '%s'.",
                    len(old_rows),
                    tbl,
                    archive_name,
                )
            except Exception as exc:
                logger.error("[VectorMemory] Failed creating archive table '%s': %s", archive_name, exc)
                return

        # 2. Attempt batch embedding with active service
        service = get_embedding_service()
        model_name = service.get_model_name()
        texts = [r["text"] or "" for r in old_rows]
        computed_vectors: Optional[List[List[float]]] = None
        try:
            new_vecs = service.embed_many(texts)
            if new_vecs and len(new_vecs) == len(old_rows) and len(new_vecs[0]) == new_dim:
                computed_vectors = new_vecs
        except Exception as exc:
            logger.info(
                "[VectorMemory] Embedding service unavailable during migration (%s). "
                "Writing placeholder vectors tagged for reindexing.",
                exc,
            )

        # 3. Construct migrated rows
        now_ts = time.time()
        migrated_params = []
        for idx, row in enumerate(old_rows):
            raw_meta = row["metadata"]
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta.strip() else {}
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}

            meta["migrated_from_dim"] = old_dim
            meta["migrated_to_dim"] = new_dim
            meta["migrated_at"] = now_ts

            if computed_vectors is not None:
                vec = computed_vectors[idx]
                meta["embedding_model"] = model_name
            else:
                vec = [0.0] * new_dim
                meta["embedding_model"] = f"migrated_v{old_dim}_pending_reindex"
                meta["needs_reindex"] = True

            migrated_params.append((
                encode_vector(vec),
                int(new_dim),
                row["text"] or "",
                json.dumps(meta),
                float(row["timestamp"] or 0.0),
            ))

        # 4. Atomically replace table rows with migrated data
        with self.db.transaction() as conn:
            conn.execute(f"DELETE FROM {tbl}")
            conn.executemany(
                f"INSERT INTO {tbl} (vector, vector_dim, text, metadata, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                migrated_params,
            )

        logger.info(
            "[VectorMemory] Zero data loss migration complete for '%s': "
            "%d records preserved with %d-dim schema (archive: '%s').",
            tbl,
            len(migrated_params),
            new_dim,
            archive_name,
        )

    def add(self, text: str, vector: List[float], metadata: Optional[Dict[str, Any]] = None) -> None:
        """Add a new semantic record to the memory."""
        model_name = get_embedding_service().get_model_name()

        full_metadata = dict(metadata or {})
        full_metadata["embedding_model"] = model_name

        self.db.execute(
            f"INSERT INTO {self.table_name} (vector, vector_dim, text, metadata, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                encode_vector(vector),
                vector_length(vector),
                text,
                json.dumps(full_metadata),
                time.time(),
            ),
        )

    def has_metadata_token(self, token: str) -> bool:
        """Parameterized check whether a JSON-encoded string token appears in metadata."""
        json_needle = json.dumps(str(token))
        escaped = (
            json_needle.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        row = self.db.fetchone(
            f"SELECT 1 FROM {self.table_name} WHERE metadata LIKE ? ESCAPE '\\' LIMIT 1",
            (f"%{escaped}%",),
        )
        return row is not None

    def search(
        self,
        query_vector: List[float],
        limit: int = 5,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Perform semantic search using numpy float32 cosine distance."""
        if not query_vector or len(query_vector) != self.get_dimension():
            return []

        rows = self.db.vector_search(
            self.table_name,
            query_vector,
            vector_col="vector",
            where_sql=filter_str or "",
            limit=limit,
        )

        model_name = get_embedding_service().get_model_name()
        mismatched_models: set[str] = set()
        processed: List[Dict[str, Any]] = []
        for row in rows:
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
            if rec_model:
                clean_rec = rec_model.replace("fastembed/", "")
                clean_curr = model_name.replace("fastembed/", "")
                if clean_rec != clean_curr:
                    mismatched_models.add(rec_model)
                    continue
            if not rec_model:
                rec_metadata["embedding_model"] = "unknown"

            processed.append({
                "text": row["text"],
                "metadata": rec_metadata,
                "score": row.get("_distance", 0.0),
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

    def clear(self) -> None:
        """Wipe the memory table."""
        if self.db.table_exists(self.table_name):
            self.db.drop_table(self.table_name)
            self.init_table()


class MultimodalVectorMemory:
    """Multimodal Semantic Memory implementing Pattern A+ with RRF fallback on SQLite.

    - ``bge_vector``: 1024-dim dense representation (BGE-M3) for text/code.
    - ``gemma_vector``: 768-dim multimodal representation (EmbeddingGemma 2) for media.
    """

    DEFAULT_BGE_DIM = DEFAULT_BGE_DIM
    DEFAULT_GEMMA_DIM = DEFAULT_GEMMA_DIM
    RRF_K = 60

    def __init__(
        self,
        table_name: str = "vault_multimodal_memory",
        db_path: Optional[Union[str, Path]] = None,
        db: Optional[SQLiteStore] = None,
    ):
        if db is not None:
            self.db = db
        elif db_path is not None:
            self.db = get_sqlite_store(db_path)
        else:
            mgr = get_memory_manager()
            self.db = mgr.db
        self.table_name = validate_ident(table_name)
        self.init_table()

    def init_table(self) -> None:
        """Ensure the multimodal table exists with dual vector BLOB columns."""
        if self.table_name == "vault_multimodal_memory":
            self.db.ensure_table(self.table_name)
        else:
            tbl = self.table_name
            self.db.ensure_table(
                tbl,
                ddl=(
                    f"CREATE TABLE IF NOT EXISTS {tbl} ("
                    f"bge_vector BLOB, "
                    f"bge_vector_dim INTEGER DEFAULT {self.DEFAULT_BGE_DIM}, "
                    f"gemma_vector BLOB, "
                    f"gemma_vector_dim INTEGER DEFAULT {self.DEFAULT_GEMMA_DIM}, "
                    f"content TEXT DEFAULT '', "
                    f"content_type TEXT DEFAULT 'note', "
                    f"file_path TEXT DEFAULT '', "
                    f"metadata TEXT DEFAULT '{{}}', "
                    f"timestamp REAL DEFAULT 0.0)"
                ),
                indexes=(
                    f"CREATE INDEX IF NOT EXISTS idx_{tbl}_path ON {tbl}(file_path)",
                    f"CREATE INDEX IF NOT EXISTS idx_{tbl}_type ON {tbl}(content_type)",
                    f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl}(timestamp)",
                ),
            )

    def add(
        self,
        content: str,
        bge_vector: Optional[List[float]] = None,
        gemma_vector: Optional[List[float]] = None,
        content_type: str = "note",
        file_path: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Add a multimodal semantic record with dual float32 BLOB vectors."""
        bge_vec = bge_vector if bge_vector is not None else [0.0] * self.DEFAULT_BGE_DIM
        gemma_vec = gemma_vector if gemma_vector is not None else [0.0] * self.DEFAULT_GEMMA_DIM
        self.db.execute(
            f"INSERT INTO {self.table_name} "
            "(bge_vector, bge_vector_dim, gemma_vector, gemma_vector_dim, "
            "content, content_type, file_path, metadata, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                encode_vector(bge_vec),
                vector_length(bge_vec),
                encode_vector(gemma_vec),
                vector_length(gemma_vec),
                content,
                content_type,
                file_path,
                json.dumps(metadata or {}),
                time.time(),
            ),
        )

    def search_column(
        self,
        query_vector: List[float],
        vector_column_name: str = "bge_vector",
        limit: int = 5,
        filter_str: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Search a specific vector column (``bge_vector`` or ``gemma_vector``)."""
        rows = self.db.vector_search(
            self.table_name,
            query_vector,
            vector_col=validate_ident(vector_column_name),
            where_sql=filter_str or "",
            limit=limit,
        )
        results: List[Dict[str, Any]] = []
        for row in rows:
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
        """Pattern A+ search with Reciprocal Rank Fusion fallback across dual columns."""
        primary_results = self.search_column(
            query_vector=primary_vector,
            vector_column_name=primary_column,
            limit=limit,
            filter_str=filter_str,
        )

        if len(primary_results) >= min_confidence_hits or secondary_vector is None:
            return primary_results

        secondary_results = self.search_column(
            query_vector=secondary_vector,
            vector_column_name=secondary_column,
            limit=limit,
            filter_str=filter_str,
        )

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

        sorted_keys = sorted(rrf_scores.keys(), key=lambda k: rrf_scores[k], reverse=True)
        fused_results: List[Dict[str, Any]] = []
        for key in sorted_keys[:limit]:
            item = items_map[key]
            item["rrf_score"] = rrf_scores[key]
            fused_results.append(item)

        return fused_results
