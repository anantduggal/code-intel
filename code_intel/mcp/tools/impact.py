"""Impact tool implementation for the code-intelligence MCP server.

Performs blast-radius analysis via Python-side BFS over reverse dependent edges
(``DEPENDENT_EDGE_WEIGHTS``), classifying affected symbols
into three confidence tiers: WILL BREAK, LIKELY AFFECTED, and MAY NEED TESTING.
A class, interface, enum or file is reached through its members too. Downstream callees are a
separate ranked tier after the callers (for a test seed: what the test exercises).

The server and the batched Cypher fallback share the traversal and ranking rules.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection
from typing import Any

from code_intel.constants import CONSTRUCTOR_INIT, RUNS
from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref, stable_key
from code_intel.mcp.hints import impact_hints
from code_intel.mcp.scope import ScopeType, filter_results_by_scope
from code_intel.mcp.serving import ServingGraph

logger = logging.getLogger(__name__)

# Tier names in display order.
_TIER_WILL_BREAK = "WILL BREAK"
_TIER_LIKELY_AFFECTED = "LIKELY AFFECTED"
_TIER_MAY_NEED_TESTING = "MAY NEED TESTING"
_TIER_ORDER = [_TIER_WILL_BREAK, _TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING]

# Cumulative confidence thresholds for tier classification.
_CUMULATIVE_WILL_BREAK_THRESHOLD = 0.7
_CUMULATIVE_LIKELY_AFFECTED_THRESHOLD = 0.3

# Maximum symbols displayed per tier before truncation.
_MAX_PER_TIER = 20

# Edges whose source depends on their target, and the weight a path through each carries.
# A subclass breaks with its base, code that passes a function on (``items.map(parse)``) with the function, and a React
# component with one it renders and a hook it uses; an importer breaks on a rename; a type use rarely breaks at runtime.
DEPENDENT_EDGE_WEIGHTS: dict[str, float] = {
    **dict.fromkeys(RUNS, 1.0),
    "REFERENCES": 1.0,
    "EXTENDS": 1.0,
    "IMPLEMENTS": 1.0,
    "IMPORTS": 0.9,
    "USES_TYPE": 0.8,
}
# A def or class nested in a def is returned, passed or registered by its owner (``return wrapper``, a decorated
# tool function inside ``register_*``, ``formatter_class = Fancy``), so the owner depends on it. Only DEFINES from a
# Function/Method to one of NESTED_KINDS is such a nesting; a class's or file's DEFINES never count (members are
# seeds, see _seed_members), so a method of a class nested in a def reaches the def only through its callers.
NESTED_KINDS = ("Function", "Class")
_NESTED_DEF_WEIGHT = 0.9
# The kinds of the types that a language gives methods.
_METHOD_OWNERS = ("Class", "Interface", "Enum")


def is_dependent_edge(edge_type: str, source_kind: str, target_kind: str) -> bool:
    """Whether an edge's source depends on its target. The one rule for cold queries and the hot hubs."""
    return edge_type in DEPENDENT_EDGE_WEIGHTS or (
        edge_type == "DEFINES" and source_kind in ("Function", "Method") and target_kind in NESTED_KINDS)


def dependent_weight(edge_type: str) -> float:
    """The weight a path through a dependent edge carries (see ``is_dependent_edge``)."""
    return DEPENDENT_EDGE_WEIGHTS.get(edge_type, _NESTED_DEF_WEIGHT)


_EDGE_RANK = {edge_type: rank for rank, edge_type in enumerate([*DEPENDENT_EDGE_WEIGHTS, "DEFINES"])}


def _edge_order(dependent: dict[str, Any]) -> tuple[int, str, str]:
    """One order for the edges into a symbol: a call before a type use, then by id. Who keeps the first of equally sure
    edges then names the same reason and the same target, whatever order the graph was stored in."""
    return _EDGE_RANK[dependent["via"]], dependent["id"], dependent["target_id"]


