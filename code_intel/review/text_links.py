"""Links the graph has no edge for, as ``review_context`` flags: a string the change adds to or removes from a list
that names one of the repository's symbols (:mod:`~code_intel.review.listed`), and a generated file whose inputs the
change edits or that it edits by hand (:mod:`~code_intel.review.generated`).

Each flag is a pointer, not a defect: it says where to look and shows that code. So it takes the low prior of a skill
flag that no finding backs, and ranks after every graph finding."""

from __future__ import annotations

import re
from itertools import islice
from typing import Any

from code_intel.review import generated, listed
from code_intel.review.model import Finding
from code_intel.review.sources import as_lines

PRIOR = ("info", 0.5)
KINDS = {"listed-symbol": "string-link", "generated-input-changed": "generated", "generated-hand-edited": "generated"}
MAX_CODE = 150  # lines of a pointed-at symbol shown: a docstring check's target is its whole docstring
MAX_USES = 200  # lines naming a word that are read: a collection read in more places than this is no pointer


class ContextView:
    """A review's change (its checks' Context) as the detectors read it."""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.added: dict[str, set[int]] = ctx.added_by_file
        self.removed: dict[str, set[int]] = ctx.removed_by_file
        self._files = set(ctx.head.files)
        self._python = sorted(p for p in self._files if ctx.head.is_python(p))
        self._uses: dict[str, list[tuple[str, int]]] = {}  # each entry of a changed list asks for the same readers

    def read(self, side: str, path: str) -> str | None:
        lines = (self.ctx.head if side == "head" else self.ctx.base).lines(path)
        return "\n".join(lines) if lines else None

    def exists(self, path: str) -> bool:
        return path in self._files

    def uses(self, word: str) -> list[tuple[str, int]]:
        if word not in self._uses:
            pattern = re.compile(rf"\b{re.escape(word)}\b")
            lines = ((path, n, text) for path in self._python for n, text in enumerate(self.ctx.head.lines(path), 1))
            self._uses[word] = list(islice(((path, n) for path, n, text in lines if pattern.search(text)), MAX_USES))
        return self._uses[word]

    def marked(self) -> list[str]:
        """Head Python files whose top lines say they are generated."""
        return [p for p in self._python if generated.header(p, self.read("head", p))]


def flags(report) -> list[dict[str, Any]]:
    """One flag per pointer of *report*'s change; none without the checks' Context."""
    if report.context is None:
        return []
    view = ContextView(report.context)
    return [_flag(view, p) for p in listed.pointers(view) + generated.pointers(view, view.marked())]


def _flag(view: ContextView, p: listed.Pointer) -> dict[str, Any]:
    severity, confidence = PRIOR
    path, line = _head_anchor(p)
    anchor = Finding(f"text:{p.rule}", severity, confidence, p.title, "", path, line)
    changed = as_lines(view.read(p.side, p.path) or "")
    return {
        "id": anchor.id,
        "rule": anchor.rule,
        "kind": KINDS[p.rule],
        "section": "in-pr",
        "severity": severity,
        "confidence": confidence,
        "symbol": "",
        "path": path,
        "line": line,
        "title": p.title,
        "proof": [
            {
                "path": p.path,
                "line": p.line,
                "in_pr": True,
                "note": "the changed line" if p.side == "head" else "the deleted line (base)",
                "snippet": changed[p.line - 1] if 0 < p.line <= len(changed) else "",
            }
        ],
        "context": [_item(view, s) for s in p.sites],
        # where the fix goes, as regions: an issue this flag supports is placed at its own evidence inside one
        "fix_at": [{"path": s.path, "line": s.start, "end_line": s.end, "why": s.note} for s in p.fix],
    }


def _head_anchor(p: listed.Pointer) -> tuple[str, int]:
    """Where a flag sits: a head line, since a deleted line's number means nothing in the file a reader opens. For a
    string the change deletes, that is the first line in the same file that reads its collection (its assignment)."""
    if p.side == "head":
        return p.path, p.line
    readers = [s for s in p.sites if s.kind == "reader"]
    same_file = [s for s in readers if s.path == p.path]
    first = (same_file or readers or [listed.Site(p.path, 1, 1, "", "reader")])[0]
    return first.path, first.start


def _item(view: ContextView, s: listed.Site) -> dict[str, Any]:
    lines = as_lines(view.read("head", s.path) or "")
    code = "" if s.kind == "input" else "\n".join(lines[s.start - 1 : min(s.end, s.start + MAX_CODE - 1)])
    return {
        "kind": s.kind,
        "path": s.path,
        "line": s.start,
        "end_line": s.end,
        "symbol": "",
        "in_pr": view.ctx.in_diff(s.path, s.start),
        "why": s.note,
        "code": code,
    }
