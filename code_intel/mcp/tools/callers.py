"""callers tool: the direct callers of one symbol, answer first."""

from __future__ import annotations

from typing import Any

from code_intel.mcp.formatting import format_symbol_ref, qualified_name_of
from code_intel.mcp.serving import ServingGraph

#: Most callers listed in one answer (the total is always given).
MAX_CALLERS = 50

#: Calls resolved below this confidence are marked, so a guess does not read as a fact.
_CONFIDENT = 0.8


def format_callers(node_id: str, adapter: Any, staleness_header: str = "", limit: int = MAX_CALLERS) -> str:
    target = adapter.find_node(node_id)
    if target is None:
        return staleness_header + f"No symbol with id `{node_id}`."
    if isinstance(adapter, ServingGraph):
        rows = [(*n[:5], conf) for n, conf in adapter.calls(node_id, incoming=True)]
    else:
        rows = adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE t.id = $id AND r.type = 'CALLS' "
            "RETURN c.id, c.name, c.kind, c.file_path, c.start_line, r.confidence "
            "ORDER BY r.confidence DESC, c.file_path, c.start_line, c.id",
            {"id": node_id},
        )
    name = qualified_name_of(node_id)
    file_path = node_id.split(":")[0]
    start = target[4] if len(target) > 4 and isinstance(target[4], int) else None
    head = f"## Callers of {format_symbol_ref(name, file_path, start)}: {len(rows)}\n"
    if not rows:
        return staleness_header + head + "\nNo calls to it were found in the indexed code (dynamic calls are not seen)."
    lines = [head]
    for n, (cid, cname, ckind, cpath, cline, conf) in enumerate(rows[:limit], 1):
        doubt = " (uncertain)" if conf is not None and conf < _CONFIDENT else ""
        lines.append(f"{n}. {format_symbol_ref(qualified_name_of(cid, cname), cpath, cline)} ({ckind}){doubt}")
    if len(rows) > limit:
        lines.append(f"\n{len(rows) - limit} more not shown. For all of them use cypher, or impact for transitive callers.")
    return staleness_header + "\n".join(lines)