# Downstream tier: what the symbol itself calls (depth 1), ranked after every caller.
_TIER_CALLEES = "CALLS INTO (downstream)"
_TIER_EXERCISED = "EXERCISED BY THIS TEST"
_MAX_CALLEES = 20

# Files shown in the ranked "likely to change with it" line.
_TOP_FILES_K = 5
_MAX_TEST_FILES = 8

_NOT_TRACKED = (
    "No dependents found in the graph. That is not proof that nothing depends on it: calls through dynamic dispatch, "
    "string lookups (getattr, registries, config) and code outside this repo are not tracked."
)


def format_impact(
    symbol_id: str,
    adapter: KuzuAdapter | ServingGraph,
    max_depth: int,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    """Analyse the blast radius of changing a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: KuzuAdapter for Cypher queries.
        max_depth: Maximum BFS depth (default 3).
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact summary with counts only.
            ``["all"]`` = full output. ``["will_break"]`` = expand only that tier.
            Valid tags: will_break, likely_affected, may_need_testing, processes, all.
        scope: Repo filter applied to BFS output (traversal crosses repos, display filters).

    Returns:
        Structured markdown with tiered impact classification and affected
        processes.
    """
    row = adapter.find_node(symbol_id)
    if row is None:
        return (
            staleness_header
            + "## Symbol Not Found\n\n"
            + f"No symbol with ID `{symbol_id}` exists in the graph.\n\n"
            + "Run **query** first to search for valid symbol IDs."
        )

    symbol_name = row[1]  # name column
    if isinstance(adapter, ServingGraph):
        seed_is_test, seed_file, seed_meta = adapter.seed_info(symbol_id)
    else:
        seed_info = adapter.query(
            "MATCH (n:CodeNode) WHERE n.id = $id RETURN n.is_test, n.file_path, n.metadata", {"id": symbol_id}
        )
        seed_is_test, seed_file, seed_meta = seed_info[0] if seed_info else (False, "", None)
    seed_is_test = bool(seed_is_test) or _is_test_path(seed_file or "")

    # -- Batch BFS traversal + process grouping --
    start = time.perf_counter()
    tiers = _batch_bfs(adapter, symbol_id, max_depth)
    callees = _batch_callees(adapter, symbol_id)

    # Filter BFS output by scope (traverse all repos, filter display)
    if scope is not None:
        tiers = _filter_tiers_by_scope(tiers, scope)
        callees = filter_results_by_scope(callees, scope, node_id_attr="id")
    callee_tier = _TIER_EXERCISED if seed_is_test else _TIER_CALLEES

    tier_processes = _batch_process_lookup(adapter, tiers)
    elapsed = time.perf_counter() - start
    logger.debug("Impact BFS completed in %.3fs", elapsed)

    all_process_names: set[str] = set()
    for procs in tier_processes.values():
        all_process_names.update(procs)

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])

    # Tag mapping: include tag -> tier display name
    _TAG_TO_TIER = {
        "will_break": _TIER_WILL_BREAK,
        "likely_affected": _TIER_LIKELY_AFFECTED,
        "may_need_testing": _TIER_MAY_NEED_TESTING,
    }

    # -- Format response --
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append(f"# Impact Analysis: {symbol_name}\n")

    # Summary line (always shown -- this IS the compact output)
    tier_counts = {t: len(tiers[t]) for t in _TIER_ORDER}
    total = sum(tier_counts.values())
    summary_parts = [f"**{total} symbols affected**"]
    for tier_name in _TIER_ORDER:
        count = tier_counts[tier_name]
        if count > 0:
            summary_parts.append(f"{count} {tier_name}")
    summary_parts.append(f"{len(all_process_names)} processes impacted")
    if callees:
        summary_parts.append(f"{len(callees)} {callee_tier.lower()}")
    parts.append(" -- ".join(summary_parts))
    if total == 0 and not seed_is_test:
        parts.append(_NOT_TRACKED + _public_api_note(seed_meta))

    test_files = _test_files(tiers)
    if test_files:
        shown = ", ".join(test_files[:_MAX_TEST_FILES])
        more = f" (+{len(test_files) - _MAX_TEST_FILES} more)" if len(test_files) > _MAX_TEST_FILES else ""
        parts.append(f"Tests that reach it: {shown}{more}")
    elif not seed_is_test:
        parts.append("Tests that reach it: none found in the graph")
    # Callees join the ranked files only for a test seed: for a source seed they lower precision against
    # the files that reference it (eval/impact_refs.py) and add nothing on co-change (ci-repos-code).
    top_files = rank_impact_files(
        tiers, callees if seed_is_test else [], k=_TOP_FILES_K, exclude_files={seed_file} if seed_file else None
    )
    if top_files:
        parts.append(f"Files most likely to change with it (top {_TOP_FILES_K}): {', '.join(top_files)}")

    # Compact mode: show process names on summary
    if not expand_all and "processes" not in expand:
        if all_process_names:
            parts.append(f"Processes: {', '.join(sorted(all_process_names))}")
    parts.append("")

    # Tier sections (only expanded when requested)
    limits = dict(zip(_TIER_ORDER, tier_limits(_MAX_PER_TIER, tier_counts[_TIER_WILL_BREAK]), strict=True))
    for tier_name in _TIER_ORDER:
        # Find matching tag for this tier
        tier_tag = next((tag for tag, tn in _TAG_TO_TIER.items() if tn == tier_name), None)
        should_expand_tier = expand_all or (tier_tag is not None and tier_tag in expand)

        if not should_expand_tier:
            continue

        symbols = sorted(tiers[tier_name], key=surest_first)
        parts.append(f"## {tier_name} ({len(symbols)})\n")
        if symbols:
            displayed = symbols[:limits[tier_name]]
            for sym in displayed:
                ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                via = f", via {sym['via']}" if sym.get("via", "CALLS") != "CALLS" else ""
                parts.append(f"- {ref} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f}{via})")
            if len(symbols) > len(displayed):
                parts.append(f"- ...and {len(symbols) - len(displayed)} more")
        else:
            parts.append("(none)")

        # Per-tier process details
        if expand_all or "processes" in expand:
            procs = tier_processes[tier_name]
            if procs:
                parts.append(f"\n**Affected processes:** {', '.join(procs)}")
        parts.append("")

    # Downstream tier, after every caller tier
    if callees and (expand_all or "callees" in expand):
        parts.append(f"## {callee_tier} ({len(callees)})\n")
        for sym in sorted(callees, key=stable_key)[:_MAX_PER_TIER]:
            ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
            parts.append(f"- {ref} (confidence: {sym['confidence']:.2f})")
        if len(callees) > _MAX_PER_TIER:
            parts.append(f"- ...and {len(callees) - _MAX_PER_TIER} more")
        parts.append("")

    # Full process details section when processes tag used without tier expansion
    if "processes" in expand and not expand_all:
        # Show per-tier process breakdown if not already shown via tier expansion
        any_tier_expanded = any(
            (tag in expand) for tag in _TAG_TO_TIER
        )
        if not any_tier_expanded:
            for tier_name in _TIER_ORDER:
                procs = tier_processes[tier_name]
                if procs:
                    parts.append(f"**Affected processes ({tier_name}):** {', '.join(procs)}")
            parts.append("")

    # Next-step hints
    if include_hints:
        parts.append(impact_hints(total, tier_counts))

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Batch query helpers
# ---------------------------------------------------------------------------


