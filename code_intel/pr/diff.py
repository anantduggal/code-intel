"""Read a git diff at hunk level and map it onto graph symbols.

``detect_changes`` maps a changed *file* to every symbol in it. A review wants the symbols whose lines changed:
a one-line fix in a 40-function module touches one function, not 40. This module parses ``git diff -U0`` into
per-file line ranges (new side) and returns the innermost Function / Method / Class each range overlaps.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any

from code_intel.gitref import why_git_failed

_GIT_LINE = re.compile(r"^diff --git a/(.*) b/(.*)$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
# A definition on a removed line: Python def/class, JS/TS function/class, Go func (with or without a receiver).
_DEF = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:def|class|function\*?|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_$][\w$]*)"
)
_SYMBOL_KINDS = ("Function", "Method", "Class")


class DiffError(RuntimeError):
    """git could not produce the diff (bad ref, not a repository)."""


@dataclass
class FileDiff:
    path: str  # new path ("" when the file was deleted)
    old_path: str  # old path ("" when the file was added)
    status: str  # added | deleted | modified | renamed
    ranges: list[tuple[int, int]] = field(default_factory=list)  # changed line spans on the new side, inclusive
    old_ranges: list[tuple[int, int]] = field(default_factory=list)  # removed line spans on the old side
    added_lines: int = 0
    removed_lines: int = 0
    removed_idents: set[str] = field(default_factory=set)  # identifiers on removed lines (was this name here before?)
    removed_defs: list[tuple[str, int]] = field(default_factory=list)  # (name, old line) of definitions on removed lines
    added_defs: set[str] = field(default_factory=set)  # names defined on added lines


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
        "git", "-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff", "-M",
        *git_diff_args(spec), "--",
    ]
    try:
        proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=60, check=False)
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
    old_line: int | None = None  # the old-side number of the next removed line; None until the file's first hunk
    for line in text.splitlines():
        if line.startswith("diff --git "):
            files.append(_file_from(line))
            old_line = None
        elif not files:
            continue
        elif old_line is not None and line.startswith(("-", "+")):
            old_line = _read_hunk_line(files[-1], line, old_line)
        elif line.startswith("@@") and (hunk := _HUNK.match(line)):
            old_line = _start_hunk(files[-1], hunk)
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


def _read_hunk_line(cur: FileDiff, line: str, old_line: int) -> int:
    """Note the definition on a removed or added line, and the names on a removed line.

    Returns the old-side number of the next removed line.
    """
    code = line[1:]
    defined = _DEF.match(code)
    if line[0] == "+":
        if defined:
            cur.added_defs.add(defined.group(1))
        return old_line
    cur.removed_idents.update(_IDENT.findall(code))
    if defined:
        cur.removed_defs.append((defined.group(1), old_line))
    return old_line + 1


def _start_hunk(cur: FileDiff, hunk: re.Match[str]) -> int:
    """Count and record a hunk's line spans from its ``@@ -a,b +c,d @@`` header.

    A missing length is 1. A pure deletion (``+c,0``) has no new lines, but the code around line ``c`` changed, so
    ``(c, c)`` is recorded, unless the deletion is at the top of the file (``c`` is 0). Returns ``a``: the old-side
    number of the hunk's first removed line (for a pure insertion, the line before it; nothing is counted from it).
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
        cur.ranges.append((new_start, new_start))
    return old_start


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


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """The inclusive spans ``a`` and ``b`` share a line."""
    return a[0] <= b[1] and b[0] <= a[1]


def symbols_in_files(adapter: Any, paths: list[str]) -> list[dict[str, Any]]:
    """Function / Method / Class nodes defined in ``paths``, with their line spans."""
    if not paths:
        return []
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path IN $files AND n.kind IN $kinds "
        "RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.is_test "
        "ORDER BY n.file_path, n.start_line",
        {"files": paths, "kinds": list(_SYMBOL_KINDS)},
    )
    return [
        {"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4], "end_line": r[5],
         "is_test": bool(r[6])}
        for r in rows
    ]


def map_hunks_to_symbols(adapter: Any, diffs: list[FileDiff]) -> list[dict[str, Any]]:
    """The symbols whose lines a diff touches, innermost only: a changed method, not also its class.

    Each result carries ``change`` and ``lines_changed`` (how many changed lines fall inside it). ``change`` is
    ``added`` for a symbol in a new file, or one whose every line is changed and whose name is on no removed line
    (so a rewritten function stays ``modified``); else ``modified``. A whole new file yields all its symbols. "Changed"
    includes the line a pure deletion follows (see :func:`_start_hunk`), so an unchanged one-line function just before
    deleted lines is ``added``.
    """
    live = [d for d in diffs if d.path and d.status != "deleted"]
    by_file: dict[str, list[dict[str, Any]]] = {}
    for sym in symbols_in_files(adapter, sorted({d.path for d in live})):
        by_file.setdefault(sym["file_path"], []).append(sym)
    out: list[dict[str, Any]] = []
    for d in live:
        symbols = by_file.get(d.path, [])
        out.extend(_all_added(symbols) if d.status == "added" else _touched(d, symbols))
    return out


def _last_line(sym: dict[str, Any]) -> int:
    """A symbol's last line; one with no recorded end is taken to be one line long."""
    return sym["end_line"] or sym["start_line"]


