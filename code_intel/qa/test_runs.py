"""``test-regression``: run the tests code-intel selects for a change at its base and at its head.

A test that passes before the change and fails after it is a finding whose proof is the failure itself, and a test the
change adds that fails at the head is one too. Tests that already failed at the base say nothing about this change and
are left out. The tests are the ones the review's test selection (:mod:`code_intel.advanced.tests_for`) picks for the
changed symbols, closest first, so a finding names the changed symbol the failing test reaches. This executes the
repository's tests with an interpreter the caller names, so it is opt-in (``code-intel review --run-tests``).

The head runs first. When no selected test runs there (every file fails to import, or pytest cannot start) on a large
repository, the base is not exported: the cause is usually a missing environment, and exporting the base to see the
same failure is the slow part. A note says so and quotes the error, because the change can be the cause (a rename
that breaks an import). On a smaller repository the base still runs, and a test that passed there and cannot run at
the head is a regression.

Both runs load :mod:`code_intel.qa.trace_plugin`, which records what the changed functions return on the tests' own
inputs; :func:`behaviour_diff` compares the two sides, and each function whose result changed on the same input is a
fact for the review (:mod:`code_intel.review.facts`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.review.checks import Context, qual_of
from code_intel.review.facts import Fact
from code_intel.review.model import ChangedSymbol, Evidence, Finding, Report
from code_intel.review.snapshot import WORKTREE, extract

RULE = "test-regression"
MAX_TESTS = 40
TIMEOUT_S = 600
BIG_REPO = 5000  # tracked files: past this, a base export only to watch the same import error fail is not worth it
_RESULT = re.compile(r"^(PASSED|FAILED|ERROR) (\S+::\S+)(?: - (.*))?$", re.MULTILINE)
_UNCOLLECTED = re.compile(r"^ERROR (\S+\.py)(?: - (.*))?$", re.MULTILINE)  # a test file that failed to import


@dataclass(frozen=True)
class Outcome:
    passed: bool
    message: str = ""


@dataclass(frozen=True)
class Run:
    """One pytest run of the selected tests on one side."""

    outcomes: dict[str, Outcome] = field(default_factory=dict)
    code: int | None = None  # pytest's exit status; None when it did not run or did not finish
    tail: str = ""  # the end of its output, quoted when nothing ran
    uncollected: dict[str, str] = field(default_factory=dict)  # test file -> its import error
    trace: list = field(default_factory=list)  # the trace plugin's rows

    @property
    def crashed(self) -> bool:
        """It started and no test ran: pytest exits 2-4 when collection or startup fails (5 is "no tests")."""
        return not self.outcomes and self.code not in (None, 0, 1, 5)

    def why_not_run(self, test: str) -> str | None:
        """Why *test* has no outcome, when this run shows it: its file failed to import, or nothing ran."""
        file = test.partition("::")[0]
        if file in self.uncollected:
            return f"its file fails to import at the head: {self.uncollected[file]}"
        return f"no selected test runs at the head (pytest exit {self.code}): {self.tail[-300:]}" if self.crashed else None


@dataclass
class TestRuns:
    """What running the selected tests showed: regressions, facts for a model review, and notes."""

    __test__ = False  # not a pytest class, despite the name

    findings: list[Finding] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def check_test_regressions(
    report: Report, repo: Path, *, python: str = sys.executable, max_tests: int = MAX_TESTS, timeout: float = TIMEOUT_S
) -> list[Finding]:
    """Findings for the selected tests that pass at the base and fail at the head (or are new and fail)."""
    return run_selected_tests(report, repo, python=python, max_tests=max_tests, timeout=timeout).findings


def run_selected_tests(
    report: Report, repo: Path, *, python: str = sys.executable, max_tests: int = MAX_TESTS, timeout: float = TIMEOUT_S
) -> TestRuns:
    """Run the selected tests at the head, then at the base, tracing the changed functions on both."""
    ctx = report.context
    reaches = tests_of_changes(ctx, report.changed) if ctx is not None else {}
    tests = list(reaches)[:max_tests]
    if ctx is None or not tests:
        return TestRuns(notes=["--run-tests: code-intel's test selection finds no test for the changed symbols"])
    targets = trace_targets(ctx, report.changed)
    with tempfile.TemporaryDirectory(prefix="code-intel-tests-") as tmp:
        aux = Path(tmp)
        shutil.copyfile(Path(__file__).with_name("trace_plugin.py"), aux / "_ci_trace.py")
        head = run_tests(repo, report.head_sha, tests, aux / "head", python, timeout, targets)
        if head.crashed and tracked_files(repo) > BIG_REPO:
            return TestRuns(notes=[_not_run_note(head)])
        base = run_tests(repo, report.base_sha, tests, aux / "base", python, timeout, targets)
    found = [_finding(ctx, t, reaches[t], after, base.outcomes.get(t)) for t in tests if (after := _regressed(t, head, base)) is not None]
    facts = [_test_fact(f) for f in found] + behaviour_facts(ctx, targets, base.trace, head.trace)
    note = (
        f"--run-tests: {len(tests)} selected test(s) at the base and the head: {len(found)} regression(s); "
        f"{len(targets)} changed function(s) traced, {sum(f.id.startswith('result:') for f in facts)} with a "
        f"different result on the same input"
    )
    return TestRuns(found, facts, [note])


def _regressed(test: str, head: Run, base: Run) -> Outcome | None:
    """The head's failure when *test* regressed: it fails (or cannot run) at the head and did not fail at the base."""
    before = base.outcomes.get(test)
    after = head.outcomes.get(test)
    if after is None and before is not None and before.passed and (why := head.why_not_run(test)):
        after = Outcome(False, why)  # passed before, cannot even run now: the change broke an import or startup
    if after is None or after.passed or (before is not None and not before.passed):
        return None  # passes now, did not run, or already failed before the change
    return after


