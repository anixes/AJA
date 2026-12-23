import os
import sys
import psutil
import lancedb
import pyarrow as pa
from aja import aja_native

def diag():
    print(f"Python: {sys.version}")
    print(f"Platform: {sys.platform}")
    print(f"Current PID: {os.getpid()}")
    
    # Environment variables
    vars_to_check = [
        "OPENBLAS_NUM_THREADS", 
        "OPENBLAS_MAIN_FREE", 
        "KMP_DUPLICATE_LIB_OK", 
        "PYTHONPATH"
    ]
    print("\n--- Environment Variables ---")
    for v in vars_to_check:
        print(f"{v}: {os.getenv(v)}")
        
    # Memory usage
    process = psutil.Process(os.getpid())
    mem = process.memory_info().rss / (1024 * 1024)
    print(f"\n--- Memory Usage ---")
    print(f"RSS: {mem:.2f} MB")
    
    # Check aja_native
    print(f"\n--- aja_native ---")
    print(f"Exports: {[n for n in dir(aja_native) if not n.startswith('_')]}")
    print(f"File: {aja_native.__file__}")
    
    # Check LanceDB
    print(f"\n--- LanceDB ---")
    try:
        from aja.config import DATA_DIR
        from aja.memory.manager import list_tables_defensive

        db = lancedb.connect(str(DATA_DIR / "lancedb"))
        print(f"Connected to LanceDB. Tables: {list_tables_defensive(db)}")
    except Exception as e:
        print(f"LanceDB Error: {e}")

if __name__ == "__main__":
    diag()
