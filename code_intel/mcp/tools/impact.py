"""Impact tool implementation for the code-intelligence MCP server.

Performs blast-radius analysis via Python-side BFS over reverse dependent edges
(``DEPENDENT_EDGE_WEIGHTS``), classifying affected symbols
into confidence tiers: USE IT DIRECTLY, LIKELY AFFECTED, and MAY NEED TESTING. Who of the direct ones will break, or may not fit any more,
only a change can tell (``code_intel.pr.verdict``).
A class, interface, enum or file is reached through its members too. Downstream callees are a
separate ranked tier after the callers (for a test seed: what the test exercises).

The server and the batched queries share the traversal and ranking rules.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import partial
from typing import Any, NamedTuple, NotRequired, TypedDict

from code_intel.constants import ASIDE_EDGES, CONSTRUCTOR_INIT, MAY_RUN, RUNS, EdgeType, NodeKind
from code_intel.db import DEPENDENCY_LINKS, LINKS, GraphStore, among
from code_intel.dispatch import Dependent, Dependents, Fits, StoredFits, may_run, only_possible
from code_intel.graph import CONFIDENT, Place, SurePlace, joined_places, places_at, places_of, sure_places
from code_intel.mcp.formatting import format_places, format_symbol_ref, qualified_name_of, stable_key, stored_entry_source
from code_intel.mcp.hints import impact_hints
from code_intel.mcp.scope import ScopeType, filter_results_by_scope
from code_intel.mcp.serving import ServingGraph
from pipeline.test_paths import is_python_test as _is_test_path

logger = logging.getLogger(__name__)

Link = tuple[str, str, str]  # who, what the stored link goes to, and its type

# Tier names in display order.
_TIER_WILL_BREAK = "WILL BREAK"
_TIER_MAY_NOT_FIT = "MAY NOT FIT"
_TIER_USES_IT = "USE IT DIRECTLY"
_TIER_LIKELY_AFFECTED = "LIKELY AFFECTED"
_TIER_MAY_NEED_TESTING = "MAY NEED TESTING"
_TIER_ORDER = [_TIER_WILL_BREAK, _TIER_MAY_NOT_FIT, _TIER_USES_IT, _TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING]

# Cumulative confidence thresholds for tier classification.
_CUMULATIVE_USES_IT_THRESHOLD = 0.7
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
    """Whether an edge's source depends on its target. The one rule for all readers of a graph."""
    return edge_type in DEPENDENT_EDGE_WEIGHTS or (
        edge_type == "DEFINES" and source_kind in ("Function", "Method") and target_kind in NESTED_KINDS)


def dependent_weight(edge_type: str) -> float:
    """The weight a path through a dependent edge carries (see ``is_dependent_edge``)."""
    return DEPENDENT_EDGE_WEIGHTS.get(edge_type, _NESTED_DEF_WEIGHT)


_EDGE_RANK = {edge_type: rank for rank, edge_type in enumerate([*DEPENDENT_EDGE_WEIGHTS, "DEFINES", *ASIDE_EDGES])}


