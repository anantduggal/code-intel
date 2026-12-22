"""What a diff changes and what depends on it: the one answer behind ``code-intel diff-impact``, the pull-request comment,
the MCP tool ``diff_impact`` and the explorer's changes overlay."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_intel.advanced.graphview import as_view
from code_intel.advanced.trace import OVERRIDE_CONFIDENCE
from code_intel.cli_graph.queries import hub_scores, merge_tiers
from code_intel.mcp.tools.impact import _affected_symbol, _batch_bfs, _batch_query_callers, _classify_tier
from code_intel.pr.diff import touched_in_graph
from code_intel.pr.removed import RemovedImpact, removed_impact
from code_intel.review.removed_uses import is_dunder, unnoticed
from code_intel.review.touched import range_diff, touched_symbols


@dataclass
class Change:
    """``changed``: every symbol the diff touches (see ``review.touched``), with its ``callers`` count. ``code``: those
    whose change can reach a dependent, which a docstring or an attribute nobody names cannot."""

    changed: list[dict[str, Any]]
    code: list[dict[str, Any]]
    removed: RemovedImpact


@dataclass
class Dependents:
    """``per_seed``: each traversed symbol's own tiers. ``merged``: symbol id -> its best tier, its row and the ids of the
    changed or removed symbols it depends on."""

    per_seed: dict[str, dict[str, list[dict[str, Any]]]]
    merged: dict[str, dict[str, Any]]


def read_change(adapter: Any, repo: str, spec: str | None) -> Change:
    """What the diff ``spec`` names in ``repo`` changed and removed, as the graph (built at its new side) has it."""
    root = Path(repo)
    diff = range_diff(root, spec)
    touched = touched_symbols(root, diff)
    changed = touched_in_graph(adapter, touched.symbols)
    callers = hub_scores(adapter, [c["id"] for c in changed])
    for c in changed:
        c["callers"] = callers.get(c["id"], 0)
    unseen = unnoticed(adapter, root, diff, {t.node.id: t.dropped for t in touched.symbols})
    code = [c for c in changed if c["change"] != "text" and c["id"] not in unseen]
    return Change(changed, code, removed_impact(adapter, repo, diff, touched.removed))


def dependents(adapter: Any, seeds: list[dict[str, Any]], removed: RemovedImpact, depth: int) -> Dependents:
    """Everything that depends on the changed symbols ``seeds`` or still uses what was removed."""
    per_seed = {s["id"]: _batch_bfs(adapter, s["id"], depth) for s in seeds}
    merged = merge_tiers(per_seed)
    for sid in _constructing(adapter, [s["id"] for s in seeds if s["name"] == "__init__"]) & merged.keys():
        merged[sid]["sym"] = {**merged[sid]["sym"], "depth": 1, "via": "CALLS"}
    for row, seed in _through_base(adapter, seeds):
        _add_direct(merged, row, {seed})
    for user in removed.users.values():
        _add_direct(merged, {k: v for k, v in user.items() if k != "uses"}, user["uses"])
    return Dependents(per_seed, merged)


def _add_direct(merged: dict[str, dict[str, Any]], row: dict[str, Any], roots: set[str]) -> None:
    """Add a direct dependent. One already there keeps its best tier and confidence and becomes direct; a use of a
    removed name says more than any other edge."""
    tier = _classify_tier(row["path_confidence"])
    have = merged.setdefault(row["id"], {"sym": row, "tier": tier, "roots": set()})
    have["roots"] |= roots
    best = max(row["path_confidence"], have["sym"]["path_confidence"])
    if have["sym"]["depth"] > 1 or row["via"] == "REMOVED":
        have["sym"] = row
    have["sym"], have["tier"] = {**have["sym"], "path_confidence": best}, _classify_tier(best)


def _through_base(adapter: Any, seeds: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """The code that calls a method a changed one overrides, with the changed one's id: the call may run the override.
    The build adds such an edge only where the receiver's type is declared. Only direct callers: further on, a guess
    would stand on a guess."""
    view = as_view(adapter)
    methods = {s["id"]: s["name"] for s in seeds if s["kind"] == "Method" and not is_dunder(s["name"])}
    found = []
    for method, owner in view.defines_into(methods, ["Class"]):
        above, level = {owner}, {owner}
        while level := {base for _, base in view.bases(level)} - above:
            above |= level
        overridden = [m for _, m, name, _ in view.defines_from(above - {owner}, ["Method"]) if name == methods[method]]
        for caller in _batch_query_callers(adapter, overridden):
            if caller["via"] == "CALLS" and caller["id"] != method:
                row = _affected_symbol({**caller, "via": "OVERRIDE"}, 1, caller["confidence"] * OVERRIDE_CONFIDENCE)
                found.append((row, method))
    return found


def _constructing(adapter: Any, inits: list[str]) -> set[str]:
    """The code that builds an object with one of these ``__init__``: the graph has it call the class, and the class
    call the ``__init__``, but it is the ``__init__``'s direct caller."""
    if not inits:
        return set()
    rows = adapter.query(
        "MATCH (s:CodeNode)-[r:CodeRelation]->(c:CodeNode)-[q:CodeRelation]->(i:CodeNode) "
        "WHERE i.id IN $inits AND c.kind = 'Class' AND r.type = 'CALLS' AND q.type = 'CALLS' RETURN DISTINCT s.id",
        {"inits": inits},
    )
    return {r[0] for r in rows}