def _all_added(symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A new file: each of its symbols is added, and every line of it changed."""
    return [{**s, "change": "added", "lines_changed": _last_line(s) - s["start_line"] + 1} for s in symbols]


def _touched(d: FileDiff, symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The innermost symbols a modified file's changed ranges overlap, in line order, with their changed lines."""
    if not d.ranges:  # a rename, a mode change, a binary file: nothing to map
        return []
    covered = {ln for lo, hi in d.ranges for ln in range(lo, hi + 1)}
    spans = _spans(symbols)  # once per file, not once per range
    hits: dict[str, dict[str, Any]] = {}
    for rng in d.ranges:
        over = [s for s, span in spans if _overlaps(rng, span)]
        for s in _innermost(over):
            lines = max(0, min(rng[1], _last_line(s)) - max(rng[0], s["start_line"]) + 1)
            entry = hits.get(s["id"])
            if entry is None:
                entry = hits[s["id"]] = {**s, "change": _change_kind(s, d, covered), "lines_changed": 0}
            entry["lines_changed"] += lines
    return sorted(hits.values(), key=lambda s: s["start_line"])


def _spans(symbols: list[dict[str, Any]]) -> list[tuple[dict[str, Any], tuple[int, int]]]:
    """Each symbol that has a start line, with its span (start, last line). One without a start is never mapped."""
    return [(s, (s["start_line"], _last_line(s))) for s in symbols if s["start_line"] is not None]


def _innermost(over: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop each symbol that contains another one in ``over``: a changed method is listed, not also its class.

    Precisely: ``s`` is dropped when another ``o`` starts no earlier and ends no later, with a different
    (start, end). Here a missing end counts as 0, unlike :func:`_last_line`, as it always has: so a class is dropped
    for a symbol inside it that has no end, two symbols with an equal span both stay, and (5, None) and (5, 0) drop
    each other.
    """
    return [
        s for s in over
        if not any(o is not s and s["start_line"] <= o["start_line"] and (o["end_line"] or 0) <= (s["end_line"] or 0)
                   and (o["start_line"], o["end_line"]) != (s["start_line"], s["end_line"]) for o in over)
    ]


def _change_kind(sym: dict[str, Any], d: FileDiff, covered: set[int]) -> str:
    """``added`` when every line of the symbol changed and its name is on no removed line, else ``modified``.

    A rewritten function keeps its name on a removed line (its old ``def``), so it stays ``modified``.
    """
    span = range(sym["start_line"], _last_line(sym) + 1)
    new = sym["name"] not in d.removed_idents and all(ln in covered for ln in span)
    return "added" if new else "modified"


def line_in_diff(diffs: list[FileDiff], file_path: str, line: int | None) -> bool:
    """True if ``file_path:line`` sits in a changed range of the diff (or in a new file)."""
    for d in diffs:
        if d.path != file_path:
            continue
        if d.status == "added":
            return True
        if line is None:
            return False
        return any(lo <= line <= hi for lo, hi in d.ranges)
    return False


def removed_definitions(adapter: Any, diffs: list[FileDiff]) -> list[dict[str, Any]]:
    """Definitions the diff deletes that the new graph no longer has anywhere, with the files that still name them.

    The new-side graph has no node for a deleted function, so its callers have no edge to follow. Instead: a name
    defined on a removed line, not defined again on an added line of the same file and defined nowhere in the graph,
    is removed; a file whose
    code still reads that name (the parser's ``name_reads``) probably breaks. A rename shows as removed + added.
    """
    cands = _removed_names(diffs)
    if not cands:
        return []
    names = sorted(cands)
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.name IN $names AND n.kind IN ['Function', 'Method', 'Class'] RETURN DISTINCT n.name",
        {"names": names},
    )
    still_defined = {r[0] for r in rows}
    gone = [cands[n] for n in names if n not in still_defined]
    if not gone:
        return []
    refs = name_references(adapter, [g["name"] for g in gone])
    for g in gone:
        g["referenced_by"] = [r for r in refs.get(g["name"], []) if r["file_path"] != g["file_path"]]
    return sorted(gone, key=lambda g: (-len(g["referenced_by"]), g["file_path"], g["old_line"]))


def _removed_names(diffs: list[FileDiff]) -> dict[str, dict[str, Any]]:
    """Each name defined on a removed line and not defined again by the same file's added lines, where it first was.

    Dunder names (``__init__``, ``__eq__``) are left out: the check goes by name, and many classes share a dunder
    name, so it cannot tell which one went.
    """
    cands: dict[str, dict[str, Any]] = {}
    for d in diffs:
        for name, old_line in d.removed_defs:
            if name not in d.added_defs and not (name.startswith("__") and name.endswith("__")):
                cands.setdefault(name, {"name": name, "file_path": d.old_path or d.path, "old_line": old_line})
    return cands


def name_references(adapter: Any, names: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Files whose code reads each name, with the lines (from File-node ``name_reads`` metadata)."""
    out: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
    for name in names:
        rows = adapter.query(
            "MATCH (f:CodeNode) WHERE f.kind = 'File' AND f.metadata CONTAINS $needle RETURN f.file_path, f.metadata",
            {"needle": f'"{name}": ['},
        )
        for fp, meta in rows:
            try:
                lines = (json.loads(meta) if meta else {}).get("name_reads", {}).get(name)
            except (TypeError, ValueError):
                lines = None
            if lines:
                out[name].append({"file_path": fp, "lines": sorted(lines)[:5]})
    return out