def _edge_order(dependent: Dependent) -> tuple[int, str, str, str]:
    """One order for the edges into a symbol: a call before a type use, then by id. Who keeps the first of equally sure
    edges then names the same reason and the same target, whatever order the graph was stored in."""
    return _EDGE_RANK[dependent["via"]], dependent["id"], dependent["target_id"], dependent.get("through", "")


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
    adapter: GraphStore | ServingGraph,
    max_depth: int,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    """Analyse the blast radius of changing a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: The stored graph.
        max_depth: Maximum BFS depth (default 3).
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact summary with counts only.
            ``["all"]`` = full output. ``["uses_it"]`` = expand only that tier (``will_break``, its name before, does the same).
            Valid tags: uses_it, likely_affected, may_need_testing, processes, all.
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
            "SELECT is_test, file_path, metadata FROM CodeNode WHERE id = :id", {"id": symbol_id}
        )
        seed_is_test, seed_file, seed_meta = seed_info[0] if seed_info else (False, "", None)
    seed_is_test = bool(seed_is_test) or _is_test_path(seed_file or "")

    # -- Batch BFS traversal + process grouping --
    start = time.perf_counter()
    tiers = _batch_bfs(adapter, symbol_id, max_depth)
    name_places(adapter, tiers)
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
        "uses_it": _TIER_USES_IT,
        "will_break": _TIER_USES_IT,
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
    if entry := stored_entry_source(seed_meta, seed_file or "", row[4]):
        parts.append(entry)
    elif total == 0 and not seed_is_test:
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
    limits = dict(zip(_TIER_ORDER, tier_limits(_MAX_PER_TIER, tier_counts[_TIER_USES_IT]), strict=True))
    for tier_name in _TIER_ORDER:
        # Find matching tag for this tier
        tags = {tag for tag, tn in _TAG_TO_TIER.items() if tn == tier_name}
        should_expand_tier = bool(tags) and (expand_all or not tags.isdisjoint(expand))

        if not should_expand_tier:
            continue

        symbols = sorted(tiers[tier_name], key=surest_first)
        parts.append(f"## {tier_name} ({len(symbols)})\n")
        if symbols:
            displayed = symbols[:limits[tier_name]]
            for sym in displayed:
                ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                via = f", via {sym['via']}" if sym.get("via", "CALLS") != "CALLS" else ""
                via += f", {through_text(sym['through'])}" if "through" in sym else ""
                at = format_places(sym.get("called_at", []))
                parts.append(f"- {ref} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f}{via})" + (f" at {at}" if at else ""))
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
            possible = f", {how_through(sym)}" if "through" in sym else ""
            parts.append(f"- {ref} (confidence: {sym['confidence']:.2f}{possible})")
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


def through_text(through: str) -> str:
    """How a row reaches what it may run: ``through`` the interface method that it calls."""
    return f"through {qualified_name_of(through)}"


def how_through(row: Mapping[str, Any]) -> str:
    """The same for a row of callers or callees, with ``possible`` where the call need not run it."""
    return f"{'possible, ' if only_possible(row) else ''}{through_text(row['through'])}"


def how_called(row: Mapping[str, Any], called_at: list[Place]) -> str:
    """How a line of callers or callees ends: the lines of the calls, and through which interface they go. Where that makes all
    of them only possible, the end says it once."""
    at = format_places([place[:2] for place in called_at] if only_possible(row) else called_at)
    if "through" in row:
        return f"{f' at {at}' if at else ''} ({how_through(row)})"
    confidence = row.get("confidence")
    return f" at {at}" if at else " (uncertain)" if confidence is not None and confidence < CONFIDENT else ""


def fits_of(adapter: GraphStore | ServingGraph) -> Fits:
    """What the graph behind ``adapter`` knows about the methods of interfaces."""
    return adapter.fits if isinstance(adapter, ServingGraph) else StoredFits(adapter)


def _batch_query_callers(adapter: GraphStore | ServingGraph, target_ids: list[str]) -> list[dict[str, Any]]:
    """Query the direct dependents of multiple symbols in one query.

    A dependent is the source of an edge of a type in ``DEPENDENT_EDGE_WEIGHTS`` into a target. Its confidence is the edge confidence times the edge type's weight.

    Args:
        adapter: The stored graph.
        target_ids: List of symbol IDs to find dependents for.

    Returns:
        List of dependent dicts with keys: id, name, kind, file_path, start_line,
        confidence (weighted, edge-level), target_id (which target it depends on),
        via (edge type), is_test and constructs (from a class to the constructor that building it runs), in ``_edge_order``.
        A caller of an interface's method that may run the target is one of its dependents too, with that method as
        ``through``.
    """
    if not target_ids:
        return []
    found = Dependents()
    found.read(target_ids, fits_of(adapter), partial(_links_into, adapter))
    return [{**row} for row in sorted(found.into(dict.fromkeys(target_ids)), key=_edge_order)]


def _links_into(adapter: GraphStore | ServingGraph, target_ids: list[str]) -> list[Dependent]:
    """The stored links of ``_batch_query_callers``, those of who reads or sets a field and of who sets a variable among them."""
    weights = {**DEPENDENT_EDGE_WEIGHTS, "DEFINES": _NESTED_DEF_WEIGHT, **dict.fromkeys(ASIDE_EDGES, 1.0)}
    if isinstance(adapter, ServingGraph):
        # The in-memory snapshot gets the same rule as the query below: DEFINES rides in with the weights, and only a
        # def's DEFINES of a nested def is kept, so served and database answers stay identical.
        return [d for d in adapter.dependents(target_ids, weights) if _is_dependent(d["via"], d["kind"], d["target_id"])]
    # DEFINES rides in the IN list and is narrowed here to a def's nested defs. Spelling that rule as an OR in the
    # WHERE made each caller query ~1.6x slower (p50 1.54 -> 2.66 ms over 300 code-intel targets); the IN list plus
    # this filter costs ~1.07x, because a target has one or two other DEFINES (its file's, its class's) to drop.
    rows = adapter.query(
        "SELECT a.id, a.name, a.kind, a.file_path, a.start_line, r.confidence, b.id, r.type, a.is_test, "
        f"a.kind = 'Class' AND instr(r.metadata, '{CONSTRUCTOR_INIT}') > 0 "
        f"FROM {DEPENDENCY_LINKS} WHERE b.id {among('target_ids')} AND r.type {among('types')}",
        {"target_ids": target_ids, "types": [*weights]},
    )
    rows = [r for r in rows if _is_dependent(r[7], r[2], r[6])]
    return [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": (1.0 if r[5] is None else r[5]) * weights[r[7]],
            "target_id": r[6],
            "via": r[7],
            "is_test": bool(r[8]),
            "constructs": bool(r[9]),
        }
        for r in rows
    ]


def _is_dependent(edge_type: str, source_kind: str, target_id: str) -> bool:
    return edge_type in ASIDE_EDGES or is_dependent_edge(edge_type, source_kind, target_id.rsplit(":", 1)[-1])


def linked_to(row: Mapping[str, Any]) -> tuple[str, float]:
    """What the stored link of a row goes to, and how sure a place of it is at most: who calls through an interface names that
    one's method, and a place is no surer than the step from there to the row's target."""
    return (row["through"], row["confidence"]) if "through" in row else (row["target_id"], 1.0)


def link_of(row: Mapping[str, Any]) -> Link:
    """The stored link of a row: who, what it goes to, and its type."""
    return row["id"], linked_to(row)[0], row["via"]


def add_uses(uses: dict[str, float], more: Mapping[str, float]) -> None:
    """Add to what a symbol ``uses``: what its links go to, each with how sure a place there is at most (``linked_to``)."""
    for target, most in more.items():
        uses[target] = max(most, uses.get(target, 0.0))


def places_between(
    adapter: GraphStore | ServingGraph, targets: Collection[str], user: str | None = None
) -> dict[tuple[str, str, str], list[SurePlace]]:
    """Where and how surely a symbol calls or uses one of *targets*, by the symbol, the target and the type of the link: every
    symbol, or *user* alone."""
    return {
        (source, target, via): sure_places(confidence, places_of(json.loads(metadata)))
        for source, target, via, confidence, metadata in _stored_into(adapter, targets, user)
    }


def values_set(adapter: GraphStore | ServingGraph, field: str) -> dict[str, list[tuple[int, str]]]:
    """What each one sets the field, or the variable, to, with the line, by who does."""
    return {
        source: [(line, value) for line, value in json.loads(metadata).get("values", ())]
        for source, _, via, _, metadata in _stored_into(adapter, [field])
        if via == EdgeType.WRITES
    }


def _stored_into(adapter: GraphStore | ServingGraph, targets: Collection[str], user: str | None = None) -> list[Any]:
    """The source, target, type, confidence and metadata of each link into *targets*, or of those that *user* has."""
    if not targets:
        return []
    if isinstance(adapter, ServingGraph):
        return adapter.links_into(targets, user)
    return adapter.query(
        f"SELECT a.id, b.id, r.type, r.confidence, r.metadata FROM {LINKS} WHERE b.id {among('ids')}{' AND a.id = :user' if user else ''}",
        {"ids": sorted(targets)} | ({"user": user} if user else {}),
    )


def self_call_sites(adapter: GraphStore | ServingGraph, ids: Collection[str]) -> dict[str, list[Place]]:
    """The sites of direct recursive calls, apart from each symbol's external callers."""
    if not ids:
        return {}
    rows: Iterable[tuple[str, float | None, str]]
    if isinstance(adapter, ServingGraph):
        rows = adapter.self_call_links(ids)
    else:
        rows = adapter.query(
            f"SELECT n.id, r.confidence, r.metadata FROM CodeNode n JOIN Link r ON r.source = n.num "
            f"WHERE n.id {among('ids')} AND r.target = n.num AND r.type = 'CALLS'",
            {"ids": list(ids)},
        )
    return {sid: places_at(confidence, meta) for sid, confidence, meta in rows}


