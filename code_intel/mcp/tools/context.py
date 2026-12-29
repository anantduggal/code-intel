"""Format context from a revision snapshot or batched database reads."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypedDict

from code_intel.constants import ASIDE_EDGES
from code_intel.db import DEPENDENCY_LINKS, LINKS, GraphStore, among, by_place, surest_first
from code_intel.dispatch import called_through
from code_intel.graph import Place, joined_places, places_at, sure_places
from code_intel.mcp.code import Source
from code_intel.mcp.formatting import format_self_calls, format_symbol_ref, format_total_header, qualified_name_of, stable_key
from code_intel.mcp.hints import context_hints
from code_intel.mcp.scope import ScopeType, build_scope_clause, filter_results_by_scope
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.skills import scoped_guidance
from code_intel.mcp.tools.impact import (
    _batch_query_callers,
    callee_entry,
    callee_rows,
    fits_of,
    how_called,
    no_surer,
    places_between,
    places_of_users,
    self_calls,
)
from code_intel.mcp.tools.users import users_of
from code_intel.models import is_aside

logger = logging.getLogger(__name__)

#: Docstring characters shown; the rest is summarised as "(+N chars)" (a long docstring buried the callers).
_DOCSTRING_CHARS = 600

# GraphStore.find_node returns n.* columns in this order:
_ALL_OF_THEM = ": the callers tool lists them all."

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
_SECTION_TAGS = frozenset({"code", "callers", "callees", "processes", "community", "heritage", "types", "skills"})  # what "all" expands
_COMMUNITY_PEERS = 5
#: Characters of code in one answer, beside other sections and alone. An agent's client refuses an answer that is too long.
CODE_ROOM, CODE_ALONE = 12_000, 60_000
CODE_SHORT = 28_000  # alone, in bytes, for a client that does not pass on more (``code_intel.mcp.surface.why_short``)
_SHARE = 1_000  # of them each of several symbols has in one answer, whatever the others take


def format_context(
    symbol_id: str,
    adapter: GraphStore | ServingGraph,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
    source: Source | None = None,
    code_room: int | None = None,
    weigh: Callable[[str], int] = len,
) -> str:
    """Build a 360-degree context view for a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: The stored graph.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact overview with counts only.
            ``["all"]`` = full output. ``["callers"]`` = expand only callers.
            Valid tags: code, callers, callees, processes, community, heritage, types, skills, all.
        source: The files the graph was built from, for the code and for skill discovery.
        code_room: Characters for the code, where one answer holds several symbols.
        weigh: What a text takes of the room, where the client counts something else than characters.
        scope: Repo filter for callers/callees/outgoing edges. None = all repos.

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

    t0 = time.monotonic()
    expand_all = include is not None and "all" in include
    tags = set(include or ())
    expanded = _SECTION_TAGS if expand_all else tags

    parts = [staleness_header] if staleness_header else []
    now = source.now(row) if source is not None else row
    code = source.code_of(now) if source is not None and now is not None and "code" in expanded else None
    parts += _identity(now or row, code.lines if code is not None else [])
    if code is not None:
        alone = tags == {"code"}
        room = code_room or (CODE_ALONE if alone else CODE_ROOM)
        parts += [code.shown(room, "" if alone else ', or context with include=["code"]', weigh), ""]
    elif source is not None and now is None:
        parts += [source.why_gone(row), ""]

    # Filter before truncating so scoped counts and displayed rows agree.
    if isinstance(adapter, ServingGraph):
        callers, callees, n_callers, n_callees = adapter.context_calls(symbol_id, _TOP_N, scope)
    else:
        callers, callees = _query_callers_callees(adapter, symbol_id, _TOP_N, scope=scope)
        n_callers, n_callees = _count_callers_callees(adapter, symbol_id, scope=scope)
    may_call, may_run = _through_interfaces(adapter, symbol_id, scope, callers, callees)
    callers, n_callers = [*callers, *({**c} for c in may_call)][:_TOP_N], n_callers + len(may_call)
    callees, n_callees = [*callees, *({**c} for c in may_run)][:_TOP_N], n_callees + len(may_run)
    if is_aside(symbol_id):  # nothing calls it, and it calls nothing
        parts += _field_sections(adapter, symbol_id, scope, "callers" in expanded)
    else:
        parts += _calls_section("Callers", callers, n_callers, "callers" in expanded, _ALL_OF_THEM)
        parts += _calls_section("Callees", callees, n_callees, "callees" in expanded, ".")
        if not expanded.isdisjoint(("callers", "callees")):
            if recursion := format_self_calls(row[3], self_calls(adapter, symbol_id)):
                parts.append(recursion)

    # Q3: outgoing non-CALLS edges (processes, community, heritage parents, types)
    outgoing = _query_outgoing_edges(adapter, symbol_id, scope=scope)
    processes = outgoing.get("STEP_IN_PROCESS", [])
    parts += _list_section("Processes", processes, _process_bullet, "processes" in expanded)
    parts += _community_section(adapter, symbol_id, outgoing.get("MEMBER_OF", []), "community" in expanded)
    parents = outgoing.get("EXTENDS", []) + outgoing.get("IMPLEMENTS", [])
    children = _query_incoming_heritage(adapter, symbol_id)  # Q3b, after the community's peers (Q4)
    parts += _heritage_section(parents, children, "heritage" in expanded)
    parts += _list_section("Types", outgoing.get("USES_TYPE", []), _type_bullet, "types" in expanded)
    if source is not None and source.roots and "skills" in expanded:
        parts += _guidance_section(row[_COL_FILE_PATH], source.roots)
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


