"""Read a git diff at hunk level, and find in the graph what it touches.

``detect_changes`` maps a changed *file* to every symbol in it. A review wants the symbols whose lines changed:
a one-line fix in a 40-function module touches one function, not 40. This module parses ``git diff -U0`` into
per-file line ranges; :mod:`code_intel.review.touched` says which symbols those lines are in, on both sides.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import SCOPE_KINDS
from code_intel.db import among, by_place
from code_intel.git_settings import without_writing
from code_intel.gitref import why_git_failed
from code_intel.review.snapshot import PLAIN_GIT
from code_intel.review.touched import TouchedSymbol

_GIT_LINE = re.compile(r"^diff --git a/(.*) b/(.*)$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class DiffError(RuntimeError):
    """git could not produce the diff (bad ref, not a repository)."""


@dataclass
class FileDiff:
    path: str  # new path ("" when the file was deleted)
    old_path: str  # old path ("" when the file was added)
    status: str  # added | deleted | modified | renamed
    ranges: list[tuple[int, int]] = field(default_factory=list)  # added line spans on the new side, inclusive
    deletions: list[int] = field(default_factory=list)  # new-side lines that a pure deletion follows
    old_ranges: list[tuple[int, int]] = field(default_factory=list)  # removed line spans on the old side
    added_lines: int = 0
    removed_lines: int = 0


def git_diff_args(spec: str | None) -> list[str]:
    """Arguments for ``git diff`` from what a person types.

    ``None``: the working tree against HEAD. ``A..B``: A against B. ``A...B``: the merge base of A and B against B
    (what a pull request shows). A single ref: the working tree against it.
    """
    return [spec or "HEAD"]


def run_git_diff(repo: str, spec: str | None) -> str:
    """``git diff -U0`` for ``spec`` in ``repo``: no context lines, so a hunk is exactly the lines that changed.

    Renames are detected (``-M``), and non-ASCII paths are not escaped (``core.quotePath=false``); a path with a
    quote or a control character still is, and is read as written. :class:`DiffError` when git cannot run or fails.
    """
    cmd = [
        "git", "-c", "core.quotePath=false", "diff", *PLAIN_GIT["diff"], "-U0", "-M",
        *git_diff_args(spec), "--",
    ]
    try:
        with without_writing(repo) as env:
            proc = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiffError(f"git diff failed: {exc}") from exc
    if proc.returncode != 0:
        raise DiffError(why_git_failed(repo, proc.stderr) or f"git diff exited {proc.returncode}")
    return proc.stdout


def _strip_prefix(p: str) -> str:
    p = p.split("\t", 1)[0]
    if p == "/dev/null":
        return ""
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse ``git diff -U0`` output into one :class:`FileDiff` per file (binary files keep no ranges).

    From a file's first hunk to the next ``diff --git``, a line that starts with ``-`` or ``+`` is a removed or added
    line even when it looks like a header: there, "--- x" is a removed "-- x". (The hunk lengths are not used to find
    where a hunk ends.) A line matching ``@@ ... @@`` starts a hunk; any other line goes to :func:`_read_header`.

    Lines are split with ``str.splitlines``, which also splits on characters such as U+2028 inside a line of code.
    """
    files: list[FileDiff] = []
    in_hunk = False  # past the file's first hunk header
    for line in text.splitlines():
        if line.startswith("diff --git "):
            files.append(_file_from(line))
            in_hunk = False
        elif not files or (in_hunk and line.startswith(("-", "+"))):
            continue
        elif line.startswith("@@") and (hunk := _HUNK.match(line)):
            _start_hunk(files[-1], hunk)
            in_hunk = True
        else:
            _read_header(files[-1], line)
    for f in files:
        _drop_missing_side(f)
    return files


def _file_from(git_line: str) -> FileDiff:
    """The file a ``diff --git a/X b/Y`` line starts.

    X and Y are its paths until ``---``/``+++`` or ``rename`` lines say otherwise. A pure rename, a mode change or a
    binary file has no ``---``/``+++`` lines, so for those X and Y may be all there is.
    """
    paths = _GIT_LINE.match(git_line)
    if paths is None:
        return FileDiff(path="", old_path="", status="modified")
    return FileDiff(path=paths.group(2), old_path=paths.group(1), status="modified")


