"""
tests/python/invariants/test_no_lies.py
======================================
Automated static invariant guard enforcing the Triad Fail-Loud Doctrine.
Verifies that no lying stubs, hardcoded typos, or machine-dependent drive
paths exist anywhere in the AJA Core codebase.
"""
import re
from pathlib import Path

FORBIDDEN_GLOBAL_PATTERNS = [
    (re.compile(r'finaPrice'), "Hardcoded typo 'finaPrice' in self-healer"),
    (re.compile(r'r?["\']E:[/\\](?:obscura|Models|PersonalVault|Llama-Turbo-Bin)'), "Machine-dependent Drive E: hardcode"),
]

def test_no_forbidden_global_patterns_in_aja_core():
    src_dir = Path("libs/aja-core/aja")
    violations = []

    for py_file in src_dir.rglob("*.py"):
        # Exclude pytest caches if any
        if ".pytest_cache" in py_file.parts or "__pycache__" in py_file.parts:
            continue
        content = py_file.read_text(encoding="utf-8")
        for pattern, label in FORBIDDEN_GLOBAL_PATTERNS:
            match = pattern.search(content)
            if match:
                violations.append(f"{py_file}: {label} (match: '{match.group(0)}')")

    assert not violations, f"Triad No-Lies violations found:\n" + "\n".join(violations)

def test_retriever_has_no_mock_score_stubs():
    retriever_file = Path("libs/aja-core/aja/retrieval/retriever.py")
    assert retriever_file.exists(), "retriever.py must exist"
    content = retriever_file.read_text(encoding="utf-8")
    assert "0.85" not in content, "retriever.py still contains mock score 0.85"
    assert "Mock Vector Result" not in content, "retriever.py still contains Mock Vector Result"
    assert "Mock Keyword Result" not in content, "retriever.py still contains Mock Keyword Result"

def test_agents_base_has_no_synthetic_success_stubs():
    agents_file = Path("libs/aja-core/aja/agents/base.py")
    assert agents_file.exists(), "agents/base.py must exist"
    content = agents_file.read_text(encoding="utf-8")
    assert '{"status": "success", "result": "Code generated and verified"}' not in content
    assert '{"status": "success", "result": "Browser task finished"}' not in content

def test_intent_engine_has_no_mock_success_stub():
    intent_file = Path("libs/aja-core/aja/autonomy/intent_engine.py")
    assert intent_file.exists(), "intent_engine.py must exist"
    content = intent_file.read_text(encoding="utf-8")
    assert 'result = {"success": True}' not in content, "intent_engine.py still contains hardcoded mock result"

def test_vision_bridge_has_no_pending_placeholder_string():
    vision_file = Path("libs/aja-core/aja/gateway/vision.py")
    assert vision_file.exists(), "vision.py must exist"
    content = vision_file.read_text(encoding="utf-8")
    assert "Semantic description pending VLM connection" not in content
