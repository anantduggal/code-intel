"""callers tool: the direct callers of one symbol, answer first."""

from __future__ import annotations

from typing import Any

from code_intel.mcp.formatting import format_symbol_ref, qualified_name_of, stable_key
from code_intel.mcp.tools.impact import _batch_query_callers, how_called, places_of_users

#: Most callers listed in one answer (the total is always given).
MAX_CALLERS = 50


def format_callers(node_id: str, adapter: Any, staleness_header: str = "", limit: int = MAX_CALLERS) -> str:
    target = adapter.find_node(node_id)
    if target is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    calls = [row for row in _batch_query_callers(adapter, [node_id]) if row["via"] == "CALLS"]
    places = places_of_users(adapter, calls)
    best = {}
    for row in calls:
        if row["id"] not in best or row["confidence"] > best[row["id"]]["confidence"]:
            best[row["id"]] = row
    rows = sorted(best.values(), key=stable_key)
    name = qualified_name_of(node_id)
    file_path = node_id.split(":")[0]
    start = target[4] if len(target) > 4 and isinstance(target[4], int) else None
    head = f"## Callers of {format_symbol_ref(name, file_path, start)}: {len(rows)}\n"
    if not rows:
        return staleness_header + head + "\nNo calls to it were found in the indexed code (dynamic calls are not seen)."
    lines = [head]
    for n, row in enumerate(rows[:limit], 1):
        ref = format_symbol_ref(qualified_name_of(row["id"], row["name"]), row["file_path"], row["start_line"])
        lines.append(f"{n}. {ref} ({row['kind']}){how_called(row, places.get((row['id'], 'CALLS'), []))}")
    if len(rows) > limit:
        lines.append(f"\n{len(rows) - limit} more not shown. For all of them use cypher, or impact for transitive callers.")
    return staleness_header + "\n".join(lines)
