import os
import sys

try:
    import psutil
except ImportError:
    psutil = None


def diag():
    print(f"Python: {sys.version}")
    print(f"Platform: {sys.platform}")
    print(f"Current PID: {os.getpid()}")

    vars_to_check = [
        "OPENBLAS_NUM_THREADS",
        "OPENBLAS_MAIN_FREE",
        "KMP_DUPLICATE_LIB_OK",
        "PYTHONPATH",
    ]
    print("\n--- Environment Variables ---")
    for v in vars_to_check:
        print(f"{v}: {os.getenv(v)}")

    print("\n--- Memory Usage ---")
    if psutil is not None:
        process = psutil.Process(os.getpid())
        mem = process.memory_info().rss / (1024 * 1024)
        print(f"RSS: {mem:.2f} MB")
    else:
        print("RSS: N/A (psutil missing)")

    print("\n--- SQLite ---")
    try:
        from aja.memory.sqlite_store import get_sqlite_store

        store = get_sqlite_store()
        print(
            f"Connected to SQLite ({store.db_path}, mode={store.journal_mode}). "
            f"Tables: {store.list_tables()}"
        )
        print(f"Metrics: {store.get_metrics()}")
    except Exception as exc:
        print(f"SQLite Error: {exc}")


if __name__ == "__main__":
    diag()
