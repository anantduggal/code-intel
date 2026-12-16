"""Format context from a revision snapshot or batched database reads."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref, format_total_header, qualified_name_of
from code_intel.mcp.hints import context_hints
from code_intel.mcp.scope import ScopeType, build_scope_clause
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.skills import scoped_guidance

logger = logging.getLogger(__name__)

#: Docstring characters shown; the rest is summarised as "(+N chars)" (a long docstring buried the callers).
_DOCSTRING_CHARS = 600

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
_COL_REPO = 15
_COL_METADATA = 16

_TOP_N = 10
_COMMUNITY_PEERS = 5


def format_context(
    symbol_id: str,
    adapter: KuzuAdapter | ServingGraph,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
    source_roots: dict[str, Path] | None = None,
) -> str:
    """Build a 360-degree context view for a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: KuzuAdapter for Cypher queries.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact overview with counts only.
            ``["all"]`` = full output. ``["callers"]`` = expand only callers.
            Valid tags: callers, callees, processes, community, heritage, types, skills, all.
        source_roots: Source directories for optional skill discovery.
        scope: Repo filter for callers/callees/outgoing edges. None = all repos.

    Returns:
        Structured markdown with identity, callers, callees, processes,
        community, heritage, and types sections.
    """
    # Q1: find_node (kept as-is)
    row = adapter.find_node(symbol_id)
    if row is None:
        return (
            staleness_header
            + "## Symbol Not Found\n\n"
            + f"No symbol with ID `{symbol_id}` exists in the graph.\n\n"
            + "Run **query** first to search for valid symbol IDs."
        )

    t0 = time.monotonic()

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])

    parts: list[str] = []

    # -- Staleness header --
    if staleness_header:
        parts.append(staleness_header)

    # -- Identity section (always full) --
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
        if len(docstring) > _DOCSTRING_CHARS:
            docstring = docstring[:_DOCSTRING_CHARS].rstrip() + f" ... (+{len(docstring) - _DOCSTRING_CHARS} chars)"
        parts.append(f"**Docstring:**\n```\n{docstring}\n```")
    parts.append("")

    # Filter before truncating so scoped counts and displayed rows agree.
    if isinstance(adapter, ServingGraph):
        callers, callees, n_callers, n_callees = adapter.context_calls(symbol_id, _TOP_N, scope)
    else:
        callers, callees = _query_callers_callees(adapter, symbol_id, _TOP_N, scope=scope)
        n_callers, n_callees = _count_callers_callees(adapter, symbol_id, scope=scope)

    # -- Callers (the count is the true total, not the length of the capped list) --
    if expand_all or "callers" in expand:
        parts.append(format_total_header("Callers", n_callers, len(callers)))
        parts.append(_format_edge_list(callers) if callers else "(none)")
        if n_callers > len(callers):
            parts.append(f"+{n_callers - len(callers)} more: the callers tool lists them all.")
        parts.append("")
    else:
        parts.append(f"Callers: {n_callers}")

    # -- Callees --
    if expand_all or "callees" in expand:
        parts.append(format_total_header("Callees", n_callees, len(callees)))
        parts.append(_format_edge_list(callees) if callees else "(none)")
        if n_callees > len(callees):
            parts.append(f"+{n_callees - len(callees)} more.")
        parts.append("")
    else:
        parts.append(f"Callees: {n_callees}")

    # Q3: outgoing non-CALLS edges (processes, community, heritage parents, types)
    outgoing = _query_outgoing_edges(adapter, symbol_id, scope=scope)

    # -- Processes --
    processes = outgoing.get("STEP_IN_PROCESS", [])
    if expand_all or "processes" in expand:
        parts.append(f"## Processes ({len(processes)})")
        if processes:
            for proc in processes:
                parts.append(f"- {proc['name']}")
        else:
            parts.append("(none)")
        parts.append("")
    else:
        parts.append(f"Processes: {len(processes)}")

    # -- Community --
    member_of = outgoing.get("MEMBER_OF", [])
    if expand_all or "community" in expand:
        parts.append("## Community")
        if member_of:
            comm = member_of[0]
            comm_id = comm["id"]
            comm_name = comm["name"]
            comm_metadata = comm.get("metadata")
            meta_str = ""
            if comm_metadata:
                meta_str = f" | size: {comm_metadata}" if isinstance(comm_metadata, int) else f" | {comm_metadata}"
            parts.append(f"**{comm_name}**{meta_str}\n")
            # Q4 (conditional): community peers
            peers = _query_community_peers(adapter, comm_id, symbol_id, _COMMUNITY_PEERS)
            if peers:
                parts.append(f"Top {len(peers)} peers:")
                for peer in peers:
                    parts.append(f"- {format_symbol_ref(peer['name'], peer['file_path'], None)} ({peer['kind']})")
            else:
                parts.append("(no peers)")
        else:
            parts.append("(none)")
        parts.append("")
    else:
        if member_of:
            comm_name = member_of[0]["name"]
            comm_id = member_of[0]["id"]
            if isinstance(adapter, ServingGraph):
                count = adapter.peer_count(comm_id, symbol_id, _COMMUNITY_PEERS)
            else:
                count = len(_query_community_peers(adapter, comm_id, symbol_id, _COMMUNITY_PEERS))
            parts.append(f"Community: {comm_name} ({count} peers)")
        else:
            parts.append("Community: (none)")

    # -- Heritage --
    heritage_parents = outgoing.get("EXTENDS", []) + outgoing.get("IMPLEMENTS", [])
    # Q3b: incoming heritage children
    children = _query_incoming_heritage(adapter, symbol_id)
    total_heritage = len(heritage_parents) + len(children)
    if expand_all or "heritage" in expand:
        parts.append(f"## Heritage ({total_heritage})")
        if heritage_parents:
            for p in heritage_parents:
                parts.append(f"- extends {format_symbol_ref(p['name'], '', None)} ({p['rel_type'].lower()})")
        if children:
            for c in children:
                parts.append(f"- extended by {format_symbol_ref(c['name'], '', None)} ({c['rel_type'].lower()})")
        if not heritage_parents and not children:
            parts.append("(none)")
        parts.append("")
    else:
        parts.append(f"Heritage: {total_heritage}")

    # -- Types --
    types = outgoing.get("USES_TYPE", [])
    if expand_all or "types" in expand:
        parts.append(f"## Types ({len(types)})")
        if types:
            for t in types:
                parts.append(f"- {format_symbol_ref(t['name'], t['file_path'], None)} ({t['kind']})")
        else:
            parts.append("(none)")
        parts.append("")
    else:
        parts.append(f"Types: {len(types)}")

    if source_roots and (expand_all or "skills" in expand):
        references = scoped_guidance(file_path, source_roots)
        if references:
            parts.append("## Local guidance (paths only)")
            parts.extend(f"- `{ref}`" for ref in references)
            parts.append("")

    # -- Next-step hints --
    if include_hints:
        parts.append(
            context_hints(
                caller_count=len(callers),
                callee_count=len(callees),
                has_processes=len(processes) > 0,
                is_dead=None,
            )
        )

    logger.debug("Context queries completed in %.3fs", time.monotonic() - t0)

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Internal query helpers (consolidated)
# ---------------------------------------------------------------------------


def _query_callers_callees(
    adapter: KuzuAdapter, symbol_id: str, limit: int, scope: ScopeType = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Q2: Fetch callers and callees in a single UNION ALL query.

    Each sub-query has its own ORDER BY / LIMIT so the DB does the work.
    Python partitions by the 'direction' column.

    When ``scope`` is set, only callers/callees matching the repo scope are returned.
    """
    caller_clause, caller_params = build_scope_clause("caller", scope, param_name="scope_caller")
    callee_clause, callee_params = build_scope_clause("callee", scope, param_name="scope_callee")
    cypher = (
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        f"WHERE target.id = $sid AND r.type = 'CALLS'{caller_clause} "
        "RETURN caller.id, caller.name, caller.kind, caller.file_path, caller.start_line, r.confidence, 'caller' "
        "ORDER BY r.confidence DESC, caller.file_path, caller.start_line, caller.id LIMIT $lim "
        "UNION ALL "
        "MATCH (source:CodeNode)-[r2:CodeRelation]->(callee:CodeNode) "
        f"WHERE source.id = $sid AND r2.type = 'CALLS'{callee_clause} "
        "RETURN callee.id, callee.name, callee.kind, callee.file_path, callee.start_line, r2.confidence, 'callee' "
        "ORDER BY r2.confidence DESC, callee.file_path, callee.start_line, callee.id LIMIT $lim"
    )
    params: dict[str, Any] = {"sid": symbol_id, "lim": limit}
    params.update(caller_params)
    params.update(callee_params)
    rows = adapter.query(cypher, params)

    callers: list[dict[str, Any]] = []
    callees: list[dict[str, Any]] = []
    for r in rows:
        entry = {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": r[5],
        }
        if r[6] == "caller":
            callers.append(entry)
        else:
            callees.append(entry)

    return callers, callees


