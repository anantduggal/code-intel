"""Anchor each issue on the changed line that introduces it; keep where it bites in its text. Model-free.

A model often states a bug at the line where it BITES (a caller, a later use) rather than at the change that
introduces it. A reviewer reading the diff, and a judge that looks near the change, then miss it. This step moves an
issue whose line is off every changed hunk:
1. to the nearest changed line of the Python function that encloses its line, when that function changed;
2. else to the first changed line of the changed function it cites: its ``symbol``, or one function of the change named
   in its text (only when exactly one matches);
3. else it stays where it is.

A moved issue keeps the old place as ``bites_at`` and in its text ("bites at path:line"), and records ``anchored``
(``from`` and ``rule``). An issue already on a changed hunk, or on a line the change removed, stays. One general rule:
no case is keyed to a file, a name or a bug.

``python -m code_intel.review.anchor REPO BASE HEAD DRAFTS.json OUT.json`` re-places stored drafts (a ``findings`` or
``issues`` list, or a bare list, of objects with ``path`` and ``line``) and prints how many moved, by rule.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_intel.review.linemap import Diff, FileDiff, git_diff

#: A word that can name a function in an issue's text.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Lines of context the model's diff shows around a change (``git diff -U3``): a line that close is on the hunk it saw.
CONTEXT = 3


@dataclass(frozen=True)
class Function:
    """A Python function or method of the head tree: its file, dotted name and lines."""

    path: str
    qualname: str
    start: int
    end: int

    @property
    def name(self) -> str:
        return self.qualname.rsplit(".", 1)[-1]


def functions(path: str, source: str) -> list[Function]:
    """Every function and method in *source*, outermost first; [] when it does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    out: list[Function] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                qual = f"{prefix}{child.name}"
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                out.append(Function(path, qual, start, child.end_lineno or child.lineno))
                visit(child, qual + ".")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")

    visit(tree, "")
    return out


@dataclass
class Change:
    """What one file's diff changed, in head line numbers: the changed lines, each hunk's changed span, and the base
    lines it removed (an issue about removed code is placed in the old file)."""

    lines: list[int]
    spans: list[tuple[int, int]]
    removed: set[int]


def change_of(fd: FileDiff) -> Change:
    lines: set[int] = set()
    spans: list[tuple[int, int]] = []
    removed: set[int] = set()
    for h in fd.hunks:
        here = set(h.added) or {max(h.new_start, 1)}  # a removal only: the head line where it was
        lines |= here
        spans.append((min(here), max(here)))
        removed |= set(h.removed)
    return Change(sorted(lines), spans, removed)


