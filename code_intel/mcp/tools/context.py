"""Context tool implementation for the code-intelligence MCP server.

Provides a 360-degree view of any symbol: callers, callees, processes,
community, types, and heritage -- all via Cypher queries against the
KuzuDB graph.
"""

from __future__ import annotations

from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_count_header, format_symbol_ref
from code_intel.mcp.hints import context_hints

# KuzuAdapter.find_node returns n.* columns in this order:
_COL_ID = 0
_COL_NAME = 1
_COL_KIND = 2
_COL_FILE_PATH = 3
_COL_START_LINE = 4
_COL_END_LINE = 5
_COL_DOCSTRING = 6
_COL_SIZE_BYTES = 7
_COL_LINE_COUNT = 8
_COL_QUALIFIED_NAME = 9
_COL_DECORATORS = 10
_COL_PARAMETERS = 11
_COL_IS_ASYNC = 12
_COL_IS_TEST = 13
_COL_SOURCE = 14
_COL_METADATA = 15

_TOP_N = 10
_COMMUNITY_PEERS = 5


def format_context(symbol_id: str, adapter: KuzuAdapter, staleness_header: str) -> str:
    """Build a 360-degree context view for a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: KuzuAdapter for Cypher queries.
        staleness_header: Pre-formatted staleness warning (may be empty).

    Returns:
        Structured markdown with identity, callers, callees, processes,
        community, heritage, and types sections.
    """
    row = adapter.find_node(symbol_id)
    if row is None:
        return (
            staleness_header
            + "## Symbol Not Found\n\n"
            + f"No symbol with ID `{symbol_id}` exists in the graph.\n\n"
            + "Run **query** first to search for valid symbol IDs."
        )

    parts: list[str] = []

    # -- Staleness header --
    if staleness_header:
        parts.append(staleness_header)

    # -- Identity section --
    name = row[_COL_NAME]
    kind = row[_COL_KIND]
    file_path = row[_COL_FILE_PATH]
    start_line = row[_COL_START_LINE]
    docstring = row[_COL_DOCSTRING]
    parameters = row[_COL_PARAMETERS]

    parts.append(f"# {name}\n")
    loc = f"{file_path}:{start_line}" if start_line is not None else file_path
    parts.append(f"**Kind:** {kind} | **File:** {loc}")
    if parameters:
        parts.append(f"**Signature:** {parameters}")
    if docstring:
        parts.append(f"**Docstring:**\n```\n{docstring}\n```")
    parts.append("")

    # -- Callers --
    caller_total = _count_edges(adapter, symbol_id, "CALLS", incoming=True)
    callers = _top_edges(adapter, symbol_id, "CALLS", incoming=True, limit=_TOP_N)
    parts.append(format_count_header("Callers", len(callers), caller_total))
    parts.append(_format_edge_list(callers) if callers else "(none)")
    parts.append("")

    # -- Callees --
    callee_total = _count_edges(adapter, symbol_id, "CALLS", incoming=False)
    callees = _top_edges(adapter, symbol_id, "CALLS", incoming=False, limit=_TOP_N)
    parts.append(format_count_header("Callees", len(callees), callee_total))
    parts.append(_format_edge_list(callees) if callees else "(none)")
    parts.append("")

    # -- Processes --
    processes = _query_processes(adapter, symbol_id)
    parts.append(f"## Processes ({len(processes)})")
    if processes:
        for proc_name in processes:
            parts.append(f"- {proc_name}")
    else:
        parts.append("(none)")
    parts.append("")

    # -- Community --
    community_info = _query_community(adapter, symbol_id)
    parts.append("## Community")
    if community_info:
        comm_name, comm_metadata, peers = community_info
        meta_str = ""
        if comm_metadata:
            meta_str = f" | size: {comm_metadata}" if isinstance(comm_metadata, int) else f" | {comm_metadata}"
        parts.append(f"**{comm_name}**{meta_str}\n")
        if peers:
            parts.append(f"Top {len(peers)} peers:")
            for peer in peers:
                parts.append(f"- {format_symbol_ref(peer['name'], peer['file_path'], None)} ({peer['kind']})")
        else:
            parts.append("(no peers)")
    else:
        parts.append("(none)")
    parts.append("")

    # -- Heritage --
    parents, children = _query_heritage(adapter, symbol_id)
    total_heritage = len(parents) + len(children)
    parts.append(f"## Heritage ({total_heritage})")
    if parents:
        for p in parents:
            parts.append(f"- extends {format_symbol_ref(p['name'], '', None)} ({p['rel_type'].lower()})")
    if children:
        for c in children:
            parts.append(f"- extended by {format_symbol_ref(c['name'], '', None)} ({c['rel_type'].lower()})")
    if not parents and not children:
        parts.append("(none)")
    parts.append("")

    # -- Types --
    types = _query_types(adapter, symbol_id)
    parts.append(f"## Types ({len(types)})")
    if types:
        for t in types:
            parts.append(f"- {format_symbol_ref(t['name'], t['file_path'], None)} ({t['kind']})")
    else:
        parts.append("(none)")
    parts.append("")

    # -- Next-step hints --
    parts.append(
        context_hints(
            caller_count=caller_total,
            callee_count=callee_total,
            has_processes=len(processes) > 0,
            is_dead=None,
        )
    )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Internal query helpers