def _batch_query_callers(adapter: KuzuAdapter | ServingGraph, target_ids: list[str]) -> list[dict[str, Any]]:
    """Query the direct dependents of multiple symbols in a single batch Cypher query.

    A dependent is the source of an edge of a type in ``DEPENDENT_EDGE_WEIGHTS`` into a target. Its confidence is the edge confidence times the edge type's weight.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        target_ids: List of symbol IDs to find dependents for.

    Returns:
        List of dependent dicts with keys: id, name, kind, file_path, start_line,
        confidence (weighted, edge-level), target_id (which target it depends on),
        via (edge type), is_test and constructs (from a class to the constructor that building it runs), in ``_edge_order``.
    """
    if not target_ids:
        return []
    if isinstance(adapter, ServingGraph):
        # The in-memory snapshot gets the same rule as the query below: DEFINES rides in with the weights, and only a
        # def's DEFINES of a nested def is kept, so served and database answers stay identical.
        served = [
            d for d in adapter.dependents(target_ids, {**DEPENDENT_EDGE_WEIGHTS, "DEFINES": _NESTED_DEF_WEIGHT})
            # str(): a served row mixes str, bool and float values; these two are always str (ids and kinds).
            if d["via"] != "DEFINES" or is_dependent_edge("DEFINES", str(d["kind"]), str(d["target_id"]).rsplit(":", 1)[-1])
        ]
        return sorted(served, key=_edge_order)
    # DEFINES rides in the IN list and is narrowed here to a def's nested defs. Spelling that rule as an OR in the
    # WHERE made each caller query ~1.6x slower (p50 1.54 -> 2.66 ms over 300 code-intel targets); the IN list plus
    # this filter costs ~1.07x, because a target has one or two other DEFINES (its file's, its class's) to drop.
    rows = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        "WHERE target.id IN $target_ids AND r.type IN $types "
        "RETURN caller.id, caller.name, caller.kind, caller.file_path, caller.start_line, "
        f"r.confidence, target.id, r.type, caller.is_test, caller.kind = 'Class' AND r.metadata CONTAINS '{CONSTRUCTOR_INIT}'",
        {"target_ids": target_ids, "types": [*DEPENDENT_EDGE_WEIGHTS, "DEFINES"]},
    )
    rows = [r for r in rows if r[7] != "DEFINES" or is_dependent_edge(r[7], r[2], r[6].rsplit(":", 1)[-1])]
    found = [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": (1.0 if r[5] is None else r[5]) * dependent_weight(r[7]),
            "target_id": r[6],
            "via": r[7],
            "is_test": bool(r[8]),
            "constructs": bool(r[9]),
        }
        for r in rows
    ]
    return sorted(found, key=_edge_order)


