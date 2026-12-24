"""callers tool: the direct callers of one symbol, answer first."""

from __future__ import annotations

from typing import Any

from code_intel.mcp.formatting import format_symbol_ref, qualified_name_of, stable_key
from code_intel.mcp.tools.impact import _batch_query_callers, how_through

#: Most callers listed in one answer (the total is always given).
MAX_CALLERS = 50

#: Calls resolved below this confidence are marked, so a guess does not read as a fact.
_CONFIDENT = 0.8


def format_callers(node_id: str, adapter: Any, staleness_header: str = "", limit: int = MAX_CALLERS) -> str:
    target = adapter.find_node(node_id)
    if target is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    best = {}
    for row in _batch_query_callers(adapter, [node_id]):
        if row["via"] == "CALLS" and (row["id"] not in best or row["confidence"] > best[row["id"]]["confidence"]):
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
        doubt = " (uncertain)" if row["confidence"] < _CONFIDENT else ""
        if "through" in row:
            doubt = f" ({how_through(row)})"
        lines.append(
            f"{n}. {format_symbol_ref(qualified_name_of(row['id'], row['name']), row['file_path'], row['start_line'])} ({row['kind']}){doubt}"
        )
    if len(rows) > limit:
        lines.append(f"\n{len(rows) - limit} more not shown. For all of them use cypher, or impact for transitive callers.")
    return staleness_header + "\n".join(lines)
