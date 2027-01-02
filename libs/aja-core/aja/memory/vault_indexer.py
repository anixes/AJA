"""
vault_indexer.py - Incremental Heading-Aware Vault Indexer for Obsidian on LanceDB
===================================================================================
Scans personal vault (e.g. via AJAPaths), chunks Markdown notes hierarchically
(H1/H2 -> H3/H4 -> paragraphs), tracks SHA-256 hashes to prevent redundant work,
generates BGE-M3 1024D embeddings for Markdown notes only (with zero-padded
gemma_vector placeholders), and indexes them into LanceDB table
`vault_multimodal_memory`.
"""

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple

from aja.paths import AJAPaths
import contextlib

logger = logging.getLogger(__name__)

# Excluded folders within Obsidian vaults (matched case-insensitively)
DEFAULT_EXCLUDED_DIRS = {
    ".obsidian",
    ".smart-env",
    ".trash",
    ".git",
    "Templates",
    ".system_generated",
    "api keys",
    "api_keys",
    "secrets",
    "credentials",
    ".secrets",
}
_EXCLUDED_DIRS_LOWER = frozenset(d.lower() for d in DEFAULT_EXCLUDED_DIRS)


class MarkdownHeadingChunker:
    """
    Recursive heading-aware chunker for Obsidian Markdown.
    Splits by H1/H2, then H3/H4, then paragraphs, maintaining heading hierarchy
    and 10% overlap for long sections.
    """

    MAX_CHUNK_CHARS = 2400  # ~600-800 tokens
    OVERLAP_CHARS = 240     # ~10% overlap

    @classmethod
    def chunk_markdown(
        cls,
        text: str,
        note_id: str,
        file_path: str,
        frontmatter_tags: Optional[List[str]] = None,
        frontmatter_meta: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        clean_text = text.strip()
        if not clean_text:
            return []

        # If note is small enough, keep as single chunk
        if len(clean_text) <= cls.MAX_CHUNK_CHARS:
            return [{
                "chunk_index": 0,
                "total_chunks": 1,
                "heading_hierarchy": [note_id],
                "heading": note_id,
                "content": clean_text,
                "file_path": file_path,
                "tags": frontmatter_tags or [],
                "metadata": frontmatter_meta or {},
            }]

        chunks: List[Dict[str, Any]] = []
        # Split on H1/H2 headings: ^#{1,2}\s+(.*)
        h1_h2_pattern = re.compile(r'^(#{1,2}\s+[^\n]+)', re.MULTILINE)
        splits = h1_h2_pattern.split(clean_text)

        raw_sections: List[Tuple[str, List[str], str]] = []

        if splits and splits[0].strip() and not h1_h2_pattern.match(splits[0]):
            raw_sections.append((note_id, [note_id], splits[0].strip()))
            idx = 1
        else:
            idx = 0

        while idx < len(splits):
            header = splits[idx].strip()
            body = splits[idx + 1].strip() if idx + 1 < len(splits) else ""
            header_title = header.lstrip("#").strip()
            raw_sections.append((header_title, [note_id, header_title], f"{header}\n\n{body}"))
            idx += 2

        # Subdivide sections that exceed MAX_CHUNK_CHARS
        for h_title, hierarchy, body in raw_sections:
            if len(body) <= cls.MAX_CHUNK_CHARS:
                chunks.append({
                    "heading_hierarchy": hierarchy,
                    "heading": h_title,
                    "content": body,
                    "file_path": file_path,
                    "tags": frontmatter_tags or [],
                    "metadata": frontmatter_meta or {},
                })
            else:
                # Subdivide by H3/H4 or paragraphs
                sub_chunks = cls._subdivide_text(body, cls.MAX_CHUNK_CHARS, cls.OVERLAP_CHARS)
                for sub in sub_chunks:
                    chunks.append({
                        "heading_hierarchy": hierarchy,
                        "heading": h_title,
                        "content": sub,
                        "file_path": file_path,
                        "tags": frontmatter_tags or [],
                        "metadata": frontmatter_meta or {},
                    })

        total = len(chunks)
        for i, c in enumerate(chunks):
            c["chunk_index"] = i
            c["total_chunks"] = total

        return chunks

    @classmethod
    def _subdivide_text(cls, text: str, max_chars: int, overlap_chars: int) -> List[str]:
        paragraphs = text.split("\n\n")
        sub_chunks: List[str] = []
        curr = ""

        for p in paragraphs:
            p_strip = p.strip()
            if not p_strip:
                continue
            if len(curr) + len(p_strip) + 2 <= max_chars:
                curr = f"{curr}\n\n{p_strip}" if curr else p_strip
            else:
                if curr:
                    sub_chunks.append(curr)
                    # Apply overlap from tail of curr
                    overlap = curr[-overlap_chars:] if len(curr) > overlap_chars else curr
                    curr = f"{overlap}\n\n{p_strip}"
                else:
                    # Single paragraph exceeds max_chars: slice with overlap
                    start = 0
                    while start < len(p_strip):
                        end = start + max_chars
                        sub_chunks.append(p_strip[start:end])
                        start += max_chars - overlap_chars
                    curr = ""

        if curr.strip():
            sub_chunks.append(curr.strip())

        return sub_chunks


class VaultIndexer:
    """
    Manages incremental indexing of Obsidian Vault into LanceDB.
    """

    METADATA_TABLE_NAME = "vault_index_metadata"

    def __init__(
        self,
        vault_path: Optional[Path] = None,
        multimodal_memory=None,
        embedding_service=None,
    ):
        self.vault_path = Path(vault_path or AJAPaths.get_vault_path()).expanduser().resolve()
        
        if multimodal_memory is None:
            from aja.memory.vector import MultimodalVectorMemory
            self.multimodal = MultimodalVectorMemory()
        else:
            self.multimodal = multimodal_memory

        if embedding_service is None:
            from aja.embeddings.service import get_embedding_service
            self.embedding_service = get_embedding_service(model_name="bge-m3")
        else:
            self.embedding_service = embedding_service

        self._init_metadata_table()

    def _init_metadata_table(self):
        """Initializes LanceDB table tracking file hashes."""
        import pyarrow as pa
        from aja.memory.manager import list_tables_defensive

        db = self.multimodal.db
        existing = list_tables_defensive(db)
        if self.METADATA_TABLE_NAME not in existing:
            schema = pa.schema([
                pa.field("file_path", pa.string()),
                pa.field("sha256_hash", pa.string()),
                pa.field("chunk_count", pa.int32()),
                pa.field("last_indexed", pa.float64()),
            ])
            db.create_table(self.METADATA_TABLE_NAME, schema=schema)

    def _get_stored_hashes(self) -> Dict[str, str]:
        """Loads all indexed file_path -> sha256_hash mappings."""
        db = self.multimodal.db
        try:
            tbl = db.open_table(self.METADATA_TABLE_NAME)
            arr = tbl.to_arrow()
            res = {}
            for row in arr.to_pylist():
                res[row["file_path"]] = row["sha256_hash"]
            return res
        except Exception:
            return {}

    def _update_file_hash(self, file_path: str, sha256_hash: str, chunk_count: int):
        """Upserts a file record in vault_index_metadata."""
        db = self.multimodal.db
        tbl = db.open_table(self.METADATA_TABLE_NAME)
        # Delete existing row for this file_path if present
        clean_path = file_path.replace("'", "''")
        with contextlib.suppress(Exception):
            tbl.delete(f"file_path = '{clean_path}'")
        tbl.add([{
            "file_path": file_path,
            "sha256_hash": sha256_hash,
            "chunk_count": chunk_count,
            "last_indexed": time.time(),
        }])

    @staticmethod
    def compute_sha256(content: str, rel_path: str) -> str:
        h = hashlib.sha256()
        h.update(rel_path.encode("utf-8"))
        h.update(b"::")
        h.update(content.encode("utf-8"))
        return h.hexdigest()

    def delete_file_vectors(self, file_path: str):
        """Deletes vectors from vault_multimodal_memory for a specific file."""
        clean_path = file_path.replace("'", "''")
        try:
            tbl = self.multimodal.db.open_table(self.multimodal.table_name)
            tbl.delete(f"file_path = '{clean_path}'")
        except Exception:
            pass

    def scan_vault_files(self) -> Generator[Path, None, None]:
        """Yields all indexable Markdown files in vault."""
        if not self.vault_path.exists():
            return

        for root, dirs, files in os.walk(self.vault_path):
            # Prune excluded directories in-place (case-insensitive)
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in _EXCLUDED_DIRS_LOWER and not d.startswith(".")
            ]
            for f in files:
                if f.endswith(".md") and not f.endswith(".lock"):
                    yield Path(root) / f

    def index_vault(self, force: bool = False, batch_size: int = 32) -> Dict[str, Any]:
        """
        Runs incremental indexing over the entire vault.
        Returns stats dict with indexed, skipped, and deleted counts.
        """
        stored_hashes = self._get_stored_hashes()
        seen_files = set()
        to_index: List[Tuple[Path, str, str, Tuple[Dict[str, Any], List[str], str]]] = []

        # 1. Discover modified/new notes
        for md_path in self.scan_vault_files():
            rel_path = str(md_path.relative_to(self.vault_path)).replace("\\", "/")
            seen_files.add(rel_path)

            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except Exception as e:
                logger.warning(f"Could not read {md_path}: {e}")
                continue

            current_hash = self.compute_sha256(raw_text, rel_path)
            if not force and stored_hashes.get(rel_path) == current_hash:
                continue  # Up-to-date, skip

            # Extract frontmatter if present
            note_meta = self._parse_frontmatter(raw_text)
            to_index.append((md_path, rel_path, current_hash, note_meta))

        # 2. Handle deleted files
        deleted_count = 0
        for stored_path in list(stored_hashes.keys()):
            if stored_path not in seen_files:
                self.delete_file_vectors(stored_path)
                try:
                    meta_tbl = self.multimodal.db.open_table(self.METADATA_TABLE_NAME)
                    clean_p = stored_path.replace("'", "''")
                    meta_tbl.delete(f"file_path = '{clean_p}'")
                except Exception:
                    pass
                deleted_count += 1

        # 3. Process batches of chunks
        indexed_chunks = 0
        indexed_files = 0

        for md_path, rel_path, file_hash, (meta, tags, body) in to_index:
            # Delete old vectors for this note first
            self.delete_file_vectors(rel_path)

            # Generate chunks
            chunks = MarkdownHeadingChunker.chunk_markdown(
                text=body,
                note_id=md_path.stem,
                file_path=rel_path,
                frontmatter_tags=tags,
                frontmatter_meta=meta,
            )

            if not chunks:
                self._update_file_hash(rel_path, file_hash, 0)
                continue

            from aja.memory.obsidian_store import _redact_value
            from aja.utils.redact import redact_secrets

            # Redact secrets before embedding or persisting into LanceDB
            redacted_chunks = [
                {
                    **c,
                    "content": redact_secrets(c["content"]),
                    "tags": [str(_redact_value(t)) for t in (c.get("tags") or [])],
                }
                for c in chunks
            ]

            # Batch embeddings
            texts_to_embed = [c["content"] for c in redacted_chunks]
            vectors = self.embedding_service.embed_many(texts_to_embed)

            # Insert into LanceDB
            lancedb_table = self.multimodal.db.open_table(self.multimodal.table_name)
            rows = []
            now_ts = time.time()
            gemma_dim = self.multimodal.DEFAULT_GEMMA_DIM

            for chunk, vec in zip(redacted_chunks, vectors, strict=True):
                chunk_meta = _redact_value({
                    "heading": chunk["heading"],
                    "heading_hierarchy": chunk["heading_hierarchy"],
                    "chunk_index": chunk["chunk_index"],
                    "total_chunks": chunk["total_chunks"],
                    "tags": chunk["tags"],
                    "note_id": md_path.stem,
                })
                rows.append({
                    "bge_vector": vec,
                    "gemma_vector": [0.0] * gemma_dim,
                    "content": chunk["content"],
                    "content_type": "note",
                    "file_path": rel_path,
                    "metadata": json.dumps(chunk_meta),
                    "timestamp": now_ts,
                })

            lancedb_table.add(rows)
            self._update_file_hash(rel_path, file_hash, len(rows))
            indexed_chunks += len(rows)
            indexed_files += 1

        skipped = len(seen_files) - indexed_files
        return {
            "vault_path": str(self.vault_path),
            "total_vault_notes": len(seen_files),
            "indexed_files": indexed_files,
            "indexed_chunks": indexed_chunks,
            "skipped_unmodified": skipped,
            "deleted_removed": deleted_count,
        }

    @staticmethod
    def _parse_frontmatter(raw_text: str) -> Tuple[Dict[str, Any], List[str], str]:
        """Parse YAML frontmatter with PyYAML, returning (meta, tags, body)."""
        import yaml

        match = re.match(
            r"^---[ \t]*\r?\n(?:(.*?)\r?\n)?---[ \t]*(?:\r?\n(.*))?$",
            raw_text,
            re.DOTALL,
        )
        if not match:
            return {}, [], raw_text

        fm_text = match.group(1) or ""
        body = (match.group(2) or "").strip()
        try:
            parsed = yaml.safe_load(fm_text) or {}
        except yaml.YAMLError as exc:
            logger.warning("Invalid YAML frontmatter ignored: %s", exc)
            return {}, [], body

        if not isinstance(parsed, dict):
            return {}, [], body

        raw_tags = parsed.get("tags", [])
        if isinstance(raw_tags, list):
            tags = [str(t).strip() for t in raw_tags if t is not None and str(t).strip()]
        elif isinstance(raw_tags, str):
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        else:
            tags = []

        meta = {str(k).lower(): v for k, v in parsed.items() if str(k).lower() != "tags"}
        return meta, tags, body
