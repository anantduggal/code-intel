"""The tests on several machines at once: who runs what, and the proof that every file ran, once.

    divide N               before the tests: gives each test file to one of N parts, by the seconds that it took in a run whose commit is on
                           main by now. All parts get their files from this one place, so two of them never divide by different seconds.
    owner-part N PART      chooses one part from the timing snapshot checked out with the owner PR.
    report XML OUT FILE..  after the tests of one part: what it was given, what ran, and how long each file took.
    gather N DIR OUT       after all parts, by the last attempt of each: red when a part is missing, or when a file of the repository was
                           given to none of them or to two.
    gather-owner N DIR OUT also checks each report against the checked-out timing snapshot and its own ordered part.

Plain Python: nothing is installed for it. The seconds only decide how even the parts are; without them a file counts by its size.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from typing import Any

API = "https://api.github.com"
SECONDS = "test-seconds"  # the artifact that a whole run leaves for the next ones
TESTS = Path("code_intel/tests")
TEST_PATTERNS = ("test_*.py", "*_test.py")
OWNER_TIMINGS = Path(".github/scripts/owner-test-centiseconds.json")
WORKERS = 4  # of one machine: a public repository's runner has four cores, and pytest starts one worker for each

Get = Callable[[str], bytes]


def files_of(root: Path) -> list[str]:
    """Every test file of the repository, by the two patterns that pytest has of its own (its setting python_files)."""
    return sorted({p.relative_to(root).as_posix() for pattern in TEST_PATTERNS for p in (root / TESTS).rglob(pattern)})


def weights(files: Iterable[str], seconds: Mapping[str, float], size: Callable[[str], int]) -> dict[str, float]:
    """The seconds of each file; one that has none counts by its size, at the pace of those that have."""
    files = list(files)
    known = {f: seconds[f] for f in files if f in seconds}
    per_byte = sum(known.values()) / max(1, sum(size(f) for f in known)) if known else 1.0
    return {f: known.get(f, size(f) * per_byte) for f in files}


def divide(weight: Mapping[str, float], parts: int) -> list[list[str]]:
    """The longest file first, each to the part that has the least so far. A part's own list keeps that order: its machine begins with the
    longest, so that none is left alone at the end."""
    given: list[list[str]] = [[] for _ in range(parts)]
    load = [0.0] * parts
    for file in sorted(weight, key=lambda f: (-weight[f], f)):
        least = min(range(parts), key=lambda p: (load[p], p))
        given[least].append(file)
        load[least] += weight[file]
    return given


def _owner_assignment(root: Path, parts: int) -> tuple[list[list[str]], str]:
    """Each job sees the same snapshot in its checkout, including when only one part runs again."""
    snapshot = (root / OWNER_TIMINGS).read_bytes()
    data = json.loads(snapshot)
    centiseconds: dict[str, int] = data.get("centiseconds", data) if isinstance(data, dict) else data
    if not isinstance(centiseconds, dict) or any(type(value) is not int or value <= 0 for value in centiseconds.values()):
        raise ValueError(f"{OWNER_TIMINGS} must map file paths to positive integer centiseconds")
    weight = weights(files_of(root), centiseconds, lambda f: (root / f).stat().st_size)
    return divide(weight, parts), sha256(snapshot).hexdigest()


def _owner_part(parts: int, part: int) -> None:
    if not 1 <= part <= parts:
        raise ValueError(f"part {part} is outside 1–{parts}")
    given, snapshot = _owner_assignment(Path(), parts)
    if not given[part - 1]:
        raise ValueError(f"part {part} has no test files")
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env:
        print("TEST_FILES=" + " ".join(given[part - 1]), file=env)
        print(f"TEST_PLAN={snapshot}", file=env)


def seconds_of_main(get: Get, repo: str) -> tuple[dict[str, float], str]:
    """The seconds by file of the newest commit of main whose tests left them, and which run that was."""
    commits = [c["sha"] for c in json.loads(get(f"/repos/{repo}/commits?sha=main&per_page=100"))]
    left = json.loads(get(f"/repos/{repo}/actions/artifacts?name={SECONDS}&per_page=100"))["artifacts"]
    by_commit = {a["workflow_run"]["head_sha"]: a for a in reversed(left) if not a["expired"]}  # of two for one commit, either will do
    for sha in commits:
        if found := by_commit.get(sha):
            with zipfile.ZipFile(io.BytesIO(get(f"/repos/{repo}/actions/artifacts/{found['id']}/zip"))) as archive:
                seconds = json.loads(archive.read(f"{SECONDS}.json"))
            return {str(f): float(s) for f, s in seconds.items()}, f"run {found['workflow_run']['id']} of {sha[:8]}"
    return {}, ""


def read_report(xml: Path) -> tuple[dict[str, float], dict[str, float]]:
    """Of pytest's own report (family xunit1, which names the file): the seconds of each file, and those of each test."""
    files: defaultdict[str, float] = defaultdict(float)
    tests: dict[str, float] = {}
    for case in ET.parse(xml).getroot().iter("testcase"):
        if file := case.get("file"):
            inside = (case.get("classname") or "").removeprefix(file.removesuffix(".py").replace("/", ".")).strip(".")
            took = float(case.get("time") or 0)
            files[file] += took
            tests["::".join(filter(None, [file, inside, case.get("name")]))] = took
    return dict(files), tests