def _seed_members(adapter: KuzuAdapter | ServingGraph, symbol_id: str) -> list[str]:
    """What changing ``symbol_id`` also changes: the methods of a class, an interface or an enum; a file's symbols and their
    methods."""
    return _members_of(adapter, [symbol_id]).get(symbol_id, [])


def _members_of(adapter: KuzuAdapter | ServingGraph, symbol_ids: Collection[str]) -> dict[str, list[str]]:
    """The members of each of the symbols that has any (``_seed_members``)."""
    owners = {s: [s] for s in symbol_ids if s.rsplit(":", 1)[-1] in (*_METHOD_OWNERS, "File")}  # a symbol -> whose members count
    members: dict[str, list[str]] = {s: [] for s in owners}
    while owners:
        frontier = sorted({o for found in owners.values() for o in found})
        if isinstance(adapter, ServingGraph):
            rows = [(owner, *row) for owner in frontier for row in adapter.defines([owner])]
        else:
            rows = adapter.query(
                "MATCH (a:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE a.id IN $ids AND r.type = 'DEFINES' "
                "RETURN a.id, m.id, m.kind",
                {"ids": frontier},
            )
        defined: dict[str, list[Any]] = {}
        for owner, member, kind in rows:
            defined.setdefault(owner, []).append((member, kind))
        deeper: dict[str, list[str]] = {}
        for symbol, found in owners.items():
            new = [row for owner in found for row in defined.get(owner, ())]
            members[symbol] += [member for member, _ in new]
            if found == [symbol] and symbol.endswith(":File") and (classes := [m for m, kind in new if kind in _METHOD_OWNERS]):
                deeper[symbol] = classes
        owners = deeper
    return members