def about_each(
    names: list[str], about: Callable[[str, int], str], *, alone: bool, most: int, room: int = CODE_ALONE, weigh: Callable[[str], int] = len
) -> str:
    """One answer for several symbols: what ``about`` says of each with so much room for its code. The first ones get most of it.
    ``alone``: only their code is asked for, and has this ``room``. ``most``: what the client passes on, as ``weigh`` counts it."""
    told: list[str] = []
    room = room if alone else CODE_ROOM
    for at, name in enumerate(names):
        one = about(name, max(_SHARE, room - _SHARE * (len(names) - 1 - at)))
        room -= weigh(one)
        most -= weigh(one)
        if told and most < 0:
            told.append(f"Not in this answer, for its length: {', '.join(names[at:])}. Ask for them again.")
            break
        told.append(one)
    return "\n\n---\n\n".join(told)


def _identity(row: Sequence[Any], code: list[str]) -> list[str]:
    """The symbol's name, kind and location, its signature, and its docstring cut to ``_DOCSTRING_CHARS``; the last two only
    where the ``code`` below does not show them."""
    start_line, docstring = row[_COL_START_LINE], "" if _holds(code, row[_COL_DOCSTRING]) else row[_COL_DOCSTRING]
    parameters = row[_COL_PARAMETERS] if not code else ""
    loc = f"{row[_COL_FILE_PATH]}:{start_line}" if start_line is not None else row[_COL_FILE_PATH]
    lines = [f"# {row[_COL_NAME]}\n", f"**Kind:** {row[_COL_KIND]} | **File:** {loc}"]
    if parameters:
        lines.append(f"**Signature:** {parameters}")
    if docstring:
        if len(docstring) > _DOCSTRING_CHARS:
            docstring = docstring[:_DOCSTRING_CHARS].rstrip() + f" ... (+{len(docstring) - _DOCSTRING_CHARS} chars)"
        lines.append(f"**Docstring:**\n```\n{docstring}\n```")
    return [*lines, ""]


def _holds(code: list[str], docstring: str | None) -> bool:
    """Whether the code shows the docstring: the first line that says something stands in it."""
    first = next((line.strip() for line in (docstring or "").splitlines() if line.strip()), "")
    return any(first in line for line in code)


def _calls_section(title: str, edges: list[dict[str, Any]], total: int, expanded: bool, hint: str) -> list[str]:
    """Callers or callees: the count alone when compact; expanded, the top rows under a header with the true total
    (not the length of the capped list), and how many more there are, followed by ``hint``."""
    if not expanded:
        return [f"{title}: {total}"]
    lines = [format_total_header(title, total, len(edges)), _format_edge_list(edges) if edges else "(none)"]
    if total > len(edges):
        lines.append(f"+{total - len(edges)} more{hint}")
    return [*lines, ""]


