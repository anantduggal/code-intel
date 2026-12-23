"""Read-only git for the advanced tools, with a hermetic config and a timeout on every call.

Git runs with an empty global and system config (``GIT_CONFIG_GLOBAL=/dev/null``, ``GIT_CONFIG_NOSYSTEM``), so a
user's aliases, pager, ``blame.ignoreRevsFile`` or ``log.follow`` never change the answer the tools compute.
``GIT_OPTIONAL_LOCKS=0`` keeps read commands from refreshing the index, so a query never writes into the repository
it reads. A ref from a caller goes through ``code_intel.gitref.check_ref`` first; the commands here take only
paths and shas that come from git or the graph, and put paths after ``--``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from code_intel.gitref import why_git_failed

DEFAULT_TIMEOUT_S = 30.0

#: For the environment of a git call that asks about a commit the clone may lack: a partial clone would download it.
NO_DOWNLOAD = {"GIT_NO_LAZY_FETCH": "1"}


class GitError(RuntimeError):
    """git failed, is missing, or ran out of time (``timed_out``)."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


def git_env(git_dir: str | Path | None = None) -> dict[str, str]:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    if git_dir is not None:
        env["GIT_DIR"] = str(git_dir)  # a bare mirror: history without a work tree (used by the evaluation)
    return env


def run_git(cwd: str | Path, *args: str, timeout: float = DEFAULT_TIMEOUT_S, git_dir: str | Path | None = None,
            ok: tuple[int, ...] = (0,), download: bool = True) -> str:
    """stdout of ``git <args>`` run in ``cwd``; :class:`GitError` on timeout or an exit status that is not in ``ok``.
    Without ``download`` a partial clone does not fetch the objects it lacks."""
    env = git_env(git_dir) if download else {**git_env(git_dir), **NO_DOWNLOAD}
    try:
        proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=str(cwd), capture_output=True,
                              text=True, timeout=timeout, env=env, errors="replace", check=False)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0] if args else ''} took over {timeout:g} s", timed_out=True) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {args[0] if args else ''} failed: {exc}") from exc
    if proc.returncode not in ok:
        raise GitError(f"git {args[0] if args else ''} failed: {why_git_failed(cwd, proc.stderr, git_env(git_dir))[:300]}")
    return proc.stdout


def repo_top(path: str | Path) -> Path | None:
    """The work-tree root that contains ``path`` (a file or directory), or None outside a git repository."""
    p = Path(path)
    start = p if p.is_dir() else p.parent
    try:
        return Path(run_git(start, "rev-parse", "--show-toplevel", timeout=10).strip())
    except GitError:
        return None


def has_commit(repo: str | Path, sha: str, timeout: float = 10) -> bool:
    """Whether the commit is in the clone ``repo`` itself: a partial clone would download what it lacks to answer."""
    try:
        run_git(repo, "cat-file", "-e", f"{sha}^{{commit}}", timeout=timeout, download=False)
    except GitError:
        return False
    return bool(sha)
