"""
aja.doctor
==========
Preflight system health check probes and diagnostics.
"""
from aja.doctor.checks import run_all_checks
from aja.doctor.cli import doctor_command

__all__ = ["run_all_checks", "doctor_command"]
