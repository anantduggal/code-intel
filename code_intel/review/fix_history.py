"""``readds-fixed-code``: a change brings back code that an earlier bug fix removed.

The reverse of ``undoes-recent-fix`` (:mod:`code_intel.qa.history`): there a change removes what a fix wrote; here it
re-adds what a fix took out, so the fixed bug can come back ("code added, removed by a fix, re-added now = a
regression"). For each distinctive line the change adds that its file does not hold at the base, ``git log -S`` at the
base finds the last commit of that file that changed how often the text occurs. When that commit removed the text
and is a code fix (the test ``undoes-recent-fix`` uses), the finding cites the fix and the tests it added.

Only the base's history is read, so no later commit can leak in. The search is bounded: at most ``MAX_SEARCHES``
lines per review, each a pickaxe over one file's history.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_intel.advanced.why import is_mechanical
from code_intel.qa.history import is_code_fix
from code_intel.review.checks import Context, is_test_path
from code_intel.review.describe import Reason
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import git

RULE = "readds-fixed-code"
MAX_SEARCHES = 12  # pickaxe searches per review; each walks one file's history
MAX_FINDINGS = 3
LINES_PER_HUNK = 2  # the most distinctive lines of each added hunk
MIN_CHARS = 16  # shorter lines (`return None`, `else:`) recur everywhere and tell no history apart
SEARCH_TIMEOUT = 30.0

_NOT_SOURCE = frozenset({".md", ".rst", ".txt", ".lock", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf"})
_COMMENT = re.compile(r"^(#|//|/\*|\*|--)")
_WORDS = re.compile(r"[A-Za-z_]\w*")
_REF = re.compile(r"#(\d+)\b")


@dataclass
class _Fix:
    sha: str
    subject: str
    time: float
    path: str  # the file the fix removed the text from
    readded: list[tuple[int, str]] = field(default_factory=list)  # (head line, text) this change brings back


def check_readds_fixed_code(ctx: Context) -> list[Finding]:
    """Findings for the lines this change adds that an earlier code fix removed from the same file."""
    repo = ctx.base.repo
    if repo is None:
        return []  # a benchmark's folder snapshot: no history to read
    fixes: dict[str, _Fix] = {}
    for new_path, old_path, line, text in _candidates(ctx)[:MAX_SEARCHES]:
        found = _fix_that_removed(repo, ctx.base.sha, old_path, text)
        if found is not None:
            fix = fixes.setdefault(found.sha, found)
            fix.readded.append((line, text))
            fix.path = new_path
    now = time.time() if ctx.head.repo is None else _commit_time(repo, ctx.head.sha)
    ranked = sorted(fixes.values(), key=lambda f: (-len(f.readded), -f.time))
    return [_finding(ctx, repo, f, now) for f in ranked[:MAX_FINDINGS]]


def _candidates(ctx: Context) -> list[tuple[str, str, int, str]]:
    """(head path, base path, head line, stripped text) of the distinctive added lines, at most LINES_PER_HUNK per
    hunk of two or more non-blank lines, longest first: what a pickaxe can tell apart."""
    out: list[tuple[str, str, int, str]] = []
    for fd in ctx.diff.files:
        if fd.new_path is None or not _source(fd.new_path):
            continue
        base_text = "\n".join(ctx.base.lines(fd.old_path)) if fd.old_path else ""
        for hunk in fd.hunks:
            out += [(fd.new_path, fd.old_path or fd.new_path, ln, t) for ln, t in _hunk_lines(hunk.added, base_text)]
    return sorted(out, key=lambda c: -len(c[3]))


def _source(path: str) -> bool:
    """Code or configuration outside the tests: not docs, lock files or images."""
    return not is_test_path(path) and PurePosixPath(path).suffix.lower() not in _NOT_SOURCE


def _hunk_lines(added: dict[int, str], base_text: str) -> list[tuple[int, str]]:
    """The LINES_PER_HUNK longest distinctive lines of a hunk of two or more non-blank added lines that the file
    does not hold at the base."""
    lines = [(ln, t.strip()) for ln, t in sorted(added.items()) if t.strip()]
    if len(lines) < 2:
        return []
    keep = [(ln, t) for ln, t in lines if _distinctive(t) and t not in base_text]
    return sorted(keep, key=lambda lt: -len(lt[1]))[:LINES_PER_HUNK]


def _distinctive(text: str) -> bool:
    """Long enough, not a comment, and holding at least one name: a line a pickaxe can find again."""
    return len(text) >= MIN_CHARS and not _COMMENT.match(text) and bool(_WORDS.search(text))


def _fix_that_removed(repo: Path, base: str, path: str, text: str) -> _Fix | None:
    """The last commit at *base* that changed how often *text* occurs in *path*, when it removed the text and is a
    code fix; None otherwise."""
    out = _git_text(repo, "log", f"-S{text}", "--format=%H%x1f%ct%x1f%s", "-n", "1", base, "--", path).strip()
    if not out:
        return None
    sha, ct, subject = out.split("\x1f", 2)
    if _count(repo, f"{sha}^", path, text) <= _count(repo, sha, path, text):
        return None  # it added the text (or moved it): not a removal
    reason = Reason(sha, subject, _REF.findall(subject), [], mechanical=is_mechanical(subject))
    return _Fix(sha, subject, float(ct), path) if is_code_fix(reason) else None


def _count(repo: Path, rev: str, path: str, text: str) -> int:
    """How often *text* occurs in *path* at *rev*; 0 when the file is absent. Bytes, so a file that is not UTF-8
    cannot fail the review."""
    blob = git(repo, "show", f"{rev}:{path}", check=False, binary=True)
    return bytes(blob).count(text.encode()) if isinstance(blob, bytes) else 0


def _git_text(repo: Path, *args: str) -> str:
    """git's output as text, any bytes that are not UTF-8 replaced (a subject or a path may hold them); "" on error."""
    out = git(repo, *args, check=False, binary=True, timeout=SEARCH_TIMEOUT)
    return bytes(out).decode("utf-8", errors="replace") if isinstance(out, bytes) else ""


