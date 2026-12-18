"""Re-run a failed Tests run's failed jobs when GitHub never gave any of them a runner.

A hosted job that no runner picks up is cancelled about 15 minutes after it was queued, with no runner and no steps
("The job was not acquired by Runner of type hosted even after multiple attempts"; the macOS arm64 pool under
capacity limits). It tested nothing, yet its run, and so main, reads as failed. This script, run by
``.github/workflows/rerun-unacquired.yml`` when a Tests run on main fails, re-runs the run's failed jobs only when
EVERY failed job is such a job. A job that got a runner and failed is a real failure: then nothing is re-run and the
run stays failed.

Stdlib only. Environment: GH_TOKEN (the workflow's token, ``actions: write``), REPO (owner/name), RUN_ID.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections.abc import Callable
from typing import Any

API = "https://api.github.com"
FAILED = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})

Fetch = Callable[[str, str], Any]  # (method, path) -> the decoded JSON reply, or None for an empty one


def unacquired(job: dict[str, Any]) -> bool:
    """A job GitHub never gave a runner: no runner name and no step."""
    return not job.get("runner_name") and not job.get("steps")


def decide(jobs: list[dict[str, Any]]) -> tuple[bool, str]:
    """Whether to re-run the run's failed jobs, and why: only when there are some and none of them got a runner."""
    failed = [j for j in jobs if j.get("conclusion") in FAILED]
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
        batch = got.get("jobs") or []
        jobs += batch
        if len(batch) < 100:
            return jobs
        page += 1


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
    token, repo, run_id = os.environ["GH_TOKEN"], os.environ["REPO"], os.environ["RUN_ID"]
    print(run(_fetch(token), repo, run_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
