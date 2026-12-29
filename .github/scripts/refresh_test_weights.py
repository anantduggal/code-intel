"""Refresh owner PR weights from named successful Python 3.11 Actions attempts.

Run from the destination checkout: python3 .github/scripts/refresh_test_weights.py OWNER/REPO RUN:ATTEMPT [...]
Uses existing gh read access and replaces only the checked-in timing snapshot.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import subprocess
import tempfile
import zipfile
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Any

from test_parts import OWNER_TIMINGS, TEST_PATTERNS, TESTS, Get, files_of, problems

PARTS = 10
AGGREGATE = "pytest (ubuntu-latest, Python 3.11)"
SHA = re.compile(r"[a-f0-9]{40}")
CHECKOUT = re.compile(r"\bgit log -1 --format=%H\s*\n\S+\s+'?([a-f0-9]{40})'?\s*$", re.MULTILINE)


def _green(record: dict[str, Any]) -> bool:
    return record.get("status") == "completed" and record.get("conclusion") == "success"


def _get(path: str) -> bytes:
    return subprocess.check_output(["gh", "api", "--allow-escape-sequences", path.lstrip("/")], timeout=25, stderr=subprocess.DEVNULL)


def _rows(get: Get, url: str, field: str) -> list[dict[str, Any]]:
    reply = json.loads(get(f"{url}?per_page=100"))
    rows = reply[field]
    for page in range(2, (reply["total_count"] + 99) // 100 + 1):
        rows.extend(json.loads(get(f"{url}?per_page=100&page={page}"))[field])
    if len(rows) != reply["total_count"]:
        raise ValueError(f"incomplete GitHub {field}")
    return rows


def _checked_out(log: bytes) -> str:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", log.decode(errors="replace"))
    found = set(CHECKOUT.findall(plain))
    if len(found) != 1:
        raise ValueError("a job has no unambiguous checkout SHA")
    return found.pop()


def _source_files(get: Get, base: str, checkout: str) -> set[str]:
    tree_id = json.loads(get(f"{base}/git/commits/{checkout}"))["tree"]["sha"]
    if not SHA.fullmatch(tree_id):
        raise ValueError("invalid source tree SHA")
    tree = json.loads(get(f"{base}/git/trees/{tree_id}?recursive=1"))
    if tree["truncated"]:
        raise ValueError("incomplete source tree")
    return {
        entry["path"]
        for entry in tree["tree"]
        if entry["type"] == "blob"
        and (path := Path(entry["path"])).is_relative_to(TESTS)
        and any(path.match(pattern) for pattern in TEST_PATTERNS)
    }


def _reports(get: Get, base: str, run: int, attempt: int) -> dict[str, dict[str, Any]]:
    stems = {f"part-3.11-{part}-{attempt}": str(part) for part in range(1, PARTS + 1)}
    artifacts = [
        row
        for row in _rows(get, f"{base}/actions/runs/{run}/artifacts", "artifacts")
        if row["name"] in stems and not row["expired"] and row["workflow_run"]["id"] == run
    ]
    if len(artifacts) != PARTS or {row["name"] for row in artifacts} != set(stems):
        raise ValueError(f"{run}:{attempt} does not have ten same-attempt artifacts")
    reports = {}
    for artifact in artifacts:
        name = artifact["name"]
        data = get(f"{base}/actions/artifacts/{artifact['id']}/zip")
        digest = artifact.get("digest")
        if digest and digest != f"sha256:{sha256(data).hexdigest()}":
            raise ValueError(f"{name} has an unexpected archive digest")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() != [f"{name}.json"]:
                raise ValueError(f"{name} does not contain its single report")
            reports[stems[name]] = json.loads(archive.read(f"{name}.json"))
    return reports


def _sample(get: Get, base: str, run: int, attempt: int) -> tuple[str, dict[str, float]]:
    url = f"{base}/actions/runs/{run}/attempts/{attempt}"
    receipt = json.loads(get(url))
    if (receipt["id"], receipt["run_attempt"], receipt["path"], receipt["event"]) != (
        run,
        attempt,
        ".github/workflows/test.yml",
        "pull_request",
    ) or not _green(receipt):
        raise ValueError(f"{run}:{attempt} is not a successful PR Tests attempt")
    names = {f"tests (Python 3.11, part {part} of {PARTS})" for part in range(1, PARTS + 1)} | {AGGREGATE}
    jobs = [job for job in _rows(get, f"{url}/jobs", "jobs") if job["name"] in names]
    if (
        len(jobs) != len(names)
        or {job["name"] for job in jobs} != names
        or any((job["run_id"], job["run_attempt"]) != (run, attempt) or not _green(job) for job in jobs)
    ):
        raise ValueError(f"{run}:{attempt} did not run all ten owner parts and their aggregate")
    checkouts = {_checked_out(get(f"{base}/actions/jobs/{job['id']}/logs")) for job in jobs}
    if len(checkouts) != 1:
        raise ValueError(f"{run}:{attempt} used multiple checkouts")
    checkout = checkouts.pop()
    reports = _reports(get, base, run, attempt)
    issues = problems(_source_files(get, base, checkout), reports, PARTS)
    plan = {report.get("plan") for report in reports.values()}
    if issues or len(plan) != 1 or not all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{64}", item) for item in plan):
        raise ValueError(f"{run}:{attempt} reports disagree with the tested checkout or plan")
    seconds = {}
    for report in reports.values():
        times = report["files"]
        if set(times) != set(report["given"]) or any(
            type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in times.values()
        ):
            raise ValueError(f"{run}:{attempt} lacks valid times for all its assigned files")
        seconds.update(times)
    return checkout, seconds


def refresh(root: Path, repo: str, pins: list[tuple[int, int]], get: Get = _get) -> None:
    if not pins or len({run for run, _ in pins}) != len(pins):
        raise ValueError("name at least one run and exactly one attempt per run")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("use an OWNER/REPO repository name")
    samples: dict[str, list[float]] = defaultdict(list)
    sources = []
    for run, attempt in sorted(pins):
        checkout, seconds = _sample(get, f"/repos/{repo}", run, attempt)
        sources.append({"run": run, "attempt": attempt, "checkout": checkout})
        for name, duration in seconds.items():
            samples[name].append(duration)
    centiseconds = {name: max(1, round(median(samples[name]) * 100)) for name in files_of(root) if name in samples}
    if not centiseconds:
        raise ValueError("no timing samples overlap the destination checkout")
    payload = json.dumps({"sources": sources, "centiseconds": centiseconds}, indent=2, sort_keys=True) + "\n"
    output = root / OWNER_TIMINGS
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        staged = Path(folder) / output.name
        staged.write_text(payload, encoding="utf-8")
        staged.replace(output)


def _pin(value: str) -> tuple[int, int]:
    if not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("use RUN:ATTEMPT")
    run, attempt = value.split(":")
    return int(run), int(attempt)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="OWNER/REPO")
    parser.add_argument("pins", metavar="RUN:ATTEMPT", nargs="+", type=_pin)
    args = parser.parse_args()
    try:
        refresh(Path.cwd(), args.repo, args.pins)
    except (KeyError, OSError, TypeError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"Cannot refresh owner test weights ({type(error).__name__}): {error}\n")


if __name__ == "__main__":
    main()
