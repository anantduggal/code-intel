"""``readds-fixed-code``: a change brings back code that an earlier bug fix removed.

The reverse of ``undoes-recent-fix`` (:mod:`code_intel.qa.history`): there a change removes what a fix wrote; here it
re-adds what a fix took out at the same location. Patch history finds candidates even when a fix moved a statement
without changing its count. A finding needs the inverse of the old edit at the position carried forward from the
fixed revision. One finding per fix and file.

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
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath

from code_intel.advanced.why import is_mechanical
from code_intel.qa.history import is_code_fix
from code_intel.review.checks import Context, is_test_path
from code_intel.review.describe import Reason
from code_intel.review.latency import in_order
from code_intel.review.linemap import FileDiff, parse_unified
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import git
from code_intel.review.sources import as_lines
from code_intel.review.whole import LOCK_FILES
from pipeline.languages.grammars import syntax_tree
from pipeline.source import source_utf8

RULE = "readds-fixed-code"
MAX_SEARCHES = 12  # pickaxe searches per review; each walks one file's history
MAX_WORKERS = 4  # cap simultaneous git walks even on a wide machine
MAX_FINDINGS = 3
LINES_PER_HUNK = 2  # the most distinctive lines of each added hunk
MAX_CHARS = 240  # longer lines are data or minified code, and a search argument has a size limit
SEARCH_TIMEOUT = 10.0  # one git call
GUARD_SECONDS = 300.0  # a hard safety only, never a budget (MAX_SEARCHES is): past it no git call starts, logged

_NOT_SOURCE = frozenset(
    {".md", ".rst", ".txt", ".lock", ".sum", ".css", ".scss", ".sass", ".less", ".svg", ".png", ".jpg", ".jpeg",
     ".gif", ".ico", ".pdf", ".bin", ".so", ".dll", ".exe", ".zip", ".gz", ".tar", ".whl", ".jar", ".class", ".pyc",
     ".mo", ".woff", ".woff2", ".ttf", ".db", ".sqlite", ".pt", ".pth", ".onnx", ".pkl", ".npy", ".npz", ".parquet"}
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
    patch: FileDiff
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
    files = ctx.diff.by_new()
    verified: dict[tuple[str, str], set[int]] = {}
    for (new_path, old_path, _, text), history in zip(candidates, matches, strict=True):
        for found in history:
            key = found.sha, new_path
            if key not in verified:
                verified[key] = _restored_lines(ctx, repo, found, files[new_path], old_path, deadline)
            lines = verified[key]
            restored = [(line, ctx.head.line(new_path, line).strip()) for line in sorted(lines)]
            if any(line_text == text for _, line_text in restored):
                found.path = new_path
                found.readded = restored
                fixes.setdefault(key, found)
                break
    if not fixes:
        return []
    now = time.time() if ctx.head.repo is None else _commit_time(repo, ctx.head.sha, deadline)
    ranked = sorted(fixes.values(), key=lambda f: (-len(f.readded), -f.time))
    return [_finding(ctx, repo, f, now, deadline) for f in ranked[:MAX_FINDINGS]]


def _candidates(ctx: Context) -> list[tuple[str, str, int, str]]:
    """Search each added text once per file, in priority order and with a cap per hunk."""
    found: dict[tuple[str, str], tuple[bool, str, int]] = {}
    for fd in ctx.diff.files:
        if fd.new_path is None or not _source(fd.new_path):
            continue
        old_path = fd.old_path
        for hunk in fd.hunks:
            for ln, text in _hunk_lines(hunk.added):
                found.setdefault((fd.new_path, text), (old_path is None, old_path or fd.new_path, ln))
    ranked = sorted(found.items(), key=lambda item: (item[1][0], -len(item[0][1])))
    return [(new, old, ln, text) for (new, text), (_new_file, old, ln) in ranked]


def _source(path: str) -> bool:
    """Code or configuration outside the tests: not docs, style sheets, lock files, images or other binaries."""
    p = PurePosixPath(path)
    return not is_test_path(path) and p.suffix.lower() not in _NOT_SOURCE and p.name.lower() not in LOCK_FILES


def _hunk_lines(added: dict[int, str]) -> list[tuple[int, str]]:
    keep = [(line, text.strip()) for line, text in sorted(added.items()) if _distinctive(text.strip())]
    return sorted(keep, key=lambda lt: -len(lt[1]))[:LINES_PER_HUNK]


def _distinctive(text: str) -> bool:
    """A line a pickaxe can find again: of a usable length, not a comment, holding a name."""
    usable = len(text) <= MAX_CHARS and "\x00" not in text
    return usable and not _COMMENT.match(text) and bool(_WORDS.search(text))


def _search(repo: Path, base: str, candidates: list[tuple[str, str, int, str]], deadline: float) -> list[list[_Fix]]:
    """Search independently, retaining candidate order for evidence, anchors and ties."""

    def lookup(candidate: tuple[str, str, int, str]) -> list[_Fix]:
        _, path, _, text = candidate
        return _fix_that_removed(repo, base, path, text, deadline)  # each git call gets SEARCH_TIMEOUT of its own

    return in_order([partial(lookup, candidate) for candidate in candidates], MAX_WORKERS)


def _fix_that_removed(repo: Path, base: str, path: str, text: str, deadline: float) -> list[_Fix]:
    """Find literal removed lines in the recent patches that mention the added text."""
    pattern = "^[[:blank:]]*" + re.escape(text) + "[[:blank:]]*$"
    out = _git_text(
        repo,
        deadline,
        "--literal-pathspecs",
        "log",
        f"-G{pattern}",
        "--format=%x1e%H%x1f%ct%x1f%s",
        "--no-ext-diff",
        "--no-renames",
        "-U0",
        "-n",
        str(MAX_SEARCHES),
        base,
        "--",
        path,
    )
    fixes = []
    for entry in out.split("\x1e")[1:]:
        header, _, patch = entry.partition("\n")
        parts = header.split("\x1f", 2)
        if len(parts) != 3 or not parts[1].isdigit() or not _is_fix(parts[2]):
            continue
        sha, at, subject = parts
        for file in parse_unified(patch).files:
            if file.old_path == path and any(line.strip() == text for hunk in file.hunks for line in hunk.removed.values()):
                fixes.append(_Fix(sha, subject, float(at), path, file))
    return fixes


def _restored_lines(ctx: Context, repo: Path, fix: _Fix, change: FileDiff, path: str, deadline: float) -> set[int]:
    old = _read(repo, deadline, "show", f"{fix.sha}^:{path}")
    fixed = _read(repo, deadline, "show", f"{fix.sha}:{path}") if fix.patch.new_path else b""
    if old is None or fixed is None or change.new_path is None:
        return set()
    base_lines = ctx.base.lines(path) if change.old_path else []
    head_lines = ctx.head.lines(change.new_path)
    old_lines = as_lines(source_utf8(path, old).decode("utf-8", errors="replace"))
    if fix.patch.new_path is None:
        return change.added_lines if change.old_path is None and old_lines == head_lines else set()
    intervening = _read(repo, deadline, "--literal-pathspecs", "diff", "--no-ext-diff", "-U0", fix.sha, ctx.base.sha, "--", path)
    if intervening is None or change.old_path is None:
        return set()
    carried = parse_unified(intervening.decode("utf-8", errors="replace")).by_old().get(path)
    fixed_lines = as_lines(source_utf8(path, fixed).decode("utf-8", errors="replace"))
    restored = set[int]()
    for earlier in fix.patch.hunks:
        if not earlier.removed:
            continue
        first, last = _range(earlier.new_start, earlier.new_len)
        for proposed in change.hunks:
            if tuple(proposed.added.values()) != tuple(earlier.removed.values()) or tuple(proposed.removed.values()) != tuple(
                earlier.added.values()
            ):
                continue
            p_first, p_last = _range(proposed.old_start, proposed.old_len)
            if _carry(first - 1, carried, len(fixed_lines), len(base_lines)) != p_first - 1:
                continue
            if _carry(last, carried, len(fixed_lines), len(base_lines)) != p_last:
                continue
            o_first, o_last = _range(earlier.old_start, earlier.old_len)
            h_first, h_last = _range(proposed.new_start, proposed.new_len)
            if old_lines[o_first - 1 : o_last - 1] != head_lines[h_first - 1 : h_last - 1]:
                continue
            if _scope(path, old_lines, o_first) == _scope(change.new_path, head_lines, h_first):
                restored.update(proposed.added)
    return restored


def _range(start: int, length: int) -> tuple[int, int]:
    first = start if length else start + 1
    return first, first + length


def _carry(line: int, diff: FileDiff | None, old_size: int, new_size: int) -> int | None:
    if line == old_size + 1:
        return new_size + 1
    return diff.map_line(line) if diff is not None and line else line


def _scope(path: str, lines: list[str], line: int) -> tuple[tuple[str, bytes, bytes], ...]:
    tree = syntax_tree(path, "\n".join(lines).encode(), in_part=True)
    if tree is None:
        return ()  # Configuration without a grammar still has exact matching text and mapped boundaries.
    column = len(lines[line - 1].encode()) - len(lines[line - 1].lstrip().encode())
    place = tree.root_node.named_descendant_for_point_range((line - 1, column), (line - 1, column + 1))
    scope = []
    while place is not None:
        name = place.child_by_field_name("name")
        condition = place.child_by_field_name("condition")
        if name is not None or condition is not None or place.type in ("block", "statement_block", "else_clause", "finally_clause"):
            scope.append(
                (place.type, (name.text or b"") if name is not None else b"", (condition.text or b"") if condition is not None else b"")
            )
        place = place.parent
    return tuple(scope)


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
                f"{fix.sha[:8]} removed it at this position",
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
