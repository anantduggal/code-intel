"""The evidence of a model's claim, given as places, with the code that stands there.

A model that copies the code it cites writes a third of its answer for nothing: the program has every line, and a copy can
be wrong. So a claim's evidence is a list of places (:data:`HOW`), and :func:`placed` puts the code beside each one, in the
form that a claim with copied code has. Evidence in that older form is left as it is.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.review.snapshot import WORKTREE, git, tracked_worktree
from code_intel.review.sources import read_listed

if TYPE_CHECKING:
    from code_intel.review.model import Report

KINDS = ("caller", "callee", "test", "diff")
#: One place in the question's form of an answer.
PLACE = '"<caller|callee|test|diff> <file>:<line> <function>"'
#: What the question says about it. A line of the old file is marked, since both sides have a line 12.
HOW = (
    "Evidence is places only, no code: the program puts the code that stands there beside each. Take them from {source}. "
    "Write a line of the old file as b12."
)
_PLACE = re.compile(
    rf"^(?:(?P<kind>{'|'.join(KINDS)})\s+)?(?P<path>\S.*?):(?P<base>b?)(?P<line>\d+)(?:[\s,:]+(?P<symbol>\S+))?.*$", re.DOTALL
)


def placed(claim: dict[str, object], lines_of: Callable[[str, str], list[str]]) -> dict[str, object]:
    """*claim* with each place among its evidence as a row with its code. *lines_of* gives a file's lines at the "head" or
    the "base" ([] when it is not there). A row of the base says so: its ``side`` is "LEFT"."""
    evidence = claim.get("evidence")
    if not isinstance(evidence, list) or not any(isinstance(e, str) for e in evidence):
        return claim
    return claim | {"evidence": [_row(e, lines_of) if isinstance(e, str) else e for e in evidence]}


def _row(cited: str, lines_of: Callable[[str, str], list[str]]) -> dict[str, object]:
    said = cited.strip().strip("`")
    m = _PLACE.match(said.strip("[]"))
    if m is None:
        return {"kind": "diff", "path": "", "line": None, "symbol": "", "text": said[:300]}
    path, line, side = m["path"], int(m["line"]), "base" if m["base"] else "head"
    text = _code(lines_of, side, path, line)
    row: dict[str, object] = {"kind": m["kind"] or "diff", "path": path, "line": line, "symbol": m["symbol"] or "", "text": text}
    if side == "base":
        row["side"] = "LEFT"
    return row


def _code(lines_of: Callable[[str, str], list[str]], side: str, path: str, line: int | None) -> str:
    lines = lines_of(side, path) if path and line else []
    return lines[line - 1].strip() if line and 0 < line <= len(lines) else ""


def _split(data: bytes) -> list[str]:
    """The lines of a file as git numbers them: only a line feed ends one, not a form feed, as ``splitlines`` has it."""
    text = data.decode(errors="replace").replace("\r\n", "\n")
    return text.removesuffix("\n").split("\n") if text else []


def sides(report: Report, repo: Path) -> Callable[[str, str], list[str]]:
    """The *lines_of* of a review: its two snapshots, or, where there is no graph, git itself and for changes that are not
    committed yet the working tree. Whoever needs a file's lines without a graph asks here."""
    if (ctx := report.context) is not None:
        both = {"head": ctx.head, "base": ctx.base}
        return lambda side, path: both[side].lines(path)
    tree = frozenset(tracked_worktree(repo)) if report.head_sha == WORKTREE else frozenset()

    @functools.cache
    def lines_of(side: str, path: str) -> list[str]:
        sha = report.head_sha if side == "head" else report.base_sha
        if sha == WORKTREE:
            return _split(read_listed(repo, path, tree) or b"")
        data = git(repo, "show", f"{sha}:{path}", check=False, binary=True)  # as text, a lone carriage return would end a line
        return _split(data if isinstance(data, bytes) else data.encode())  # nothing: no such file on that side

    return lines_of
