from pathlib import Path
import sqlite3

db_path = Path(".aja/aja.db")
if not db_path.exists():
    print(f"No SQLite database found at {db_path}.")
    raise SystemExit(0)

from aja.memory.sqlite_store import SQLiteStore

store = SQLiteStore(db_path)
try:
    tables = store.list_tables()
    print(f"Checking {len(tables)} tables in {db_path} (mode={store.journal_mode})...")
    for name in tables:
        try:
            cols = store.table_columns(name)
            count = store.count_rows(name)
            vec_cols = [c for c in cols if c == "vector" or c.endswith("_vector")]
            if vec_cols:
                dims = {c: store.get_table_vector_dim(name, c) for c in vec_cols}
                print(f"Table '{name}': {count} rows, vector dims={dims}")
                if "vector" in dims and dims["vector"] not in (None, 384):
                    print(f"  [MISMATCH] Expected 384, found {dims['vector']}")
            else:
                print(f"Table '{name}': {count} rows, no vector columns.")
        except sqlite3.Error as exc:
            print(f"Table '{name}': Error reading schema: {exc}")
finally:
    store.close()
