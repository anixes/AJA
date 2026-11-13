"""Invariants test package forwarding to tests/python/invariants.py."""
import importlib.util
from pathlib import Path

_invariants_file = Path(__file__).resolve().parent.parent / "invariants.py"
_spec = importlib.util.spec_from_file_location("invariants_engine", _invariants_file)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

check_invariants = _mod.check_invariants
VALID_EVENT_STATUSES = _mod.VALID_EVENT_STATUSES

__all__ = ["check_invariants", "VALID_EVENT_STATUSES"]