def self_calls(adapter: GraphStore | ServingGraph, node_id: str) -> list[Place]:
    return self_call_sites(adapter, [node_id]).get(node_id, [])


def no_surer(places: Iterable[SurePlace], most: float) -> list[SurePlace]:
    """The same places, none of them surer than *most*."""
    return [(line, column, min(confidence, most)) for line, column, confidence in places]


def places_of_users(adapter: GraphStore | ServingGraph, rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], list[Place]]:
    """Where the symbols in *rows* (of ``_batch_query_callers``) call or use the targets there, by symbol and type of link."""
    linked: dict[tuple[str, str], dict[str, float]] = {}
    for row in rows:
        add_uses(linked.setdefault((row["id"], row["via"]), {}), dict([linked_to(row)]))
    found: dict[tuple[str, str], list[SurePlace]] = {}
    for (source, target, via), places in places_between(adapter, {t for uses in linked.values() for t in uses}).items():
        if target in linked.get((source, via), {}):
            found.setdefault((source, via), []).extend(no_surer(places, linked[source, via][target]))
    return {key: joined_places(places) for key, places in found.items()}


def name_places(
    adapter: GraphStore | ServingGraph,
    tiers: dict[str, list[dict[str, Any]]],
    may_run: Mapping[str, float] | None = None,
    own: Mapping[Link, list[SurePlace]] | None = None,
) -> None:
    """Each direct use learns where it stands in the text: ``called_at``, beside the places it has already. ``may_run``: how
    surely a call of these reaches what was asked for (the method that a changed one overrides); a call of any other does. ``own``:
    those places of a link that are said of a row which is not ``apart``, where not all of them are."""
    direct = {sym["id"]: sym for found in tiers.values() for sym in found if sym.get("uses")}
    at = {source: sure_places(1.0, sym.get("called_at", [])) for source, sym in direct.items()}
    for (source, target, via), places in places_between(adapter, {t for sym in direct.values() for t in sym["uses"]}).items():
        if source in direct and target in direct[source]["uses"]:
            if own and not direct[source].get("apart"):
                places = own.get((source, target, via), places)
            reaches = (may_run or {}).get(target, 1.0)
            at[source] += [(line, column, sure * reaches) for line, column, sure in no_surer(places, direct[source]["uses"][target])]
    for source, found in at.items():
        if places := joined_places(found):
            direct[source]["called_at"] = places


