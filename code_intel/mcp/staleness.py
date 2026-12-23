"""How far the graph is behind the repository: the commit its build recorded, against the HEAD of the folder asked about.

The one source of the line that says so, for the command line, for every MCP answer and for the agent hook.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from code_intel.advanced.gitutil import NO_DOWNLOAD, has_commit
from code_intel.freshness.revisions import graph_dir
from pipeline.git_head import no_commit_yet

WAIT = 2.0  # seconds, for all that is asked for one answer: it goes out without the line when git does not say sooner how old its graph is


def deadline() -> float:
    """The `time.monotonic` until which git may work for an answer that is asked for now."""
    return time.monotonic() + WAIT


class Built(NamedTuple):
    """The commit a repository of the graph was at: "" when it had none yet."""

    folder: str
    commit: str


class _Slow(Exception):
    """git did not answer in time."""


def _git(repo: str | Path, until: float, *args: str) -> str | None:
    if (left := until - time.monotonic()) <= 0:
        raise _Slow
    try:
        run = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, timeout=left, check=False, env={**os.environ, **NO_DOWNLOAD}
        )
    except subprocess.TimeoutExpired as late:
        raise _Slow from late
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def built_from(db_path: str | Path, repo_path: str | Path, until: float) -> list[Built]:
    """The commit the graph was built from, to be compared with the folder ``repo_path``: that of the build's ``--frontend``
    in a clone that has no other. A graph of several repositories has one for each, to be compared with its own folder.
    Empty when nothing tells."""

    def has(sha: str) -> bool:
        return has_commit(repo_path, sha, timeout=max(until - time.monotonic(), 0))

    try:
        built = json.loads((graph_dir(db_path) / "manifest.json").read_text())
    except (OSError, ValueError):
        return []
    if several := built.get("repo_commits"):
        return [Built(folder, commit) for folder, commit in several.items()]
    commit, of_frontend = built.get("be_commit_sha"), str(built.get("fe_commit_sha") or "")
    if str(built.get("path_filter")).startswith("repos:"):
        return []  # an older build of several repositories: it kept the commit of one, and not of which
    if of_frontend and (commit is None or (not has(commit) and has(of_frontend))):
        commit = of_frontend
    return [Built(str(repo_path), commit)] if commit is not None else []


def _head(repo: str, until: float) -> tuple[str, bool] | None:
    """The commit at HEAD, and whether the clone is shallow. None without a commit there."""
    said = _git(repo, until, "rev-parse", "HEAD", "--is-shallow-repository")
    if said is None:
        return None
    commit, _, shallow = said.partition("\n")
    return commit, shallow != "false"


_counted: dict[tuple[str, str, str], int] = {}  # by `_count`
_KEPT = 64


def _count(repo: str, built: str, head: str, until: float) -> int | None:
    """How many commits ``head`` has that ``built`` does not know: the same for every answer until HEAD moves. None when the
    clone lacks one of the two: it is asked again, as it can get the commit."""
    if (known := _counted.get((repo, built, head))) is not None:
        return known
    if (said := _git(repo, until, "rev-list", "--count", f"{built}..{head}")) is None:
        return None
    if len(_counted) >= _KEPT:
        _counted.clear()
    _counted[repo, built, head] = int(said)
    return int(said)


def _behind(built: Built, head: tuple[str, bool], until: float) -> int | None:
    commit, shallow = head
    if commit == built.commit:
        return 0
    if shallow or not built.commit:  # a shallow clone can lack some of the commits between the two
        return None
    return _count(built.folder, built.commit, commit, until)


def commits_behind(built: Built, until: float) -> int | None:
    """How many commits HEAD has that the graph does not know. None when nobody can tell: no commit then or now, or a clone
    that lacks some."""
    try:
        head = _head(built.folder, until)
        return _behind(built, head, until) if head else None
    except _Slow:
        return None


def _said(built: Built, until: float) -> str:
    """What the graph is or was, when its commit is not HEAD; else ""."""
    head = _head(built.folder, until)
    if head is None:
        return (
            f"is built at {built.commit[:8]}, and HEAD names no commit" if built.commit and no_commit_yet(built.folder, until=until) else ""
        )
    if not built.commit:
        return "was built before the first commit"
    behind = _behind(built, head, until)
    if behind:
        return f"is {behind} commit{'' if behind == 1 else 's'} behind HEAD"
    # an older commit is checked out, or nobody can count
    return "" if head[0] == built.commit else f"is built at {built.commit[:8]}, HEAD is {head[0][:8]}"


def note_for(builds: list[Built], until: float) -> str:
    """One line when a commit of the graph is not HEAD, else ""; also "" when git has not told ``until`` then (`deadline`)."""
    try:
        said = {built: text for built in builds if (text := _said(built, until))}
    except _Slow:
        return ""
    if not said:
        return ""
    if len(builds) == 1:
        (text,) = said.values()
        return f"Note: the graph {text}; run `code-intel build --incremental` for current answers."
    each = "; ".join(f"{Path(built.folder).name}: it {text}" for built, text in said.items())
    return f"Note: the graph is not of today's code ({each}); run `code-intel build` for current answers."


def staleness_note(db_path: str | Path, repo_path: str | Path) -> str:
    """`note_for` the graph that is published at ``db_path`` now."""
    until = deadline()
    return note_for(built_from(db_path, repo_path, until), until)


def changed_since(built: Built, until: float) -> list[str]:
    """The files that differ between the commit of the graph and HEAD, as far as this clone can tell."""
    try:
        names = _git(built.folder, until, "diff", "--name-only", f"{built.commit}..HEAD") if built.commit else None
    except _Slow:
        return []
    return names.splitlines() if names else []
