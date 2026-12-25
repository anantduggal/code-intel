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
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from code_intel.review.checks import is_test_path
from code_intel.review.describe import Ancestry, Reason, why_of_lines
from code_intel.review.snapshot import git

ARMS = {"plain": False, "past-formatting": True}  # arm -> why_of_lines(look_past_formatting=...)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.MULTILINE)


@dataclass
class Arm:
    owners: dict[str, int] = field(default_factory=dict)  # owner kind -> lines (a dict: asdict() miscopies a Counter)
    seconds: float = 0.0


@dataclass
class Result:
    repo: str
    rev: str
    commits: int
    lines: int = 0
    arms: dict[str, Arm] = field(default_factory=lambda: {a: Arm() for a in ARMS})
    commits_reaching_a_reason_past_formatting: int = 0
    examples_formatting_to_reason: list[dict[str, object]] = field(default_factory=list)


def _git(repo: Path, *args: str) -> str:
    return str(git(repo, *args))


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
    except RuntimeError:
        return {}  # a root commit
    out: dict[str, list[int]] = {}
    for path in (f for f in files if not is_test_path(f)):
        diff = _git(repo, "diff", "-U0", "--no-color", f"{commit}^", commit, "--", path)
        lines = [ln for m in _HUNK.finditer(diff) for ln in range(int(m.group(1)), int(m.group(1)) + int(m.group(2) or 1))]
        if lines:
            out[path] = lines
    return out


def owner_kind(r: Reason) -> str:
    """What owns a line: a formatting commit, a commit with a reason (what description-why may cite), or neither."""
    return "formatting" if r.mechanical else "reason" if r.gives_a_reason else "no-reason"


def _owners(repo: Path, base: str, path: str, lines: list[int], arm: str, res: Result) -> dict[int, str]:
    """{line: owner kind} under *arm*, with its time and counts added to *res*."""
    t0 = time.perf_counter()
    reasons = why_of_lines(Ancestry(repo, base), path, lines, look_past_formatting=ARMS[arm])
    res.arms[arm].seconds += time.perf_counter() - t0
    kind = {ln: owner_kind(r) for r in reasons for ln in r.lines}
    owners = res.arms[arm].owners
    for k in (kind.get(ln, "not-blamed") for ln in lines):
        owners[k] = owners.get(k, 0) + 1
    return kind


def run(repo: Path, rev: str, n: int) -> Result:
    picked = commits(repo, rev, n)
    res = Result(repo.name, _git(repo, "rev-parse", "--short", rev).strip(), len(picked))
    gained_commits: set[str] = set()  # commits with a line that reaches a reason only past a formatting commit
    for i, c in enumerate(picked):
        base = _git(repo, "rev-parse", f"{c}^").strip()
        order = list(ARMS) if i % 2 == 0 else list(ARMS)[::-1]  # alternate: git's cache favours the second arm
        for path, lines in removed_lines(repo, c).items():
            res.lines += len(lines)
            kind = {arm: _owners(repo, base, path, lines, arm, res) for arm in order}
            gained = [ln for ln in lines if kind["plain"].get(ln) == "formatting" and kind["past-formatting"].get(ln) == "reason"]
            if gained:
                gained_commits.add(c)
                if len(res.examples_formatting_to_reason) < 10:
                    res.examples_formatting_to_reason.append({"commit": c[:10], "path": path, "lines": gained[:5]})
    res.commits_reaching_a_reason_past_formatting = len(gained_commits)
    return res


def table(res: Result) -> str:
    rows = [
        f"{res.commits} commits of {res.repo} at {res.rev}, {res.lines} removed or rewritten lines",
        "",
        "| arm | owned by formatting | owned by a commit with a reason | with no reason | not blamed | seconds |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, arm in res.arms.items():
        o = {k: arm.owners.get(k, 0) for k in ("formatting", "reason", "no-reason", "not-blamed")}
        rows.append(f"| {name} | {o['formatting']} | {o['reason']} | {o['no-reason']} | {o['not-blamed']} | {arm.seconds:.1f} |")
    rows += [
        "",
        f"commits with a line that reaches a reason only past a formatting commit: {res.commits_reaching_a_reason_past_formatting}",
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
        args.out.write_text(json.dumps(asdict(res), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