def _seed_members(adapter: GraphStore | ServingGraph, symbol_id: str) -> list[str]:
    """What changing ``symbol_id`` also changes: the methods of a class, an interface or an enum; a file's symbols and their
    methods."""
    return _members_of(adapter, [symbol_id]).get(symbol_id, [])


def _members_of(adapter: GraphStore | ServingGraph, symbol_ids: Collection[str]) -> dict[str, list[str]]:
    """The members of each of the symbols that has any (``_seed_members``). What stands in a method of a class, a function of its own
    too, is in the class."""
    owners = {s: [s] for s in symbol_ids if s.rsplit(":", 1)[-1] in (*_METHOD_OWNERS, "File")}  # a symbol -> whose members count
    members: dict[str, list[str]] = {s: [] for s in owners}
    while owners:
        frontier = sorted({o for found in owners.values() for o in found})
        if isinstance(adapter, ServingGraph):
            rows = [(owner, *row) for owner in frontier for row in adapter.defines([owner])]
        else:
            rows = adapter.query(
                f"SELECT a.id, b.id, b.kind FROM {LINKS} WHERE a.id {among('ids')} AND r.type = 'DEFINES'",
                {"ids": frontier},
            )
        defined: dict[str, list[Any]] = {}
        for owner, member, kind in rows:
            defined.setdefault(owner, []).append((member, kind))
        deeper: dict[str, list[str]] = {}
        for symbol, found in owners.items():
            new = [row for owner in found for row in defined.get(owner, ())]
            is_deeper = found != [symbol] and not symbol.endswith(":File")
            members[symbol] += [member for member, kind in new if not is_deeper or kind == "Function"]  # a class in a method is one of its own
            if symbol.endswith(":File"):
                if found == [symbol] and (classes := [m for m, kind in new if kind in _METHOD_OWNERS]):
                    deeper[symbol] = classes
            elif inside := [m for m, kind in new if kind in ("Method", "Function")]:
                deeper[symbol] = inside
        owners = deeper
    return members


class _Callee(NamedTuple):
    """What some symbols call: the surest confidence and the sum of it over their calls. ``through``: the interface's method
    that they call, when this one is only what the call may run, and ``asked`` each of that kind that they call."""

    id: str
    name: str
    kind: str
    file_path: str | None
    start_line: int | None
    confidence: float
    weight: float
    through: str | None = None
    asked: tuple[str, ...] = ()


class CalleeEntry(TypedDict):
    """A callee as the tools hand it on."""

    id: str
    name: str
    kind: str
    file_path: str | None
    start_line: int | None
    confidence: float
    through: NotRequired[str]


def callee_rows(adapter: GraphStore | ServingGraph, seeds: list[str]) -> list[_Callee]:
    """Every direct call out of *seeds*, in one batch, and then each method that calls to an interface's method may run, the
    surest first: once for all calls that ask for the same methods. So the first row of a callee says whether it is
    called or only possible. Callees outside the repo are left out."""
    if isinstance(adapter, ServingGraph):
        rows = adapter.callees(seeds)
    else:
        rows = adapter.query(
            f"SELECT b.id, b.name, b.kind, b.file_path, b.start_line, r.confidence FROM {DEPENDENCY_LINKS} WHERE a.id {among('ids')} AND r.type = 'CALLS'",
            {"ids": seeds},
        )
    fits = fits_of(adapter)
    asks = fits.marks({r[0] for r in rows}) if rows else {}
    calls: dict[str, list[tuple[float, str]]] = {}
    for r in rows:
        if r[0] in asks:
            calls.setdefault(asks[r[0]], []).append((1.0 if r[5] is None else r[5], r[0]))
    run, sure = may_run(calls, fits) if calls else ({}, {})
    refs = _references(adapter, sorted({x for methods in run.values() for x in methods}))
    named = [(r, 1.0 if r[5] is None else r[5]) for r in rows if r[2] != NodeKind.EXTERNAL_MODULE]
    called = [_Callee(r[0], r[1], r[2], r[3], r[4], sure, sure) for r, sure in named]
    possible = []
    for asked, methods in run.items():
        through_each = [(min(conf, sure[asked]), method) for conf, method in calls[asked]]
        confidence, through = min(through_each, key=lambda call: (-call[0], call[1]))
        weight = sum(conf for conf, _ in through_each)
        possible += [_Callee(*refs[x], confidence, weight, through, tuple(method for _, method in calls[asked])) for x in methods]
    return called + sorted(possible, key=lambda c: (-c.confidence, c.id, c.through or ""))


