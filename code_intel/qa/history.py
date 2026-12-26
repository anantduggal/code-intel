"""``undoes-recent-fix``: a change rewrites or removes lines that a recent bug fix wrote.

A fix that is undone re-opens its bug, and fixes are often incomplete: 14.8-24.4 % of fixes are themselves wrong
(Yin et al., "How do fixes become bugs?", FSE 2011). So the lines a change removes or rewrites are blamed on the base,
past formatting commits (:func:`code_intel.review.describe.why_of_lines`, the blame ``description-why`` uses), and the
rule fires when one of their owners is a code fix committed less than ``WINDOW_DAYS`` before the change.

A code fix is a commit whose subject says it fixes something (fix, bug, crash, regression, broken, incorrect, wrong)
and not docs, tests, CI, lint or typing: a typo fix in a docstring guards nothing.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from pathlib import Path

from code_intel.advanced.why import is_mechanical
from code_intel.models import Node, NodeKind
from code_intel.review.checks import Context, is_test_path, qual_of, span
from code_intel.review.describe import Reason, why_of_ranges
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import git

RULE = "undoes-recent-fix"
WINDOW_DAYS = 365
MAX_FINDINGS = 5  # five undone fixes already make the point

_FIX = re.compile(r"\b(fix(e[sd])?|bug(fix)?|crash(es|ed)?|regression|broken|incorrect(ly)?|wrong(ly)?)\b", re.IGNORECASE)
_NOT_CODE = re.compile(  # fixes to docs, tests, CI, lint or type annotations: none changes what the code does
    r"\b(typos?|docs?|docstrings?|documentation|changelog|readme|ci|tests?|spelling|grammar|examples?"
    r"|lint|flake8|ruff|black|isort|E\d{3}|line-too-long|mypy|pyright|typing|annotations?|type hints?|variance)\b",
    re.IGNORECASE,
)


def is_code_fix(reason: Reason) -> bool:
    """The commit says it fixes code, not docs, tests, CI, lint or typing, and it is not a reformat."""
    return not reason.mechanical and bool(_FIX.search(reason.subject)) and not _NOT_CODE.search(reason.subject)


def check_undoes_recent_fix(ctx: Context, window_days: int = WINDOW_DAYS) -> list[Finding]:
    """Findings for the lines this change removes or rewrites whose last real author is a recent code fix."""
    findings = recent_fix_findings(ctx, window_days)
    attach_fix_tests(ctx, findings)
    return findings


def attach_fix_tests(ctx: Context, findings: list[Finding]) -> None:
    """Resolve tests on the thread that owns the graph's lazy selection caches."""
    for finding in findings:
        sid = finding.symbol
        ix = ctx.hix if sid in ctx.hix.symbols else ctx.bix
        paths = finding.facts["fix_tests"]
        finding.tests = [t for t in ix.tests_reaching(sid, limit=50) if t.split("::", 1)[0] in paths]


def recent_fix_findings(ctx: Context, window_days: int = WINDOW_DAYS) -> list[Finding]:
    """Read git history and immutable graph facts before resolving tests."""
    repo = ctx.base.repo
    if repo is None:
        return []  # a benchmark's folder snapshot: no history to read
    if _only_reformats(repo, ctx):
        return []  # a formatter or an upgrader moved the fix's lines; it did not change what they do
    # the change is dated by its commit; uncommitted changes and a benchmark's folder copy (no repo) are dated now
    now = time.time() if ctx.head.repo is None else _commit_time(repo, ctx.head.sha)
    out: list[Finding] = []
    seen: set[str] = set()
    rewritten = list(rewritten_lines(ctx))
    reasons = why_of_ranges(ctx.ancestry(repo), [(node.file_path, lines) for _, node, lines in rewritten], unknown=ctx.unknown_authors)
    for (sid, node, _), owners in zip(rewritten, reasons, strict=True):
        for r in owners:
            if r.sha in seen or not is_code_fix(r):
                continue
            age_days = (now - r.time) / 86400
            if age_days > window_days:
                continue
            seen.add(r.sha)
            out.append(_finding(ctx, sid, node, r, age_days))
            if len(out) >= MAX_FINDINGS:
                return out
    return out


def cut_history_note(ctx: Context) -> str:
    """What :func:`recent_fix_findings` could not check in a shallow clone; "" when it knew the author of every line."""
    if not (n := len(ctx.unknown_authors)):
        return ""
    return (
        f"this clone has only the latest part of the history (a shallow clone), and {n} of the removed or rewritten lines may be "
        "older: whether the change undoes a recent fix there was not checked. `git fetch --unshallow` brings the missing commits"
    )