def _callee_rows(adapter: KuzuAdapter | ServingGraph, seeds: list[str]) -> list[Any]:
    """Every direct call out of *seeds*, in one batch: ``(callee id, name, kind, file, line, confidence)``. Callees
    outside the repo are left out."""
    if isinstance(adapter, ServingGraph):
        return adapter.callees(seeds)
    return adapter.query(
        "MATCH (s:CodeNode)-[r:CodeRelation]->(t:CodeNode) "
        "WHERE s.id IN $ids AND r.type = 'CALLS' AND t.kind <> 'ExternalModule' "
        "RETURN t.id, t.name, t.kind, t.file_path, t.start_line, r.confidence",
        {"ids": seeds},
    )


def callees_by_depth(adapter: KuzuAdapter | ServingGraph, symbol_id: str, max_depth: int) -> list[dict[str, Any]]:
    """What the symbol calls, and what those call, up to *max_depth* calls away: each callee once, at its nearest
    depth, with the best confidence of the calls that reach it there. One batch query per depth. As for its direct
    callees, a class's or file's members seed the first level; callees outside the repo are left out.

    Within a depth, callees are in file and line order (the order a reader walks them)."""
    seeds = [symbol_id, *_seed_members(adapter, symbol_id)]
    seen, frontier, found = set(seeds), seeds, []
    for depth in range(1, max_depth + 1):
        level: dict[str, dict[str, Any]] = {}
        for tid, name, kind, file_path, start_line, conf in _callee_rows(adapter, frontier):
            if tid in seen:
                continue
            entry = level.setdefault(tid, {"id": tid, "name": name, "kind": kind, "file_path": file_path,
                                           "start_line": start_line, "depth": depth, "confidence": 0.0})
            entry["confidence"] = max(entry["confidence"], 1.0 if conf is None else conf)
        if not level:
            break
        found += sorted(level.values(), key=lambda c: (c["file_path"] or "", c["start_line"] or 0, c["id"]))
        seen.update(level)
        frontier = list(level)
    return found


def _batch_callees(adapter: KuzuAdapter | ServingGraph, symbol_id: str, limit: int = _MAX_CALLEES) -> list[dict[str, Any]]:
    """What the symbol (and, for a class or file, its members) calls directly, ranked.

    Ranked by summed edge confidence over the seed's call sites, then by file and line. Callees
    outside the repo and the seed's own members are left out.
    """
    seeds = [symbol_id, *_seed_members(adapter, symbol_id)]
    rows = _callee_rows(adapter, seeds)
    seed_set = set(seeds)
    best: dict[str, dict[str, Any]] = {}
    for tid, name, kind, file_path, start_line, conf in rows:
        if tid in seed_set:
            continue
        conf = 1.0 if conf is None else conf
        entry = best.setdefault(tid, {"id": tid, "name": name, "kind": kind, "file_path": file_path,
                                      "start_line": start_line, "confidence": 0.0, "score": 0.0})
        entry["confidence"] = max(entry["confidence"], conf)
        entry["score"] += conf
    # id last: two callees can share file and line (or both lack a line), and then storage order would decide
    # which of them survives the limit
    ranked = sorted(best.values(), key=lambda c: (-c["score"], c["file_path"] or "", c["start_line"] or 0, c["id"]))
    return ranked[:limit]


def rank_impact_files(
    tiers: dict[str, list[dict[str, Any]]],
    callees: list[dict[str, Any]],
    k: int | None = None,
    exclude_files: set[str] | None = None,
) -> list[str]:
    """Files ranked by how likely they change with the seed: callers first, then downstream callees.

    Callers are ordered by path confidence (high first), then depth; callees follow in
    their own rank. Each file appears once, at its best position; cut at ``k`` (grade at a fixed k).
    Measured against the files that reference a symbol (eval/impact_refs.py), this order beats
    scoring a file by its summed path confidence on click, rich and code-intel.
    """
    callers = sorted(
        (s for t in _TIER_ORDER for s in tiers.get(t, [])),
        key=lambda s: (-s["path_confidence"], *stable_key(s)),
    )
    files: list[str] = []
    seen = set(exclude_files or ())
    for sym in [*callers, *sorted(callees, key=stable_key)]:
        fp = sym.get("file_path")
        if fp and fp not in seen:
            seen.add(fp)
            files.append(fp)
            if k is not None and len(files) >= k:
                break
    return files