class Anchors:
    """The change of a diff, and the head's Python functions in its changed files, for :meth:`place`."""

    def __init__(self, diff: Diff, read_head: Callable[[str], str | None]):
        self.changes = {fd.new_path: change_of(fd) for fd in diff.files if fd.new_path}
        self.funcs: dict[str, list[Function]] = {}
        for path in self.changes:
            source = read_head(path) if path.endswith(".py") else None
            self.funcs[path] = functions(path, source) if source else []
        #: the changed functions of the whole change: those holding a changed line
        self.changed_funcs = [f for path, fs in self.funcs.items() for f in fs if self._lines_in(f)]

    def _lines_in(self, f: Function) -> list[int]:
        return [ln for ln in self.changes[f.path].lines if f.start <= ln <= f.end]

    def on_change(self, path: str, line: int) -> bool:
        """Whether *line* of *path* is on a changed hunk as the model's diff shows it (with :data:`CONTEXT` lines around
        each change), or is a base line the change removed."""
        ch = self.changes.get(path)
        return ch is not None and (any(a - CONTEXT <= line <= b + CONTEXT for a, b in ch.spans) or line in ch.removed)

    def _enclosing(self, path: str, line: int) -> Function | None:
        inside = [f for f in self.funcs.get(path, []) if f.start <= line <= f.end and self._lines_in(f)]
        return min(inside, key=lambda f: f.end - f.start, default=None)  # the innermost changed one

    def _cited(self, issue: dict[str, Any], path: str) -> Function | None:
        symbol = str(issue.get("symbol") or "")
        by_symbol = [f for f in self.changed_funcs if symbol and (f.qualname == symbol or f.name == symbol.rsplit(".", 1)[-1])]
        if len(by_symbol) > 1:
            by_symbol = [f for f in by_symbol if f.path == path] or by_symbol
        if len(by_symbol) == 1:
            return by_symbol[0]
        words = set(_NAME.findall(" ".join(str(issue.get(k) or "") for k in ("what", "title", "body"))))
        named = {f for f in self.changed_funcs if f.name in words and len(f.name) > 2}
        return next(iter(named)) if len(named) == 1 else None

    def place(self, issue: dict[str, Any]) -> dict[str, Any]:
        """*issue*, moved onto the change that introduces it when its line is off every changed hunk (see the module)."""
        path = str(issue.get("path") or "").removeprefix("./")
        line = _int(issue.get("line"))
        if line is None or (path not in self.changes and not self.changed_funcs):
            return issue
        if self.on_change(path, line):
            return _with_bites(issue)
        if f := self._enclosing(path, line):
            rule, to = "enclosing", min(self._lines_in(f), key=lambda ln: (abs(ln - line), ln))
        elif f := self._cited(issue, path):
            rule, to = "cited", self._lines_in(f)[0]
        else:
            return issue
        bites = {"path": path, "line": line}
        moved = issue | {
            "path": f.path,
            "line": to,
            "bites_at": issue.get("bites_at") or bites,
            "anchored": {"from": bites, "rule": rule, "function": f.qualname},
        }
        return _with_bites(moved)


def _with_bites(issue: dict[str, Any]) -> dict[str, Any]:
    """*issue* with "bites at path:line" in its text when it bites somewhere else than where it is anchored."""
    b = issue.get("bites_at")
    if not isinstance(b, dict) or _int(b.get("line")) is None:
        return issue
    where = f"{b.get('path') or issue.get('path')}:{_int(b.get('line'))}"
    if where == f"{issue.get('path')}:{issue.get('line')}":
        return issue
    note = f" (bites at {where})"
    key = "what" if "what" in issue else "body" if "body" in issue else "what"
    text = str(issue.get(key) or "")
    return issue if note.strip() in text else issue | {key: text + note}


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def place_all(issues: Iterable[dict[str, Any]], anchors: Anchors) -> list[dict[str, Any]]:
    return [anchors.place(i) for i in issues]


USAGE = "usage: python -m code_intel.review.anchor REPO BASE HEAD DRAFTS.json OUT.json"


def main(argv: list[str]) -> int:
    """Re-place stored drafts: ``REPO BASE HEAD DRAFTS.json OUT.json``."""
    from code_intel.review.snapshot import git

    if len(argv) != 5:
        print(USAGE, file=sys.stderr)
        return 2
    repo, base, head, src, dst = Path(argv[0]), argv[1], argv[2], Path(argv[3]), Path(argv[4])

    def read_head(path: str) -> str | None:
        out = git(repo, "show", f"{head}:{path}", check=False)
        return str(out) or None

    anchors = Anchors(git_diff(repo, base, head), read_head)
    data = json.loads(src.read_text())
    key = next((k for k in ("findings", "issues") if isinstance(data, dict) and isinstance(data.get(k), list)), None)
    rows = data[key] if key else data
    placed = place_all(rows, anchors)
    rules: dict[str, int] = {}
    for p in placed:
        if "anchored" in p:
            rules[p["anchored"]["rule"]] = rules.get(p["anchored"]["rule"], 0) + 1
    dst.write_text(json.dumps(data | {key: placed} if key else placed, indent=1))
    print(json.dumps({"issues": len(placed), "moved": sum(rules.values()), "by_rule": rules}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
