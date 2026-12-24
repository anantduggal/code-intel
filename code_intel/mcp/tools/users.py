"""Who uses a symbol: the one rule behind the tool ``callers`` and the command."""

from __future__ import annotations

from typing import Any

from code_intel.constants import ASIDE_EDGES, RUNS, EdgeType
from code_intel.graph import joined_places
from code_intel.mcp.tools.impact import _batch_query_callers, linked_to, no_surer, places_between, values_set
from code_intel.mcp.tools.own_uses import own_uses
from code_intel.models import is_aside


def users_of(
    adapter: Any, node_id: str, members: list[str], own: list[dict[str, Any]] | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The direct users of a symbol and its *members*: those that run it, or of a field those that read it and those that
    set it; and those that refer to it in other ways, as who sets a variable does, of what runs it, too, only where that has a place of
    its own. Who sets it has the ``values``. A row for each user and type of link, its surest, with all its ``places``, and in ``targets`` such a row for each that it uses,
    the symbol itself first. What members do among themselves is no use of it, and where they make one of its class is told apart:
    *own*, which is ``own_uses`` of the symbol for who has it already. A method that names its class refers to it. A constructor is run
    by who makes one of its class, or of one that inherits it."""
    found = _batch_query_callers(adapter, [node_id, *members])
    made = {row["id"] for row in found if row["constructs"]} - {node_id, *members}
    found = [row for row in found if not row["constructs"]] + [
        row for row in _batch_query_callers(adapter, sorted(made)) if row["via"] == "CALLS" and not row["constructs"]
    ]
    rows = [row for row in found if row["target_id"] == node_id or row["id"] not in {node_id, *members}]
    stored = places_between(adapter, {linked_to(row)[0] for row in rows})
    best: dict[tuple[str, str], dict[str, Any]] = {}
    uses: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in rows:
        key, (goes_to, most) = (row["id"], row["via"]), linked_to(row)
        at = no_surer(stored.get((row["id"], goes_to, row["via"]), ()), most)
        best[key] = _surest(best.get(key), row)
        known = uses.setdefault(key, {}).get(row["target_id"])
        uses[key][row["target_id"]] = _surest(known, row) | {"places": [*(known["places"] if known else ()), *at]}
    users = []
    for key, row in best.items():
        targets = {
            t: uses[key][t] | {"places": joined_places(uses[key][t]["places"])} for t in sorted(uses[key], key=lambda t: (t != node_id, t))
        }
        users.append(row | {"places": joined_places(place for use in uses[key].values() for place in use["places"]), "targets": targets})
    values = values_set(adapter, node_id) if any(row["via"] == EdgeType.WRITES for row in users) else {}
    users = [row | {"values": values.get(row["id"], [])} if row["via"] == EdgeType.WRITES else row for row in users]
    main = (*RUNS, *ASIDE_EDGES) if is_aside(node_id) else RUNS
    running = [row for row in users if row["via"] in main]
    shown: dict[str, set[int]] = {}  # who runs it -> the lines where it does: ``Mail.send(m)`` names the class on the line of the call
    for row in running:
        shown.setdefault(row["id"], set()).update(line for line, *_ in row["places"])
    others = [
        row | {"places": [place for place in row["places"] if place[0] not in shown.get(row["id"], ())]}
        for row in users
        if row["via"] not in main
    ]
    others = [row for row in others if row["places"] or row["id"] not in shown]
    told = {row["id"]: {line for line, *_ in row["called_at"]} for row in (own_uses(adapter, node_id) if own is None else own)}
    left = [_without(row, told[row["id"]]) if row["id"] in told else row for row in others]
    return [row for row in running if row["id"] not in members], [row for row in left if row["places"] or row["id"] not in told]


def _without(row: dict[str, Any], lines: set[int]) -> dict[str, Any]:
    """The same user without its places on these *lines*."""
    targets = {t: use | {"places": [at for at in use["places"] if at[0] not in lines]} for t, use in row["targets"].items()}
    return row | {"places": [at for at in row["places"] if at[0] not in lines], "targets": targets}


def _surest(known: dict[str, Any] | None, row: dict[str, Any]) -> dict[str, Any]:
    return row if known is None or row["confidence"] > known["confidence"] else known
