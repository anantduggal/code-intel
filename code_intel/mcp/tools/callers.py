"""callers tool: who calls one symbol directly, answer first, and who refers to it in other ways."""

from __future__ import annotations

from collections import Counter
from typing import Any

from code_intel.constants import RUNS
from code_intel.graph import joined_places
from code_intel.mcp.formatting import format_symbol_ref, qualified_name_of, stable_key
from code_intel.mcp.tools.impact import _batch_query_callers, _seed_members, how_called, linked_to, no_surer, places_between

#: Most users listed in one answer, those that call it first (the totals are always given).
MAX_CALLERS = 50
#: What a user does with the symbol, by the type of its link.
_DOES = {
    "RENDERS": "renders it",
    "USES_HOOK": "uses the hook",
    "REFERENCES": "uses it as a value",
    "USES_TYPE": "uses it as a type",
    "IMPORTS": "imports it",
    "EXTENDS": "extends it",
    "IMPLEMENTS": "implements it",
    "DEFINES": "defines it",
}


def users_of(adapter: Any, node_id: str, members: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The direct users of a symbol and its *members*: those that run it, and those that refer to it in other ways, of what runs
    it, too, only where that has a place of its own. A row for each user and type of link, its surest, with all its ``places``, and
    in ``targets`` such a row for each that it uses, the symbol itself first. What members do among themselves is no use of it; a
    method that makes one of its class is."""
    rows = [
        row
        for row in _batch_query_callers(adapter, [node_id, *members])
        if row["target_id"] == node_id or row["id"] not in {node_id, *members}
    ]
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
    running = [row for row in users if row["via"] in RUNS]
    calling = {row["id"] for row in running}
    return running, [row for row in users if row["via"] not in RUNS and (row["places"] or row["id"] not in calling)]


def _surest(known: dict[str, Any] | None, row: dict[str, Any]) -> dict[str, Any]:
    return row if known is None or row["confidence"] > known["confidence"] else known


def format_callers(node_id: str, adapter: Any, staleness_header: str = "", limit: int = MAX_CALLERS) -> str:
    target = adapter.find_node(node_id)
    if target is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    members = _seed_members(adapter, node_id)
    running, others = (_by_user(rows, node_id) for rows in users_of(adapter, node_id, members))
    start = target[4] if len(target) > 4 and isinstance(target[4], int) else None
    inside = "" if not members else ", all that is in it included" if node_id.endswith(":File") else ", its methods included"
    head = f"## Callers of {format_symbol_ref(qualified_name_of(node_id), node_id.split(':')[0], start)}{inside}: "
    lines = [f"{head}{len(running)}\n"]
    for n, rows in enumerate(running[:limit], 1):
        lines.append(f"{n}. {_user(rows, node_id)}")
    if not running:
        lines.append("No calls to it were found in the indexed code (dynamic calls are not seen).")
    elif len(running) > limit:
        lines.append(f"\n{len(running) - limit} more not shown. For all of them use sql, or impact for transitive callers.")
    if others:
        room = max(0, limit - len(running))
        lines += [_other_ways(others, room), *(f"- {_user(rows, node_id)}" for rows in others[:room])]
    return staleness_header + "\n".join(lines)


def _by_user(rows: list[dict[str, Any]], node_id: str) -> list[list[dict[str, Any]]]:
    """The rows of each user together. Who uses the symbol itself comes before who only uses one of its members, and is not cut for them."""
    users: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: (node_id not in r["targets"], *stable_key(r))):
        users.setdefault(row["id"], []).append(row)
    return list(users.values())


def _user(rows: list[dict[str, Any]], node_id: str) -> str:
    """One user: where it stands, the lines of its uses, and what it does there if that is no plain call of the symbol itself."""
    row = rows[0]
    first, *more = (_uses(row, node_id, alone=len(rows) == 1) for row in rows)
    user = f"{format_symbol_ref(qualified_name_of(row['id'], row['name']), row['file_path'], row['start_line'])} ({row['kind']})"
    return user + first + "".join(f";{use.lstrip(',')}" for use in more)


def _uses(row: dict[str, Any], node_id: str, alone: bool) -> str:
    """The uses of one kind; ``alone``, a plain call needs no word. Where they go to several members, each has its own lines."""
    calls = row["via"] == "CALLS"
    if [*row["targets"]] == [node_id]:
        return how_called(row, row["places"]) + ("" if calls and alone else f", {'calls it' if calls else _DOES[row['via']]}")
    does = "calls " if calls else f"{_DOES[row['via']]}: "
    each = [(f"`{qualified_name_of(t).rpartition('.')[2]}`", how_called(use, use["places"])) for t, use in row["targets"].items()]
    if len(each) == 1:
        return f"{each[0][1]}, {does}{each[0][0]}"
    return f", {does}{', '.join(name + at for name, at in each)}"


def _other_ways(users: list[list[dict[str, Any]]], room: int) -> str:
    """How many refer to it without a call, and in which ways; and how many of them have no room."""
    ways = Counter(_DOES[row["via"]] for rows in users for row in rows)
    hidden = len(users) - room
    cut = "" if hidden <= 0 else " (not shown)" if not room else f" ({hidden} not shown)"
    each = ", ".join(f"{n} {way if n == 1 else way.replace('s ', ' ', 1)}" for way, n in sorted(ways.items()))  # 1 uses it, 2 use it
    return f"\n{len(users)} refer{'s' if len(users) == 1 else ''} to it in other ways: {each}{cut}"