def _query_outgoing_edges(
    adapter: KuzuAdapter | ServingGraph, symbol_id: str, scope: ScopeType = None
) -> dict[str, list[dict[str, Any]]]:
    """Q3: Fetch all outgoing non-CALLS edges in a single query.

    Covers: STEP_IN_PROCESS, MEMBER_OF, EXTENDS, IMPLEMENTS, USES_TYPE.
    Returns dict keyed by edge type.

    When ``scope`` is set, only targets matching the repo scope are returned.
    """
    if isinstance(adapter, ServingGraph):
        return adapter.relations(symbol_id, scope)
    scope_clause, scope_params = build_scope_clause("other", scope)
    cypher = (
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(other:CodeNode) "
        f"WHERE sym.id = $sid AND r.type <> 'CALLS'{scope_clause} "
        "RETURN other.id, other.name, other.kind, other.file_path, r.type, other.metadata "
        "ORDER BY r.type, other.file_path, other.start_line, other.id"
    )
    params: dict[str, Any] = {"sid": symbol_id}
    params.update(scope_params)
    rows = adapter.query(cypher, params)

    result: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        edge_type = r[4]
        entry: dict[str, Any] = {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "rel_type": edge_type,
            "metadata": r[5],
        }
        result.setdefault(edge_type, []).append(entry)

    return result


