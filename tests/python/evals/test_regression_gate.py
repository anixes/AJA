"""
tests/python/evals/test_regression_gate.py
=========================================
Wires run_regression_gate execution into automated pytest suite against golden_baseline.json.
"""
import json
from pathlib import Path
import pytest

from aja.evals.runner import run_regression_gate


def test_golden_baseline_json_exists_and_valid():
    baseline_path = Path("tests/evals/golden_baseline.json")
    assert baseline_path.exists(), "tests/evals/golden_baseline.json must exist"
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert "missions" in data
    assert "m_offline_e2e" in data["missions"]
    metrics = data["missions"]["m_offline_e2e"]["metrics"]
    assert "turn_count" in metrics
    assert "latency_ceiling_ms" in metrics
    assert "recall_accuracy_threshold" in metrics
    assert "tool_invocation_count" in metrics


def test_regression_gate_passes_golden_mission(tmp_path):
    missions_dir = tmp_path / "missions"
    missions_dir.mkdir(parents=True)
    mid = "m_offline_e2e"
    journal_path = missions_dir / f"mission_{mid}.jsonl"
    events = [
        {"event_type": "MISSION_CREATED", "sequence": 0, "timestamp": "2026-08-20T10:00:00Z", "mission_id": mid},
        {"event_type": "MISSION_RUN_STARTED", "sequence": 1, "timestamp": "2026-08-20T10:00:00.100Z", "mission_id": mid},
        {"event_type": "MISSION_PLAN_GENERATED", "sequence": 2, "timestamp": "2026-08-20T10:00:00.200Z", "mission_id": mid},
        {"event_type": "TOOL_CALLED", "tool": "write_file", "sequence": 3, "timestamp": "2026-08-20T10:00:00.300Z", "mission_id": mid},
        {"event_type": "TOOL_COMPLETED", "tool": "write_file", "success": True, "exit_code": 0, "sequence": 4, "timestamp": "2026-08-20T10:00:00.400Z", "mission_id": mid},
        {"event_type": "MISSION_COMPLETED", "success": True, "result_summary": "done", "sequence": 5, "timestamp": "2026-08-20T10:00:00.500Z", "mission_id": mid},
    ]
    with journal_path.open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")

    baseline_path = Path("tests/evals/golden_baseline.json")
    report = run_regression_gate(baseline_path=baseline_path, missions_dir=missions_dir)
    assert report.passed is True
    assert len(report.entries) == 1
    assert report.entries[0].status == "pass"
    assert report.entries[0].score == 1.0


def test_regression_gate_detects_metric_regression(tmp_path):
    missions_dir = tmp_path / "missions"
    missions_dir.mkdir(parents=True)
    mid = "m_offline_e2e"
    journal_path = missions_dir / f"mission_{mid}.jsonl"
    # Latency exceeding 2000ms ceiling (5.0s offset)
    events = [
        {"event_type": "MISSION_CREATED", "sequence": 0, "timestamp": "2026-08-20T10:00:00Z", "mission_id": mid},
        {"event_type": "MISSION_COMPLETED", "success": True, "sequence": 1, "timestamp": "2026-08-20T10:00:05Z", "mission_id": mid},
    ]
    with journal_path.open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")

    baseline_path = Path("tests/evals/golden_baseline.json")
    report = run_regression_gate(baseline_path=baseline_path, missions_dir=missions_dir)
    assert report.passed is False
    assert report.entries[0].status == "regression"
    assert any("ceiling" in f for f in report.entries[0].failures)