def _commit_time(repo: Path, sha: str) -> float:
    return float(str(git(repo, "show", "-s", "--format=%ct", sha)).strip())


def _fix_tests(repo: Path, sha: str) -> list[str]:
    """The test files the fix commit added or changed: the tests that pin what it fixed."""
    out = _git_text(repo, "show", "--format=", "--name-only", "--no-renames", sha)
    return [p for p in out.splitlines() if p and is_test_path(p)]


def _finding(ctx: Context, repo: Path, fix: _Fix, now: float) -> Finding:
    days = max(0, round((now - fix.time) / 86400))
    refs = _REF.findall(fix.subject)
    tests = _fix_tests(repo, fix.sha)
    line, _text = fix.readded[0]
    pinned = f"; the fix's tests are {', '.join(tests[:3])}." if tests else "."
    return Finding(
        rule=RULE,
        severity="warning",
        confidence=0.6,
        title=f'this change re-adds code that a fix removed {days} days ago, {fix.sha[:8]} "{fix.subject[:80]}"',
        message=f"Code a fix took out can bring its bug back. Check that the bug the fix names cannot recur{pinned}",
        path=fix.path,
        line=line,
        side="RIGHT",
        evidence=[
            Evidence(
                fix.path,
                ln,
                "added line, removed earlier by the fix",
                text[:160],
                "RIGHT",
                f"git log -S at base: {fix.sha[:8]} removed it",
                True,
            )
            for ln, text in fix.readded[:3]
        ],
        suggestion="Run the fix's tests, or say in the description why the removed code is safe again.",
        facts={
            "commit": fix.sha,
            "subject": fix.subject,
            "age_days": days,
            "refs": refs,
            "fix_tests": tests,
            "readded_lines": [ln for ln, _t in fix.readded],
        },
    )
