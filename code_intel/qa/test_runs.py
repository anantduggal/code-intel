"""``test-regression``: run the tests code-intel selects for a change at its base and at its head.

A test that passes before the change and fails after it is a finding whose proof is the failure itself, and a test the
change adds that fails at the head is one too. Tests that already failed at the base say nothing about this change and
are left out. The tests are the ones the review's test selection (:mod:`code_intel.advanced.tests_for`) picks for the
changed symbols, closest first, so a finding names the changed symbol the failing test reaches. This executes the
repository's tests only on request, in the sandbox or explicitly on this machine.

The head runs first. When no selected test runs there (every file fails to import, or pytest cannot start) on a large
repository, skip the base test run. A note says so and quotes the error, because the change can be the cause (a rename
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
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.review.checks import Context, qual_of
from code_intel.review.facts import Fact
from code_intel.review.model import ChangedSymbol, Evidence, Finding, Report
from code_intel.review.sandbox import _MAX_OUTPUT, Sandbox, Unavailable, _capture, _Source, _Worker, missing_input
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import WORKTREE
from pipeline.languages.of_file import is_python

RULE = "test-regression"
MAX_TESTS = 40
TIMEOUT_S = 600
BIG_REPO = 5000  # tracked files: past this, a base export only to watch the same import error fail is not worth it
DEFAULT_SANDBOX = Sandbox()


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
    present: frozenset[str] = frozenset()  # a skipped test at the base is not a new test
    trace_cut: bool = False

    @property
    def crashed(self) -> bool:
        """It started and no test ran: pytest exits 2-4 when collection or startup fails (5 is "no tests")."""
        return not self.outcomes and self.code not in (None, 0, 1, 5)

    def why_not_run(self, test: str) -> str | None:
        """Only attribute a collection failure to the test file pytest named."""
        file = test.partition("::")[0]
        if file in self.uncollected:
            return f"its file fails to import at the head: {self.uncollected[file]}"
        return None


@dataclass
class TestRuns:
    """What running the selected tests showed: regressions, facts for a model review, and notes."""

    __test__ = False  # not a pytest class, despite the name

    findings: list[Finding] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LocalTests:
    """Only for explicitly trusted code. The disposable directory is not an access boundary."""

    python: str = sys.executable
    variables: tuple[str, ...] = ()

    def run(self, source: _Source, script: str, body: str, args: list[str]) -> tuple[int, str]:
        python = shutil.which(self.python)
        if not python:
            raise Unavailable("choose an installed interpreter with --test-python")
        python = os.path.abspath(python)
        scratch = ScratchDir.create()
        try:
            root = scratch.path / "repo"
            home = scratch.path / "home"
            root.mkdir()
            home.mkdir()
            with tarfile.open(fileobj=source.packet(script, body)) as archive:
                archive.extractall(root, filter="data")
            env = {name: os.environ[name] for name in self.variables if name in os.environ}
            env.setdefault("PATH", os.path.dirname(python) + os.pathsep + os.defpath)
            env.update(HOME=str(home), TMPDIR=str(scratch.path), PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1")
            code, data = _capture([python, script, *args], env, None, source.deadline, cwd=root, local=True)
            return code, data.decode(errors="replace")
        finally:
            scratch.remove()


def check_test_regressions(
    report: Report, repo: Path, *, runner: Sandbox | LocalTests = DEFAULT_SANDBOX, max_tests: int = MAX_TESTS, timeout: float = TIMEOUT_S
) -> list[Finding]:
    """The list-only API must distinguish an unavailable worker from a clean result."""
    return _selected(report, repo, runner, max_tests, timeout).findings


def run_selected_tests(
    report: Report, repo: Path, *, runner: Sandbox | LocalTests = DEFAULT_SANDBOX, max_tests: int = MAX_TESTS, timeout: float = TIMEOUT_S
) -> TestRuns:
    """Continue the review without comparing partial results when either side is unavailable."""
    try:
        return _selected(report, repo, runner, max_tests, timeout)
    except Unavailable as exc:
        if isinstance(runner, Sandbox):
            help_text = (
                "Use local Docker and --test-image BASE@sha256:ID with the full base commit and a trusted local "
                "Linux image containing Python, pytest and the project's dependencies."
            )
        else:
            help_text = "Check --test-python and the project's dependencies."
        return TestRuns(notes=[f"TESTS DID NOT RUN. {exc}. {help_text}"])


def _selected(report: Report, repo: Path, runner: Sandbox | LocalTests, max_tests: int, timeout: float) -> TestRuns:
    ctx = report.context
    reaches = tests_of_changes(ctx, report.changed) if ctx is not None else {}
    tests = list(reaches)[:max_tests]
    flag = "--run-tests-here" if isinstance(runner, LocalTests) else "--run-tests"
    if ctx is None or not tests:
        return TestRuns(notes=[f"{flag}: code-intel's test selection finds no test for the changed symbols"])
    targets = trace_targets(ctx, report.changed)
    files = ctx.head.files if report.head_sha == WORKTREE else None
    try:
        with ExitStack() as stack:
            worker = (
                runner
                if isinstance(runner, LocalTests)
                else stack.enter_context(
                    replace(runner, seconds=min(runner.seconds, timeout)).open(repo, report.base_sha, report.head_sha, working_files=files)
                )
            )
            head = run_tests(repo, report.head_sha, tests, worker, timeout, targets, files)
            if head.crashed and len(ctx.base.files) > BIG_REPO:
                return TestRuns(notes=[_not_run_note(head)])
            base = run_tests(repo, report.base_sha, tests, worker, timeout, targets, None)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise Unavailable("could not prepare the reviewed files or launch pytest") from exc
    if base.crashed or (head.crashed and not head.uncollected):
        raise Unavailable("pytest did not finish collecting the selected tests")
    if not (head.outcomes or base.outcomes):
        raise Unavailable("no selected test completed on either revision")
    # Pytest expands one selected function into one node ID per parameter set.
    cases = sorted(head.outcomes.keys() | base.outcomes.keys())
    found = [
        _finding(ctx, case, reaches[test], after, base.outcomes.get(case))
        for test in tests
        for case in cases
        if _case_of(case, test) and (after := _regressed(case, head, base)) is not None
    ]
    facts = [_test_fact(f) for f in found] + behaviour_facts(ctx, targets, base.trace, head.trace)
    note = (
        f"{flag}: {len(tests)} selected test(s), {len(base.outcomes)} case(s) completed at the base and "
        f"{len(head.outcomes)} at the head, {len(found)} regression(s). "
        f"{len({row[1] for row in base.trace + head.trace})} changed function(s) traced, {sum(f.id.startswith('result:') for f in facts)} with a "
        f"different result on the same input"
    )
    if head.trace_cut or base.trace_cut:
        note += ". Reached the trace limit. All test outcomes were kept, but only cases with complete traces contribute result comparisons."
    return TestRuns(found, facts, [note])


def _case_of(node: str, test: str) -> bool:
    return node == test or (node.startswith(test + "[") and node.endswith("]"))


def _regressed(test: str, head: Run, base: Run) -> Outcome | None:
    """The head's failure when *test* regressed: it fails (or cannot run) at the head and did not fail at the base."""
    before = base.outcomes.get(test)
    if before is None and any(_case_of(test, target) for target in base.present):
        return None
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
    repo: Path, sha: str, tests: list[str], worker: _Worker | LocalTests, timeout: float, targets: dict[str, str], files: list[str] | None
) -> Run:
    """Run only tests present in the frozen input. An absent test differs from a failed launch."""
    with ExitStack() as stack:
        source = (
            stack.enter_context(_Source(repo, sha, time.monotonic() + timeout, files))
            if isinstance(worker, LocalTests)
            else worker.sources[sha]
        )
        present = [test for test in tests if _defined(source, test)]
        if not present:
            return Run()
        script = f"_ci_trace_{secrets.token_hex(8)}.py"
        body = Path(__file__).with_name("trace_plugin.py").read_text(encoding="utf-8")
        # Reserve at least half the worker output for pytest and its outcomes.
        args = [json.dumps(list(targets)), str(_MAX_OUTPUT // 2), *present]
        if isinstance(worker, LocalTests):
            code, output = worker.run(source, script, body, args)
        else:
            code, output = worker.run(sha, script, body, ("/usr/bin/env", "PYTHONHASHSEED=0", "python", script, *args))
        return _decode(code, output, present, targets)


def _defined(source: _Source, test: str) -> bool:
    path, _, rest = test.partition("::")
    if reason := missing_input(source.omitted, path):
        raise Unavailable(reason)
    name = rest.split("::")[-1].split("[")[0]
    text = source.text(path)
    if not text and source.files.get(path, (0, 0))[1]:
        raise Unavailable("a selected test file exceeds the source reading limit")
    return re.search(rf"^\s*(async\s+)?def {re.escape(name)}\b", text, re.MULTILINE) is not None


def _strings(values: object, size: int) -> bool:
    return isinstance(values, list) and len(values) == size and all(isinstance(value, str) for value in values)


def _decode(code: int, output: str, tests: list[str], targets: dict[str, str]) -> Run:
    """Only a complete, bounded report for the requested tests can enter the comparison."""
    before, marker, body = output.rpartition("\ncode-intel-pytest ")
    if not marker or code not in (0, 1, 2, 4):
        raise Unavailable("pytest could not start or finish in the selected environment")
    try:
        status, results, errors, trace, trace_cut = json.loads(body.partition("\n")[0])
        if (
            type(status) is not int
            or status != code
            or not isinstance(results, dict)
            or not isinstance(errors, dict)
            or not isinstance(trace, list)
            or type(trace_cut) is not bool
        ):
            raise ValueError
        # A failed file import with explicit node IDs can exit with "no collectors" (4).
        if (code in (2, 4)) != bool(errors):
            raise ValueError
        paths = {t.partition("::")[0] for t in tests}
        if not all(isinstance(msg, str) and path in paths for path, msg in errors.items()):
            raise ValueError
        outcomes: dict[str, Outcome] = {}
        seen = set()
        for node, result in results.items():
            if not isinstance(result, list) or len(result) != 2 or not isinstance(result[1], str):
                raise ValueError
            test = next((t for t in tests if _case_of(node, t)), None)
            if test is None:
                raise ValueError
            seen.add(test)
            passed, message = result
            if passed is None:  # skipped
                continue
            if type(passed) is not bool:
                raise ValueError
            outcomes[node] = Outcome(passed, message)
        if not errors and (seen != set(tests) or (code == 1) != any(not outcome.passed for outcome in outcomes.values())):
            raise ValueError
        for row in trace:
            if (
                not isinstance(row, list)
                or len(row) != 5
                or not _strings(row[:2] + row[3:], 4)
                or row[0] not in results
                or row[1] not in targets
            ):
                raise ValueError
            if not isinstance(row[2], dict) or not all(_strings(v, 2) for v in row[2].values()):
                raise ValueError
        return Run(outcomes, code, before[-2000:], errors, [row for row in trace if row[0] in outcomes], frozenset(tests), trace_cut)
    except (TypeError, ValueError, RecursionError) as exc:
        raise Unavailable("pytest returned an incomplete or invalid result") from exc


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
            and is_python(node)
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
