from pathlib import Path

from aja.memory.sqlite_store import SQLiteStore

db_path = Path(".aja/aja.db")
if not db_path.exists():
    print(f"No SQLite database found at {db_path}.")
    raise SystemExit(0)

target_tables = ["aja_skills", "core_plans", "decision_logs", "mission_semantic"]

print(f"Cleaning up {len(target_tables)} tables in {db_path}...")

store = SQLiteStore(db_path)
try:
    for name in target_tables:
        try:
            store.drop_table(name)
            store.ensure_table(name)
            print(f"Table '{name}': Reset with canonical SQLite schema.")
        except Exception as exc:
            print(f"Table '{name}': Error resetting: {exc}")
finally:
    store.close()

print("Database ready with canonical 384D SQLite schemas.")