def _not_run_note(head: Run) -> str:
    return (
        f"TESTS DID NOT RUN: no selected test runs at the head (pytest exit {head.code}), so the base was not run "
        f"either on a repository this large. If the error names this repository's own code, the change may have "
        f"broken an import: {head.tail[-400:].strip()}"
    )


def tracked_files(repo: Path) -> int:
    res = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, check=False)
    return res.stdout.count(b"\0")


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


def run_tests(
    repo: Path, sha: str, tests: list[str], dest: Path, python: str, timeout: float, targets: dict[str, str] | None = None
) -> Run:
    """Run the *tests* that exist in commit *sha* (the working tree for ``WORKTREE``) with pytest. With *targets*
    ({path::qualified name: symbol id}) and the trace plugin copied next to *dest* as ``_ci_trace.py``, the run also
    records what those functions return."""
    root = repo if sha == WORKTREE else dest
    if sha != WORKTREE:
        dest.mkdir(parents=True)
        extract(repo, sha, dest)
    present = [t for t in tests if _defined(root, t)]
    if not present:
        return Run()
    src = root / "src" if (root / "src").is_dir() else root
    trace_out = dest.with_suffix(".trace.json")
    argv, env = (
        [python, "-m", "pytest", "-q", "-rA", "--no-header", "-p", "no:cacheprovider"],
        {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if targets:
        argv += ["-p", "_ci_trace"]
        # a fixed hash seed: set and dict reprs must not differ between the two sides by chance
        env.update(
            PYTHONPATH=f"{src}{os.pathsep}{dest.parent}",
            PYTHONHASHSEED="0",
            CI_TRACE_OUT=str(trace_out),
            CI_TRACE_TARGETS=json.dumps([t.split("::", 1) for t in targets]),
        )
    try:
        res = subprocess.run([*argv, *present], cwd=root, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return Run()  # a run that does not finish proves nothing either way
    return Run(
        {m.group(2): Outcome(m.group(1) == "PASSED", (m.group(3) or "").strip()) for m in _RESULT.finditer(res.stdout)},
        res.returncode,
        (res.stdout + res.stderr)[-2000:],
        {m.group(1): (m.group(2) or "").strip() for m in _UNCOLLECTED.finditer(res.stdout)},
        json.loads(trace_out.read_text()) if trace_out.is_file() else [],
    )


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


def trace_targets(ctx: Context, changed: list[ChangedSymbol]) -> dict[str, str]:
    """{path::qualified name: symbol id} for the changed Python functions and methods both sides have: the ones whose
    results on the same input can be compared."""
    out = {}
    for c in changed:
        node = ctx.hix.symbols.get(c.id)
        if (
            c.change == "modified"
            and node is not None
            and node.file_path.endswith(".py")
            and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD)
            and not ctx.hix.is_test(node)
        ):
            out[f"{node.file_path}::{qual_of(node.id)}"] = c.id
    return out


def behaviour_diff(at_base: list, at_head: list) -> list[dict]:
    """Per function: the inputs (test, arguments) seen at both sides, and those whose results (return value, and
    self's attributes for a method) differ. An input is matched on the parameters both sides have, so a new
    parameter does not make every call new. Rows: [test, function, {param: [digest, repr]}, result digest, result]."""
    params: list[dict] = [defaultdict(set), defaultdict(set)]
    for names, rows in zip(params, (at_base, at_head), strict=True):
        for _test, name, args, *_ in rows:
            names[name] |= set(args)
    sides: list[dict] = [defaultdict(set), defaultdict(set)]
    shown: dict = {}
    for side, rows in zip(sides, (at_base, at_head), strict=True):
        for test, name, args, rkey, result in rows:
            both = sorted(k for k in params[0][name] & params[1][name] if k in args)
            key = (name, test, tuple((k, args[k][0]) for k in both))
            side[key].add(rkey)
            shown.update({rkey: result, key: ", ".join(f"{k}={args[k][1]}" for k in both)[:200]})
    by_fn: dict[str, dict] = {}
    for key in sorted(sides[0].keys() & sides[1].keys()):
        f = by_fn.setdefault(key[0], {"function": key[0], "inputs": 0, "differ": 0, "examples": []})
        f["inputs"] += 1
        if sides[0][key] != sides[1][key]:
            f["differ"] += 1
            if len(f["examples"]) < 3:
                old, new = sorted(sides[0][key] - sides[1][key]), sorted(sides[1][key] - sides[0][key])
                was, now = shown[old[0]] if old else "", shown[new[0]] if new else ""
                f["examples"].append({"test": key[1], "args": shown[key], "base": was, "head": now})
    return list(by_fn.values())


def behaviour_facts(ctx: Context, targets: dict[str, str], at_base: list, at_head: list) -> list[Fact]:
    """A fact per changed function that returned something else on an input the tests gave it at both sides."""
    out = []
    for f in behaviour_diff(at_base, at_head):
        if not f["differ"]:
            continue
        sid, ex = targets[f["function"]], f["examples"][0]
        node = ctx.hix.symbols[sid]
        out.append(
            Fact(
                f"result:{f['function']}",
                "test",
                sid,
                node.file_path,
                ctx.anchor_head(node),
                f"{ex['args']} -> base {ex['base']} | head {ex['head']}"[:400],
                f"same inputs, different result in {f['differ']} of {f['inputs']} input(s) the tests give it "
                f"at both sides (first: {ex['test']})",
            )
        )
    return out


def _test_fact(f: Finding) -> Fact:
    test, new = f.facts["test"], f.facts["new_test"]
    what = "a test this change adds fails at the head" if new else "passed at the base, fails at the head"
    return Fact(f"test:{test}", "test", f.symbol or "", test.partition("::")[0], None, f.message[:300], what, proof=not new)