def _references(adapter: GraphStore | ServingGraph, ids: list[str]) -> dict[str, tuple[str, str, str, str | None, int | None]]:
    """id -> ``(id, name, kind, file, line)``."""
    if not ids:
        return {}
    if isinstance(adapter, ServingGraph):
        return {i: (row[0], row[1], row[2], row[3], row[4]) for i in ids if (row := adapter.find_node(i)) is not None}
    rows = adapter.query(f"SELECT id, name, kind, file_path, start_line FROM CodeNode WHERE id {among('ids')}", {"ids": ids})
    return {r[0]: (r[0], r[1], r[2], r[3], r[4]) for r in rows}


def callees_by_depth(adapter: GraphStore | ServingGraph, symbol_id: str, max_depth: int) -> list[dict[str, Any]]:
    """What the symbol calls, and what those call, up to *max_depth* calls away: each callee once, at its nearest
    depth, with the best confidence of the calls that reach it there. One batch query per depth, and one more for what is
    only ``possible``: reached through an interface, or by something that is itself only possible. As for its direct
    callees, a class's or file's members seed the first level; callees outside the repo are left out.

    Within a depth, callees are in file and line order (the order a reader walks them)."""
    seeds = [symbol_id, *_seed_members(adapter, symbol_id)]
    seen, found = set(seeds), []
    called, possible = seeds, []
    for depth in range(1, max_depth + 1):
        level: dict[str, dict[str, Any]] = {}
        rows = [(c, only_possible(callee_entry(c))) for c in callee_rows(adapter, called)] if called else []
        rows += [(c, True) for c in callee_rows(adapter, possible)] if possible else []
        for c, may_be in rows:
            if c.id in seen:
                continue
            entry = level.setdefault(c.id, callee_entry(c) | {"depth": depth, "possible": may_be})
            entry["confidence"] = max(entry["confidence"], c.confidence)
        if not level:
            break
        found += sorted(level.values(), key=lambda c: (c["file_path"] or "", c["start_line"] or 0, c["id"]))
        seen.update(level)
        called = [i for i, entry in level.items() if not entry["possible"]]
        possible = [i for i, entry in level.items() if entry["possible"]]
    return found


def callee_entry(callee: _Callee) -> CalleeEntry:
    entry: CalleeEntry = {
        "id": callee.id,
        "name": callee.name,
        "kind": callee.kind,
        "file_path": callee.file_path,
        "start_line": callee.start_line,
        "confidence": callee.confidence,
    }
    if callee.through:
        entry["through"] = callee.through
    return entry


def _batch_callees(adapter: GraphStore | ServingGraph, symbol_id: str, limit: int = _MAX_CALLEES) -> list[dict[str, Any]]:
    """What the symbol (and, for a class or file, its members) calls directly, ranked. One that a call may only run has the
    interface's method that is called as ``through``.

    Ranked by summed edge confidence over the seed's call sites, then by file and line. Callees
    outside the repo and the seed's own members are left out.
    """
    seeds = [symbol_id, *_seed_members(adapter, symbol_id)]
    rows = callee_rows(adapter, seeds)
    seed_set = set(seeds)
    best: dict[str, dict[str, Any]] = {}
    for c in rows:
        if c.id in seed_set:
            continue
        entry = best.setdefault(c.id, callee_entry(c) | {"score": 0.0})
        entry["confidence"] = max(entry["confidence"], c.confidence)
        entry["score"] += c.weight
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