def _query_incoming_heritage(adapter: KuzuAdapter | ServingGraph, symbol_id: str) -> list[dict[str, Any]]:
    """Q3b: Fetch incoming EXTENDS/IMPLEMENTS edges (heritage children)."""
    if isinstance(adapter, ServingGraph):
        return adapter.children(symbol_id)
    cypher = (
        "MATCH (child:CodeNode)-[r:CodeRelation]->(sym:CodeNode) "
        "WHERE sym.id = $sid AND (r.type = 'EXTENDS' OR r.type = 'IMPLEMENTS') "
        "RETURN child.id, child.name, child.kind, r.type "
        "ORDER BY r.type, child.file_path, child.start_line, child.id"
    )
    rows = adapter.query(cypher, {"sid": symbol_id})
    return [{"id": r[0], "name": r[1], "kind": r[2], "rel_type": r[3]} for r in rows]


def _query_community_peers(
    adapter: KuzuAdapter | ServingGraph, comm_id: str, symbol_id: str, limit: int
) -> list[dict[str, Any]]:
    """Q4 (conditional): Fetch community peers, excluding the target symbol."""
    if isinstance(adapter, ServingGraph):
        return adapter.peers(comm_id, symbol_id, limit)
    cypher = (
        "MATCH (peer:CodeNode)-[r:CodeRelation]->(comm:CodeNode) "
        "WHERE comm.id = $cid AND r.type = 'MEMBER_OF' AND peer.id <> $sid "
        "RETURN peer.id, peer.name, peer.kind, peer.file_path "
        "ORDER BY peer.file_path, peer.start_line, peer.id LIMIT $lim"
    )
    rows = adapter.query(cypher, {"cid": comm_id, "sid": symbol_id, "lim": limit})
    return [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3]} for r in rows]


def _count_callers_callees(adapter: KuzuAdapter, symbol_id: str, scope: ScopeType = None) -> tuple[int, int]:
    """True numbers of distinct callers and callees (the lists themselves are capped at the top N)."""
    caller_clause, caller_params = build_scope_clause("caller", scope, param_name="scope_caller")
    callee_clause, callee_params = build_scope_clause("callee", scope, param_name="scope_callee")
    n_callers = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        f"WHERE target.id = $sid AND r.type = 'CALLS'{caller_clause} RETURN count(DISTINCT caller.id)",
        {"sid": symbol_id, **caller_params},
    )[0][0]
    n_callees = adapter.query(
        "MATCH (source:CodeNode)-[r:CodeRelation]->(callee:CodeNode) "
        f"WHERE source.id = $sid AND r.type = 'CALLS'{callee_clause} RETURN count(DISTINCT callee.id)",
        {"sid": symbol_id, **callee_params},
    )[0][0]
    return int(n_callers), int(n_callees)


def _format_edge_list(edges: list[dict[str, Any]]) -> str:
    """One bullet per edge: the name tools accept back (``Cart.add_item``) and file:line; doubtful edges marked."""
    lines: list[str] = []
    for e in edges:
        ref = format_symbol_ref(qualified_name_of(e["id"], e["name"]), e["file_path"], e["start_line"])
        conf = e.get("confidence")
        lines.append(f"- {ref}" + (" (uncertain)" if conf is not None and conf < 0.8 else ""))
    return "\n".join(lines)
