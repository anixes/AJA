"""
tests/python/unit/orchestration/test_worktree.py
=================================================
Unit tests for Git Worktree Worker Isolation (Milestone 5 Target 1).
Verifies creation, cleanup, FileLock contention, Windows read-only removal,
and graceful fallback on non-git workspaces.
"""

import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from aja.orchestration.worktree import WorktreeManager


def _init_git_repo(repo_dir: Path) -> None:
    """Initialize a git repo with a commit on main branch."""
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "TestUser"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@aja.ai"], cwd=str(repo_dir), check=True, capture_output=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=str(repo_dir), check=True, capture_output=True)


def test_worktree_fallback_non_git(tmp_path: Path):
    """Test that a non-git directory returns is_git_repo=False and create_worktree returns None."""
    non_git_dir = tmp_path / "not_a_git_repo"
    non_git_dir.mkdir()

    mgr = WorktreeManager(non_git_dir)
    assert not mgr.is_git_repo()

    wt_path = mgr.create_worktree("task-non-git")
    assert wt_path is None

    # Context manager should yield None and exit cleanly
    with mgr.worktree_context("task-non-git") as ctx_path:
        assert ctx_path is None


def test_worktree_creation_and_cleanup(tmp_path: Path):
    """Test creating a worktree, writing changes, and cleaning up while retaining the branch."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _init_git_repo(repo_dir)

    mgr = WorktreeManager(repo_dir)
    assert mgr.is_git_repo()

    task_id = "test-create-1"
    wt_path = mgr.create_worktree(task_id)
    assert wt_path is not None
    assert wt_path.exists()
    assert (wt_path / ".git").is_file()  # Worktree .git is a pointer file

    # Write a new file inside the worktree
    new_file = wt_path / "worker_output.txt"
    new_file.write_text("Worker generated content\n", encoding="utf-8")

    # Commit changes in worktree
    subprocess.run(["git", "add", "worker_output.txt"], cwd=str(wt_path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Worker commit"], cwd=str(wt_path), check=True, capture_output=True)

    # Cleanup worktree
    diff = mgr.cleanup_worktree(task_id, retain_branch=True)

    # Assert worktree folder is removed from disk
    assert not wt_path.exists()

    # Assert branch worker-{task_id} still exists in main git repo with the commit
    branch_check = subprocess.run(
        ["git", "branch", "--list", f"worker-{task_id}"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"worker-{task_id}" in branch_check.stdout

    # Assert recorded diff is captured
    assert diff is not None
    assert "worker_output.txt" in diff


def test_worktree_context_manager(tmp_path: Path):
    """Test the worktree_context context manager lifecycle."""
    repo_dir = tmp_path / "repo_ctx"
    repo_dir.mkdir()
    _init_git_repo(repo_dir)

    mgr = WorktreeManager(repo_dir)
    task_id = "ctx-task-99"

    wt_path_ref = None
    with mgr.worktree_context(task_id) as wt_path:
        assert wt_path is not None
        assert wt_path.exists()
        wt_path_ref = wt_path

    # Upon exiting with block, worktree must be removed
    assert wt_path_ref is not None
    assert not wt_path_ref.exists()


def test_worktree_mutex_serialization(tmp_path: Path):
    """Test concurrent thread locking using FileLock."""
    repo_dir = tmp_path / "repo_threads"
    repo_dir.mkdir()
    _init_git_repo(repo_dir)

    mgr = WorktreeManager(repo_dir)
    counter = {"active": 0, "max_concurrent": 0}
    lock_counter = threading.Lock()

    def worker_action():
        with mgr.acquire_lock(timeout=15.0):
            with lock_counter:
                counter["active"] += 1
                if counter["active"] > counter["max_concurrent"]:
                    counter["max_concurrent"] = counter["active"]
            import time
            time.sleep(0.05)
            with lock_counter:
                counter["active"] -= 1

    threads = [threading.Thread(target=worker_action) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Under FileLock, exactly 1 thread was active inside critical section at any moment
    assert counter["max_concurrent"] == 1


def test_worktree_stale_reap(tmp_path: Path):
    """Test that manually removed folders or orphaned worktrees are reaped properly."""
    repo_dir = tmp_path / "repo_stale"
    repo_dir.mkdir()
    _init_git_repo(repo_dir)

    mgr = WorktreeManager(repo_dir)
    task_id = "stale-1"

    # Create worktree
    wt_path = mgr.create_worktree(task_id)
    assert wt_path is not None and wt_path.exists()

    # Simulate crash / abrupt process termination by leaving the directory as stale
    # Calling reap_stale_worktrees should clear it
    reaped = mgr.reap_stale_worktrees()
    assert f"worker-{task_id}" in reaped
    assert not wt_path.exists()

    # Subsequent creation on the same task_id must succeed cleanly
    wt_path2 = mgr.create_worktree(task_id)
    assert wt_path2 is not None and wt_path2.exists()
    mgr.cleanup_worktree(task_id)


def test_windows_readonly_and_lock_recovery(tmp_path: Path):
    """Test that defensive_rmtree clears read-only attributes on files without error."""
    test_dir = tmp_path / "readonly_dir"
    test_dir.mkdir()
    ro_file = test_dir / "locked_file.txt"
    ro_file.write_text("Read only content", encoding="utf-8")

    # Set file to read-only (Windows stat.S_IREAD)
    os.chmod(str(ro_file), stat.S_IREAD)

    mgr = WorktreeManager(tmp_path)
    success = mgr._defensive_rmtree(test_dir)
    assert success
    assert not test_dir.exists()
