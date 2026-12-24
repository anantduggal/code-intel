"""What the explorer page asks the graph, by name: ``POST /api/mcp`` with the tool ``page``, a question and its values.

The page sends no query text. Each answer is JSON: rows as objects, in one fixed order.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from code_intel.constants import EdgeType
from code_intel.db import LINKS, GraphStore, among, by_place
from code_intel.graph import places_at

#: Code-to-code links: what makes a symbol a hub and what the scene draws.
STRUCTURAL = [
    EdgeType.CALLS.value, EdgeType.IMPORTS.value, EdgeType.EXTENDS.value, EdgeType.IMPLEMENTS.value, EdgeType.USES_TYPE.value,
    EdgeType.RENDERS.value, EdgeType.USES_HOOK.value, EdgeType.ROUTES_TO.value, EdgeType.CALLS_ENDPOINT.value,
]  # fmt: skip
#: The dead_code tool's own filter, on a symbol ``n``.
_DEAD = (
    "n.kind IN ('Function', 'Class', 'Method') AND instr(n.metadata, '\"dead_reason\"') > 0 AND ("
    + " OR ".join(f'instr(n.metadata, \'"dead_status": "{status}"\') > 0' for status in ("dead", "suspected", "deprecated"))
    + ")"
)
#: A symbol ``n`` with its community ``c``, if it is in one.
_WITH_COMMUNITY = "CodeNode n LEFT JOIN Link m ON m.source = n.num AND m.type = 'MEMBER_OF' LEFT JOIN CodeNode c ON c.num = m.target"
#: The symbols ``n`` of a community ``c``.
_MEMBERS = "CodeNode c JOIN Link m ON m.target = c.num AND m.type = 'MEMBER_OF' JOIN CodeNode n ON n.num = m.source"
#: How many structural links a symbol ``n`` has, both ways.
_DEGREE = " + ".join(f"(SELECT count(*) FROM Link WHERE {end} = n.num AND type {among('structural')})" for end in ("source", "target"))


def _rows(store: GraphStore, columns: str, sql: str, **values: object) -> list[dict[str, object]]:
    return [dict(zip(columns.split(), row, strict=True)) for row in store.query(sql, values)]


def totals(store: GraphStore) -> dict[str, int]:
    """How many symbols, links and communities there are."""
    [(nodes, edges, communities)] = store.query(
        "SELECT (SELECT count(*) FROM CodeNode), (SELECT count(*) FROM Link), (SELECT count(*) FROM CodeNode WHERE kind = 'Community')"
    )
    return {"nodes": nodes, "edges": edges, "communities": communities}


def communities(store: GraphStore, min_members: int, limit: int) -> list[dict[str, object]]:
    """The communities with at least ``min_members``, the largest first."""
    return _rows(
        store, "id name metadata members",
        "SELECT c.id, c.name, c.metadata, count(*) AS members FROM Link m JOIN CodeNode c ON c.num = m.target "
        "WHERE m.type = 'MEMBER_OF' GROUP BY c.num HAVING members >= :least ORDER BY members DESC, c.id LIMIT :limit",
        least=min_members, limit=limit,
    )  # fmt: skip


def community_links(store: GraphStore, limit: int) -> list[dict[str, object]]:
    """How many structural links lead from one community to another, the most first."""
    return _rows(
        store, "source target weight",
        "SELECT a.id AS source, b.id AS target, links.weight FROM (SELECT ma.target AS a, mb.target AS b, count(*) AS weight FROM Link r "
        "JOIN Link ma ON ma.source = r.source AND ma.type = 'MEMBER_OF' JOIN Link mb ON mb.source = r.target AND mb.type = 'MEMBER_OF' "
        f"WHERE r.type {among('structural')} AND ma.target <> mb.target GROUP BY ma.target, mb.target) links "
        "JOIN CodeNode a ON a.num = links.a JOIN CodeNode b ON b.num = links.b ORDER BY links.weight DESC, a.id, b.id LIMIT :limit",
        structural=STRUCTURAL, limit=limit,
    )  # fmt: skip


def members(store: GraphStore, community: str, offset: int, limit: int) -> dict[str, object]:
    """One page of a community's symbols, those with the most structural links first, and how many it has."""
    [(total,)] = store.query(f"SELECT count(*) FROM {_MEMBERS} WHERE c.id = :community", {"community": community})
    rows = _rows(
        store, "id name kind file_path start_line degree",
        f"SELECT n.id, n.name, n.kind, n.file_path, n.start_line, {_DEGREE} AS degree FROM {_MEMBERS} WHERE c.id = :community "
        "ORDER BY degree DESC, n.id LIMIT :limit OFFSET :offset",
        community=community, structural=STRUCTURAL, limit=limit, offset=offset,
    )  # fmt: skip
    return {"members": rows, "total": total}


