"""``readds-fixed-code``: a change brings back code that an earlier bug fix removed.

The reverse of ``undoes-recent-fix`` (:mod:`code_intel.qa.history`): there a change removes what a fix wrote; here it
re-adds what a fix took out, so the fixed bug can come back ("code added, removed by a fix, re-added now = a
regression"). For each distinctive line the change adds that its file does not hold at the base, ``git log -S`` at the
base finds the last commit of that file that changed how often the text occurs. When that commit removed the text
and is a code fix (the test ``undoes-recent-fix`` uses; a revert is not a fix, even of one), the finding cites the
fix and the tests it changed. One finding per fix and file.

Only the base's history is read, so no later commit can leak in. The check is bounded and never fails a review: at
most ``MAX_SEARCHES`` lines (modified files first, each text once), each git call at most ``SEARCH_TIMEOUT`` seconds; a
git error, a timeout or an over-long line skips that line. The clock never cuts the searches short: only a hard
safety guard (``GUARD_SECONDS``) does, and it says so in the log.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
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
MAX_WORKERS = 4  # cap simultaneous git walks even on a wide machine
MAX_FINDINGS = 3
LINES_PER_HUNK = 2  # the most distinctive lines of each added hunk
MIN_CHARS = 16  # shorter lines (`return None`, `else:`) recur everywhere and tell no history apart
MAX_CHARS = 240  # longer lines are data or minified code, and a search argument has a size limit
SEARCH_TIMEOUT = 10.0  # one git call
GUARD_SECONDS = 300.0  # a hard safety only, never a budget (MAX_SEARCHES is): past it no git call starts, logged

_NOT_SOURCE = frozenset(
    {".md", ".rst", ".txt", ".lock", ".sum", ".css", ".scss", ".sass", ".less", ".svg", ".png", ".jpg", ".jpeg",
     ".gif", ".ico", ".pdf", ".bin", ".so", ".dll", ".exe", ".zip", ".gz", ".tar", ".whl", ".jar", ".class", ".pyc",
     ".mo", ".woff", ".woff2", ".ttf", ".db", ".sqlite", ".pt", ".pth", ".onnx", ".pkl", ".npy", ".npz", ".parquet"}
)  # fmt: skip
_LOCK_FILES = frozenset(
    {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "go.sum", "cargo.lock", "poetry.lock",
     "uv.lock", "pipfile.lock", "composer.lock", "gemfile.lock"}
)  # fmt: skip
_COMMENT = re.compile(r"^(#|//|/\*|\*|--)")
_WORDS = re.compile(r"[A-Za-z_]\w*")
_REF = re.compile(r"#(\d+)\b")
_REVERT = re.compile(r"^\s*revert\b", re.IGNORECASE)
_GIT_ERRORS = (subprocess.TimeoutExpired, OSError, ValueError, RuntimeError)  # timeout, argument too long, an embedded NUL


@dataclass
class _Fix:
    sha: str
    subject: str
    time: float
    path: str  # the head file the change re-adds the removed text to
    readded: list[tuple[int, str]] = field(default_factory=list)  # (head line, text) this change brings back


def check_readds_fixed_code(ctx: Context) -> list[Finding]:
    """Findings for the lines this change adds that an earlier code fix removed from the same file."""
    repo = ctx.base.repo
    if repo is None:
        return []  # a folder snapshot without git: no history to read
    fixes: dict[tuple[str, str], _Fix] = {}
    deadline = time.monotonic() + GUARD_SECONDS
    candidates = _candidates(ctx)[:MAX_SEARCHES]
    matches = _search(repo, ctx.base.sha, candidates, deadline)
    for (new_path, _, line, text), found in zip(candidates, matches, strict=True):
        if found is not None:
            fix = fixes.setdefault((found.sha, new_path), _Fix(found.sha, found.subject, found.time, new_path))
            fix.readded.append((line, text))
    if not fixes:
        return []
    now = time.time() if ctx.head.repo is None else _commit_time(repo, ctx.head.sha, deadline)
    ranked = sorted(fixes.values(), key=lambda f: (-len(f.readded), -f.time))
    return [_finding(ctx, repo, f, now, deadline) for f in ranked[:MAX_FINDINGS]]


def _candidates(ctx: Context) -> list[tuple[str, str, int, str]]:
    """(head path, base path, head line, stripped text) of the distinctive added lines the file does not hold at the
    base, at most LINES_PER_HUNK per hunk of two or more non-blank lines, each text once: files that existed first
    (a new file has no history to search), longest lines first."""
    found: dict[str, tuple[bool, str, str, int]] = {}
    for fd in ctx.diff.files:
        if fd.new_path is None or not _source(fd.new_path):
            continue
        old_path = fd.old_path
        at_base = _lazy_lines(ctx, old_path)
        for hunk in fd.hunks:
            for ln, t in _hunk_lines(hunk.added, at_base):
                found.setdefault(t, (old_path is None, fd.new_path, old_path or fd.new_path, ln))
    ranked = sorted(found.items(), key=lambda kv: (kv[1][0], -len(kv[0])))
    return [(new, old, ln, t) for t, (_new_file, new, old, ln) in ranked]


def _source(path: str) -> bool:
    """Code or configuration outside the tests: not docs, style sheets, lock files, images or other binaries."""
    p = PurePosixPath(path)
    return not is_test_path(path) and p.suffix.lower() not in _NOT_SOURCE and p.name.lower() not in _LOCK_FILES


def _lazy_lines(ctx: Context, old_path: str | None) -> Callable[[], set[str]]:
    """The stripped lines of a base file, read once and only when a hunk needs them (most files never do)."""
    cache: list[set[str]] = []

    def get() -> set[str]:
        if not cache:
            cache.append({line.strip() for line in ctx.base.lines(old_path)} if old_path else set())
        return cache[0]

    return get


def _hunk_lines(added: dict[int, str], at_base: Callable[[], set[str]]) -> list[tuple[int, str]]:
    """The LINES_PER_HUNK longest distinctive lines of a hunk of two or more non-blank added lines that the file
    does not hold at the base."""
    lines = [(ln, t.strip()) for ln, t in sorted(added.items()) if t.strip()]
    keep = [(ln, t) for ln, t in lines if _distinctive(t)] if len(lines) >= 2 else []
    keep = [(ln, t) for ln, t in keep if t not in at_base()] if keep else []
    return sorted(keep, key=lambda lt: -len(lt[1]))[:LINES_PER_HUNK]


def _distinctive(text: str) -> bool:
    """A line a pickaxe can find again: of a usable length, not a comment, holding a name."""
    usable = MIN_CHARS <= len(text) <= MAX_CHARS and "\x00" not in text
    return usable and not _COMMENT.match(text) and bool(_WORDS.search(text))


def _search(repo: Path, base: str, candidates: list[tuple[str, str, int, str]], deadline: float) -> list[_Fix | None]:
    """Search independently, retaining candidate order for evidence, anchors and ties."""

    def lookup(candidate: tuple[str, str, int, str]) -> _Fix | None:
        _, path, _, text = candidate
        return _fix_that_removed(repo, base, path, text, deadline)  # each git call gets SEARCH_TIMEOUT of its own

    if len(candidates) < 2:
        return [lookup(c) for c in candidates]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        return list(pool.map(lookup, candidates))


def _fix_that_removed(repo: Path, base: str, path: str, text: str, deadline: float) -> _Fix | None:
    """The last commit at *base* that changed how often *text* occurs in *path*, when it removed the text and is a
    code fix; None otherwise, and on any git error."""
    out = _git_text(repo, deadline, "--literal-pathspecs", "log", f"-S{text}", "--format=%H%x1f%ct%x1f%s", "-n", "1", base, "--", path)
    parts = out.strip().split("\x1f", 2)
    if len(parts) != 3:
        return None
    sha, ct, subject = parts
    if not _is_fix(subject):
        return None
    before = _count(repo, f"{sha}^", path, text, deadline)
    if not before:
        return None
    after = _count(repo, sha, path, text, deadline)
    if after is None or before <= after:
        return None
    return _Fix(sha, subject, float(ct), path)


def _is_fix(subject: str) -> bool:
    """A code fix, by the test ``undoes-recent-fix`` uses; a revert is not one, even of a fix."""
    if _REVERT.match(subject):
        return False
    return is_code_fix(Reason("", subject, _REF.findall(subject), [], mechanical=is_mechanical(subject)))


def _read(repo: Path, deadline: float, *args: str) -> bytes | None:
    """Each git call gets only the remaining allowance. Do not start work after expiry; a call the clock stops is
    logged, as one never started is."""
    remaining = min(SEARCH_TIMEOUT, deadline - time.monotonic())
    if remaining <= 0:
        logging.getLogger(__name__).warning(
            "fix history: past its deadline, a git call was not started (%s)", args[-1][:80] if args else ""
        )
        return None
    try:
        out = git(repo, *args, binary=True, timeout=remaining)
    except subprocess.TimeoutExpired:  # stopped by the clock (the guard's remainder or its own timeout): said, never silent
        logging.getLogger(__name__).warning(
            "fix history: past its deadline, a git call was stopped after %.0f s (%s)", remaining, args[-1][:80] if args else ""
        )
        return None
    except _GIT_ERRORS:
        return None
    return out if isinstance(out, bytes) else None


def _count(repo: Path, rev: str, path: str, text: str, deadline: float = float("inf")) -> int | None:
    """Only a confirmed missing path counts as zero when its blob could not be read."""
    blob = _read(repo, deadline, "show", f"{rev}:{path}")
    if blob is not None:
        return blob.count(text.encode())
    entry = _read(repo, deadline, "--literal-pathspecs", "ls-tree", "-z", rev, "--", path)
    return 0 if entry == b"" else None


def _git_text(repo: Path, deadline: float, *args: str) -> str:
    return (_read(repo, deadline, *args) or b"").decode("utf-8", errors="replace")


def _commit_time(repo: Path, sha: str, deadline: float) -> float:
    """The commit's date; now, when git cannot say."""
    out = _git_text(repo, deadline, "show", "-s", "--format=%ct", sha).strip()
    return float(out) if out.isdigit() else time.time()


def _fix_tests(repo: Path, sha: str, deadline: float) -> list[str]:
    """The test files the fix commit added or changed: the tests that pin what it fixed."""
    out = _git_text(repo, deadline, "show", "--format=", "--name-only", "--no-renames", sha)
    return [p for p in out.splitlines() if p and is_test_path(p)]


def _finding(ctx: Context, repo: Path, fix: _Fix, now: float, deadline: float) -> Finding:
    days = max(0, round((now - fix.time) / 86400))
    refs = _REF.findall(fix.subject)
    tests = _fix_tests(repo, fix.sha, deadline)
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
