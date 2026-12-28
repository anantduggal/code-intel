"""Verify a full Tests run before reusing it on main. Handle unacquired jobs on failed pushes.

The push workflow calls ``proof`` with read-only access to Actions. A successful dispatch of test.yml
on the exact same commit runs the full suite. Otherwise the push calls test.yml itself.

A hosted job that no runner picks up is cancelled about 15 minutes after it was queued, with no runner and no steps
("The job was not acquired by Runner of type hosted even after multiple attempts"; the macOS arm64 pool under
capacity limits). It tested nothing, yet its run, and so main, reads as failed. This script, run by
``.github/workflows/rerun-unacquired.yml`` when a Tests run on main fails, re-runs the run's failed jobs only when
EVERY failed job is such a job. A job that got a runner and failed is a real failure: then nothing is re-run and the
run stays failed. The job that waits for all parts of the tests is red whenever one of them is: it says nothing of its own.

Only the re-run workflow has write access to Actions and supplies RUN_ID.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from typing import Any

API = "https://api.github.com"
FAILED = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
DOCS_JOB = "Docs facts and strict site"
OTHERS = "Every part was green"  # the first step of test.yml's job `pytest`: red there, it repeats the red of a part

Fetch = Callable[[str, str], Any]  # (method, path) -> the decoded JSON reply, or None for an empty one


def unacquired(job: dict[str, Any]) -> bool:
    """A job GitHub never gave a runner: no runner name and no step."""
    return not job.get("runner_name") and not job.get("steps")


def repeats(job: dict[str, Any]) -> bool:
    """A job that is red only because another one is: that other job is judged by itself."""
    red = [step.get("name") for step in job.get("steps") or [] if step.get("conclusion") in FAILED]
    return red[:1] == [OTHERS]


def decide(jobs: list[dict[str, Any]]) -> tuple[bool, str]:
    """Whether to re-run the run's failed jobs, and why: only when there are some and none of them got a runner."""
    failed = [j for j in jobs if j.get("conclusion") in FAILED and not repeats(j)]
    if not failed:
        return False, "no failed job"
    ran = sorted(str(j.get("name")) for j in failed if not unacquired(j))
    if ran:
        return False, f"{len(ran)} failed job(s) ran on a runner, a real failure, not re-run: {', '.join(ran)}"
    names = ", ".join(sorted(str(j.get("name")) for j in failed))
    return True, f"{len(failed)} failed job(s) never got a runner, re-run: {names}"


def jobs_of(fetch: Fetch, repo: str, run_id: str) -> list[dict[str, Any]]:
    """Every job of the run's latest attempt."""
    jobs: list[dict[str, Any]] = []
    page = 1
    while True:
        got = fetch("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}")
        batch = got["jobs"]
        jobs += batch
        if len(batch) < 100:
            if len(jobs) != got["total_count"]:
                raise ValueError("incomplete list of jobs")
            return jobs
        page += 1


def tested(fetch: Fetch, repo: str, sha: str) -> tuple[int, int] | None:
    """Only the latest full run on this commit can supply the result for main."""
    path = f"/repos/{repo}/actions/workflows/test.yml/runs?event=workflow_dispatch&head_sha={sha}&per_page=100"
    reply = fetch("GET", path)
    runs = reply["workflow_runs"]
    if not runs or len(runs) != reply["total_count"]:
        return None
    latest = max(runs, key=lambda run: run["id"])
    if (
        latest["head_sha"] != sha
        or latest["event"] != "workflow_dispatch"
        or latest["status"] != "completed"
        or latest["conclusion"] != "success"
    ):
        return None
    jobs = jobs_of(fetch, repo, str(latest["id"]))
    names = {job["name"] for job in jobs}
    if DOCS_JOB not in names or len(names) != len(jobs):
        return None
    if not all(
        job["run_id"] == latest["id"]
        and job["run_attempt"] == latest["run_attempt"]
        and job["head_sha"] == sha
        and job["status"] == "completed"
        and job["conclusion"] == "success"
        for job in jobs
    ):
        return None
    return latest["id"], latest["run_attempt"]


def run(fetch: Fetch, repo: str, run_id: str) -> str:
    """Decide for one run, re-run its failed jobs when the decision says so, and say what was done."""
    rerun, why = decide(jobs_of(fetch, repo, run_id))
    if rerun:
        fetch("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")
    return why


def _fetch(token: str) -> Fetch:
    def fetch(method: str, path: str) -> Any:
        req = urllib.request.Request(API + path, method=method, data=b"" if method == "POST" else None)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
        return json.loads(body) if body else None

    return fetch


def main() -> int:
    fetch, repo = _fetch(os.environ["GH_TOKEN"]), os.environ["REPO"]
    if sys.argv[1:] == ["proof"]:
        try:
            receipt = tested(fetch, repo, os.environ["GITHUB_SHA"])
        except (OSError, HTTPException, KeyError, TypeError, ValueError):
            print("Could not verify the earlier run. Running the full suite on main.")
            return 0
        if receipt is not None:
            run_id, attempt = receipt
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"tested=yes\nrun_id={run_id}\nrun_attempt={attempt}", file=output)
    else:
        print(run(fetch, repo, os.environ["RUN_ID"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
