"""Freshness SLO: how far the published graph is behind the repo, and how fast updates become queryable.

Every publish appends one line to ``<state>/freshness.jsonl``. Each line records the revision, its
commit and that commit's committer time, the publish time, and, when the commit is new in the graph,
when it reached this checkout and ``lag_s``: the time from there to a queryable graph. Running servers
reload on their next request (:mod:`code_intel.mcp.graph_state`), so a published revision is a queryable
one. ``code-intel status`` reads this file.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from code_intel.freshness.revisions import UPDATES_FILE, BuildLocked, RevisionStore
from code_intel.gitref import NO_COMMIT
from pipeline.git_head import no_commit_yet

KEEP_UPDATES = 500


def _git(repo: Path, *args: str) -> str | None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        p = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def commit_time(repo: Path, sha: str) -> float | None:
    out = _git(repo, "show", "-s", "--format=%ct", sha, "--") if sha else None
    return float(out) if out and out.isdigit() else None


def reached_checkout(repo: Path, sha: str) -> float | None:
    """When HEAD last came to ``sha``, by git's own log of HEAD (a commit, pull, switch, clone or new worktree), or None when
    git keeps none. A commit can be years older than that. HEAD may have moved on since, and git also logs steps that leave it
    where it was, such as a new branch."""
    log = _git(repo, "log", "-g", "--date=unix", "--format=%H %gd", "HEAD", "--") if sha else None  # "<sha> HEAD@{<seconds>}"
    entries = (line.split(" ", 1) for line in (log or "").splitlines())
    since = itertools.dropwhile(lambda entry: entry[0] != sha, entries)
    stay = [when for _, when in itertools.takewhile(lambda entry: entry[0] == sha, since)]
    return float(stay[-1].rpartition("{")[2].rstrip("}")) if stay else None


def record_update(
    state_dir: Path,
    repo: Path,
    rev: str,
    sha: str,
    build_s: float,
    incremental: bool,
    published_at: float | None = None,
    update: bool = True,
    committed: float | None = None,
    new_commit: bool = True,
) -> dict[str, Any]:
    """Append one update record (and trim the file to the newest ``KEEP_UPDATES``). Never raises on I/O errors.

    ``update`` is False for a bootstrap: the first graph of a state directory. It is not an answer to a change, so the
    percentiles leave it out; the record is kept for the history. ``new_commit`` is False when the graph before was of the
    same commit: an edit, or the same build again. Such an update has a build time and no lag, since that commit was
    queryable already.
    """
    published_at = time.time() if published_at is None else published_at
    ct = committed if committed is not None else commit_time(repo, sha)
    reached = reached_checkout(repo, sha) if update and new_commit else None
    record = {
        "rev": rev,
        "sha": sha,
        "commit_time": ct,
        "published_at": round(published_at, 3),
        "reached_at": reached,
        "lag_s": round(published_at - reached, 3) if reached is not None else None,
        "build_s": round(build_s, 3),
        "incremental": incremental,
        "update": update,
    }
    path = Path(state_dir) / UPDATES_FILE
    with contextlib.suppress(OSError):
        with open(path, "a") as f:
            f.write(json.dumps(record) + "\n")
        lines = path.read_text().splitlines()
        if len(lines) > 2 * KEEP_UPDATES:
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines[-KEEP_UPDATES:]) + "\n")
            os.replace(tmp, path)
    return record


def read_updates(state_dir: Path, last: int | None = None) -> list[dict[str, Any]]:
    path = Path(state_dir) / UPDATES_FILE
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-last:] if last else lines:
        with contextlib.suppress(ValueError):
            out.append(json.loads(line))
    return out


def _quantile(values: list[float], q: float) -> float | None:
    """Nearest-rank quantile: the smallest value with at least ``q`` of the values at or below it.

    (``int(q * n)`` returned the maximum for p95 of 20 values and the larger of 2 values for p50.)
    """
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def freshness_status(repo: Path, state_dir: Path, window: int = 20) -> dict[str, Any]:
    """The graph's revision against the repo's HEAD, its lag, Layer-2 state, build activity and recent update times."""
    repo, state_dir = Path(repo), Path(state_dir)
    store = RevisionStore(state_dir)
    cur = store.current()
    status: dict[str, Any] = {"state_dir": str(state_dir), "revision": None, "graph_sha": None, "published_at": None}
    graph_sha = ""
    layer2: str | None = None
    if cur is not None:
        record = {}
        with contextlib.suppress(OSError, ValueError):
            record = json.loads((state_dir / "CURRENT").read_text())
        graph_sha = cur.sha
        layer2 = record.get("layer2")
        status.update(revision=cur.rev, graph_sha=cur.sha, published_at=record.get("published_at"))
    else:  # legacy layout or nothing built
        with contextlib.suppress(OSError, ValueError):
            manifest = json.loads(((store.input_dir() or state_dir) / "manifest.json").read_text())
            graph_sha = manifest.get("be_commit_sha", "")
            layer2 = manifest.get("layer2")
            status.update(revision="legacy", graph_sha=graph_sha)
    status["built"] = status["revision"] is not None

    head = _git(repo, "rev-parse", "HEAD") or ""
    status["head"] = head
    status["no_commit_yet"] = not head and no_commit_yet(repo)
    behind: int | None = None
    lag_s: float | None = None
    if graph_sha and head:
        if graph_sha == head:
            behind, lag_s = 0, 0.0
        elif _git(repo, "merge-base", "--is-ancestor", graph_sha, head) is not None:
            count = _git(repo, "rev-list", "--count", f"{graph_sha}..{head}")
            behind = int(count) if count and count.isdigit() else None
            oldest = (_git(repo, "log", "--reverse", "--format=%ct", f"{graph_sha}..{head}") or "").split("\n")[0]
            lag_s = round(time.time() - float(oldest), 1) if oldest.isdigit() else None
    status["commits_behind"] = behind  # None: the graph's commit is not an ancestor of HEAD (rewritten or other branch)
    status["lag_s"] = lag_s  # how long the oldest commit not in the graph has waited
    status["layer2"] = layer2 or "complete"

    status["building"] = False
    try:
        if state_dir.is_dir():  # to take the lock would make it, and a question makes no folder
            with store.lock():
                pass
    except BuildLocked:
        status["building"] = True
    except OSError:
        status["building"] = None

    updates = [u for u in read_updates(state_dir, last=window) if u.get("update", True)]  # bootstraps excluded
    lags = [u["lag_s"] for u in updates if u.get("reached_at") is not None]  # older records count from the commit's own time
    builds = [u["build_s"] for u in updates if isinstance(u.get("build_s"), (int, float))]
    status["updates"] = {
        "count": len(updates),
        "commits": len(lags),
        "lag_p50_s": _quantile(lags, 0.5),
        "lag_p95_s": _quantile(lags, 0.95),
        "build_p50_s": _quantile(builds, 0.5),
        "build_p95_s": _quantile(builds, 0.95),
        "last": updates[-1] if updates else None,
    }
    return status


def format_status(s: dict[str, Any]) -> str:
    def secs(v: Any) -> str:
        return "n/a" if v is None else f"{v:.1f} s"

    lines = []
    if not s["built"]:
        lines.append(f"graph    none in {s['state_dir']} (run `code-intel build`)")
    else:
        lines.append(
            f"graph    revision {s['revision']} ({'commit ' + s['graph_sha'][:12] if s['graph_sha'] else 'built before the first commit'})"
            + (f", published {s['published_at']}" if s.get("published_at") else "")
        )
    head = s["head"][:12] or "unknown"
    if s["no_commit_yet"]:
        lines.append(f"repo     {NO_COMMIT}, so nothing says how far the graph is behind (`code-intel build --incremental` updates it)")
    elif s["commits_behind"] == 0:
        lines.append(f"repo     HEAD {head}: up to date")
    elif s["built"] and not s["graph_sha"]:
        lines.append(f"repo     HEAD {head}: the graph is from before the first commit (rebuild)")
    elif s["commits_behind"] is None:
        lines.append(f"repo     HEAD {head}: the graph's commit is not an ancestor of HEAD (rebuild)")
    else:
        lines.append(f"repo     HEAD {head}: {s['commits_behind']} commit(s) behind, oldest waiting {secs(s['lag_s'])}")
    lines.append(f"layer2   {s['layer2']}")
    lines.append("build    " + {True: "running", False: "idle", None: "unknown"}[s["building"]])
    u = s["updates"]
    if u["count"]:
        lines.append(
            f"updates  last {u['count']}: build p50 {secs(u['build_p50_s'])}, p95 {secs(u['build_p95_s'])}"
            + (
                f"; {u['commits']} new commit(s) queryable p50 {secs(u['lag_p50_s'])}, p95 {secs(u['lag_p95_s'])} after reaching this checkout"
                if u["commits"]
                else ""
            )
        )
    else:
        lines.append("updates  none since the first build")
    return "\n".join(lines)
