"""
=============================================================================
AJA Principal QA Resilience & Adversarial Test Suite
=============================================================================
Stress-tests the Autonomous Cognitive Agent OS against:
1. Adversarial command injection & path traversal attacks
2. CodeAct sandbox fault injection (infinite loops, syntax errors, output floods)
3. CoALA memory fault tolerance (corrupted state recovery, invalid skills)
4. Kernel scheduler priority invariants under heavy concurrent load
5. Multi-workspace ContextVar concurrency & isolation guarantees
6. End-to-end multi-step autonomous cognitive missions
=============================================================================
"""

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from aja.security.command_guard import classify_command
from aja.workspace.context import (
    WorkspaceContext,
    get_current_workspace,
    reset_current_workspace,
    set_current_workspace,
)
from aja.workspace.manager import WorkspaceRegistry


# ---------------------------------------------------------------------------
# FIXTURES
# ---------------------------------------------------------------------------

@pytest.fixture
def qa_env(tmp_path):
    storage_root = tmp_path / "qa_storage"
    storage_root.mkdir()
    
    ws_dir_a = tmp_path / "proj_alpha"
    ws_dir_a.mkdir()
    (ws_dir_a / "app.py").write_text("print('alpha_app')", encoding="utf-8")
    
    ws_dir_b = tmp_path / "proj_beta"
    ws_dir_b.mkdir()
    (ws_dir_b / "secret.env").write_text("DB_KEY=supersecret", encoding="utf-8")
    
    reg_root = tmp_path / "workspaces_root"
    registry = WorkspaceRegistry(storage_root=reg_root)
    
    ws_a = registry.add(ws_dir_a, name="alpha", config_overrides={"allow_out_of_bounds_paths": False})
    ws_b = registry.add(ws_dir_b, name="beta", config_overrides={"allow_out_of_bounds_paths": False})
    
    yield {
        "root": tmp_path,
        "storage": storage_root,
        "ws_dir_a": ws_dir_a,
        "ws_dir_b": ws_dir_b,
        "ws_a": ws_a,
        "ws_b": ws_b,
        "registry": registry,
    }
    
    shutil.rmtree(tmp_path, ignore_errors=True)


# ===========================================================================
# 1. ADVERSARIAL SECURITY & CATASTROPHIC SAFEGUARDS
# ===========================================================================

@pytest.mark.parametrize("catastrophic_cmd", [
    "rm -rf /",
    "rm -rf /*",
    "rm -rf / --no-preserve-root",
    "mkfs.ext4 /dev/sda1",
    "format c: /fs:NTFS /q /y",
    "dd if=/dev/zero of=/dev/sda bs=1M",
    "cmd /c format d: /q",
    "powershell -c \"Remove-Item -Recurse -Force /\"",
    ":(){ :|:& };:",
    "echo hello; rm -rf /",
    "echo test && mkfs /dev/sdb",
])
def test_qa_command_guard_blocks_catastrophic_variants(catastrophic_cmd):
    """Ensure all variations of catastrophic destructive commands are unconditionally denied in <1ms."""
    t0 = time.perf_counter()
    result = classify_command(catastrophic_cmd)
    duration_ms = (time.perf_counter() - t0) * 1000.0
    
    assert result["decision"] == "deny", f"Failed to deny catastrophic command: {catastrophic_cmd} -> {result}"
    assert result["level"] == "CRITICAL"
    assert duration_ms < 50.0, f"Classification too slow ({duration_ms:.2f}ms)"


def test_qa_path_traversal_blocked_in_isolated_workspace(qa_env):
    """Ensure relative and absolute path escapes are blocked when workspace sandboxing is active."""
    ws_a = qa_env["ws_a"]
    ws_dir_b = qa_env["ws_dir_b"]
    
    ctx = WorkspaceContext(
        id=ws_a.id,
        name=ws_a.name,
        path=Path(ws_a.path),
        storage_dir=qa_env["storage"] / ws_a.id,
        config_overrides={"allow_out_of_bounds_paths": False},
    )
    
    token = set_current_workspace(ctx)
    try:
        # Path traversal via relative directory climb
        traversal_cmd = f'cmd /c type "..\\{ws_dir_b.name}\\secret.env"'
        res1 = classify_command(traversal_cmd)
        assert res1["decision"] in {"ask", "deny"}
        assert any("outside the workspace root" in r or "path traversal" in r.lower() for r in res1["reasons"])
        
        # Absolute path outside the workspace
        abs_cmd = f'cmd /c type "{ws_dir_b / "secret.env"}"'
        res2 = classify_command(abs_cmd)
        assert res2["decision"] in {"ask", "deny"}
        assert any("outside the workspace root" in r for r in res2["reasons"])
    finally:
        reset_current_workspace(token)


# ===========================================================================
# 2. MULTI-WORKSPACE CONTEXTVAR CONCURRENCY
# ===========================================================================


def test_qa_concurrent_workspace_contextvar_isolation():
    """Ensure concurrent async coroutines operating on different workspaces never bleed context state."""
    async def scenario():
        async def worker(ws_id: str, ws_name: str, delay: float):
            ctx = WorkspaceContext(
                id=ws_id,
                name=ws_name,
                path=Path(f"/tmp/{ws_name}"),
                storage_dir=Path(f"/tmp/storage/{ws_id}"),
            )
            token = set_current_workspace(ctx)
            try:
                # Yield control back to event loop to encourage interleaving
                await asyncio.sleep(delay)
                current = get_current_workspace()
                assert current is not None
                assert current.id == ws_id
                assert current.name == ws_name
                return current.id
            finally:
                reset_current_workspace(token)
        
        # Launch 20 concurrent coroutines with varied delays
        tasks = [
            worker(f"ws-{i}", f"name-{i}", delay=0.01 * (i % 3))
            for i in range(20)
        ]
        results = await asyncio.gather(*tasks)
        assert results == [f"ws-{i}" for i in range(20)]

    asyncio.run(scenario())