def problems(files: Iterable[str], reports: Mapping[str, Mapping[str, Any]], parts: int) -> list[str]:
    """What keeps *reports*, one for each part that got to its end, from being one whole run of *files*. A file counts where it was given:
    a part is red when pytest did not come to one of its files (tests/conftest.py), and the job that calls this is red with any part."""
    numbers = [str(n) for n in range(1, parts + 1)]
    said = [f"part {n} left no report: it was cancelled, or ended before its tests did" for n in numbers if n not in reports]
    given = Counter(f for report in reports.values() for f in report["given"])
    said += [f"{f} was given to no part" for f in sorted(set(files) - given.keys())]
    said += [f"{f} was given to {n} parts" for f, n in sorted(given.items()) if n > 1]
    said += [f"{f} was given to a part, and the repository has no such file" for f in sorted(given.keys() - set(files))]
    return said


def _get(token: str) -> Get:
    class NoTokenElsewhere(urllib.request.HTTPRedirectHandler):
        """An artifact lies with another host, which refuses a request that carries GitHub's token beside its own signature."""

        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request | None:
            new = super().redirect_request(req, fp, code, msg, headers, newurl)
            if new is not None:
                new.remove_header("Authorization")
            return new

    opener = urllib.request.build_opener(NoTokenElsewhere)

    def get(path: str) -> bytes:
        req = urllib.request.Request(API + path, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"})
        with opener.open(req, timeout=10) as reply:
            return reply.read()

    return get


def _divide(parts: int) -> None:
    root = Path()
    try:
        seconds, where = seconds_of_main(_get(os.environ["GH_TOKEN"]), os.environ["GITHUB_REPOSITORY"])
    except (OSError, HTTPException, KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
        seconds, where = {}, ""
        print(
            f"::warning::The seconds of an earlier run could not be read ({type(error).__name__}: {error}). The files are divided by size."
        )
    weight = weights(files_of(root), seconds, lambda f: (root / f).stat().st_size)
    given = divide(weight, parts)
    print(f"{len(weight)} test files by {where or 'their size'}; {sum(f not in seconds for f in weight)} without seconds")
    for n, files in enumerate(given, 1):
        print(
            f"part {n}: {len(files)} files, {sum(weight[f] for f in files) / WORKERS:.0f} for each worker, longest {weight[files[0]]:.0f} {files[0]}"
        )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("parts=" + json.dumps({str(n): " ".join(files) for n, files in enumerate(given, 1)}), file=output)


def _report(xml: str, out: str, given: list[str]) -> None:
    files, tests = read_report(Path(xml))
    report: dict[str, str | list[str] | dict[str, float]] = {"given": given, "files": files, "tests": tests}
    if plan := os.environ.get("TEST_PLAN"):
        report["plan"] = plan
    Path(out).write_text(json.dumps(report), encoding="utf-8")
    print(f"{len(given)} files given, {len(files)} with tests, {len(tests)} tests, {sum(files.values()):.0f} s added up")


def _gather(parts: int, folder: str, out: str, *, owner: bool = False) -> int:
    last: dict[str, tuple[int, Path]] = {}
    for path in Path(folder).rglob("part-*.json"):  # part-PYTHON-PART-ATTEMPT
        part, attempt = path.stem.split("-")[-2:]
        last[part] = max(last.get(part, (0, path)), (int(attempt), path))
    reports = {part: json.loads(path.read_text(encoding="utf-8")) for part, (_, path) in sorted(last.items())}
    said = problems(files_of(Path()), reports, parts)
    if owner:
        given, snapshot = _owner_assignment(Path(), parts)
        expected = {str(n): files for n, files in enumerate(given, 1)}
        said += [
            f"part {part} used a different timing snapshot or assignment"
            for part, report in reports.items()
            if report.get("plan") != snapshot or report["given"] != expected.get(part)
        ]
    slowest = sorted(((s, name) for r in reports.values() for name, s in r["tests"].items()), reverse=True)
    print(
        f"{sum(len(r['given']) for r in reports.values())} files, {len(slowest)} tests in {len(reports)} parts. The 60 slowest, fixtures included:"
    )
    for took, name in slowest[:60]:
        print(f"{took:8.2f}s {name}")
    seconds = {f: round(s, 2) for r in reports.values() for f, s in r["files"].items()}
    Path(out).write_text(json.dumps(seconds, indent=0, sort_keys=True), encoding="utf-8")
    for line in said:
        print(f"::error::{line}")
    return 1 if said else 0


def main(argv: list[str]) -> int:
    match argv:
        case ["divide", parts]:
            _divide(int(parts))
        case ["owner-part", parts, part]:
            _owner_part(int(parts), int(part))
        case ["report", xml, out, *given]:
            _report(xml, out, given)
        case ["gather", parts, folder, out]:
            return _gather(int(parts), folder, out)
        case ["gather-owner", parts, folder, out]:
            return _gather(int(parts), folder, out, owner=True)
        case _:
            raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