def links_of(store: GraphStore, ids: list[str], limit: int) -> list[dict[str, object]]:
    """The structural links that start or end at one of ``ids``, each once."""
    sides = " UNION ".join(
        f"SELECT a.id AS source, b.id AS target, r.type AS type FROM {LINKS} WHERE {end}.id {among('ids')} AND r.type {among('structural')}"
        for end in ("a", "b")
    )
    return _rows(
        store, "source target type", f"{sides} ORDER BY source, target, type LIMIT :limit", ids=ids, structural=STRUCTURAL, limit=limit
    )


def connections(store: GraphStore, id: str, limit: int) -> list[dict[str, object]]:
    """What the symbol links to, then what links to it, at most ``limit`` each way, with the places of its calls; not its
    community."""
    return [
        {"called_at": places_at(cast("float | None", row.pop("confidence")), str(row.pop("metadata"))), **row, "direction": direction}
        for direction, near, far in (("out", "a", "b"), ("in", "b", "a"))
        for row in _rows(
            store, "confidence metadata type id name kind file_path",
            f"SELECT r.confidence, r.metadata, r.type, {far}.id, {far}.name, {far}.kind, {far}.file_path FROM {LINKS} WHERE {near}.id = :id AND r.type <> 'MEMBER_OF' "
            f"ORDER BY r.type, {far}.name, {far}.id LIMIT :limit",
            id=id, limit=limit,
        )
    ]  # fmt: skip


def node(store: GraphStore, id: str) -> dict[str, object] | None:
    """One symbol with its community."""
    found = _rows(
        store, "id name kind file_path start_line end_line docstring repo metadata communityId communityName",
        "SELECT n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.docstring, n.repo, n.metadata, c.id, c.name "
        f"FROM {_WITH_COMMUNITY} WHERE n.id = :id ORDER BY c.id LIMIT 1",
        id=id,
    )  # fmt: skip
    return found[0] if found else None


def degrees(store: GraphStore, ids: list[str]) -> list[dict[str, object]]:
    """How many structural links each of ``ids`` has."""
    return _rows(store, "id degree", f"SELECT n.id, {_DEGREE} FROM CodeNode n WHERE n.id {among('ids')}", ids=ids, structural=STRUCTURAL)


def named(store: GraphStore, text: str, limit: int) -> list[str]:
    """The ids of the symbols whose name holds ``text``, the shortest names first: for a graph without a search index."""
    rows = store.query(
        "SELECT id FROM CodeNode WHERE instr(lower(name), :text) > 0 ORDER BY length(name), id LIMIT :limit",
        {"text": text.lower(), "limit": limit},
    )
    return [node_id for (node_id,) in rows]


def with_communities(store: GraphStore, ids: list[str]) -> list[dict[str, object]]:
    """Each of ``ids`` that the graph has, with its community."""
    return _rows(
        store, "id name kind file_path start_line communityId communityName",
        f"SELECT n.id, n.name, n.kind, n.file_path, n.start_line, c.id, c.name FROM {_WITH_COMMUNITY} WHERE n.id {among('ids')} "
        "ORDER BY n.id, c.id",
        ids=ids,
    )  # fmt: skip


def dead(store: GraphStore) -> list[dict[str, object]]:
    """Every symbol that the dead_code tool names, with its community, if it is in one."""
    return _rows(
        store, "id name kind file_path start_line metadata communityId",
        f"SELECT n.id, n.name, n.kind, n.file_path, n.start_line, n.metadata, c.id FROM {_WITH_COMMUNITY} WHERE {_DEAD} "
        f"ORDER BY {by_place('n')}, c.id",
    )  # fmt: skip


_QUESTIONS: dict[str, Callable[..., object]] = {
    q.__name__: q
    for q in (
        totals,
        communities,
        community_links,
        members,
        links_of,
        connections,
        node,
        degrees,
        named,
        with_communities,
        dead,
    )
}


def answer(store: GraphStore, question: str, values: dict[str, object]) -> object:
    """The answer to one of the page's questions. ValueError for a name or a value that there is not."""
    ask = _QUESTIONS.get(question)
    if ask is None:
        raise ValueError(f"unknown question {question!r}")
    try:
        return ask(store, **values)
    except TypeError as error:
        raise ValueError(f"{question}: {error}") from error
