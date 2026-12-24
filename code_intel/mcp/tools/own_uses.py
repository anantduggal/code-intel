"""Where a class is built by its own members (``Node(..)`` in a method of ``Node``).

Its members change with it, so they are none of its dependents, and no count has them. But who changes how it is built has to
change these places too, so every answer to "who uses it" tells them in a line of their own.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from code_intel.constants import BUILT, MAKES_SELF, RUNS
from code_intel.db import GraphStore
from code_intel.graph import Place, SurePlace, joined_places, places_of, sure_places
from code_intel.mcp.formatting import format_places
from code_intel.mcp.serving import METADATA, ServingGraph
from code_intel.mcp.tools.impact import _METHOD_OWNERS, _seed_members, _stored_into

_MOST_LINES = 50  # that one line of an answer names


def own_uses(adapter: GraphStore | ServingGraph, symbol_id: str) -> list[dict[str, Any]]:
    """The members of a class that build it, each with the places as ``called_at``, in the order of the text; none
    for another symbol. One member that calls another is none, except in Rust, where a function of the type builds it."""
    if symbol_id.rsplit(":", 1)[-1] not in _METHOD_OWNERS:
        return []
    members = set(_seed_members(adapter, symbol_id))
    found: defaultdict[str, list[SurePlace]] = defaultdict(list)
    built: defaultdict[str, list[Place]] = defaultdict(list)
    makes: dict[str, bool] = {}
    for user, target, via, confidence, stored in _stored_into(adapter, {symbol_id, *members}):
        if user not in members:
            continue
        metadata = json.loads(stored)
        if target != symbol_id:
            if target not in makes:
                makes[target] = _makes_self(adapter, target)
            if not makes[target]:
                continue
        elif via == "USES_TYPE":  # a type that is only named, as in a signature, builds nothing
            built[user] += [[line] for line in metadata.get(BUILT, ())]
            continue
        elif via not in RUNS:  # it extends it, or uses an object that is built elsewhere
            continue
        found[user] += sure_places(confidence, places_of(metadata))
    if (own := adapter.find_node(symbol_id)) is not None and own[METADATA]:  # its fields are no symbols
        built[symbol_id] += [[line] for line in json.loads(own[METADATA]).get(BUILT, ())]
    rows = []
    for user in dict.fromkeys((*found, *built)):
        places = sorted([*joined_places(found[user]), *built[user]], key=lambda at: at[0])
        if places and (row := adapter.find_node(user)) is not None:
            rows.append(dict(zip(("id", "name", "kind", "file_path", "start_line"), row, strict=False), called_at=places))
    home = symbol_id.split(":", 1)[0]
    return sorted(rows, key=lambda r: (r["file_path"] != home, r["file_path"], r["called_at"][0][0], r["id"]))


def _makes_self(adapter: GraphStore | ServingGraph, member: str) -> bool:
    row = adapter.find_node(member)
    return bool(row and row[METADATA] and json.loads(row[METADATA]).get(MAKES_SELF))


def own_uses_line(symbol_id: str, rows: list[dict[str, Any]]) -> str:
    """``In the class itself: 3 lines, 5, 9 (2 times), more.go:14``; "" without any. Lines, since not every language's links say
    where on its line a call stands; of many the first, and how many more."""
    if not rows:
        return ""
    by_file: defaultdict[str, defaultdict[int, list[Place]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        for at in row["called_at"]:
            by_file[row["file_path"]][at[0]].append(at)
    count, home, told, left = sum(map(len, by_file.values())), symbol_id.split(":", 1)[0], list[str](), _MOST_LINES
    for path, lines in by_file.items():
        if first := sorted(lines)[:left]:
            left -= len(first)
            told.append(
                f"{'' if path == home else f'{path}:'}{format_places([at for line in first for at in lines[line]], most=_MOST_LINES)}"
            )
    more = f" and {count - _MOST_LINES} more" if count > _MOST_LINES else ""
    return f"In the {_word(symbol_id)} itself: {count} line{'' if count == 1 else 's'}, {', '.join(told)}{more}"


def outside_of(symbol_id: str, has_own: bool) -> str:
    """What "no callers" has to add where the class has uses of its own: `` outside of the class``."""
    return f" outside of the {_word(symbol_id)}" if has_own else ""


def _word(symbol_id: str) -> str:
    return symbol_id.rsplit(":", 1)[-1].lower()
