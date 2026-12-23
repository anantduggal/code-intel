"""Whether HEAD names a commit. git answers for a project before its first commit as it does for a damaged branch."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Mapping
from pathlib import Path


def _git(
    repo: str | Path | None, env: Mapping[str, str] | None, *args: str, until: float | None = None
) -> subprocess.CompletedProcess[str]:
    wait = 10 if until is None else max(until - time.monotonic(), 0)
    return subprocess.run(["git", *args], cwd=repo or None, env=env, capture_output=True, text=True, errors="surrogateescape", timeout=wait)


def damaged_branch(repo: str | Path | None, env: Mapping[str, str] | None = None, until: float | None = None) -> str:
    """git's words when it cannot read the current branch, "" otherwise. Asked for the commit it says "none" there, as
    it does before the first commit; asked which branch HEAD is, it answers only for a branch it can read or make."""
    if _git(repo, env, "rev-parse", "--verify", "--quiet", "HEAD", until=until).returncode != 1:
        return ""
    branch = _git(repo, env, "symbolic-ref", "--quiet", "HEAD", until=until)
    if branch.returncode == 0:
        return ""
    said = _git(repo, env, "for-each-ref", until=until).stderr.strip()  # names the branch
    return said or branch.stderr.strip() or "HEAD is broken"


def no_commit_yet(repo: str | Path | None, env: Mapping[str, str] | None = None, until: float | None = None) -> bool:
    """Whether the current branch has no commit, as between ``git init`` and the first one. What asks for a commit there
    fails with git's words for a wrong name; this says why. False when git has not answered ``until`` then
    (`time.monotonic`)."""
    try:
        asked = _git(repo, env, "rev-parse", "--verify", "--quiet", "HEAD", until=until)
        return asked.returncode == 1 and not damaged_branch(repo, env, until)
    except (subprocess.SubprocessError, OSError):
        return False
