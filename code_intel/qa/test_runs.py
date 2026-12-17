"""``test-regression``: run the tests code-intel selects for a change at its base and at its head.

A test that passes before the change and fails after it is a finding whose proof is the failure itself, and a test the
change adds that fails at the head is one too. Tests that already failed at the base say nothing about this change and
are left out. The tests are the ones the review's test selection (:mod:`code_intel.advanced.tests_for`) picks for the
changed symbols, closest first, so a finding names the changed symbol the failing test reaches. This executes the
repository's tests with an interpreter the caller names, so it is opt-in (``code-intel review --run-tests``).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from code_intel.review.checks import Context
from code_intel.review.model import ChangedSymbol, Evidence, Finding, Report
from code_intel.review.snapshot import WORKTREE, extract

RULE = "test-regression"
MAX_TESTS = 40
TIMEOUT_S = 600
_RESULT = re.compile(r"^(PASSED|FAILED|ERROR) (\S+::\S+)(?: - (.*))?$", re.MULTILINE)


@dataclass(frozen=True)
class Outcome:
    passed: bool
    message: str = ""


def check_test_regressions(
    report: Report, repo: Path, *, python: str = sys.executable, max_tests: int = MAX_TESTS, timeout: float = TIMEOUT_S
) -> list[Finding]:
    """Findings for the selected tests that pass at the base and fail at the head (or are new and fail)."""
    ctx = report.context
    if ctx is None:
        return []
    reaches = tests_of_changes(ctx, report.changed)
    tests = list(reaches)[:max_tests]
    if not tests:
        return []
    with tempfile.TemporaryDirectory(prefix="code-intel-tests-") as tmp:
        head = run_tests(repo, report.head_sha, tests, Path(tmp) / "head", python, timeout)
        base = run_tests(repo, report.base_sha, tests, Path(tmp) / "base", python, timeout)
    out = []
    for test in tests:
        after, before = head.get(test), base.get(test)
        if after is None or after.passed or (before is not None and not before.passed):
            continue  # passes now, did not run, or already failed before the change
        out.append(_finding(ctx, test, reaches[test], after, before))
    return out


def tests_of_changes(ctx: Context, changed: list[ChangedSymbol]) -> dict[str, list[str]]:
    """{test id: the changed non-test symbols it reaches}, tests ordered by their best rank over the symbols."""
    best: dict[str, tuple] = {}
    reaches: dict[str, list[str]] = {}
    for c in changed:
        ix = ctx.bix if c.change in ("removed", "moved", "renamed") else ctx.hix
        if ix.is_test(ix.symbols.get(c.id)):
            continue
        for hit in ix.selected_tests(c.id):
            key = (*hit.rank(), hit.node_id)
            best[hit.node_id] = min(key, best.get(hit.node_id, key))
            reaches.setdefault(hit.node_id, []).append(c.id)
    return {t: reaches[t] for t in sorted(best, key=best.__getitem__)}


def run_tests(repo: Path, sha: str, tests: list[str], dest: Path, python: str, timeout: float) -> dict[str, Outcome]:
    """Run the *tests* that exist in commit *sha* (the working tree for ``WORKTREE``) with pytest: {test id: outcome}."""
    root = repo if sha == WORKTREE else dest
    if sha != WORKTREE:
        dest.mkdir(parents=True)
        extract(repo, sha, dest)
    present = [t for t in tests if _defined(root, t)]
    if not present:
        return {}
    src = root / "src" if (root / "src").is_dir() else root
    env = {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        res = subprocess.run(
            [python, "-m", "pytest", "-q", "-rA", "--no-header", "-p", "no:cacheprovider", *present],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {}  # a run that does not finish proves nothing either way
    return {m.group(2): Outcome(m.group(1) == "PASSED", (m.group(3) or "").strip()) for m in _RESULT.finditer(res.stdout)}


def _defined(root: Path, test: str) -> bool:
    """The test's file exists in this tree and defines its function (pytest refuses a whole run over one missing id)."""
    path, _, rest = test.partition("::")
    name = rest.split("::")[-1].split("[")[0]
    try:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return re.search(rf"^\s*(async\s+)?def {re.escape(name)}\b", text, re.MULTILINE) is not None


def _finding(ctx: Context, test: str, symbols: list[str], after: Outcome, before: Outcome | None) -> Finding:
    sid = symbols[0]
    node = ctx.hix.symbols.get(sid) or ctx.bix.symbols[sid]
    path, line = node.file_path, ctx.anchor_head(node) if sid in ctx.hix.symbols else node.start_line
    new = before is None
    what = "a test this change adds fails" if new else "a test that passed before this change fails after it"
    return Finding(
        rule=RULE,
        severity="error" if not new else "warning",
        confidence=0.9,
        title=f"`{test}` fails at the head" + ("" if new else " and passed at the base"),
        message=f"{what}: {after.message or 'see the test output'}",
        path=path,
        line=line,
        symbol=sid,
        evidence=[
            Evidence(
                test.partition("::")[0],
                None,
                f"{test}: failed at the head" + ("" if new else ", passed at the base"),
                after.message[:300],
                "RIGHT",
                "pytest run",
            )
        ],
        suggestion="Run the test; fix the change or, if the new behaviour is intended, the test.",
        tests=[test],
        facts={"test": test, "reaches": symbols[:5], "new_test": new},
    )
