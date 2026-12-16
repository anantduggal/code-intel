"""Does ``description-why`` reach the commit that wrote a line, or stop at the formatter that last touched it?

``description-why`` blames the lines a change removes or rewrites and reports the commits that gave a reason for
them. A formatter pass (black, ruff, isort) owns every line it touched, so plain blame answers "formatter" for much
of a formatted file, and a commit that only reformats has no reason to report.

For the last N non-merge commits that change non-test Python files, the base-side lines each commit removes or
rewrites are blamed by :func:`code_intel.review.describe.why_of_lines` in two arms:

| arm | blame |
|---|---|
| plain | one ``git blame`` (the behaviour before blame looked past formatting commits) |
| past-formatting | again past each commit that only reformats, and past ``.git-blame-ignore-revs`` |

Every line is then owned by a formatting commit, by a commit that gives a reason (an issue reference, a sentence
that states a reason, or a fix-style subject: the commits ``description-why`` may cite), or by one that gives none.

    python -m eval.review.why_bench --repo <click checkout> --commits 300 --out why.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from code_intel.review import describe
from code_intel.review.checks import is_test_path

ARMS = ("plain", "past-formatting")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.MULTILINE)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=120).stdout


def commits(repo: Path, rev: str, n: int) -> list[str]:
    """The last *n* non-merge commits before *rev* that remove or rewrite lines of a non-test Python file."""
    out = []
    for c in _git(repo, "log", "--no-merges", "--format=%H", rev, "--", "*.py").split():
        if removed_lines(repo, c):
            out.append(c)
            if len(out) >= n:
                break
    return out


def removed_lines(repo: Path, commit: str) -> dict[str, list[int]]:
    """{base path: base lines the commit removes or rewrites}, non-test Python files only (what the check blames)."""
    try:
        files = _git(repo, "diff", "--name-only", "--diff-filter=MD", f"{commit}^", commit, "--", "*.py").split()
    except subprocess.CalledProcessError:
        return {}  # a root commit
    out: dict[str, list[int]] = {}
    for path in files:
        if is_test_path(path):
            continue
        diff = _git(repo, "diff", "-U0", "--no-color", f"{commit}^", commit, "--", path)
        lines = [
            ln
            for m in _HUNK.finditer(diff)
            for ln in range(int(m.group(1)), int(m.group(1)) + (1 if m.group(2) is None else int(m.group(2))))
        ]
        if lines:
            out[path] = lines
    return out


def run(repo: Path, rev: str, n: int) -> dict[str, Any]:
    picked = commits(repo, rev, n)
    totals: dict[str, Counter] = {a: Counter() for a in ARMS}
    seconds = dict.fromkeys(ARMS, 0.0)
    examples: list[dict[str, Any]] = []
    gained_commits: set[str] = set()  # commits with a line that reaches a reason only past a formatting commit
    saved = describe._MAX_REBLAME, describe._ignore_revs_file
    # how each arm runs why_of_lines: ``plain`` turns off the look past formatting commits (the saved settings are
    # the shipped ones: read them once, before any arm changes them)
    settings = {"plain": (0, lambda _repo, _sha: set()), "past-formatting": saved}
    try:
        for i, c in enumerate(picked):
            base = _git(repo, "rev-parse", f"{c}^").strip()
            for path, lines in removed_lines(repo, c).items():
                owned: dict[str, dict[int, str]] = {}
                for arm in ARMS if i % 2 == 0 else ARMS[::-1]:  # alternate the order: git's cache favours the second
                    describe._MAX_REBLAME, describe._ignore_revs_file = settings[arm]
                    t0 = time.perf_counter()
                    reasons = describe.why_of_lines(repo, base, path, lines)
                    seconds[arm] += time.perf_counter() - t0
                    kind: dict[int, str] = {}
                    for r in reasons:
                        k = (
                            "formatting"
                            if r.mechanical
                            else "reason"
                            if (r.refs or r.stated or describe._REASON.search(r.subject))
                            else "no-reason"
                        )
                        for ln in r.lines:
                            kind[ln] = k
                    for ln in lines:
                        totals[arm][kind.get(ln, "not-blamed")] += 1
                    owned[arm] = kind
                gained = [ln for ln in lines if owned["plain"].get(ln) == "formatting" and owned["past-formatting"].get(ln) == "reason"]
                if gained:
                    gained_commits.add(c)
                    if len(examples) < 10:
                        examples.append({"commit": c[:10], "path": path, "lines": gained[:5]})
    finally:
        describe._MAX_REBLAME, describe._ignore_revs_file = saved
    return {
        "repo": repo.name,
        "rev": _git(repo, "rev-parse", "--short", rev).strip(),
        "commits": len(picked),
        "lines": sum(totals["plain"].values()),
        "arms": {a: {**dict(totals[a]), "seconds": round(seconds[a], 1)} for a in ARMS},
        "commits_reaching_a_reason_past_formatting": len(gained_commits),
        "examples_formatting_to_reason": examples,
    }


def table(res: dict[str, Any]) -> str:
    rows = [
        f"{res['commits']} commits of {res['repo']} at {res['rev']}, {res['lines']} removed or rewritten lines",
        "",
        "| arm | owned by formatting | owned by a commit with a reason | with no reason | not blamed | seconds |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm, s in res["arms"].items():
        rows.append(
            f"| {arm} | {s.get('formatting', 0)} | {s.get('reason', 0)} | {s.get('no-reason', 0)} | "
            f"{s.get('not-blamed', 0)} | {s['seconds']} |"
        )
    rows += [
        "",
        f"commits with a line that reaches a reason only past a formatting commit: {res['commits_reaching_a_reason_past_formatting']}",
    ]
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.review.why_bench", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--commits", type=int, default=300)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    res = run(args.repo.resolve(), args.rev, args.commits)
    print(table(res))
    if args.out:
        args.out.write_text(json.dumps(res, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
