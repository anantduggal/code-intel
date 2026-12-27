"""The evidence of a model's claim, given as places, with the code that stands there.

A model that copies the code it cites writes a third of its answer for nothing: the program has every line, and a copy can
be wrong. So a claim's evidence is a list of places (:data:`HOW`), and :func:`placed` puts the code beside each one, in the
form that a claim with copied code has. Evidence in that older form is left as it is.
"""

from __future__ import annotations

import functools
import posixpath
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.constants import NodeKind
from code_intel.review.linemap import parse_unified
from code_intel.review.snapshot import WORKTREE, working_files
from code_intel.review.sources import as_lines, read_blob, read_listed

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.linemap import FileDiff
    from code_intel.review.model import Report

KINDS = ("caller", "callee", "test", "diff")
RUN = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK})
#: One place in the question's form of an answer.
PLACE = '"<caller|callee|test|diff> <file>:<line> <function>"'
#: What the question says about it. A line of the old file is marked, since both sides have a line 12.
HOW = (
    "Evidence is places only, no code: the program puts the code that stands there beside each. Take them from {source}. "
    "Write a line of the old file as b12."
)
HOW_ONE = (
    "Evidence is the ONE other place that decides, no code: the program puts the code that stands there beside it; [] when the line "
    "itself shows it. Write a line of the old file as b12."
)
_PLACE = re.compile(
    rf"^(?:(?P<kind>{'|'.join(KINDS)})\s+)?(?P<path>\S.*?):(?P<base>b?)(?P<line>\d{{1,9}})(?!\d)(?:[\s,:]+(?P<symbol>\S+))?.*$", re.DOTALL
)


def placed(claim: dict[str, object], lines_of: Callable[[str, str], list[str]]) -> dict[str, object]:
    """*claim* with each place among its evidence as a row with its code. *lines_of* gives a file's lines at the "head" or
    the "base" ([] when it is not there). A row of the base says so: its ``side`` is "LEFT"."""
    evidence = claim.get("evidence")
    if not isinstance(evidence, list) or not any(isinstance(e, str) for e in evidence):
        return claim
    return claim | {"evidence": [_row(e, lines_of) if isinstance(e, str) else e for e in evidence]}