def rewritten_lines(ctx: Context) -> Iterator[tuple[str, Node, list[int]]]:
    """(symbol id, its base node, the lines of it this change removes) for the modified and removed non-test
    functions and methods, the most called first."""
    for sid in _rewritten_ids(ctx):
        node = ctx.bix.symbols[sid]
        if is_test_path(node.file_path):
            continue
        a, b = span(node)
        lines = sorted(ln for ln in ctx.removed_by_file.get(node.file_path, ()) if a <= ln <= b)
        if lines:
            yield sid, node, lines


def _rewritten_ids(ctx: Context) -> list[str]:
    """Modified functions and methods (a class changes whenever one of them does) and removed symbols that did not
    move or get renamed, the most called first."""
    sids = [s for s in ctx.modified_ids if ctx.hix.symbols[s].kind != NodeKind.CLASS]
    sids += [s for s in ctx.removed_ids if s not in ctx.moved and s not in ctx.renamed]
    return sorted(sids, key=lambda s: (-len(ctx.bix.callers(s)), s))


def _only_reformats(repo: Path, ctx: Context) -> bool:
    """Every commit of the change only reformats (the why layer's reading of a subject); never for uncommitted work."""
    if ctx.head.repo is None:
        return False
    subjects = str(git(repo, "log", "--format=%s", f"{ctx.base.sha}..{ctx.head.sha}", check=False)).splitlines()
    return bool(subjects) and all(is_mechanical(s) for s in subjects)


def _commit_time(repo: Path, sha: str) -> float:
    return float(str(git(repo, "show", "-s", "--format=%ct", sha)).strip())


def _anchor(ctx: Context, node: Node, lines: list[int]) -> tuple[str, int, str]:
    """Where the comment goes: the first line that replaced the removed ones (head side), else, for a pure deletion,
    the head line next to the gap, else (the file is gone) the removed line itself."""
    fd = ctx.diff.by_old().get(node.file_path)
    hunk = fd.hunk_for_old(lines[0]) if fd is not None else None
    if fd is None or fd.new_path is None or hunk is None:
        return node.file_path, lines[0], "LEFT"
    return fd.new_path, min(hunk.added) if hunk.added else max(hunk.new_start, 1), "RIGHT"


def _fix_tests(repo: Path, sha: str) -> list[str]:
    """The test files the fix commit added or changed: the tests that pin what it fixed."""
    out = str(git(repo, "show", "--format=", "--name-only", "--no-renames", sha, check=False))
    return [p for p in out.splitlines() if p and is_test_path(p)]


def _message(r: Reason, fix_tests: list[str]) -> str:
    stated = f"Its message says: \u201c{r.stated[0]}\u201d " if r.stated else ""
    tests = f"; the fix's tests are {', '.join(fix_tests[:3])}." if fix_tests else "."
    return f"{stated}A fix that is undone re-opens its bug. Check that the new code still does what the fix made it do{tests}"


def _finding(ctx: Context, sid: str, node: Node, r: Reason, age_days: float) -> Finding:
    repo = ctx.base.repo
    assert repo is not None  # checked by the caller
    path, line, side = _anchor(ctx, node, r.lines)
    ref = f" (#{', #'.join(r.refs)})" if r.refs else ""
    days = max(0, round(age_days))
    fix_tests = _fix_tests(repo, r.sha)
    return Finding(
        rule=RULE,
        severity="warning",
        confidence=0.6,
        title=f'`{qual_of(sid)}`: this change rewrites lines a fix wrote {days} days ago, {r.sha[:8]} "{r.subject[:80]}"{ref}',
        message=_message(r, fix_tests),
        path=path,
        line=line,
        side=side,
        symbol=sid,
        evidence=[
            Evidence(
                node.file_path,
                ln,
                "removed line, written by the fix",
                ctx.base.line(node.file_path, ln).strip()[:160],
                "LEFT",
                r.blame_fact,
                True,
            )
            for ln in r.lines[:3]
        ],
        suggestion="Run the fix's tests, or say in the description why the fix no longer applies.",
        facts={
            "commit": r.sha,
            "subject": r.subject,
            "age_days": days,
            "refs": r.refs,
            "reasons": r.stated,
            "past_formatting": r.past,
            "fix_tests": fix_tests,
            "callers": len(ctx.bix.callers(sid)),
        },
    )
