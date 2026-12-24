"""What a diff removed and who still uses it, as the report shows it: the ``removed`` section and rows for the tiers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_intel.constants import PYTHON_EXTENSIONS, SCOPE_KINDS
from code_intel.db import among
from code_intel.graph import joined_places, sure_places
from code_intel.models import Node
from code_intel.pr.diff import symbols_in_files
from code_intel.review.linemap import Diff
from code_intel.review.removed_uses import Use, Verdict, is_dunder, passed_on_uses, removed_uses
from pipeline.languages.of_file import suffix

#: Confidence of a row: the name is gone from there, or another definition of it answers now.
_PROVEN, _REBOUND = 1.0, 0.5


@dataclass
class RemovedImpact:
    listed: list[dict[str, Any]]  # the report's ``removed`` section
    users: dict[str, dict[str, Any]]  # symbol id -> its row, with ``path_confidence``, the ids it ``uses`` and ``called_at``
    names: dict[str, str]  # id -> name of each removed definition


def removed_impact(adapter: Any, repo: str, diff: Diff, removed: list[Node]) -> RemovedImpact:
    """The *removed* definitions that the graph no longer has anywhere or that something still uses, most used first:
    ``referenced_by`` is where the code breaks, ``unclear`` where the code does not settle it, ``rebound`` where another
    definition of the name (a base class's, a builtin) answers now. With them the names that a file only passed on, by an import, and that
    somebody still takes from there.
    """
    passed = passed_on_uses(adapter, Path(repo), diff, removed)
    if not removed and not passed:
        return RemovedImpact([], {}, {})
    uses = removed_uses(adapter, Path(repo), diff, removed) | {n.id: found for n, found in passed}
    gone = _defined_nowhere(adapter, sorted({n.name for n in removed}))
    removed = [*removed, *(n for n, _ in passed)]
    listed = []
    told: set[tuple[str, str, int]] = set()  # one unclear use, though several classes lost a method of its name
    for n in removed:
        found = uses.get(n.id, [])
        unclear = {(n.name, u.path, u.line): u for u in found if u.verdict is Verdict.UNCLEAR}
        entry = {
            "name": n.name,
            "file_path": n.file_path,
            "old_line": n.start_line,
            "referenced_by": _by_file(u for u in found if u.verdict is Verdict.BROKEN),
            "unclear": _by_file(u for key, u in unclear.items() if key not in told),
            "rebound": _by_file(u for u in found if u.verdict is Verdict.REBOUND),
        }
        told |= unclear.keys()
        if entry["referenced_by"] or entry["unclear"] or entry["rebound"] or (n.name in gone and not is_dunder(n.name)):
            listed.append(entry)
    listed.sort(key=lambda g: (-len(g["referenced_by"]), -len(g["unclear"]), g["file_path"], g["old_line"] or 0))
    return RemovedImpact(listed, _users(adapter, uses), {n.id: n.name for n in removed})


def _defined_nowhere(adapter: Any, names: list[str]) -> set[str]:
    rows = adapter.query(
        f"SELECT DISTINCT name FROM CodeNode WHERE name {among('names')} AND kind {among('kinds')}",
        {"names": names, "kinds": sorted(SCOPE_KINDS)},
    )
    return set(names) - {r[0] for r in rows}


def _by_file(uses: Any) -> list[dict[str, Any]]:
    lines: dict[str, set[int]] = {}
    for u in uses:
        lines.setdefault(u.path, set()).add(u.line)
    return [{"file_path": path, "lines": sorted(at)} for path, at in sorted(lines.items())]


def _users(adapter: Any, uses: dict[str, list[Use]]) -> dict[str, dict[str, Any]]:
    """The symbols whose code holds the uses that break or change; a use at module level is in no symbol."""
    settled = [(nid, u) for nid, found in uses.items() for u in found if u.verdict is not Verdict.UNCLEAR]
    symbols: dict[str, list[dict[str, Any]]] = {}
    for s in symbols_in_files(adapter, sorted({u.path for _, u in settled})):
        symbols.setdefault(s["file_path"], []).append(s)
    out: dict[str, dict[str, Any]] = {}
    for nid, use in settled:
        at = _around(symbols.get(use.path, []), use)
        if at is None or at["id"] == nid:
            continue
        confidence = _REBOUND if use.verdict is Verdict.REBOUND else _PROVEN
        row = out.setdefault(at["id"], {**at, "depth": 1, "via": "REMOVED", "path_confidence": confidence, "uses": set(), "called_at": []})
        row["path_confidence"] = max(row["path_confidence"], confidence)
        row["uses"].add(nid)
        row["called_at"] = joined_places([*sure_places(1.0, row["called_at"]), (use.line, None, confidence)])
    return out


def _around(symbols: list[dict[str, Any]], use: Use) -> dict[str, Any] | None:
    """The innermost symbol of the file that holds the use."""
    if use.owners:
        by_line = {s["start_line"]: s for s in symbols}
        return next((by_line[line] for line in reversed(use.owners) if line in by_line), None)
    if suffix(use.path) in ("", *PYTHON_EXTENSIONS):  # what stands in a Python function has its owners
        return None
    inside = [s for s in symbols if (s["start_line"] or 0) <= use.line <= (s["end_line"] or 0)]
    return max(inside, key=lambda s: s["start_line"], default=None)
