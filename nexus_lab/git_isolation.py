"""Local Git branches and linked worktrees for workflow tasks."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .sanitizer import sanitize
from .state_store import _local_path


class GitIsolationError(RuntimeError):
    """A Git operation failed or the checkout no longer matches the task."""


@dataclass(frozen=True)
class IsolatedWorkspace:
    repo_root: Path
    workspace_path: Path
    branch_name: str
    is_worktree: bool


def _validate_ref(value: str) -> None:
    if (not isinstance(value, str) or not value or value.startswith("-")
            or not value.isprintable() or any(c.isspace() for c in value)):
        raise ValueError("Invalid Git reference")


def validate_branch_name(branch_name: str) -> str:
    """Reject unsafe options, path components and Git ref syntax."""
    _validate_ref(branch_name)
    if (branch_name in {"@", "HEAD"} or branch_name.endswith(".")
            or ".." in branch_name or "@{" in branch_name
            or any(c in branch_name for c in "~^:?*[\\")
            or any(not part or part.startswith(".") or part.endswith(".lock")
                   for part in branch_name.split("/"))):
        raise ValueError("Invalid Git branch name")
    return branch_name


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, shell=False, stdin=subprocess.DEVNULL,
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except subprocess.CalledProcessError as exc:
        detail = sanitize((exc.stderr or "").strip()) or f"exit code {exc.returncode}"
        raise GitIsolationError(f"git {args[0]} failed: {detail}") from None
    except OSError as exc:
        raise GitIsolationError(sanitize(str(exc))) from None
    return result.stdout.rstrip("\n")


def create_isolated_workspace(
    repo_root: Path, branch_name: str, *, use_worktree: bool = False,
    worktree_dir: Path | None = None, base_ref: str = "HEAD",
) -> IsolatedWorkspace:
    """Switch to a new branch in place or check it out at a separate path."""
    validate_branch_name(branch_name)
    _validate_ref(base_ref)
    if type(use_worktree) is not bool:
        raise ValueError("use_worktree must be boolean")
    root = Path(repo_root).resolve()
    if _git(root, "rev-parse", "--show-prefix"):
        raise GitIsolationError("Expected the repository root")
    if use_worktree:
        if worktree_dir is None:
            path = _local_path(root / ".nexus_state" / "worktrees" / branch_name)
        else:
            path = (root / worktree_dir).resolve()
        if path == root or path.is_relative_to(root / ".git"):
            raise ValueError("Invalid worktree path")
        # Git can create the branch before it discovers an occupied destination.
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            raise GitIsolationError("Worktree destination is not an empty directory")
        _git(root, "worktree", "add", "-b", branch_name, str(path), base_ref)
    else:
        path = root
        _git(root, "switch", "--no-overwrite-ignore", "-c", branch_name, base_ref)
    return IsolatedWorkspace(root, path, branch_name, use_worktree)


def cleanup_isolated_workspace(
    isolated: IsolatedWorkspace, *, delete_branch: bool = False,
) -> None:
    """Remove a clean worktree or switch back, retaining the branch by default."""
    branch = validate_branch_name(isolated.branch_name)
    if type(delete_branch) is not bool or type(isolated.is_worktree) is not bool:
        raise ValueError("Worktree and branch deletion flags must be boolean")
    root, path = isolated.repo_root, isolated.workspace_path
    if not path.is_absolute() or (path != root) != isolated.is_worktree:
        raise ValueError("Invalid isolated workspace path")
    if _git(path, "branch", "--show-current") != branch:
        raise GitIsolationError("The active branch has changed")
    if isolated.is_worktree:
        # Git's own worktree removal check does not protect ignored files.
        if _git(path, "status", "--porcelain", "--ignored", "--untracked-files=all"):
            raise GitIsolationError("Worktree contains local changes")
        _git(root, "worktree", "remove", str(path))
    else:
        # checkout handles a previously detached HEAD as well as a branch.
        _git(root, "checkout", "--no-overwrite-ignore", "-", "--")
    if delete_branch:
        _git(root, "branch", "-d", "--", branch)