def _batch_query_processes(adapter: GraphStore | ServingGraph, symbol_ids: list[str]) -> dict[str, list[str]]:
    """Query process associations for multiple symbols in one query.

    Args:
        adapter: The stored graph.
        symbol_ids: List of symbol IDs to find process associations for.

    Returns:
        Mapping of symbol_id -> list of process names.
    """
    if not symbol_ids:
        return {}
    if isinstance(adapter, ServingGraph):
        return adapter.processes(symbol_ids)
    rows = adapter.query(
        f"SELECT a.id, b.name FROM {LINKS} WHERE a.id {among('symbol_ids')} AND r.type = 'STEP_IN_PROCESS'",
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


#: Of a walk, who depends -> on what -> the link. Of several links between two the surest.
Steps = dict[str, dict[str, Dependent]]


def who_runs_it(
    adapter: GraphStore | ServingGraph, symbol_id: str, max_depth: int | None = None
) -> tuple[dict[str, list[dict[str, Any]]], Steps, set[str], dict[str, list[Dependent]]]:
    """:func:`_batch_bfs` along the links that can run something; the links of that walk; what it began with, the symbol and its
    members; and who needs only the shape of one of these (:func:`only_shape`), with its links to them."""
    own, steps, known = {symbol_id, *_seed_members(adapter, symbol_id)}, Steps(), Dependents()

    def callers_for(ids: list[str]) -> Iterator[Dependent]:
        known.read(ids, fits_of(adapter), partial(_links_into, adapter))
        return known.into(ids, once=True)

    declared = {s for s in own if _interface_of(s) in own}
    tiers = _traverse(own, max_depth, callers_for, declared, steps)
    if not (shape := only_shape(adapter, steps)):
        return tiers, steps, own, {}
    needs = {a: found for a, on in steps.items() if (found := [row for b, row in on.items() if b in own and (a, b) in shape])}
    running = Steps()
    return _traverse(
        own, max_depth, lambda ids: (c for c in callers_for(ids) if (c["id"], c["target_id"]) not in shape), declared, running
    ), running, own, needs


def only_shape(adapter: GraphStore | ServingGraph, steps: Steps) -> set[tuple[str, str]]:
    """The steps, as who and on what, where nothing is run: a value is taken as an interface there, or a type implements one. The
    place breaks when the signature changes, and only then."""
    linked = {(a, linked_to(row)[0], row["via"]): (a, b) for a, on in steps.items() for b, row in on.items()}
    shape = {pair for (_, _, via), pair in linked.items() if via == "IMPLEMENTS"}
    targets = {b for _, b, via in linked if via in ("REFERENCES", "USES_TYPE")}
    if not targets:
        return shape
    if isinstance(adapter, ServingGraph):
        found = {(a, b, via) for a, b, via, _, metadata in adapter.links_into(targets) if '"via_interface"' in (metadata or "")}
    else:
        rows = adapter.query(
            f"SELECT a.id, b.id, r.type FROM {LINKS} WHERE b.id {among('ids')} AND instr(r.metadata, '\"via_interface\"') > 0",
            {"ids": sorted(targets)},
        )
        found = {(a, b, via) for a, b, via in rows}
    return shape | {linked[link] for link in found if link in linked}


_WITH_WAYS = 600  # rows of an answer for which the ones on the way are looked up: more have no room


def who_reaches(node_id: str, adapter: Any, max_depth: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Who reaches the symbol by steps that can run it, the surest first, each with whom it uses on the way (``next``) and whether
    it is only ``possible``; and who needs only its shape, directly. What stands behind those does not depend on it. The one rule for the
    tool and the command."""
    tiers, steps, own, needs = who_runs_it(adapter, node_id, max_depth)
    name_places(adapter, tiers)
    rows = {s["id"]: dict(s, tier=t) for t in _TIER_ORDER for s in tiers[t]}
    links = {(a, b): row for a, on in steps.items() for b, row in on.items()}
    hops, sure = _hops(links, own, max_depth), _hops({pair: row for pair, row in links.items() if not _only_may(row)}, own, max_depth)
    for a, row in rows.items():
        row["possible"] = a not in sure
    ways = {
        a: [(b, link) for b, link in sorted(steps[a].items()) if hops.get(b) == hops[a] - 1]
        for a in sorted(rows, key=lambda a: _surest_and_nearest(rows[a]))[:_WITH_WAYS]
        if rows[a]["depth"] > 1
    }
    at = places_between(adapter, {linked_to(link)[0] for on in ways.values() for _, link in on})
    for a, on in ways.items():
        rows[a]["next"] = [(rows.get(b, {"id": b}), joined_places(at.get((a, linked_to(link)[0], link["via"]), ()))) for b, link in on]
    more_than_imports = {a for a, _, via in places_between(adapter, own) if via in DEPENDENT_EDGE_WEIGHTS and via != "IMPORTS"}
    at = places_between(adapter, {linked_to(row)[0] for found in needs.values() for row in found})
    shape = [
        {**found[0], "called_at": joined_places(p for row in found for p in at.get((a, linked_to(row)[0], row["via"]), ()))}
        for a, found in needs.items()
    ]
    return _each_place_once(list(rows.values()), more_than_imports), sorted(shape, key=stable_key)


def _only_may(row: Mapping[str, Any]) -> bool:
    """Whether this link only may be: a call through an interface, of an override, or on a value whose type nobody knows."""
    return only_possible(row) or (row["via"] in RUNS and row["confidence"] <= MAY_RUN)


def _surest_and_nearest(row: dict[str, Any]) -> tuple[Any, ...]:
    return _TIER_ORDER.index(row["tier"]), row["possible"], surest_first(row)


def _each_place_once(rows: list[dict[str, Any]], more_than_imports: set[str]) -> list[dict[str, Any]]:
    """Without the files that only import the symbol where something in them uses it: they would count twice."""
    using = {s["file_path"] for s in rows if s["depth"] == 1 and s["kind"] != "File"}
    return [s for s in rows if not (s["kind"] == "File" and s["via"] == "IMPORTS" and s["file_path"] in using and s["id"] not in more_than_imports)]


def _hops(links: Mapping[tuple[str, str], Dependent], own: set[str], max_depth: int | None) -> dict[str, int]:
    """How many steps each one stands from what the walk began with, by these links alone: who and on what -> the link. As in `_traverse`,
    a class that runs its constructor is no step for who makes one."""
    users: dict[str, list[str]] = defaultdict(list)
    for a, b in links:
        users[b].append(a)
    hops, level = dict.fromkeys(own, 0), set(own)
    for depth in _steps(max_depth):
        level = {a for b in level for a in users[b] if a not in hops}
        if depth == 1:
            built = {a for a in level if any(links[a, b]["constructs"] for b in own if (a, b) in links)}
            level |= {a for b in built for a in users[b] if a not in hops and links[a, b]["via"] == EdgeType.CALLS}
        if not level:
            break
        hops.update(dict.fromkeys(level, depth))
    return {i: n for i, n in hops.items() if i not in own}


def _batch_bfs(
    adapter: GraphStore | ServingGraph, symbol_id: str, max_depth: int | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Perform BFS over reverse dependent edges, classifying dependents into tiers.

    Uses one batched query per depth level instead of per-node queries,
    reducing query count from O(N) to O(depth).

    Cumulative path confidence is the product of edge confidences along each
    BFS path.  Multi-path resolution picks the max cumulative confidence
    (optimistic -- strongest evidence wins).

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: The stored graph.
        symbol_id: Root symbol ID to start BFS from.
        max_depth: Maximum BFS depth; None searches to the end.

    Returns:
        Dict mapping tier names to lists of caller dicts (with ``depth`` and
        ``path_confidence`` fields).
    """
    return batch_bfs_each(adapter, [symbol_id], max_depth)[symbol_id]


def batch_bfs_each(
    adapter: GraphStore | ServingGraph,
    symbol_ids: Collection[str],
    max_depth: int | None = None,
    alone: Collection[str] = (),
    no_use: Callable[[list[Dependent]], Mapping[Link, bool]] | None = None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """The dependents by tier of each of the symbols (``_batch_bfs``). What depends on a symbol is read once for all of
    them: one query a level, however many symbols there are. ``alone``: the symbols whose members did not change with them, and
    of which no direct use surely breaks: a class of which one field changed, which who uses the class may never read.
    ``no_use``: which of these links of files are no use by the code of the file, see ``_traverse``."""
    members = _members_of(adapter, [s for s in symbol_ids if s not in alone])
    seeds = {s: {s, *members.get(s, ())} for s in symbol_ids}
    known = Dependents()
    of_files: list[Dependent] = []
    level = {s for found in seeds.values() for s in found}
    for depth in _steps(max_depth):
        known.read(sorted(level), fits_of(adapter), partial(_links_into, adapter))
        users = list(known.into(level, once=True))
        if depth == 1 and (built := {c["id"] for c in users if c["constructs"]}):
            known.read(sorted(built), fits_of(adapter), partial(_links_into, adapter))
            users += known.into(built, once=True)
        of_files += (c for c in users if c["kind"] == "File")
        level = {c["id"] for c in users if c["kind"] != "File" and c["id"] not in known}
        if not level:
            break
    last = no_use(of_files) if no_use is not None and of_files else {}

    def walk(own: set[str]) -> dict[str, list[dict[str, Any]]]:
        unsure = {s for s in own if s in alone or _interface_of(s) in own}
        return _traverse(own, max_depth, partial(known.into, once=True), unsure, last=last)

    return {s: walk(seeds[s]) for s in symbol_ids}


def _interface_of(symbol_id: str) -> str:
    """The id of the interface that declares ``symbol_id``, if an interface does."""
    return f"{symbol_id.rpartition(':')[0].rpartition('.')[0]}:Interface"


def _steps(max_depth: int | None) -> Iterable[int]:
    """1, 2, ... up to ``max_depth``; without one, for as long as the walk finds something."""
    return itertools.count(1) if max_depth is None else range(1, max_depth + 1)


def _traverse(
    seeds, max_depth: int | None, callers_for, declared: Collection[str] = (), steps: Steps | None = None, last: Mapping[Link, bool] | None = None
):
    """Apply the same path confidence, depth and tier rules to every graph reader. Each step goes on from the symbols that the
    last one found, or found a surer path to, so a row has its fewest hops and the confidence of its best path. Without
    ``max_depth`` it ends when a step finds neither. ``declared``: the seeds that an interface only declares. Who calls one
    never names the interface, and breaks only when that method changes: a use that is one step further away. Who calls a class that runs
    a seed as its constructor uses the seed directly: that class is no step of its own.
    ``callers_for``: the links into some symbols, the surest first; one that leads to several of them through an interface is
    needed for the first only (``Dependents.into``). ``steps`` gets every link of the walk: who depends -> on what, by the surest.
    ``last``: links of files that say nothing of what the code of the file does. Where no other link leads to the file, it has a row of those that
    are True, which is ``apart``."""
    uses: dict[str, Dependent] = {}  # id -> its surest direct use of a seed: the edge, with its confidence
    linked: dict[str, dict[str, float]] = {}  # id -> what all its direct uses go to, see `add_uses`
    found: dict[str, dict[str, Any]] = {}
    confidence: dict[str, float] = dict.fromkeys(seeds, 1.0)
    waiting: dict[int, list[Dependent]] = {}  # depth -> the links in ``last``

    def step(callers: Iterable[Dependent], depth: int, last: Mapping[Link, bool] = last or {}) -> set[str]:
        """Takes these links in, and gives who is to be asked next."""
        surest: dict[str, tuple[float, Dependent]] = {}  # caller -> its surest path of this step, and the last edge of it
        for caller in sorted(callers, key=_edge_order):
            if (apart := last.get(link_of(caller))) is not None:
                if apart:
                    waiting.setdefault(depth, []).append(caller)
                continue
            sure = confidence[caller["target_id"]] * caller["confidence"]
            if steps is not None:
                steps.setdefault(caller["id"], {}).setdefault(caller["target_id"], caller)
            if depth == 1 and caller["target_id"] not in declared:
                add_uses(linked.setdefault(caller["id"], {}), dict([linked_to(caller)]))
                if caller["id"] not in uses or sure > uses[caller["id"]]["confidence"]:
                    uses[caller["id"]] = {**caller, "confidence": sure}
            if caller["id"] not in surest or sure > surest[caller["id"]][0]:
                surest[caller["id"]] = (sure, caller)
        level = set()
        for caller_id, (sure, caller) in surest.items():
            if caller_id in confidence and sure <= confidence[caller_id]:
                continue
            confidence[caller_id] = sure
            if caller_id in found:
                found[caller_id]["path_confidence"] = sure
            else:
                found[caller_id] = _affected_symbol(caller, depth, sure)
            if caller["kind"] != "File":  # an importer or module-scope caller: nothing depends on a file's code
                level.add(caller_id)
        return level

    level = set(seeds)
    for depth in _steps(max_depth):
        ordered = sorted(level, key=lambda s: (-confidence[s], s))
        asked = ([s for s in ordered if s not in declared], [s for s in ordered if s in declared])  # the two count differently
        callers = [c for ids in asked if ids for c in callers_for(ids)]
        level = step(callers, depth)
        if depth == 1 and (built := sorted({c["id"] for c in callers if c["constructs"]}.difference(seeds))):
            level |= step((c for c in callers_for(built) if c["via"] == EdgeType.CALLS), depth, {})  # the only links to who builds one
        if not level:
            break
    if waiting:
        used = {*found}
        for depth, links in waiting.items():
            step((link for link in links if link["id"] not in used), depth, {})
        for file in found.keys() - used:
            found[file]["apart"] = True
    return _label(found.values(), uses, linked)


def _label(rows: Iterable[dict[str, Any]], uses: dict[str, Dependent], linked: dict[str, dict[str, float]]) -> dict[str, list[dict[str, Any]]]:
    """The rows under their tiers: only a sure direct use of a seed is in USE IT DIRECTLY. The surest rows come first in every tier. A direct
    one has what it ``uses``, for ``name_places``."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    for sym in sorted(rows, key=lambda s: _TIER_ORDER.index(_certainty(s["path_confidence"]))):
        use = uses.get(sym["id"])
        if use:
            sym = {**sym, "uses": linked[sym["id"]]}
        out[_classify_tier(sym["path_confidence"], use["confidence"] if use else 0.0)].append(sym)
    return out


def _affected_symbol(caller: Mapping[str, Any], depth: int, path_confidence: float) -> dict[str, Any]:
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
        **({"through": caller["through"]} if "through" in caller else {}),
    }


def _batch_process_lookup(
    adapter: GraphStore | ServingGraph, tiers: dict[str, list[dict[str, Any]]]
) -> dict[str, list[str]]:
    """Look up process associations for all symbols across all tiers in one query.

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: The stored graph.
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
    ``use_confidence``: its surest direct use of what changed, 0 without one. Only a direct use can break, and whether it does
    depends on the change: code further away still finds the names and signatures it uses."""
    if use_confidence >= _CUMULATIVE_USES_IT_THRESHOLD:
        return _TIER_USES_IT
    if path_confidence >= _CUMULATIVE_LIKELY_AFFECTED_THRESHOLD:
        return _TIER_LIKELY_AFFECTED
    return _TIER_MAY_NEED_TESTING


def _certainty(path_confidence: float) -> str:
    """The tier this confidence would give a direct use: how sure a row is, however far away."""
    return _classify_tier(path_confidence, path_confidence)


def surest_first(sym: dict[str, Any]) -> tuple:
    """Sort key for dependents: by certainty, then nearest first."""
    return (_TIER_ORDER.index(_certainty(sym["path_confidence"])), *stable_key(sym))


def tier_limits(limit: int, direct: int) -> tuple[int, ...]:
    """How many rows to print of each tier, in tier order. LIKELY AFFECTED gets the room that the *direct* ones leave: the sure
    but indirect rows are listed there."""
    return tuple(limit + max(0, limit - direct) if tier == _TIER_LIKELY_AFFECTED else limit for tier in _TIER_ORDER)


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
