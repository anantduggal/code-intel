"""Read a git diff at hunk level and map it onto graph symbols.

``detect_changes`` maps a changed *file* to every symbol in it. A review wants the symbols whose lines changed:
a one-line fix in a 40-function module touches one function, not 40. This module parses ``git diff -U0`` into
per-file line ranges (new side) and returns the innermost Function / Method / Class each range overlaps.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from typing import Any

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
    if not spec:
        return ["HEAD"]
    return [spec]


def run_git_diff(repo: str, spec: str | None) -> str:
    cmd = [
        "git", "-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff", "-M",
        *git_diff_args(spec), "--",
    ]
    try:
        proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiffError(f"git diff failed: {exc}") from exc
    if proc.returncode != 0:
        raise DiffError(proc.stderr.strip() or f"git diff exited {proc.returncode}")
    return proc.stdout


def _strip_prefix(p: str) -> str:
    p = p.split("\t", 1)[0]
    if p == "/dev/null":
        return ""
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse ``git diff -U0`` output into one :class:`FileDiff` per file (binary files keep no ranges)."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    in_hunk = False  # ---/+++ are headers only before a file's first hunk; inside one, "--- x" is a removed "-- x"
    old_line = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            cur = FileDiff(path="", old_path="", status="modified")
            files.append(cur)
            # Fallback paths for diffs with no ---/+++ lines (pure renames, mode changes, binary files).
            m = re.match(r"^diff --git a/(.*) b/(.*)$", line)
            if m:
                cur.old_path, cur.path = m.group(1), m.group(2)
            continue
        if cur is None:
            continue
        if in_hunk:
            if line.startswith("-"):
                cur.removed_idents.update(_IDENT.findall(line[1:]))
                m = _DEF.match(line[1:])
                if m:
                    cur.removed_defs.append((m.group(1), old_line))
                old_line += 1
                continue
            if line.startswith("+"):
                m = _DEF.match(line[1:])
                if m:
                    cur.added_defs.add(m.group(1))
                continue
            if line.startswith("\\"):
                continue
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
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            if not m:
                continue
            in_hunk = True
            old_start, old_len = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            old_line = old_start
            new_start, new_len = int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1)
            cur.added_lines += new_len
            cur.removed_lines += old_len
            if old_len:
                cur.old_ranges.append((old_start, old_start + old_len - 1))
            if new_len:
                cur.ranges.append((new_start, new_start + new_len - 1))
            elif new_start > 0:
                # Pure deletion: lines went away after new_start; the code around that point changed.
                cur.ranges.append((new_start, new_start))
    for f in files:
        if f.status == "added":
            f.old_path = ""
        elif f.status == "deleted":
            f.path = ""
    return files


def read_diff(repo: str, spec: str | None) -> list[FileDiff]:
    return parse_unified_diff(run_git_diff(repo, spec))


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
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
    """The symbols whose lines a diff touches, innermost first: a changed method, not also its class.

    Each result carries ``change`` and ``lines_changed`` (how many changed lines fall inside it). ``change`` is
    ``added`` for a symbol in a new file, or one whose every line is changed and whose name is on no removed line
    (so a rewritten function stays ``modified``); else ``modified``. A whole new file yields all its symbols.
    """
    live = [d for d in diffs if d.path and d.status != "deleted"]
    by_file: dict[str, list[dict[str, Any]]] = {}
    for sym in symbols_in_files(adapter, sorted({d.path for d in live})):
        by_file.setdefault(sym["file_path"], []).append(sym)

    out: list[dict[str, Any]] = []
    for d in live:
        syms = by_file.get(d.path, [])
        if d.status == "added":
            for s in syms:
                out.append({**s, "change": "added", "lines_changed": (s["end_line"] or s["start_line"]) - s["start_line"] + 1})
            continue
        hits: dict[str, dict[str, Any]] = {}
        covered = {ln for lo, hi in d.ranges for ln in range(lo, hi + 1)} if d.ranges else set()
        for rng in d.ranges:
            over = [s for s in syms if s["start_line"] is not None and _overlaps(rng, (s["start_line"], s["end_line"] or s["start_line"]))]
            # Innermost: drop a symbol that contains another symbol overlapping the same range.
            inner = [
                s for s in over
                if not any(o is not s and s["start_line"] <= o["start_line"] and (o["end_line"] or 0) <= (s["end_line"] or 0)
                           and (o["start_line"], o["end_line"]) != (s["start_line"], s["end_line"]) for o in over)
            ]
            for s in inner:
                lo, hi = max(rng[0], s["start_line"]), min(rng[1], s["end_line"] or s["start_line"])
                entry = hits.get(s["id"])
                if entry is None:
                    # New: every line of it is changed and its name is on no removed line.
                    span = range(s["start_line"], (s["end_line"] or s["start_line"]) + 1)
                    new = s["name"] not in d.removed_idents and all(ln in covered for ln in span)
                    entry = hits[s["id"]] = {**s, "change": "added" if new else "modified", "lines_changed": 0}
                entry["lines_changed"] += max(0, hi - lo + 1)
        out.extend(sorted(hits.values(), key=lambda s: s["start_line"]))
    return out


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
    defined on a removed line, not re-added by the diff and defined nowhere in the graph, is removed; a file whose
    code still reads that name (the parser's ``name_reads``) probably breaks. A rename shows as removed + added.
    """
    cands: dict[str, dict[str, Any]] = {}
    for d in diffs:
        for name, old_line in d.removed_defs:
            if name in d.added_defs or (name.startswith("__") and name.endswith("__")):
                continue
            cands.setdefault(name, {"name": name, "file_path": d.old_path or d.path, "old_line": old_line})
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


def name_references(adapter: Any, names: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Files whose code reads each name, with the lines (from File-node ``name_reads`` metadata)."""
    import json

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