# ---------------------------------------------------------------------------


def _count_edges(adapter: KuzuAdapter, symbol_id: str, edge_type: str, *, incoming: bool) -> int:
    """Count edges of a given type to/from a symbol."""
    if incoming:
        cypher = "MATCH (other:CodeNode)-[r:CodeRelation]->(target:CodeNode) WHERE target.id = $symbol_id AND r.type = $edge_type RETURN count(other)"
    else:
        cypher = "MATCH (source:CodeNode)-[r:CodeRelation]->(other:CodeNode) WHERE source.id = $symbol_id AND r.type = $edge_type RETURN count(other)"
    rows = adapter.query(cypher, {"symbol_id": symbol_id, "edge_type": edge_type})
    return int(rows[0][0]) if rows else 0


def _top_edges(
    adapter: KuzuAdapter,
    symbol_id: str,
    edge_type: str,
    *,
    incoming: bool,
    limit: int,
) -> list[dict[str, Any]]:
    """Return top N connected symbols sorted by confidence DESC."""
    if incoming:
        cypher = (
            "MATCH (other:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
            "WHERE target.id = $symbol_id AND r.type = $edge_type "
            "RETURN other.id, other.name, other.kind, other.file_path, other.start_line, r.confidence "
            "ORDER BY r.confidence DESC LIMIT $limit"
        )
    else:
        cypher = (
            "MATCH (source:CodeNode)-[r:CodeRelation]->(other:CodeNode) "
            "WHERE source.id = $symbol_id AND r.type = $edge_type "
            "RETURN other.id, other.name, other.kind, other.file_path, other.start_line, r.confidence "
            "ORDER BY r.confidence DESC LIMIT $limit"
        )
    rows = adapter.query(cypher, {"symbol_id": symbol_id, "edge_type": edge_type, "limit": limit})
    return [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": r[5],
        }
        for r in rows
    ]


def _format_edge_list(edges: list[dict[str, Any]]) -> str:
    """Format a list of edge results as markdown bullets."""
    lines: list[str] = []
    for e in edges:
        ref = format_symbol_ref(e["name"], e["file_path"], e["start_line"])
        lines.append(f"- {ref} (confidence: {e['confidence']:.1f})")
    return "\n".join(lines)


def _query_processes(adapter: KuzuAdapter, symbol_id: str) -> list[str]:
    """Return process names for a symbol."""
    rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'STEP_IN_PROCESS' RETURN proc.name",
        {"symbol_id": symbol_id},
    )
    return [r[0] for r in rows]


def _query_community(
    adapter: KuzuAdapter,
    symbol_id: str,
) -> tuple[str, Any, list[dict[str, Any]]] | None:
    """Return (community_name, metadata, peers) or None."""
    # Find the community this symbol belongs to
    comm_rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(comm:CodeNode) "
        "WHERE sym.id = $symbol_id AND r.type = 'MEMBER_OF' "
        "RETURN comm.id, comm.name, comm.metadata",
        {"symbol_id": symbol_id},
    )
    if not comm_rows:
        return None

    comm_id = comm_rows[0][0]
    comm_name = comm_rows[0][1]
    comm_metadata = comm_rows[0][2]

    # Find top peers in the same community
    peer_rows = adapter.query(
        "MATCH (peer:CodeNode)-[r:CodeRelation]->(comm:CodeNode) "
        "WHERE comm.id = $comm_id AND r.type = 'MEMBER_OF' AND peer.id <> $symbol_id "
        "RETURN peer.id, peer.name, peer.kind, peer.file_path "
        "LIMIT $limit",
        {"comm_id": comm_id, "symbol_id": symbol_id, "limit": _COMMUNITY_PEERS},
    )
    peers = [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3]} for r in peer_rows]
    return comm_name, comm_metadata, peers


def _query_heritage(
    adapter: KuzuAdapter,
    symbol_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (parents, children) for heritage edges."""
    # Parents: symbol extends/implements something
    parent_rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(parent:CodeNode) "
        "WHERE sym.id = $symbol_id AND (r.type = 'EXTENDS' OR r.type = 'IMPLEMENTS') "
        "RETURN parent.id, parent.name, parent.kind, r.type",
        {"symbol_id": symbol_id},
    )
    parents = [{"id": r[0], "name": r[1], "kind": r[2], "rel_type": r[3]} for r in parent_rows]

    # Children: something extends/implements this symbol
    child_rows = adapter.query(
        "MATCH (child:CodeNode)-[r:CodeRelation]->(sym:CodeNode) "
        "WHERE sym.id = $symbol_id AND (r.type = 'EXTENDS' OR r.type = 'IMPLEMENTS') "
        "RETURN child.id, child.name, child.kind, r.type",
        {"symbol_id": symbol_id},
    )
    children = [{"id": r[0], "name": r[1], "kind": r[2], "rel_type": r[3]} for r in child_rows]

    return parents, children


def _query_types(adapter: KuzuAdapter, symbol_id: str) -> list[dict[str, Any]]:
    """Return types used by a symbol."""
    rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(typ:CodeNode) "
        "WHERE sym.id = $symbol_id AND r.type = 'USES_TYPE' "
        "RETURN typ.id, typ.name, typ.kind, typ.file_path",
        {"symbol_id": symbol_id},
    )
    return [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3]} for r in rows]
