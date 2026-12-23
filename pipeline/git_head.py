"""Whether HEAD names a commit. git answers for a project before its first commit as it does for a damaged branch."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorktreeStatus:
    head: str
    clean: bool


def worktree_status(root: Path) -> WorktreeStatus | None:
    """One observation of HEAD and tracked edits. Unknown status never permits reuse."""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-uno", "-z"],
            cwd=root,
            capture_output=True,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    head = None
    for record in result.stdout.split(b"\0"):
        if record.startswith(b"# branch.oid "):
            oid = record.removeprefix(b"# branch.oid ")
            if oid == b"(initial)":
                head = ""
            elif oid and all(c in b"0123456789abcdef" for c in oid):
                head = oid.decode("ascii")
        elif record and not record.startswith(b"# "):
            # A rename has another path after the NUL. Never interpret a path as a header.
            return WorktreeStatus(head, False) if head is not None else None
    return WorktreeStatus(head, True) if head is not None else None


def _git(repo: str | Path | None, env: Mapping[str, str] | None, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo or None, env=env, capture_output=True, text=True, errors="surrogateescape", timeout=10)


def damaged_branch(repo: str | Path | None, env: Mapping[str, str] | None = None) -> str:
    """git's words when it cannot read the current branch, "" otherwise. Asked for the commit it says "none" there, as
    it does before the first commit; asked which branch HEAD is, it answers only for a branch it can read or make."""
    if _git(repo, env, "rev-parse", "--verify", "--quiet", "HEAD").returncode != 1:
        return ""
    branch = _git(repo, env, "symbolic-ref", "--quiet", "HEAD")
    if branch.returncode == 0:
        return ""
    return _git(repo, env, "for-each-ref").stderr.strip() or branch.stderr.strip() or "HEAD is broken"  # the first names the branch


def no_commit_yet(repo: str | Path | None, env: Mapping[str, str] | None = None) -> bool:
    """Whether the current branch has no commit, as between ``git init`` and the first one. What asks for a commit there
    fails with git's words for a wrong name; this says why."""
    try:
        return _git(repo, env, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 1 and not damaged_branch(repo, env)
    except (subprocess.SubprocessError, OSError):
        return False
