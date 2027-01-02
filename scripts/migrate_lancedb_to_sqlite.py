#!/usr/bin/env python3
"""
One-shot verified migration from LanceDB (.aja/lancedb) to SQLite (.aja/aja.db).

Usage:
    # Read-only inspection & simulation (writes nothing, moves nothing):
    python scripts/migrate_lancedb_to_sqlite.py --dry-run

    # Live migration (backs up .aja/lancedb -> .aja/lancedb.bak.<YYYYMMDD_HHMMSS>,
    # stages .aja/aja.db.tmp, verifies row counts + integrity + FTS5 + cosine,
    # then atomically swaps into .aja/aja.db):
    python scripts/migrate_lancedb_to_sqlite.py --execute

    # Custom paths (e.g., testing against a temp copy):
    python scripts/migrate_lancedb_to_sqlite.py --execute --source /tmp/lancedb --target /tmp/aja.db --skip-lock-check
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# Ensure local aja package is importable when invoked directly.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_AJA_CORE = _REPO_ROOT / "libs" / "aja-core"
if str(_AJA_CORE) not in sys.path:
    sys.path.insert(0, str(_AJA_CORE))

from aja.memory.sqlite_store import (
    FTS_DEFINITIONS,
    SCHEMA_DEFINITIONS,
    SQLiteStore,
    encode_vector,
    init_all_schemas,
)

SKIP_TABLES = frozenset({"__manifest", "self_evolve_knowledge", "verify_memory.db"})
EXPECTED_LIVE_TOTAL = 5175
BATCH_SIZE = 500
VECTOR_COLS = ("vector", "bge_vector", "gemma_vector")
BOOL_COLS = frozenset(
    {
        "success",
        "supports_tests",
        "supports_git_operations",
        "supports_deployment",
    }
)


def _list_lance_tables(db: Any) -> List[str]:
    """List all LanceDB tables with generous pagination limit."""
    if hasattr(db, "list_tables"):
        try:
            resp = db.list_tables(limit=1000)
        except TypeError:
            resp = db.list_tables()
        tables = resp.tables if hasattr(resp, "tables") else resp
        return sorted(str(t) for t in tables)
    return sorted(str(t) for t in db.table_names())


def _iter_table_batches(table: Any, batch_size: int = BATCH_SIZE):
    """Yield batches of row dicts from a LanceDB table in bounded chunks."""
    try:
        scanner = table.to_lance().scanner(batch_size=batch_size)
        for batch in scanner.to_batches():
            yield batch.to_pylist()
        return
    except Exception:
        pass
    arrow_tbl = table.to_arrow()
    for batch in arrow_tbl.to_batches(max_chunksize=batch_size):
        yield batch.to_pylist()


def _normalize_row(table_name: str, row: Dict[str, Any], target_cols: List[str]) -> Tuple[Any, ...]:
    """Normalize a single LanceDB row into SQLite column order."""
    out = dict(row)

    # Normalize Windows backslashes in path-like fields
    if table_name == "aja_territory_knowledge":
        if isinstance(out.get("path"), str):
            out["path"] = out["path"].replace("\\", "/")
        raw_meta = out.get("metadata_json")
        if isinstance(raw_meta, str) and raw_meta.strip():
            with contextlib.suppress(ValueError, TypeError):
                meta = json.loads(raw_meta)
                if isinstance(meta, dict) and isinstance(meta.get("rel_path"), str):
                    meta["rel_path"] = meta["rel_path"].replace("\\", "/")
                    out["metadata_json"] = json.dumps(meta)
    elif table_name in ("vault_multimodal_memory", "vault_index_metadata"):
        if isinstance(out.get("file_path"), str):
            out["file_path"] = out["file_path"].replace("\\", "/")

    # Encode vectors as little-endian float32 BLOBs + companion *_dim columns
    for vec_col in VECTOR_COLS:
        dim_col = f"{vec_col}_dim"
        if vec_col in out:
            raw_vec = out[vec_col]
            if raw_vec is None:
                out[vec_col] = None
                if dim_col in target_cols:
                    out[dim_col] = None
            else:
                arr = np.asarray(raw_vec, dtype="<f4").reshape(-1)
                out[vec_col] = arr.tobytes() if arr.size > 0 else None
                if dim_col in target_cols:
                    out[dim_col] = int(arr.size) if arr.size > 0 else None

    # Convert booleans to SQLite integers
    for bcol in BOOL_COLS:
        if bcol in out and out[bcol] is not None:
            out[bcol] = int(bool(out[bcol]))

    return tuple(out.get(col) for col in target_cols)


def _check_no_running_daemons() -> None:
    """Abort live migration if an AJA server or worker lock is actively held."""
    try:
        from aja.runtime.single_instance import is_running
    except Exception:
        return
    for lock_name in ("serve", "worker", "telegram"):
        if is_running(lock_name):
            raise RuntimeError(
                f"Active '{lock_name}' daemon lock detected. "
                "Stop running AJA processes before migrating .aja/lancedb."
            )


def _verify_fts_and_vectors(store: SQLiteStore) -> List[str]:
    """Run spot-checks for FTS5 MATCH and numpy cosine search (incl. zero-vector guard)."""
    notes: List[str] = []

    # 1. Spot-check FTS5 MATCH across populated FTS tables
    for base_tbl, (fts_name, _cols) in FTS_DEFINITIONS.items():
        if not store.table_exists(base_tbl) or store.count_rows(base_tbl) == 0:
            continue
        sample_col = "content" if base_tbl != "mission_semantic" else "text"
        sample_row = store.fetchone(
            f"SELECT {sample_col} FROM {base_tbl} "
            f"WHERE {sample_col} IS NOT NULL AND length(trim({sample_col})) > 0 LIMIT 1"
        )
        if sample_row and sample_row[0]:
            token = str(sample_row[0]).strip().split()[0]
            hits = store.fts_search(fts_name, token, base_table=base_tbl, limit=3)
            notes.append(f"FTS5 {fts_name}({token[:24]!r}) -> {len(hits)} hit(s)")
        # Also verify adversarial punctuation does not crash FTS5
        store.fts_search(fts_name, '"foo-bar" OR (NOT *) : ^', base_table=base_tbl, limit=1)

    # 2. Spot-check numpy float32 cosine search + zero-vector safety
    for tbl, vec_col, dim in (
        ("aja_territory_knowledge", "vector", 384),
        ("mission_semantic", "vector", 384),
        ("core_plans", "vector", 384),
        ("aja_tasks", "vector", 384),
    ):
        if not store.table_exists(tbl) or store.count_rows(tbl) == 0:
            continue
        probe = np.zeros(dim, dtype="<f4")
        probe[0] = 1.0
        hits = store.vector_search(tbl, probe, vector_col=vec_col, limit=3)
        for h in hits:
            dist = h.get("_distance")
            if dist is None or not np.isfinite(dist):
                raise RuntimeError(f"Non-finite distance in {tbl}: {dist!r}")
        # Verify zero-query guard yields distance == 1.0
        zero_hits = store.vector_search(tbl, np.zeros(dim, dtype="<f4"), vector_col=vec_col, limit=1)
        if zero_hits and abs(zero_hits[0]["_distance"] - 1.0) > 1e-5:
            raise RuntimeError(
                f"Zero-vector query guard failed on {tbl}: got {zero_hits[0]['_distance']}"
            )
        notes.append(f"Cosine {tbl}.{vec_col} -> {len(hits)} hit(s), zero-guard OK")

    return notes


def migrate(
    source_dir: Path,
    target_db: Path,
    *,
    execute: bool = False,
    expected_total: Optional[int] = EXPECTED_LIVE_TOTAL,
    skip_lock_check: bool = False,
) -> Dict[str, Any]:
    """Run dry-run or live LanceDB -> SQLite migration."""
    import lancedb

    source_dir = source_dir.resolve()
    target_db = target_db.resolve()

    if not source_dir.exists():
        raise FileNotFoundError(f"Source LanceDB directory not found: {source_dir}")

    if not execute:
        print(f"[DRY-RUN] Inspecting {source_dir} -> {target_db}")
        db = lancedb.connect(str(source_dir))
        names = _list_lance_tables(db)
        report: Dict[str, Any] = {
            "mode": "dry-run",
            "source": str(source_dir),
            "target": str(target_db),
            "tables": {},
            "skipped": [],
            "corrupt": [],
            "total_rows": 0,
        }
        for name in names:
            if name in SKIP_TABLES:
                report["skipped"].append(name)
                print(f"  [SKIP] {name}")
                continue
            try:
                tbl = db.open_table(name)
                cnt = len(tbl)
                report["tables"][name] = cnt
                report["total_rows"] += cnt
                print(f"  [PLAN] {name}: {cnt} rows")
            except (ValueError, OSError) as exc:
                report["corrupt"].append({"table": name, "error": str(exc)})
                report["tables"][name] = 0
                print(f"  [CORRUPT->EMPTY] {name}: {exc}")
        print(f"[DRY-RUN] Would migrate {report['total_rows']} rows across {len(report['tables'])} tables.")
        if expected_total is not None and report["total_rows"] != expected_total:
            print(f"[DRY-RUN] NOTE: Expected {expected_total} rows, counted {report['total_rows']}.")
        return report

    # ── Live execution mode ──────────────────────────────────────────────────
    if not skip_lock_check:
        _check_no_running_daemons()

    if target_db.exists():
        raise FileExistsError(
            f"Target SQLite DB already exists: {target_db}. "
            "Move or remove it first to avoid overwriting existing data."
        )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_dir = source_dir.parent / f"{source_dir.name}.bak.{timestamp}"
    tmp_db = target_db.parent / f"{target_db.name}.tmp"

    target_db.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        stale = Path(f"{tmp_db}{suffix}")
        if stale.exists():
            stale.unlink()

    print(f"[LIVE] Moving {source_dir} -> {backup_dir}")
    os.replace(source_dir, backup_dir)

    store: Optional[SQLiteStore] = None
    try:
        db = lancedb.connect(str(backup_dir))
        names = _list_lance_tables(db)

        store = SQLiteStore(tmp_db)
        init_all_schemas(store)

        source_counts: Dict[str, int] = {}
        skipped: List[str] = []
        corrupt: List[Dict[str, str]] = []
        total_migrated = 0

        for name in names:
            if name in SKIP_TABLES:
                skipped.append(name)
                print(f"  [SKIP] {name}")
                continue

            if name not in SCHEMA_DEFINITIONS:
                skipped.append(name)
                print(f"  [SKIP-UNKNOWN] {name} (not in canonical SCHEMA_DEFINITIONS)")
                continue

            try:
                lance_tbl = db.open_table(name)
                expected_cnt = len(lance_tbl)
            except (ValueError, OSError) as exc:
                corrupt.append({"table": name, "error": str(exc)})
                source_counts[name] = 0
                print(f"  [CORRUPT->EMPTY] {name}: {exc}")
                continue

            target_cols = store.table_columns(name)
            placeholders = ", ".join("?" for _ in target_cols)
            col_list = ", ".join(target_cols)
            insert_sql = f"INSERT OR REPLACE INTO {name} ({col_list}) VALUES ({placeholders})"

            inserted = 0
            for batch in _iter_table_batches(lance_tbl, batch_size=BATCH_SIZE):
                if not batch:
                    continue
                params = [_normalize_row(name, row, target_cols) for row in batch]
                with store.transaction() as conn:
                    conn.executemany(insert_sql, params)
                inserted += len(params)

            actual_cnt = store.count_rows(name)
            if actual_cnt != expected_cnt:
                raise RuntimeError(
                    f"Row-count mismatch on '{name}': source={expected_cnt}, "
                    f"inserted={inserted}, sqlite={actual_cnt}"
                )
            source_counts[name] = actual_cnt
            total_migrated += actual_cnt
            print(f"  [OK] {name}: {actual_cnt} rows")

        if expected_total is not None and total_migrated != expected_total:
            raise RuntimeError(
                f"Total row-count mismatch: expected={expected_total}, migrated={total_migrated}"
            )

        integrity = store.integrity_check()
        if integrity.lower() != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        print(f"[CHECK] PRAGMA integrity_check -> {integrity}")

        spot_notes = _verify_fts_and_vectors(store)
        for note in spot_notes:
            print(f"[CHECK] {note}")

        store.maintenance()
        store.checkpoint_truncate()
        store.close()
        store = None

        wal_leftover = Path(f"{tmp_db}-wal")
        if wal_leftover.exists() and wal_leftover.stat().st_size > 0:
            raise RuntimeError(
                f"Staged WAL file is non-empty after close ({wal_leftover.stat().st_size} bytes); "
                "refusing to swap incomplete DB file."
            )
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{tmp_db}{suffix}")
            if sidecar.exists():
                with contextlib.suppress(OSError):
                    sidecar.unlink()

        os.replace(tmp_db, target_db)
        print(f"[DONE] Atomically moved {tmp_db} -> {target_db}")
        print(f"[DONE] Backup preserved at {backup_dir}")
        print(f"[DONE] Total migrated rows: {total_migrated}")

        return {
            "mode": "execute",
            "source_backup": str(backup_dir),
            "target": str(target_db),
            "tables": source_counts,
            "skipped": skipped,
            "corrupt": corrupt,
            "total_rows": total_migrated,
            "integrity": integrity,
            "checks": spot_notes,
        }
    except Exception:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{tmp_db}{suffix}")
            if p.exists():
                with contextlib.suppress(OSError):
                    p.unlink()
        print(
            f"[ABORT] Migration failed. Original LanceDB data is safely preserved at {backup_dir}. "
            f"Restore with: os.replace({str(backup_dir)!r}, {str(source_dir)!r})",
            file=sys.stderr,
        )
        raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate AJA LanceDB store to SQLite (WAL + FTS5 + numpy float32)."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Read-only simulation (default when --execute is not passed).",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Perform live backup, staged migration, verification, and atomic swap.",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=_REPO_ROOT / ".aja" / "lancedb",
        help="Source LanceDB directory (default: .aja/lancedb).",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=_REPO_ROOT / ".aja" / "aja.db",
        help="Target SQLite database file (default: .aja/aja.db).",
    )
    parser.add_argument(
        "--expected-total",
        type=int,
        default=EXPECTED_LIVE_TOTAL,
        help=f"Expected total row count across migrated tables (default: {EXPECTED_LIVE_TOTAL}).",
    )
    parser.add_argument(
        "--no-expected-total",
        action="store_true",
        default=False,
        help="Skip total row-count assertion.",
    )
    parser.add_argument(
        "--skip-lock-check",
        action="store_true",
        default=False,
        help="Skip checking active serve/worker/telegram locks.",
    )
    args = parser.parse_args()

    expected = None if args.no_expected_total else args.expected_total
    migrate(
        args.source,
        args.target,
        execute=bool(args.execute),
        expected_total=expected,
        skip_lock_check=bool(args.skip_lock_check),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
