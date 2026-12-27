import asyncio
import logging
import threading
import time
from typing import Optional
from aja.memory.secretary import get_aja_memory
from aja.memory.manager import get_memory_manager
from aja.config import PROJECT_ROOT, DATA_DIR
from aja.persistence.tasks import cleanup_old_tasks as cleanup_core_tasks
from aja.persistence.tools import cleanup_old_entries
from aja.decision.feedback import cleanup_old_decisions
from aja.decision.failure_analysis import cleanup_old_failures

logger = logging.getLogger("aja.maintenance")

ACTIVE_MAINTENANCE_TABLES = [
    "aja_runtime_events",
    "aja_tasks",
    "aja_approvals",
    "mission_semantic",
    "decision_logs",
    "aja_territory_knowledge",
]


def run_maintenance_cycle(mem=None, stop_event: Optional[threading.Event] = None) -> None:
    """Execute one maintenance pass: pruning, compaction, reflection, baton/handover hygiene, and territory indexing."""
    if stop_event and stop_event.is_set():
        return
    if mem is None:
        mem = get_aja_memory()

    logger.info("Executing periodic pruning...")
    # AJA Memory Pruning
    mem.prune_events(max_rows=1000)
    mem.cleanup_old_tasks(ttl_days=30)
    mem.cleanup_old_approvals(ttl_days=30)

    if stop_event and stop_event.is_set():
        return

    # LanceDB Table Compaction & Version Cleanup
    try:
        core_mgr = get_memory_manager()
        for tbl in ACTIVE_MAINTENANCE_TABLES:
            if stop_event and stop_event.is_set():
                return
            if core_mgr.compact_table(tbl):
                logger.info("Compacted and cleaned LanceDB table: %s", tbl)
    except Exception as e:
        logger.warning("Periodic table compaction encountered an error: %s", e)

    if stop_event and stop_event.is_set():
        return

    # Core Engine Pruning
    cleanup_core_tasks(ttl_days=30)
    cleanup_old_entries(ttl_days=30)
    cleanup_old_decisions(ttl_days=30)
    cleanup_old_failures(ttl_days=30)

    if stop_event and stop_event.is_set():
        return

    # --- Phase 26: Reflective Learning (Advanced) ---
    # Run BEFORE baton expiry cleanup so expiring .json pointers never orphan
    # .arrow files into losing their "reflected": True flag.
    try:
        from aja.autonomy.reflection import run_reflection
        logger.info("Triggering reflective learning loop...")
        asyncio.run(run_reflection())
    except Exception as e:
        logger.error(f"Reflection failed: {e}")

    if stop_event and stop_event.is_set():
        return

    # Baton Expiry Cleanup (handles JSON close-before-unlink, arrow_ref validation, orphan sweep, RAM cache eviction)
    try:
        from aja.runtime.handover import BatonManager
        BatonManager().cleanup_expired()
    except Exception as e:
        logger.error(f"Baton cleanup failed: {e}")

    if stop_event and stop_event.is_set():
        return

    # --- Phase 5: Handover Hygiene (handover.json OTCs) ---
    try:
        from aja.orchestration.handover import HandoverManager
        manager = HandoverManager()
        manager.cleanup_expired()
    except Exception as e:
        logger.error(f"Handover cleanup failed: {e}")

    if stop_event and stop_event.is_set():
        return

    # --- Phase 14: Deep Territory RAG (Power 4) ---
    try:
        from aja.memory.territory import TerritoryScanner
        logger.info("AJA Memory: Starting territory re-indexing...")
        scanner = TerritoryScanner()
        asyncio.run(scanner.scan_all())
    except Exception as e:
        logger.error(f"Territory indexing failed: {e}")


def run_maintenance(stop_event: Optional[threading.Event] = None):
    """
    Background maintenance service for AJA.
    Cleans up old logs, prunes LanceDB, and verifies system integrity.
    """
    logger.info("Starting AJA Maintenance Service...")
    mem = get_aja_memory()

    while not (stop_event and stop_event.is_set()):
        try:
            run_maintenance_cycle(mem=mem, stop_event=stop_event)

            logger.info("Maintenance cycle complete. Sleeping for 1 hour.")
            if stop_event is not None:
                if stop_event.wait(3600):
                    break
            else:
                time.sleep(3600) # Run every hour
        except KeyboardInterrupt:
            logger.info("Maintenance service stopping...")
            break
        except Exception as e:
            logger.error(f"Maintenance error: {e}")
            if stop_event is not None:
                if stop_event.wait(60):
                    break
            else:
                time.sleep(60) # Retry after 1 minute if it fails

if __name__ == "__main__":
    run_maintenance()
