import os


def test_lancedb(tmp_path):
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_MAIN_FREE"] = "1"
    import lancedb

    db_path = tmp_path / "lancedb"
    db = lancedb.connect(str(db_path))
    assert db is not None
    listed = db.list_tables()
    tables = listed.tables if hasattr(listed, "tables") else list(listed)
    assert isinstance(tables, list)