def _is_test_path(file_path: str) -> bool:
    """Same path convention the parser uses for ``is_test``."""
    parts = file_path.split("/")
    name = parts[-1] if parts else ""
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py" or any(
        p in ("tests", "test") for p in parts[:-1]
    )


def _test_files(tiers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Test files among the dependents, closest (lowest depth, highest confidence) first."""
    tests = sorted(
        (s for t in _TIER_ORDER for s in tiers.get(t, []) if s.get("is_test") or _is_test_path(s.get("file_path") or "")),
        key=stable_key,
    )
    out: list[str] = []
    for sym in tests:
        if sym["file_path"] not in out:
            out.append(sym["file_path"])
    return out


def _public_api_note(metadata_json: str | None) -> str:
    try:
        reason = (json.loads(metadata_json) if metadata_json else {}).get("alive_reason") or ""
    except (TypeError, ValueError):
        reason = ""
    if "public_api" in reason or "exported" in reason:
        return " It is exported or public API, so callers outside this repo are likely."
    return ""


def _batch_query_processes(adapter: KuzuAdapter | ServingGraph, symbol_ids: list[str]) -> dict[str, list[str]]:
    """Query process associations for multiple symbols in a single batch Cypher query.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        symbol_ids: List of symbol IDs to find process associations for.

    Returns:
        Mapping of symbol_id -> list of process names.
    """
    if not symbol_ids:
        return {}
    if isinstance(adapter, ServingGraph):
        return adapter.processes(symbol_ids)
    rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) "
        "WHERE sym.id IN $symbol_ids AND r.type = 'STEP_IN_PROCESS' "
        "RETURN sym.id, proc.name",
        {"symbol_ids": symbol_ids},
    )
    result: dict[str, list[str]] = {}
    for row in rows:
        sym_id, proc_name = row[0], row[1]
        result.setdefault(sym_id, []).append(proc_name)
    return result


# ---------------------------------------------------------------------------
# Extracted BFS and process lookup (importable by Phase 32 diff_impact)
# ---------------------------------------------------------------------------


def _batch_bfs(
    adapter: KuzuAdapter | ServingGraph, symbol_id: str, max_depth: int
) -> dict[str, list[dict[str, Any]]]:
    """Perform BFS over reverse dependent edges, classifying dependents into tiers.

    Uses one batch Cypher query per depth level instead of per-node queries,
    reducing query count from O(N) to O(depth).

    Cumulative path confidence is the product of edge confidences along each
    BFS path.  Multi-path resolution picks the max cumulative confidence
    (optimistic -- strongest evidence wins).

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        symbol_id: Root symbol ID to start BFS from.
        max_depth: Maximum BFS depth.

    Returns:
        Dict mapping tier names to lists of caller dicts (with ``depth`` and
        ``path_confidence`` fields).
    """
    return batch_bfs_each(adapter, [symbol_id], max_depth)[symbol_id]


def batch_bfs_each(
    adapter: KuzuAdapter | ServingGraph, symbol_ids: Collection[str], max_depth: int
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """The dependents by tier of each of the symbols (``_batch_bfs``). What depends on a symbol is read once for all of
    them: one query a level, however many symbols there are."""
    hubs = getattr(adapter, "impact_hubs", None)
    ready = {s: hubs[s] for s in symbol_ids if s in hubs} if max_depth == 3 and isinstance(hubs, dict) else {}
    members = _members_of(adapter, [s for s in symbol_ids if s not in ready])
    seeds = {s: {s, *members.get(s, ())} for s in symbol_ids if s not in ready}
    known: dict[str, list[dict[str, Any]]] = {}
    level = {s for found in seeds.values() for s in found}
    for _ in range(max_depth):
        known.update((s, []) for s in level)
        for caller in _batch_query_callers(adapter, sorted(level)):
            known[caller["target_id"]].append(caller)
        level = {c["id"] for s in level for c in known[s] if c["kind"] != "File"} - known.keys()
        if not level:
            break

    def walk(own: set[str]) -> dict[str, list[dict[str, Any]]]:
        declared = {s for s in own if _interface_of(s) in own}
        return _traverse(own, max_depth, lambda ids: [c for s in ids for c in known[s]], declared)

    return {s: ready[s] if s in ready else walk(seeds[s]) for s in symbol_ids}


def _interface_of(symbol_id: str) -> str:
    """The id of the interface that declares ``symbol_id``, if an interface does."""
    return f"{symbol_id.rpartition(':')[0].rpartition('.')[0]}:Interface"


def _traverse(seeds, max_depth, callers_for, declared: Collection[str] = ()):
    """Share path confidence, depth and tier rules between hot and cold searches. ``declared``: the seeds that an interface
    only declares. Who calls one never names the interface, and breaks only when that method changes: a direct use, not one
    that will break."""
    uses: dict[str, dict[str, Any]] = {}  # id -> its surest direct use of a seed: the edge, with its confidence
    built: set[str] = set()  # the classes that run a seed as their constructor: who calls one uses the seed directly
    tiers: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    visited: set[str] = set(seeds)
    current_level: set[str] = set(seeds)
    cumulative_conf: dict[str, float] = dict.fromkeys(seeds, 1.0)
    # Track tier placement for multi-path upgrades: caller_id -> (tier, index)
    tier_placement: dict[str, tuple[str, int]] = {}

    for depth in range(1, max_depth + 1):
        callers = sorted(callers_for(list(current_level)), key=_edge_order)
        next_level: set[str] = set()

        # First pass: compute best cumulative per unique caller_id at this level
        best_cumulative: dict[str, float] = {}
        caller_data: dict[str, dict[str, Any]] = {}
        for caller in callers:
            caller_id = caller["id"]
            parent_id = caller["target_id"]
            parent_cumulative = cumulative_conf.get(parent_id, 1.0)
            child_cumulative = parent_cumulative * caller["confidence"]
            if (depth == 1 and parent_id not in declared) or (parent_id in built and caller["via"] == "CALLS"):
                if caller_id not in uses or child_cumulative > uses[caller_id]["confidence"]:
                    uses[caller_id] = {"confidence": child_cumulative, "via": caller["via"]}
                if depth == 1 and caller["constructs"]:
                    built.add(caller_id)

            if caller_id not in best_cumulative or child_cumulative > best_cumulative[caller_id]:
                best_cumulative[caller_id] = child_cumulative
                caller_data[caller_id] = caller

        # Second pass: classify and handle multi-path upgrades
        for caller_id, child_cumulative in best_cumulative.items():
            if caller_id in visited:
                # Multi-path upgrade: check if new path has higher cumulative
                if child_cumulative > cumulative_conf.get(caller_id, 0.0):
                    cumulative_conf[caller_id] = child_cumulative
                    new_tier = _certainty(child_cumulative)
                    if caller_id in tier_placement:
                        old_tier, old_idx = tier_placement[caller_id]
                        if old_tier != new_tier:
                            # Remove from old tier and add to new
                            tiers[old_tier][old_idx] = None  # type: ignore[assignment]
                            caller = caller_data[caller_id]
                            sym_dict = _affected_symbol(caller, depth, child_cumulative)
                            tier_placement[caller_id] = (new_tier, len(tiers[new_tier]))
                            tiers[new_tier].append(sym_dict)
                continue

            visited.add(caller_id)
            cumulative_conf[caller_id] = child_cumulative

            tier = _certainty(child_cumulative)
            caller = caller_data[caller_id]
            sym_dict = _affected_symbol(caller, depth, child_cumulative)
            tier_placement[caller_id] = (tier, len(tiers[tier]))
            tiers[tier].append(sym_dict)
            if caller["kind"] != "File":  # an importer or module-scope caller: nothing depends on a file's code
                next_level.add(caller_id)

        current_level = next_level
        if not current_level:
            break

    # Clean up None entries from multi-path upgrades
    for tier_name in _TIER_ORDER:
        tiers[tier_name] = [s for s in tiers[tier_name] if s is not None]

    return _label(tiers, uses)


def _label(tiers: dict[str, list[dict[str, Any]]], uses: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The rows grouped by certainty, each under its tier instead: a direct use of a seed is at depth 1 whatever
    longer path is surer, and only a sure one stays in WILL BREAK. The surest rows come first in every tier."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    for sym in (s for t in _TIER_ORDER for s in tiers[t]):
        use = uses.get(sym["id"])
        if use and sym["depth"] > 1:
            sym = {**sym, "depth": 1, "via": use["via"]}
        out[_classify_tier(sym["path_confidence"], use["confidence"] if use else 0.0)].append(sym)
    return out


def _affected_symbol(caller: dict[str, Any], depth: int, path_confidence: float) -> dict[str, Any]:
    return {
        "id": caller["id"],
        "name": caller["name"],
        "kind": caller["kind"],
        "file_path": caller["file_path"],
        "start_line": caller["start_line"],
        "depth": depth,
        "path_confidence": path_confidence,
        "via": caller.get("via", "CALLS"),
        "is_test": caller.get("is_test", False),
    }


def _batch_process_lookup(
    adapter: KuzuAdapter | ServingGraph, tiers: dict[str, list[dict[str, Any]]]
) -> dict[str, list[str]]:
    """Look up process associations for all symbols across all tiers in one query.

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        tiers: Dict mapping tier names to lists of caller dicts (from ``_batch_bfs``).

    Returns:
        Dict mapping tier names to sorted lists of process names.
    """
    # Collect all symbol IDs across all tiers
    all_symbol_ids: list[str] = []
    for tier_name in _TIER_ORDER:
        for sym in tiers[tier_name]:
            all_symbol_ids.append(sym["id"])

    # Single batch query for all process associations
    sym_to_procs = _batch_query_processes(adapter, all_symbol_ids)

    # Reconstruct per-tier process name sets
    tier_processes: dict[str, list[str]] = {}
    for tier_name in _TIER_ORDER:
        tier_procs: set[str] = set()
        for sym in tiers[tier_name]:
            tier_procs.update(sym_to_procs.get(sym["id"], []))
        tier_processes[tier_name] = sorted(tier_procs)

    return tier_processes


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _classify_tier(path_confidence: float, use_confidence: float) -> str:
    """The one rule for a dependent's tier. ``path_confidence``: the surest path to the change, of any length.
    ``use_confidence``: its surest direct use of what changed, 0 without one. Only a direct use can break: code
    further away still finds the names and signatures it uses."""
    if use_confidence >= _CUMULATIVE_WILL_BREAK_THRESHOLD:
        return _TIER_WILL_BREAK
    if path_confidence >= _CUMULATIVE_LIKELY_AFFECTED_THRESHOLD:
        return _TIER_LIKELY_AFFECTED
    return _TIER_MAY_NEED_TESTING


def _certainty(path_confidence: float) -> str:
    """The tier this confidence would give a direct use: how sure a row is, however far away."""
    return _classify_tier(path_confidence, path_confidence)


def surest_first(sym: dict[str, Any]) -> tuple:
    """Sort key for dependents: by certainty, then nearest first."""
    return (_TIER_ORDER.index(_certainty(sym["path_confidence"])), *stable_key(sym))


def tier_limits(limit: int, will_break: int) -> tuple[int, int, int]:
    """How many rows to print of each tier, in tier order. LIKELY AFFECTED gets the room WILL BREAK leaves: the sure
    but indirect rows are listed there."""
    return limit, limit + max(0, limit - will_break), limit


def _filter_tiers_by_scope(
    tiers: dict[str, list[dict[str, Any]]],
    scope: ScopeType,
) -> dict[str, list[dict[str, Any]]]:
    """Filter BFS tier results by scope using node_id prefix convention.

    Traversal crosses repos but display only shows matching scope.
    """
    filtered: dict[str, list[dict[str, Any]]] = {}
    for tier_name in _TIER_ORDER:
        filtered[tier_name] = filter_results_by_scope(tiers[tier_name], scope, node_id_attr="id")
    return filtered