def named(repo: Path, report: Report, claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*claims* with the function or class that each stands in, where the answer does not say it, and with the side of the file that its
    line is of. A line that is marked so is the old file's, and so is each line of a file by its old name. Where the number of a line that the
    change removed fits both files, it is the new one's, and it has a name only when both say the same: no name is better than a wrong one. A file
    that no parser reads has none."""
    from code_intel.review.touched import symbols_in

    where = Where(report.change, functools.partial(sides(report, repo), "head"))
    of = [where.side(c) for c in claims]
    at = report.tree
    read = functools.partial(symbols_in, repo)
    head = functools.partial(read, at.tree, read=at.read) if at is not None else functools.partial(read, report.head_sha)
    now = head({str(c["path"]) for c, (side, _) in zip(claims, of, strict=True) if c.get("path") and side == ""})
    before = symbols_in(
        repo,
        report.base_sha,
        {where.old(p) for c, (side, sure) in zip(claims, of, strict=True) if (p := str(c.get("path") or "")) and (side or not sure)},
    )
    out = []
    for c, (side, _) in zip(claims, of, strict=True):
        name = where.name(c, lambda path: before.get(path, []), lambda path: now.get(path, []))
        out.append(c | ({"side": side} if side else {}) | ({"symbol": name} if name and not c.get("symbol") else {}))
    return out


class Where:
    """Which file the places of a *change* are of, the new or the old one, and what stands around them. *now*: the lines of a file as the change leaves it."""

    def __init__(self, change: str, now: Callable[[str], list[str]]) -> None:
        files, self._now = parse_unified(change).files, now
        self._of = {str(f.new_path or f.old_path): f for f in files}
        self._gone = {f.old_path for f in files if f.status == "renamed"} - self._of.keys()

    def side(self, claim: dict[str, Any]) -> tuple[str, bool]:
        path = str(claim.get("path") or "")
        return ("LEFT", True) if path in self._gone else _side(self._of.get(path), claim, lambda: len(self._now(path)))

    def old(self, path: str) -> str:
        return (f.old_path if (f := self._of.get(path)) is not None else None) or path

    def name(self, claim: dict[str, Any], before: Callable[[str], Iterable[Node]], now: Callable[[str], Iterable[Node]]) -> str:
        """What the line of *claim* stands in: *before* and *now* give the definitions of a file on each side. "" where the number can be of
        both and they do not say the same: no name is better than a wrong one."""
        names = set(self.both(claim, before, now))
        return names.pop() if len(names) == 1 else ""

    def both(self, claim: dict[str, Any], before: Callable[[str], Iterable[Node]], now: Callable[[str], Iterable[Node]]) -> list[str]:
        """The same by each file that the line can be of: the old one's name, the new one's, or one of them where it is sure."""
        (side, sure), path, line = self.side(claim), str(claim.get("path") or ""), claim.get("line")
        names = [innermost(before(self.old(path)), line)] if side or not sure else []
        return names + ([innermost(now(path), line)] if not side else [])


def _side(f: FileDiff | None, claim: dict[str, Any], long: Callable[[], int]) -> tuple[str, bool]:
    """Which file the line of *claim* is of, "LEFT" for the old one, and whether that is sure. *f*: what the change did to it. *long*: how many lines it has now. Whoever
    means a line of the old file marks it, so a number alone is the new one's wherever that one goes so far: code that only moved can stand at the number of a line
    that is gone."""
    line = claim.get("line")
    if claim.get("side") == "RIGHT":
        return "", True
    if claim.get("side") == "LEFT" or (f is not None and f.new_path is None):
        return "LEFT", True
    if f is None or not isinstance(line, int) or line not in f.removed_lines:
        return "", True
    return ("", False) if line <= long() else ("LEFT", True)


def innermost(nodes: Iterable[Node], line: object) -> str:
    """The function or method around the *line*; where there is none, the class, the constant or the field."""
    from code_intel.review.checks import qual_of  # not at the top: it loads the graph's code

    around = [n for n in nodes if isinstance(line, int) and n.start_line and n.start_line <= line <= (n.end_line or 0)]
    around = [n for n in around if n.kind in RUN] or around  # ``self.sum = 1`` is a line of ``__init__``, and defines a field as well
    inner = min(around, key=lambda n: (n.end_line or 0) - (n.start_line or 0), default=None)
    return qual_of(inner.id) if inner is not None else ""


def _row(cited: str, lines_of: Callable[[str, str], list[str]]) -> dict[str, object]:
    said = cited.strip().strip("`")
    m = _PLACE.match(said.strip("[]"))
    if m is None:
        return {"kind": "diff", "path": "", "line": None, "symbol": "", "text": said[:300]}
    path, line, side = posixpath.normpath(m["path"]), int(m["line"]), "base" if m["base"] else "head"
    text = _code(lines_of, side, path, line)
    row: dict[str, object] = {"kind": m["kind"] or "diff", "path": path, "line": line, "symbol": m["symbol"] or "", "text": text}
    if side == "base":
        row["side"] = "LEFT"
    return row


def _code(lines_of: Callable[[str, str], list[str]], side: str, path: str, line: int | None) -> str:
    lines = lines_of(side, path) if path and line else []
    return lines[line - 1].strip() if line and 0 < line <= len(lines) else ""


def _split(data: bytes) -> list[str]:
    return as_lines(data.decode(errors="replace"))


def sides(report: Report, repo: Path) -> Callable[[str, str], list[str]]:
    """The *lines_of* of a review: its two snapshots, or, where there is no graph, git itself and for changes that are not
    committed yet the files as the model reads them, else the working tree. Whoever needs a file's lines without a graph asks here."""
    if (ctx := report.context) is not None:
        both = {"head": ctx.head, "base": ctx.base}
        return lambda side, path: both[side].lines(path)
    at = report.tree
    tree = working_files(repo) if report.head_sha == WORKTREE and at is None else frozenset()

    was = {f.new_path: f.old_path for f in parse_unified(report.change).files if f.status == "renamed"}

    @functools.cache
    def lines_of(side: str, path: str) -> list[str]:
        if side == "head" and at is not None:
            return _split(at.read(path) or b"")
        sha = report.head_sha if side == "head" else report.base_sha
        path = path if side == "head" else was.get(path) or path
        if sha == WORKTREE:
            return _split(read_listed(repo, path, tree) or b"")
        return _split(read_blob(repo, sha, path) or b"")  # nothing: no such file on that side

    return lines_of
