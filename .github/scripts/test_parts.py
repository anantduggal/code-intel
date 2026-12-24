"""What each test file takes, read from the report that pytest writes (``--junitxml``, family xunit1: it names the file).

    python3 test_parts.py seconds REPORT.xml OUT.json

OUT.json: ``{"files": {file: seconds}, "tests": {file: [names]}}``. The seconds are those of all its tests with their fixtures, added up.
Plain Python, nothing to install.
"""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path


def read_report(report: Path) -> dict[str, dict]:
    """The seconds and the names of the tests of each file."""
    seconds: defaultdict[str, float] = defaultdict(float)
    tests: defaultdict[str, list[str]] = defaultdict(list)
    for case in ET.parse(report).getroot().iter("testcase"):  # our own pytest wrote it a moment ago
        file = case.get("file")
        if not file:
            raise ValueError(f"no file for {case.get('classname')}::{case.get('name')}: is junit_family xunit1?")
        module = file.removesuffix(".py").replace("/", ".")
        inside = (case.get("classname") or "").removeprefix(module).strip(".")
        seconds[file] += float(case.get("time") or 0)
        tests[file].append("::".join(filter(None, [inside, case.get("name")])))
    if not tests:
        raise ValueError(f"{report} names no test")
    return {
        "files": {f: round(s, 2) for f, s in sorted(seconds.items())},
        "tests": {f: sorted(names) for f, names in sorted(tests.items())},
    }


def main(argv: list[str]) -> int:
    command, report, out = argv
    if command != "seconds":
        raise SystemExit(__doc__)
    found = read_report(Path(report))
    Path(out).write_text(json.dumps(found, indent=0), encoding="utf-8")
    slowest = sorted(found["files"].items(), key=lambda row: -row[1])
    print(f"{len(slowest)} files, {sum(map(len, found['tests'].values()))} tests, {sum(found['files'].values()):.0f} s added up")
    for file, took in slowest[:60]:
        print(f"{took:8.1f} s {len(found['tests'][file]):5} tests  {file}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