def _start_hunk(cur: FileDiff, hunk: re.Match[str]) -> None:
    """Count and record a hunk's line spans from its ``@@ -a,b +c,d @@`` header.

    A missing length is 1. A pure deletion (``+c,0``) has no new lines: line ``c``, which it follows, is recorded in
    ``deletions``, unless the deletion is at the top of the file (``c`` is 0).
    """
    old_from, old_count, new_from, new_count = hunk.groups()
    old_start, new_start = int(old_from), int(new_from)
    old_len = 1 if old_count is None else int(old_count)
    new_len = 1 if new_count is None else int(new_count)
    cur.added_lines += new_len
    cur.removed_lines += old_len
    if old_len:
        cur.old_ranges.append((old_start, old_start + old_len - 1))
    if new_len:
        cur.ranges.append((new_start, new_start + new_len - 1))
    elif new_start > 0:
        cur.deletions.append(new_start)


def _read_header(cur: FileDiff, line: str) -> None:
    """A file header line: the file's status or one of its paths.

    Every other line that is not inside a hunk also comes here and is ignored: an ``index`` or ``similarity`` line,
    git's "\\ No newline at end of file", a malformed ``@@`` line (which leaves the hunk state as it was).
    """
    if line.startswith("new file mode"):
        cur.status = "added"
    elif line.startswith("deleted file mode"):
        cur.status = "deleted"
    elif line.startswith("rename from "):
        cur.old_path, cur.status = line[len("rename from "):], "renamed"
    elif line.startswith("rename to "):
        cur.path = line[len("rename to "):]
    elif line.startswith("--- "):
        cur.old_path = _strip_prefix(line[4:])
    elif line.startswith("+++ "):
        cur.path = _strip_prefix(line[4:])


def _drop_missing_side(f: FileDiff) -> None:
    """An added file has no old path and a deleted file no new path, whatever its header lines said."""
    if f.status == "added":
        f.old_path = ""
    elif f.status == "deleted":
        f.path = ""


def read_diff(repo: str, spec: str | None) -> list[FileDiff]:
    """The diff ``spec`` names in ``repo`` (see :func:`git_diff_args`), parsed."""
    return parse_unified_diff(run_git_diff(repo, spec))


def symbols_in_files(adapter: Any, paths: list[str], kinds: Collection[str] = SCOPE_KINDS) -> list[dict[str, Any]]:
    """The nodes of these *kinds* defined in ``paths`` (as given: those that a diff can touch), with their line spans."""
    if not paths:
        return []
    rows = adapter.query(
        "SELECT id, name, kind, file_path, start_line, end_line, is_test FROM CodeNode "
        f"WHERE file_path {among('files')} AND kind {among('kinds')} ORDER BY {by_place()}",
        {"files": paths, "kinds": sorted(kinds)},
    )
    return [
        {"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4], "end_line": r[5],
         "is_test": bool(r[6])}
        for r in rows
    ]


def touched_in_graph(adapter: Any, touched: list[TouchedSymbol]) -> list[dict[str, Any]]:
    """The graph's rows of the symbols a diff touches, by file and line, each with its ``change`` and ``lines_changed``.

    A symbol the graph does not have is left out (a graph from before the change, a file the build excludes)."""
    by_id = {t.node.id: t for t in touched}
    rows = symbols_in_files(adapter, sorted({t.node.file_path for t in touched}))
    return [{**r, "change": by_id[r["id"]].change, "lines_changed": by_id[r["id"]].lines} for r in rows if r["id"] in by_id]


def line_in_diff(diffs: list[FileDiff], file_path: str, line: int | None) -> bool:
    """True if the diff added or rewrote ``file_path:line`` (or it is in a new file)."""
    for d in diffs:
        if d.path != file_path:
            continue
        if d.status == "added":
            return True
        if line is None:
            return False
        return any(lo <= line <= hi for lo, hi in d.ranges)
    return False