def _field_sections(adapter: GraphStore | ServingGraph, field: str, scope: ScopeType, expanded: bool) -> list[str]:
    """Who sets the field, and who reads it."""
    users, _ = users_of(adapter, field, [])
    if scope is not None:
        users = filter_results_by_scope(users, scope, node_id_attr="id")
    parts = []
    for title, via in (("Set by", "WRITES"), ("Read by", "READS")):
        rows = [{**row, "called_at": row["places"]} for row in sorted(users, key=stable_key) if row["via"] == via]
        parts += _calls_section(title, rows[:_TOP_N], len(rows), expanded, _ALL_OF_THEM)
    return parts


def _list_section(
    title: str, items: list[dict[str, Any]], bullet: Callable[[dict[str, Any]], str], expanded: bool
) -> list[str]:
    """A section of one bullet per item: the count alone when compact; expanded, a header with the count and each
    item's ``bullet``. The bullets are built only when they are shown: a compact reply reads no item."""
    if not expanded:
        return [f"{title}: {len(items)}"]
    return _expanded_list(title, [bullet(item) for item in items])


def _heritage_section(parents: list[dict[str, Any]], children: list[dict[str, Any]], expanded: bool) -> list[str]:
    """What the symbol extends or implements (``parents``), then what extends or implements it (``children``): the
    count alone when compact; expanded, one bullet each."""
    if not expanded:
        return [f"Heritage: {len(parents) + len(children)}"]
    return _expanded_list(
        "Heritage",
        [f"- extends {format_symbol_ref(p['name'], '', None)} ({p['rel_type'].lower()})" for p in parents]
        + [f"- extended by {format_symbol_ref(c['name'], '', None)} ({c['rel_type'].lower()})" for c in children],
    )


def _expanded_list(title: str, bullets: list[str]) -> list[str]:
    return [f"## {title} ({len(bullets)})", *(bullets or ["(none)"]), ""]


def _process_bullet(proc: dict[str, Any]) -> str:
    return f"- {proc['name']}"


def _type_bullet(used_type: dict[str, Any]) -> str:
    return f"- {format_symbol_ref(used_type['name'], used_type['file_path'], None)} ({used_type['kind']})"


def _community_section(
    adapter: GraphStore | ServingGraph, symbol_id: str, member_of: list[dict[str, Any]], expanded: bool
) -> list[str]:
    """The symbol's community: its name and peer count when compact; expanded, its metadata (its size, when that is a
    number) and its top peers. Reads the peers from the graph (Q4)."""
    if not member_of:
        return ["## Community", "(none)", ""] if expanded else ["Community: (none)"]
    comm = member_of[0]
    if not expanded:
        name = comm["name"]
        if isinstance(adapter, ServingGraph):
            count = adapter.peer_count(comm["id"], symbol_id, _COMMUNITY_PEERS)
        else:
            count = len(_query_community_peers(adapter, comm["id"], symbol_id, _COMMUNITY_PEERS))
        return [f"Community: {name} ({count} peers)"]
    comm_id, name, metadata = comm["id"], comm["name"], comm.get("metadata")
    meta_str = (f" | size: {metadata}" if isinstance(metadata, int) else f" | {metadata}") if metadata else ""
    lines = ["## Community", f"**{name}**{meta_str}\n"]
    peers = _query_community_peers(adapter, comm_id, symbol_id, _COMMUNITY_PEERS)  # Q4
    if not peers:
        return [*lines, "(no peers)", ""]
    peer_lines = [f"- {format_symbol_ref(peer['name'], peer['file_path'], None)} ({peer['kind']})" for peer in peers]
    return [*lines, f"Top {len(peers)} peers:", *peer_lines, ""]


def _guidance_section(file_path: str, source_roots: dict[str, Path]) -> list[str]:
    """Paths of the local guidance (skills) that apply to the symbol's file, or nothing when none does."""
    references = scoped_guidance(file_path, source_roots)
    if not references:
        return []
    return ["## Local guidance (paths only)", *(f"- `{ref}`" for ref in references), ""]


