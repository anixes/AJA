from __future__ import annotations

import logging
import ntpath
import stat
import shutil
import subprocess
import os
from pathlib import Path
from typing import List, Optional

from aja.config import PROJECT_ROOT, DATA_DIR
from aja.runtime.execution.contracts import WorkspaceDiff, WorkspaceSnapshot
import contextlib

logger = logging.getLogger(__name__)

EXEC_WORKSPACE_MARKER = ".aja_exec_workspace"


def _validate_session_id(session_id: str) -> str:
    """Validate execution session IDs to prevent path traversal or drive escapes."""
    if not isinstance(session_id, str) or not session_id or session_id != session_id.strip():
        raise ValueError(f"Invalid execution session_id: {session_id!r}")
    if (
        "\x00" in session_id
        or "/" in session_id
        or "\\" in session_id
        or ".." in session_id
        or ":" in session_id
        or session_id in {".", ".."}
        or session_id.endswith(".")
        or ntpath.splitdrive(session_id)[0]
        or Path(session_id).is_absolute()
        or Path(session_id).name != session_id
    ):
        raise ValueError(f"Invalid execution session_id (path characters disallowed): {session_id!r}")
    return session_id


class WorkspaceManager:
    """Creates isolated local execution roots and summarizes mutations."""

    def __init__(self, project_root: Optional[Path] = None, base_dir: Optional[Path] = None):
        self.project_root = (project_root or PROJECT_ROOT).resolve()
        self.base_dir = (base_dir or DATA_DIR / "execution_workspaces").resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def create(self, session_id: str, mode: str = "isolated") -> WorkspaceSnapshot:
        session_id = _validate_session_id(session_id)
        artifact_root = self.base_dir.parent / "executions" / session_id / "artifacts"
        artifact_root.mkdir(parents=True, exist_ok=True)

        if mode == "direct":
            return WorkspaceSnapshot(
                session_id=session_id,
                source_root=str(self.project_root),
                execution_root=str(self.project_root),
                artifact_root=str(artifact_root),
                mode="direct",
                cleanup_required=False,
            )

        execution_root = self.base_dir / session_id
        if execution_root.exists():
            def remove_readonly(func, path, _):
                os.chmod(path, stat.S_IWRITE)
                with contextlib.suppress(Exception):
                    func(path)
            shutil.rmtree(execution_root, onerror=remove_readonly)

        if self._can_use_worktree():
            created = self._create_worktree(execution_root)
            if created:
                self._write_marker(execution_root, session_id)
                return WorkspaceSnapshot(
                    session_id=session_id,
                    source_root=str(self.project_root),
                    execution_root=str(execution_root),
                    artifact_root=str(artifact_root),
                    mode="git_worktree",
                )

        self._copy_workspace(execution_root)
        self._write_marker(execution_root, session_id)
        return WorkspaceSnapshot(
            session_id=session_id,
            source_root=str(self.project_root),
            execution_root=str(execution_root),
            artifact_root=str(artifact_root),
            mode="temp_copy",
        )

    def _write_marker(self, execution_root: Path, session_id: str) -> None:
        marker_path = execution_root / EXEC_WORKSPACE_MARKER
        try:
            marker_path.write_text(f"{session_id}\n", encoding="utf-8")
        except OSError as exc:
            logger.debug("Failed writing execution workspace marker at %s: %s", marker_path, exc)

    def diff(self, snapshot: WorkspaceSnapshot) -> WorkspaceDiff:
        root = Path(snapshot.execution_root)
        diff_text = ""
        untracked: List[str] = []
        if snapshot.mode in {"git_worktree", "temp_copy"} and (root / ".git").exists():
            untracked_text = self._run_git(root, ["ls-files", "--others", "--exclude-standard"])
            untracked = [
                line for line in untracked_text.splitlines()
                if line.strip() and line.strip() != EXEC_WORKSPACE_MARKER
            ]
            self._run_git(root, ["add", "-A", "--", ".", f":!{EXEC_WORKSPACE_MARKER}"])
            diff_text = self._run_git(root, ["diff", "--staged", "--binary"])

        artifact_files = self._list_relative_files(Path(snapshot.artifact_root))
        return WorkspaceDiff(
            session_id=snapshot.session_id,
            diff_text=diff_text,
            untracked_files=untracked,
            artifact_files=artifact_files,
        )

    def prepare_merge_summary(self, snapshot: WorkspaceSnapshot) -> dict:
        workspace_diff = self.diff(snapshot)
        return {
            "session_id": snapshot.session_id,
            "execution_root": snapshot.execution_root,
            "source_root": snapshot.source_root,
            "changed": bool(workspace_diff.diff_text or workspace_diff.untracked_files),
            "untracked_files": workspace_diff.untracked_files,
            "artifact_files": workspace_diff.artifact_files,
            "diff": workspace_diff.diff_text,
        }

    def cleanup(self, snapshot: WorkspaceSnapshot) -> None:
        if not snapshot.cleanup_required:
            return
        root = Path(snapshot.execution_root)
        if snapshot.mode == "git_worktree":
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(root)],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=20,
            )
        if root.exists():
            def remove_readonly(func, path, _):
                os.chmod(path, stat.S_IWRITE)
                with contextlib.suppress(Exception):
                    func(path)
            import time
            for _ in range(5):
                try:
                    shutil.rmtree(root, onerror=remove_readonly)
                    break
                except Exception:
                    time.sleep(0.2)
            else:
                shutil.rmtree(root, ignore_errors=True)

    def cleanup_stale(self) -> List[str]:
        removed: List[str] = []
        if not self.base_dir.exists():
            return removed
        def remove_readonly(func, path, _):
            os.chmod(path, stat.S_IWRITE)
            with contextlib.suppress(Exception):
                func(path)
        for path in self.base_dir.iterdir():
            if not path.is_dir() or path.is_symlink():
                continue
            is_exec_workspace = (
                (path / EXEC_WORKSPACE_MARKER).is_file()
                or path.name.startswith("exec-")
            )
            if not is_exec_workspace:
                continue
            try:
                shutil.rmtree(path, onerror=remove_readonly)
                removed.append(path.name)
            except Exception:
                continue
        return removed

    def _can_use_worktree(self) -> bool:
        import os
        if os.name == 'nt':
            return False
        if not (self.project_root / ".git").exists():
            return False
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=10,
            )
            return res.returncode == 0 and res.stdout.strip() == "true"
        except Exception as exc:
            logger.debug("Failed checking git worktree capability on %s: %s", self.project_root, exc)
            return False

    def _create_worktree(self, execution_root: Path) -> bool:
        try:
            res = subprocess.run(
                ["git", "worktree", "add", "--detach", str(execution_root), "HEAD"],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if res.returncode != 0:
                logger.debug("git worktree add failed (exit %s): %s", res.returncode, res.stderr)
            return res.returncode == 0
        except Exception as exc:
            logger.debug("Failed creating git worktree at %s: %s", execution_root, exc)
            return False

    def _copy_workspace(self, execution_root: Path) -> None:
        def _ignore_patterns(path, names):
            ignore_set = {
                ".git", ".venv", "venv", "env", "__pycache__", ".pytest_cache", ".mypy_cache",
                "node_modules", "target", ".pytest-tmp", ".pytest-aja",
                ".gsd", "temp_batons", ".aja", "workspaces", "execution_workspaces", "graphify-out", ".understand-anything",
                "packages", "docker", "docs", "external", "logs", "scratch", "real_world_e2e_env"
            }
            return [
                n for n in names
                if n in ignore_set
                or n.startswith((".pytest-", ".venv", ".env"))
                or n.endswith(".log") or n.endswith(".tmp") or n.endswith(".whl")
            ]
        
        shutil.copytree(self.project_root, execution_root, ignore=_ignore_patterns)
        
        if not (execution_root / ".git").exists() and shutil.which("git"):
            self._run_git(execution_root, ["init"])
            self._run_git(execution_root, ["config", "user.email", "aja@local"])
            self._run_git(execution_root, ["config", "user.name", "AJA Runtime"])
            self._run_git(execution_root, ["add", "-A"])
            self._run_git(execution_root, ["commit", "-m", "init"])

    def _run_git(self, cwd: Path, args: List[str]) -> str:
        try:
            res = subprocess.run(
                ["git", *args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode != 0:
                logger.debug("git %s in %s exited with %s: %s", " ".join(args), cwd, res.returncode, res.stderr)
            return res.stdout if res.returncode == 0 else ""
        except Exception as exc:
            logger.debug("git %s in %s failed: %s", " ".join(args), cwd, exc)
            return ""

    def _list_relative_files(self, root: Path) -> List[str]:
        if not root.exists():
            return []
        return [str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()]
