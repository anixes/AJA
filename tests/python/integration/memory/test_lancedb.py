from aja.memory.manager import list_tables_defensive
from aja.memory.sqlite_store import SQLiteStore


def test_sqlite_store_smoke(tmp_path):
    db_path = tmp_path / "aja.db"
    store = SQLiteStore(db_path)
    try:
        assert store is not None
        assert store.integrity_check() == "ok"
        tables = list_tables_defensive(store)
        assert isinstance(tables, list)
    finally:
        store.close()

