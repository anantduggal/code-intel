"""What a diff removed and who still uses it, as the report shows it: the ``removed`` section and rows for the tiers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.constants import DEFINITION_KINDS, SCOPE_KINDS, NodeKind
from code_intel.db import among
from code_intel.graph import joined_places, sure_places
from code_intel.models import Node
from code_intel.pr.bases import NOTHING_LOST, Lost
from code_intel.pr.diff import symbols_in_files
from code_intel.review.checks import qual_of
from code_intel.review.go_uses import ReadOfGo
from code_intel.review.linemap import Diff
from code_intel.review.removed_uses import Use, Verdict, _Head, head_in_database, passed_on_uses, removed_uses, runs_unnamed

#: Confidence of a row: the name is gone from there, or another definition of it answers now.
_PROVEN, _REBOUND = 1.0, 0.5


@dataclass
class RemovedImpact:
    listed: list[dict[str, Any]]  # the report's ``removed`` section
    # symbol id -> its row, with ``path_confidence``, the ids it ``uses`` with how surely each is gone, and ``called_at``
    users: dict[str, dict[str, Any]]
    names: dict[str, str]  # id -> name of each removed definition
    nodes: dict[str, Node] = field(default_factory=dict)


def removed_impact(
    adapter: Any,
    repo: str,
    diff: Diff,
    removed: list[Node],
    lost: Lost = NOTHING_LOST,
    go: ReadOfGo | None = None,
    head: _Head | None = None,
) -> RemovedImpact:
    """The *removed* definitions that the graph no longer has anywhere or that something still uses, most used first:
    ``referenced_by`` is where the code breaks, ``unclear`` where the code does not settle it, ``rebound`` where another
    definition of the name (a base class's, a builtin) answers now. With them the names that a file only passed on, by an import, and that
    somebody still takes from there. *lost*: what a class had from a base that is none of it any more, each as a member of that class: told only
    where something uses it. *go*: what is read of Go for the same diff.
    """
    head = head or head_in_database(adapter, Path(repo), diff, go)
    passed = passed_on_uses(adapter, Path(repo), diff, removed, go, head)
    if not removed and not passed and not lost.nodes:
        return RemovedImpact([], {}, {}, {})
    uses = removed_uses(adapter, Path(repo), diff, [*removed, *lost.nodes], go, head) | {n.id: found for n, found in passed}
    gone = _defined_nowhere(adapter, sorted({n.name for n in removed}))
    removed = [*removed, *(n for n, _ in passed), *lost.nodes]
    listed = []
    told: set[tuple[str, str, int]] = set()  # one unclear use, though several classes lost a method of its name
    for n in removed:
        found = uses.get(n.id, [])
        unclear = {(n.name, u.path, u.line): u for u in found if u.verdict is Verdict.UNCLEAR}
        entry = {
            "id": n.id,
            "name": qual_of(n.id) if n.id in lost.base_of else n.name,
            "file_path": n.file_path,
            "old_line": n.start_line,
            "referenced_by": _by_file(u for u in found if u.verdict is Verdict.BROKEN),
            "unclear": _by_file(u for key, u in unclear.items() if key not in told),
            "rebound": _by_file(u for u in found if u.verdict is Verdict.REBOUND),
        }
        told |= unclear.keys()
        if (
            entry["referenced_by"]
            or entry["unclear"]
            or entry["rebound"]
            or (n.name in gone and not runs_unnamed(n) and n.id not in lost.base_of)
        ):
            listed.append(entry)
    listed.sort(key=lambda g: (-len(g["referenced_by"]), -len(g["unclear"]), g["file_path"], g["old_line"] or 0))
    names = {n.id: qual_of(n.id) if n.id in lost.base_of else n.name for n in removed}
    return RemovedImpact(listed, _users(adapter, uses), names, {n.id: n for n in removed})


def _defined_nowhere(adapter: Any, names: list[str]) -> set[str]:
    rows = adapter.query(
        f"SELECT DISTINCT name FROM CodeNode WHERE name {among('names')} AND kind {among('kinds')}",
        {"names": names, "kinds": sorted(SCOPE_KINDS)},
    )
    return set(names) - {r[0] for r in rows}


def _by_file(uses: Any) -> list[dict[str, Any]]:
    """With ``where``, in words, for the lines that lose the name in some builds only: " on windows"."""
    lines: dict[tuple[str, str], set[int]] = {}
    for u in uses:
        lines.setdefault((u.path, u.where), set()).add(u.line)
    return [{"file_path": path, "lines": sorted(at), **({"where": where} if where else {})} for (path, where), at in sorted(lines.items())]


def _users(adapter: Any, uses: dict[str, list[Use]]) -> dict[str, dict[str, Any]]:
    """The symbols whose code holds the uses that break or change, and the file for one that is in none. The import of such a name is the line that
    fails first: it is told where nothing else of its file is, for that name."""
    settled = [(nid, u) for nid, found in uses.items() for u in found if u.verdict is not Verdict.UNCLEAR]
    paths = sorted({u.path for _, u in settled})
    symbols: dict[str, list[dict[str, Any]]] = {}
    for s in symbols_in_files(adapter, paths, DEFINITION_KINDS):
        symbols.setdefault(s["file_path"], []).append(s)
    files = {f["file_path"]: f for f in symbols_in_files(adapter, paths, {NodeKind.FILE})}
    out: dict[str, dict[str, Any]] = {}
    told: set[tuple[str, str]] = set()
    for nid, use in sorted(settled, key=lambda one: one[1].is_import):
        at = _around(symbols.get(use.path, []), use)
        if at is None and not (use.is_import and (nid, use.path) in told):
            at = files.get(use.path)
        if at is None or at["id"] == nid:
            continue
        told.add((nid, use.path))
        confidence = _REBOUND if use.verdict is Verdict.REBOUND else _PROVEN
        row = out.setdefault(at["id"], {**at, "depth": 1, "via": "REMOVED", "path_confidence": confidence, "uses": {}, "called_at": []})
        row["path_confidence"] = max(row["path_confidence"], confidence)
        row["uses"][nid] = max(row["uses"].get(nid, 0.0), confidence)
        row["called_at"] = joined_places([*sure_places(1.0, row["called_at"]), (use.line, None, confidence)])
        if use.verdict is Verdict.BROKEN:
            row.setdefault("removed_at", {}).setdefault(nid, []).append((use.line, use.where))
    return out


def _around(symbols: list[dict[str, Any]], use: Use) -> dict[str, Any] | None:
    """The innermost symbol of the file that holds the use."""
    if use.owners is not None:
        by_line = {s["start_line"]: s for s in symbols}
        return next((by_line[line] for line in reversed(use.owners) if line in by_line), None)
    inside = [s for s in symbols if (s["start_line"] or 0) <= use.line <= (s["end_line"] or 0)]
    return max(inside, key=lambda s: s["start_line"], default=None)
