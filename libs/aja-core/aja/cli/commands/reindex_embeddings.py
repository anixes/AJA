"""
AJA CLI Command: reindex-embeddings
===================================
Rebuilds persisted SQLite vector stores with the currently configured embedding
model. Run this after changing SwarmSettings.embedding_model — vectors from
different models live in incompatible spaces and are filtered out at search
time until reindexed.
"""

import argparse
import json
import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

_REINDEX_BATCH = 64


def _reindex_vector_memory_tables(db) -> dict[str, int]:
    """Re-embed text rows in VectorMemory-style tables (vector/text/metadata/timestamp)."""
    from aja.embeddings.service import get_embedding_service
    from aja.memory.sqlite_store import encode_vector, vector_length
    from aja.memory.vector import VectorMemory

    service = get_embedding_service()
    counts: dict[str, int] = {}
    for table_name in ("mission_semantic", "aja_episodes"):
        if not db.table_exists(table_name):
            counts[table_name] = -1
            continue
        rows = db.fetchall(
            f"SELECT rowid, text, metadata, timestamp FROM {table_name}"
        )
        if not rows:
            counts[table_name] = 0
            continue

        texts = [r["text"] or "" for r in rows]
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _REINDEX_BATCH):
            vectors.extend(service.embed_many(texts[start : start + _REINDEX_BATCH]))

        memory = VectorMemory(table_name=table_name, db=db)
        model_name = service.get_model_name()
        params = []
        for row, vec in zip(rows, vectors, strict=True):
            metadata = {}
            try:
                metadata = json.loads(row["metadata"] or "{}")
                if not isinstance(metadata, dict):
                    metadata = {}
            except (TypeError, ValueError):
                metadata = {}
            metadata["embedding_model"] = model_name
            params.append(
                (
                    encode_vector(vec),
                    vector_length(vec),
                    row["text"],
                    json.dumps(metadata),
                    float(row["timestamp"] or 0.0),
                )
            )
        with memory.db.transaction() as conn:
            conn.execute(f"DELETE FROM {table_name}")
            conn.executemany(
                f"INSERT INTO {table_name} (vector, vector_dim, text, metadata, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                params,
            )
        counts[table_name] = len(params)
    return counts


def _reindex_territory_knowledge() -> dict[str, int]:
    """Re-embed the secretary-owned RAG table ``aja_territory_knowledge``."""
    from aja.embeddings.service import get_embedding_service
    from aja.memory.secretary import get_aja_memory
    from aja.memory.sqlite_store import encode_vector, vector_length

    memory = get_aja_memory()
    db = memory.db

    if not db.table_exists("aja_territory_knowledge"):
        return {"aja_territory_knowledge": -1}

    rows = db.fetchall(
        "SELECT id, path, content, metadata_json, updated_at FROM aja_territory_knowledge"
    )
    if not rows:
        return {"aja_territory_knowledge": 0}

    service = get_embedding_service()
    texts = [r["content"] or "" for r in rows]
    vectors: list[list[float]] = []
    for start in range(0, len(texts), _REINDEX_BATCH):
        vectors.extend(service.embed_many(texts[start : start + _REINDEX_BATCH]))

    model_name = service.get_model_name()
    params = []
    for row, vec in zip(rows, vectors, strict=True):
        metadata = {}
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
            if not isinstance(metadata, dict):
                metadata = {}
        except (TypeError, ValueError):
            metadata = {}
        metadata["embedding_model"] = model_name
        norm_path = str(row["path"] or "").replace("\\", "/")
        if isinstance(metadata.get("rel_path"), str):
            metadata["rel_path"] = metadata["rel_path"].replace("\\", "/")
        params.append(
            (
                encode_vector(vec),
                vector_length(vec),
                norm_path,
                json.dumps(metadata),
                row["id"],
            )
        )

    with db.transaction() as conn:
        conn.executemany(
            "UPDATE aja_territory_knowledge "
            "SET vector = ?, vector_dim = ?, path = ?, metadata_json = ? "
            "WHERE id = ?",
            params,
        )
    return {"aja_territory_knowledge": len(params)}


def cmd_reindex_embeddings(args: Optional[List[str]] = None) -> None:
    """Rebuild all persisted vector stores with the current embedding model."""
    parser = argparse.ArgumentParser(
        prog="aja reindex-embeddings",
        description=(
            "Rebuild all persisted SQLite vector stores with the currently "
            "configured embedding model."
        ),
    )
    try:
        parser.parse_args(list(args) if args is not None else [])
    except SystemExit as exc:
        if exc.code == 0:
            return
        raise

    from rich.console import Console
    from rich.panel import Panel

    console = Console()
    from aja.embeddings.service import get_active_model, get_embedding_service

    console.print(
        Panel(
            f"Reindexing vector stores with model: [bold cyan]{get_active_model()}[/bold cyan]",
            title="AJA Embedding Reindex",
            border_style="cyan",
        )
    )

    from aja.memory.manager import get_memory_manager

    db = get_memory_manager().db
    try:
        counts = _reindex_vector_memory_tables(db)
    except Exception as exc:
        logger.exception("VectorMemory reindex failed")
        console.print(f"[red]VectorMemory reindex failed:[/] {type(exc).__name__}: {exc}")
        counts = {}
    try:
        counts.update(_reindex_territory_knowledge())
    except Exception as exc:
        logger.exception("Territory knowledge reindex failed")
        console.print(f"[red]Territory knowledge reindex failed:[/] {type(exc).__name__}: {exc}")

    any_done = False
    for table_name, count in counts.items():
        if count < 0:
            console.print(f"  [dim]- {table_name}: not present, skipped[/dim]")
        else:
            any_done = True
            console.print(f"  [green]✔ {table_name}: {count} rows re-embedded[/green]")

    if not any_done:
        console.print("[yellow]Nothing to reindex — vector stores are empty or absent.[/yellow]")
    else:
        console.print(
            "[bold cyan]Engine:[/] Reindex complete. New searches now use "
            f"'{get_embedding_service().get_model_name()}' vectors exclusively."
        )