# ---------------------------------------------------------------------------
# Internal query helpers (consolidated)
# ---------------------------------------------------------------------------


def _query_callers_callees(
    adapter: GraphStore, symbol_id: str, limit: int, scope: ScopeType = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Q2: Fetch callers and callees in a single UNION ALL query.

    Each sub-query has its own ORDER BY / LIMIT so the DB does the work.
    Python partitions by the 'direction' column.

    When ``scope`` is set, only callers/callees matching the repo scope are returned.
    """
    caller_clause, caller_params = build_scope_clause("a", scope, param_name="scope_caller")
    callee_clause, callee_params = build_scope_clause("b", scope, param_name="scope_callee")
    sql = (
        "SELECT * FROM (SELECT a.id, a.name, a.kind, a.file_path, a.start_line, r.confidence, 'caller', r.metadata "
        f"FROM {DEPENDENCY_LINKS} WHERE b.id = :sid AND r.type = 'CALLS'{caller_clause} ORDER BY {surest_first('a')} LIMIT :lim) "
        "UNION ALL SELECT * FROM (SELECT b.id, b.name, b.kind, b.file_path, b.start_line, r.confidence, 'callee', r.metadata "
        f"FROM {DEPENDENCY_LINKS} WHERE a.id = :sid AND r.type = 'CALLS'{callee_clause} ORDER BY {surest_first('b')} LIMIT :lim)"
    )
    params: dict[str, Any] = {"sid": symbol_id, "lim": limit}
    params.update(caller_params)
    params.update(callee_params)
    rows = adapter.query(sql, params)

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
            "called_at": places_at(r[5], r[7]),
        }
        if r[6] == "caller":
            callers.append(entry)
        else:
            callees.append(entry)

    return callers, callees


def _query_outgoing_edges(
    adapter: GraphStore | ServingGraph, symbol_id: str, scope: ScopeType = None
) -> dict[str, list[dict[str, Any]]]:
    """Q3: Fetch all outgoing edges but CALLS and `ASIDE_EDGES` in a single query.

    Covers: STEP_IN_PROCESS, MEMBER_OF, EXTENDS, IMPLEMENTS, USES_TYPE.
    Returns dict keyed by edge type.

    When ``scope`` is set, only targets matching the repo scope are returned.
    """
    if isinstance(adapter, ServingGraph):
        return adapter.relations(symbol_id, scope)
    scope_clause, scope_params = build_scope_clause("b", scope)
    sql = (
        f"SELECT b.id, b.name, b.kind, b.file_path, r.type, b.metadata FROM {LINKS} "
        f"WHERE a.id = :sid AND r.type NOT {among('left_out')}{scope_clause} ORDER BY r.type, {by_place('b')}"
    )
    params: dict[str, Any] = {"sid": symbol_id, "left_out": ["CALLS", *(kind.value for kind in ASIDE_EDGES)]}
    params.update(scope_params)
    rows = adapter.query(sql, params)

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


def _query_incoming_heritage(adapter: GraphStore | ServingGraph, symbol_id: str) -> list[dict[str, Any]]:
    """Q3b: Fetch incoming EXTENDS/IMPLEMENTS edges (heritage children)."""
    if isinstance(adapter, ServingGraph):
        return adapter.children(symbol_id)
    sql = (
        f"SELECT a.id, a.name, a.kind, r.type FROM {LINKS} "
        f"WHERE b.id = :sid AND r.type IN ('EXTENDS', 'IMPLEMENTS') ORDER BY r.type, {by_place('a')}"
    )
    rows = adapter.query(sql, {"sid": symbol_id})
    return [{"id": r[0], "name": r[1], "kind": r[2], "rel_type": r[3]} for r in rows]


def _query_community_peers(
    adapter: GraphStore | ServingGraph, comm_id: str, symbol_id: str, limit: int
) -> list[dict[str, Any]]:
    """Q4 (conditional): Fetch community peers, excluding the target symbol."""
    if isinstance(adapter, ServingGraph):
        return adapter.peers(comm_id, symbol_id, limit)
    sql = (
        f"SELECT a.id, a.name, a.kind, a.file_path FROM {LINKS} "
        f"WHERE b.id = :cid AND r.type = 'MEMBER_OF' AND a.id <> :sid ORDER BY {by_place('a')} LIMIT :lim"
    )
    rows = adapter.query(sql, {"cid": comm_id, "sid": symbol_id, "lim": limit})
    return [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3]} for r in rows]


def _count_callers_callees(adapter: GraphStore, symbol_id: str, scope: ScopeType = None) -> tuple[int, int]:
    """True numbers of distinct callers and callees (the lists themselves are capped at the top N)."""
    caller_clause, caller_params = build_scope_clause("a", scope, param_name="scope_caller")
    callee_clause, callee_params = build_scope_clause("b", scope, param_name="scope_callee")
    n_callers = adapter.query(
        f"SELECT count(DISTINCT a.id) FROM {DEPENDENCY_LINKS} WHERE b.id = :sid AND r.type = 'CALLS'{caller_clause}",
        {"sid": symbol_id, **caller_params},
    )[0][0]
    n_callees = adapter.query(
        f"SELECT count(DISTINCT b.id) FROM {DEPENDENCY_LINKS} WHERE a.id = :sid AND r.type = 'CALLS'{callee_clause}",
        {"sid": symbol_id, **callee_params},
    )[0][0]
    return int(n_callers), int(n_callees)


class _Possible(TypedDict):
    """One that a call to the interface's method ``through`` may run, or that makes such a call."""

    id: str
    name: str
    file_path: str
    start_line: int | None
    confidence: float
    through: str
    called_at: list[Place]


def _through_interfaces(
    adapter: GraphStore | ServingGraph, symbol_id: str, scope: ScopeType, *listed: list[dict[str, Any]]
) -> tuple[list[_Possible], list[_Possible]]:
    """Who may run the symbol by a call to an interface's method, and what its own such calls may run, each with that method as
    ``through`` and the places of these calls. Those that a call names are no part of it: where they are ``listed`` (callers,
    callees), they learn these places, too."""
    rows = _batch_query_callers(adapter, [symbol_id]) if called_through([symbol_id], fits_of(adapter)) else []
    callers = [r for r in rows if r["via"] == "CALLS"]
    runs = callee_rows(adapter, [symbol_id])
    callees = [{**callee_entry(c)} for c in runs]
    calls_it = {user: places for (user, _), places in places_of_users(adapter, [r for r in callers if "through" in r]).items()}
    own = places_between(adapter, {method for c in runs for method in c.asked}, symbol_id)
    calls: dict[str, list[Place]] = {}
    for c in runs:
        for method in c.asked:
            calls.setdefault(c.id, []).extend(joined_places(no_surer(own.get((symbol_id, method, "CALLS"), ()), c.confidence)))
    out = []
    for found, places, entries in zip((callers, callees), (calls_it, calls), listed, strict=True):
        for entry in entries:
            entry["called_at"] = joined_places(sure_places(1.0, [*entry["called_at"], *places.get(entry["id"], ())]))
        named = {r["id"] for r in found if "through" not in r}
        possible: dict[str, _Possible] = {}
        for r in sorted(found, key=stable_key):
            if r["id"] not in named:
                possible.setdefault(r["id"], _Possible(
                    id=r["id"], name=r["name"], file_path=r["file_path"], start_line=r["start_line"], confidence=r["confidence"],
                    through=r["through"], called_at=joined_places(sure_places(1.0, places.get(r["id"], ()))),
                ))
        out.append(filter_results_by_scope(list(possible.values()), scope, node_id_attr="id"))
    return out[0], out[1]


def _format_edge_list(edges: list[dict[str, Any]]) -> str:
    """One bullet per edge: the name tools accept back (``Cart.add_item``) and file:line; doubtful edges marked; and the lines
    of the calls, in the file of the one who calls."""
    lines: list[str] = []
    for e in edges:
        ref = format_symbol_ref(qualified_name_of(e["id"], e["name"]), e["file_path"], e["start_line"])
        lines.append(f"- {ref}{how_called(e, e['called_at'])}")
    return "\n".join(lines)
