# tests/python/unit/config/test_no_hardcoded_drive_e.py
import re
from pathlib import Path

def test_core_has_no_drive_e_literals():
    target_files = [
        Path("libs/aja-core/aja/capabilities/browser.py"),
        Path("libs/aja-core/aja/models/local_manager.py"),
        Path("libs/aja-core/aja/embeddings/service.py"),
        Path("libs/aja-core/aja/memory/vault_indexer.py"),
    ]
    pattern = re.compile(r'r?["\']E:[/\\]', re.IGNORECASE)
    violations = []
    for f in target_files:
        if f.exists():
            text = f.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    violations.append(f"{f}:{idx}: {line.strip()}")
    assert not violations, f"Found hardcoded E: drive paths:\n" + "\n".join(violations)
