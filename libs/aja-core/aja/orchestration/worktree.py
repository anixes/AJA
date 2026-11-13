"""
libs/aja-core/aja/orchestration/worktree.py
============================================
Git Worktree Worker Isolation Manager for AJA OS.
Provides atomic, lock-protected worktree lifecycle management on Windows and POSIX,
with defensive file handle cleanup, exponential backoff, and non-git fallback.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Iterator, List, Optional, Union

from filelock import FileLock

from aja.config import PROJECT_ROOT

logger = logging.getLogger(__name__)


def _remove_readonly(func, path, exc_info):
    """Callback for shutil.rmtree to clear read-only flag on Windows."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


class WorktreeManager:
    """
    Manages isolated Git worktree lifecycles for concurrent agent tasks.
    Guarantees zero repository pollution, IPC mutex serialization, and
    defensive Windows file handle cleanup.
    """

    def __init__(self, workspace_dir: Optional[Union[str, Path]] = None) -> None:
        self.project_root = (
            Path(workspace_dir).resolve() if workspace_dir else Path(PROJECT_ROOT).resolve()
        )
        self.worktrees_dir = (self.project_root / ".aja" / "worktrees").resolve()
        self.lock_path = self.worktrees_dir / ".lock"

    def is_git_repo(self, workspace_dir: Optional[Union[str, Path]] = None) -> bool:
        """
        Check if the specified directory (or project_root) is a valid Git repository.
        Fails safely and returns False if git is unavailable or directory is not a repo.
        """
        target_dir = Path(workspace_dir).resolve() if workspace_dir else self.project_root
        if not (target_dir / ".git").exists() and not (target_dir / ".git").is_file():
            # Quick check: if .git does not exist at all, skip subprocess
            return False
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(target_dir),
                capture_output=True,
                text=True,
                timeout=5,
            )
            return res.returncode == 0 and res.stdout.strip() == "true"
        except Exception as e:
            logger.debug("is_git_repo check failed for %s: %s", target_dir, e)
            return False

    def acquire_lock(self, timeout: float = 30.0) -> FileLock:
        """Acquire an inter-process FileLock for worktree administrative operations."""
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.lock_path), timeout=timeout)

    def _defensive_rmtree(self, path: Path) -> bool:
        """
        Defensively remove a directory tree with 5-step exponential backoff
        and read-only attribute clearing on Windows.
        """
        if not path.exists():
            return True

        backoff_delays = [0.1, 0.2, 0.4, 0.8, 1.6]
        for delay in backoff_delays:
            try:
                # Ensure write permissions across all files and folders
                for root, dirs, files in os.walk(str(path)):
                    for f in files:
                        try:
                            os.chmod(os.path.join(root, f), stat.S_IWRITE)
                        except Exception:
                            pass
                    for d in dirs:
                        try:
                            os.chmod(os.path.join(root, d), stat.S_IWRITE)
                        except Exception:
                            pass
                shutil.rmtree(str(path), onerror=_remove_readonly)
                if not path.exists():
                    return True
            except Exception as e:
                logger.debug("Transient error during defensive_rmtree on %s: %s", path, e)
            time.sleep(delay)

        # Final check
        if path.exists():
            try:
                shutil.rmtree(str(path), ignore_errors=True)
            except Exception:
                pass
        return not path.exists()

    def create_worktree(self, task_id: str, base_ref: str = "HEAD") -> Optional[Path]:
        """
        Create an isolated git worktree for worker task_id under FileLock protection.
        Returns the resolved Path to the created worktree, or None if not supported.
        """
        if not self.is_git_repo():
            logger.warning(
                "Cannot create worktree: %s is not a git repository.", self.project_root
            )
            return None

        clean_id = str(task_id).replace("/", "_").replace("\\", "_")
        worktree_path = (self.worktrees_dir / f"worker-{clean_id}").resolve()
        branch_name = f"worker-{clean_id}"

        with self.acquire_lock():
            # Clean up dangling references or dirty directories if leftover
            if worktree_path.exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(worktree_path)],
                    cwd=str(self.project_root),
                    capture_output=True,
                    timeout=20,
                )
                self._defensive_rmtree(worktree_path)
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )

            cmd = [
                "git",
                "-c",
                "core.longpaths=true",
                "worktree",
                "add",
                "-B",
                branch_name,
                str(worktree_path),
                base_ref,
            ]
            res = subprocess.run(
                cmd,
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if res.returncode != 0:
                logger.error(
                    "Failed to create git worktree at %s (code %d): %s",
                    worktree_path,
                    res.returncode,
                    res.stderr,
                )
                return None

            logger.info("Created isolated git worktree at %s (branch %s)", worktree_path, branch_name)
            return worktree_path

    def cleanup_worktree(
        self, task_id: str, retain_branch: bool = True, base_ref: str = "HEAD"
    ) -> Optional[str]:
        """
        Remove worktree, prune administrative metadata, and defensively clear files.
        Optionally captures and returns the git diff of the branch vs base_ref.
        """
        if not self.is_git_repo():
            return None

        clean_id = str(task_id).replace("/", "_").replace("\\", "_")
        worktree_path = (self.worktrees_dir / f"worker-{clean_id}").resolve()
        branch_name = f"worker-{clean_id}"
        diff_output: Optional[str] = None

        with self.acquire_lock():
            # 1. Record git diff of committed work
            try:
                diff_res = subprocess.run(
                    ["git", "diff", f"{base_ref}..{branch_name}"],
                    cwd=str(self.project_root),
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if diff_res.returncode == 0:
                    diff_output = diff_res.stdout
            except Exception as e:
                logger.debug("Could not record diff for %s: %s", branch_name, e)

            # 2. Remove worktree using git command
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )

            # 3. Prune dangling administrative worktree metadata
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )

            # 4. Defensive directory cleanup if filesystem still has files
            if worktree_path.exists():
                self._defensive_rmtree(worktree_path)

            # 5. Optionally delete the branch if requested
            if not retain_branch:
                subprocess.run(
                    ["git", "branch", "-D", branch_name],
                    cwd=str(self.project_root),
                    capture_output=True,
                    timeout=10,
                )

            logger.info("Cleaned up worktree for task %s (retain_branch=%s)", task_id, retain_branch)
            return diff_output

    def reap_stale_worktrees(self) -> List[str]:
        """
        Scan .aja/worktrees/ on startup or pre-flight to clear orphaned worktree folders
        and prune administrative metadata.
        """
        if not self.is_git_repo() or not self.worktrees_dir.exists():
            return []

        reaped = []
        with self.acquire_lock():
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )
            for item in self.worktrees_dir.iterdir():
                if item.is_dir() and item.name.startswith("worker-"):
                    success = self._defensive_rmtree(item)
                    if success:
                        reaped.append(item.name)
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )

        logger.info("Reaped %d stale worktree(s): %s", len(reaped), reaped)
        return reaped

    @contextlib.contextmanager
    def worktree_context(
        self, task_id: str, base_ref: str = "HEAD", retain_branch: bool = True
    ) -> Iterator[Optional[Path]]:
        """
        Context manager for an isolated worktree execution session.
        Yields the worktree Path (or None if repo is non-git), and cleans up upon exit.
        """
        wt_path = self.create_worktree(task_id, base_ref=base_ref)
        try:
            yield wt_path
        finally:
            if wt_path is not None:
                self.cleanup_worktree(task_id, retain_branch=retain_branch, base_ref=base_ref)
