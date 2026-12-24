"""Read-only graph access for test selection, over the Kuzu database or an in-memory ``KnowledgeGraph``.

``tests_for`` asks the graph a fixed set of questions. :class:`KuzuView` answers them with the batched Cypher the
tool ran before this module existed, so its results and latency are unchanged. :class:`MemoryView` answers the same
questions from indexes over a :class:`~code_intel.graph.KnowledgeGraph`. That is the graph ``code-intel review``
builds in memory for each side of a change, with no database. Without it, ``review`` could only run a weaker copy
of the selection. A test builds one graph, loads it into Kuzu, and checks that both views select the same tests.

MemoryView reads the graph the way the database loader stores it:
- an edge with an end that is not a node is dropped;
- one edge is kept per (source, target, type), the one with the highest confidence (the first on ties);
- decorators and metadata come back as JSON text.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Protocol

from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.advanced.trace import (
    _CLASS_KINDS,
    _CONSTRUCTORS,
    _CONSTRUCTS,
    _DEF_KINDS,
    _NESTED,
    _OVERRIDE,
    OVERRIDE_CONFIDENCE,
    EdgeInfo,
    _call_via,
    through_interfaces,
)
from code_intel.db import KuzuAdapter
from code_intel.dispatch import HeldFits, groups_through
from code_intel.graph import places_at
from code_intel.mcp.tools.impact import dependent_weight

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Edge, Node

#: Node columns :meth:`GraphView.field` reads.
FIELDS = ("decorators", "parameters", "metadata")
_CALLABLES = ("Function", "Method")


class GraphView(Protocol):
    """The reads test selection makes. Every method takes a whole frontier at once, so a database answers each in
    one query. Rows come in no particular order."""

    def infos(self, ids: Iterable[str]) -> dict[str, NodeInfo]:
        """Node rows for ``ids`` (unknown ids are left out)."""
        ...

    def field(self, ids: Iterable[str], name: str) -> dict[str, Any]:
        """id -> the node's ``decorators`` / ``parameters`` / ``metadata`` (JSON text for the first and last), for
        the ``ids`` where it is set."""
        ...

    def in_files(self, paths: Iterable[str], kinds: Iterable[str]) -> list[str]:
        """Ids of the nodes of ``kinds`` in the files ``paths``."""
        ...

    def test_candidates(self) -> list[str]:
        """Functions and methods marked as tests or named ``test*`` / ``Test*``."""
        ...

    def rust_attrs(self) -> dict[str, str]:
        """id -> attributes (JSON text) of every Rust function or method that has attributes."""
        ...

    def test_side_params(self) -> dict[str, str]:
        """id -> parameter text of the functions and methods in test code (``is_test``, or 'test' in the path)."""
        ...

    def fixture_constructs(self) -> list[tuple[str, str]]:
        """(fixture, class): functions decorated as fixtures, and the classes they call."""
        ...

    def defines_from(self, ids: Iterable[str], kinds: Iterable[str] | None = None) -> list[tuple[str, str, str, str]]:
        """(owner, member, member name, member kind) for the DEFINES edges out of ``ids`` (members of ``kinds``)."""
        ...

    def defines_into(self, ids: Iterable[str], kinds: Iterable[str]) -> list[tuple[str, str]]:
        """(member, owner) for the DEFINES edges into ``ids`` from owners of ``kinds``."""
        ...

    def bases(self, ids: Iterable[str]) -> list[tuple[str, str]]:
        """(class, base) for the EXTENDS edges out of ``ids``."""
        ...

    def importers(self, ids: Iterable[str]) -> list[tuple[str, str, str]]:
        """(imported, importer, importer's file path) for the IMPORTS edges into ``ids``."""
        ...

    def reverse_edges(self, ids: Iterable[str], types: tuple[str, ...], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """(src, dst, info) for the edges of ``types`` into ``ids``, as ``trace`` expands a reverse search: plus a
        base method for each override of it in ``ids`` (with CALLS), and a class for its constructor. ``kinds``
        gets the kind of each ``src``. The calls through an interface are apart (:meth:`calls_through`)."""
        ...

    def calls_through(self, ids: Iterable[str], kinds: dict[str, str]) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
        """(src, G, info) for the calls that may run some of ``ids`` through an interface, and G -> those of ``ids``: one
        call once, however many it may run. ``kinds`` as above."""
        ...


def as_view(graph: GraphView | KuzuAdapter) -> GraphView:
    """A view over ``graph``: an adapter is wrapped in a :class:`KuzuView`; a view is returned as it is."""
    return KuzuView(graph) if isinstance(graph, KuzuAdapter) else graph


class KuzuView:
    """:class:`GraphView` over the Kuzu database: one Cypher query per read."""

    def __init__(self, adapter: KuzuAdapter) -> None:
        self.adapter = adapter

    def infos(self, ids: Iterable[str]) -> dict[str, NodeInfo]:
        """See :meth:`GraphView.infos`."""
        return node_infos(self.adapter, list(ids))

    def field(self, ids: Iterable[str], name: str) -> dict[str, Any]:
        """See :meth:`GraphView.field`."""
        if name not in FIELDS:
            raise ValueError(f"unknown node field {name!r}")
        ids = list(ids)
        if not ids:
            return {}
        return dict(
            self.adapter.query(f"MATCH (n:CodeNode) WHERE n.id IN $ids AND n.{name} IS NOT NULL RETURN n.id, n.{name}", {"ids": ids})
        )

    def in_files(self, paths: Iterable[str], kinds: Iterable[str]) -> list[str]:
        """See :meth:`GraphView.in_files`."""
        paths = list(paths)
        if not paths:
            return []
        rows = self.adapter.query(
            "MATCH (n:CodeNode) WHERE n.file_path IN $files AND n.kind IN $kinds RETURN n.id", {"files": paths, "kinds": list(kinds)}
        )
        return [r[0] for r in rows]

    def test_candidates(self) -> list[str]:
        """See :meth:`GraphView.test_candidates`."""
        rows = self.adapter.query(
            "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method'] AND (n.is_test OR n.name STARTS WITH 'test' "
            "OR n.name STARTS WITH 'Test') RETURN n.id"
        )
        return [r[0] for r in rows]

    def rust_attrs(self) -> dict[str, str]:
        """See :meth:`GraphView.rust_attrs`."""
        return dict(
            self.adapter.query(
                "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method'] AND n.file_path ENDS WITH '.rs' "
                "AND n.decorators IS NOT NULL RETURN n.id, n.decorators"
            )
        )

    def test_side_params(self) -> dict[str, str]:
        """See :meth:`GraphView.test_side_params`."""
        return dict(
            self.adapter.query(
                "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method'] AND n.parameters IS NOT NULL "
                "AND (n.is_test OR n.file_path CONTAINS 'test') RETURN n.id, n.parameters"
            )
        )

    def fixture_constructs(self) -> list[tuple[str, str]]:
        """See :meth:`GraphView.fixture_constructs`."""
        rows = self.adapter.query(
            "MATCH (f:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE f.kind IN ['Function', 'Method'] AND "
            "f.decorators CONTAINS 'fixture' AND r.type = 'CALLS' AND c.kind = 'Class' RETURN f.id, c.id"
        )
        return [(f, c) for f, c in rows]

    def defines_from(self, ids: Iterable[str], kinds: Iterable[str] | None = None) -> list[tuple[str, str, str, str]]:
        """See :meth:`GraphView.defines_from`."""
        ids = list(ids)
        if not ids:
            return []
        where = " AND m.kind IN $kinds" if kinds is not None else ""
        params: dict[str, Any] = {"ids": ids, **({"kinds": list(kinds)} if kinds is not None else {})}
        rows = self.adapter.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE a.id IN $ids AND r.type = 'DEFINES'"
            f"{where} RETURN a.id, m.id, m.name, m.kind",
            params,
        )
        return [(a, m, name or "", kind or "") for a, m, name, kind in rows]

    def defines_into(self, ids: Iterable[str], kinds: Iterable[str]) -> list[tuple[str, str]]:
        """See :meth:`GraphView.defines_into`."""
        ids = list(ids)
        if not ids:
            return []
        rows = self.adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(m:CodeNode) WHERE m.id IN $ids AND r.type = 'DEFINES' "
            "AND c.kind IN $kinds RETURN m.id, c.id",
            {"ids": ids, "kinds": list(kinds)},
        )
        return [(m, c) for m, c in rows]

    def bases(self, ids: Iterable[str]) -> list[tuple[str, str]]:
        """See :meth:`GraphView.bases`."""
        ids = list(ids)
        if not ids:
            return []
        rows = self.adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE c.id IN $ids AND r.type = 'EXTENDS' RETURN c.id, b.id",
            {"ids": ids},
        )
        return [(c, b) for c, b in rows]

    def importers(self, ids: Iterable[str]) -> list[tuple[str, str, str]]:
        """See :meth:`GraphView.importers`."""
        ids = list(ids)
        if not ids:
            return []
        rows = self.adapter.query(
            "MATCH (f:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE t.id IN $ids AND r.type = 'IMPORTS' RETURN t.id, f.id, f.file_path",
            {"ids": ids},
        )
        return [(t, f, fp or "") for t, f, fp in rows]

    def reverse_edges(self, ids: Iterable[str], types: tuple[str, ...], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """See :meth:`GraphView.reverse_edges`."""
        from code_intel.advanced.trace import _expand

        return _expand(self.adapter, set(ids), False, types, kinds)

    def calls_through(self, ids: Iterable[str], kinds: dict[str, str]) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
        """See :meth:`GraphView.calls_through`."""
        from code_intel.advanced.trace import calls_through

        return calls_through(self.adapter, list(dict.fromkeys(ids)), kinds)


class MemoryView:
    """:class:`GraphView` over an in-memory :class:`~code_intel.graph.KnowledgeGraph`, indexed once.

    Build one per graph and reuse it: the indexes cost one pass over the nodes and edges.
    """

    def __init__(self, graph: KnowledgeGraph) -> None:
        self._nodes: dict[str, Node] = {n.id: n for n in graph.iter_nodes()}
        best: dict[tuple[str, str, str], Edge] = {}
        for e in graph.iter_edges():
            if e.source_id not in self._nodes or e.target_id not in self._nodes:
                continue  # the loader drops an edge to or from a node it does not hold
            key = (e.source_id, e.target_id, _value(e.type))
            old = best.get(key)
            if old is None or e.confidence > old.confidence:
                best[key] = e
        self._into: dict[str, list[Edge]] = {}
        self._out: dict[str, list[Edge]] = {}
        for e in best.values():
            self._into.setdefault(e.target_id, []).append(e)
            self._out.setdefault(e.source_id, []).append(e)
        self._fits = HeldFits.of(graph)
        self._by_file: dict[str, list[Node]] = {}
        for n in self._nodes.values():
            self._by_file.setdefault(n.file_path or "", []).append(n)

    def _kind(self, node_id: str) -> str:
        return _value(self._nodes[node_id].kind) or ""

    def infos(self, ids: Iterable[str]) -> dict[str, NodeInfo]:
        """See :meth:`GraphView.infos`."""
        out = {}
        for i in ids:
            n = self._nodes.get(i)
            if n is not None:
                out[i] = NodeInfo(
                    id=n.id,
                    name=n.name or "",
                    kind=_value(n.kind) or "",
                    file_path=n.file_path or "",
                    start_line=n.start_line,
                    end_line=n.end_line,
                    is_test=bool(n.is_test),
                )
        return out

    def _field(self, n: Node, name: str) -> Any:
        if name == "parameters":
            return n.parameters
        value = n.decorators if name == "decorators" else n.metadata
        return json.dumps(value) if value is not None else None  # as the loader stores it

    def field(self, ids: Iterable[str], name: str) -> dict[str, Any]:
        """See :meth:`GraphView.field`."""
        if name not in FIELDS:
            raise ValueError(f"unknown node field {name!r}")
        out = {}
        for i in ids:
            n = self._nodes.get(i)
            if n is not None and (value := self._field(n, name)) is not None:
                out[i] = value
        return out

    def in_files(self, paths: Iterable[str], kinds: Iterable[str]) -> list[str]:
        """See :meth:`GraphView.in_files`."""
        kinds = set(kinds)
        return [n.id for p in dict.fromkeys(paths) for n in self._by_file.get(p, ()) if _value(n.kind) in kinds]

    def _callables(self) -> Iterable[Node]:
        return (n for n in self._nodes.values() if _value(n.kind) in _CALLABLES)

    def test_candidates(self) -> list[str]:
        """See :meth:`GraphView.test_candidates`."""
        return [n.id for n in self._callables() if n.is_test or (n.name or "").startswith(("test", "Test"))]

    def rust_attrs(self) -> dict[str, str]:
        """See :meth:`GraphView.rust_attrs`."""
        return {
            n.id: json.dumps(n.decorators) for n in self._callables() if (n.file_path or "").endswith(".rs") and n.decorators is not None
        }

    def test_side_params(self) -> dict[str, str]:
        """See :meth:`GraphView.test_side_params`."""
        return {n.id: n.parameters for n in self._callables() if n.parameters is not None and (n.is_test or "test" in (n.file_path or ""))}

    def fixture_constructs(self) -> list[tuple[str, str]]:
        """See :meth:`GraphView.fixture_constructs`."""
        out = []
        for f in self._callables():
            if f.decorators is None or "fixture" not in json.dumps(f.decorators):
                continue
            out.extend(
                (f.id, e.target_id) for e in self._out.get(f.id, ()) if _value(e.type) == "CALLS" and self._kind(e.target_id) == "Class"
            )
        return out

    def defines_from(self, ids: Iterable[str], kinds: Iterable[str] | None = None) -> list[tuple[str, str, str, str]]:
        """See :meth:`GraphView.defines_from`."""
        wanted = set(kinds) if kinds is not None else None
        out = []
        for a in dict.fromkeys(ids):
            for e in self._out.get(a, ()):
                if _value(e.type) != "DEFINES":
                    continue
                m = self._nodes[e.target_id]
                if wanted is None or _value(m.kind) in wanted:
                    out.append((a, m.id, m.name or "", _value(m.kind) or ""))
        return out

    def defines_into(self, ids: Iterable[str], kinds: Iterable[str]) -> list[tuple[str, str]]:
        """See :meth:`GraphView.defines_into`."""
        wanted = set(kinds)
        return [
            (m, e.source_id)
            for m in dict.fromkeys(ids)
            for e in self._into.get(m, ())
            if _value(e.type) == "DEFINES" and self._kind(e.source_id) in wanted
        ]

    def bases(self, ids: Iterable[str]) -> list[tuple[str, str]]:
        """See :meth:`GraphView.bases`."""
        return [(c, e.target_id) for c in dict.fromkeys(ids) for e in self._out.get(c, ()) if _value(e.type) == "EXTENDS"]

    def importers(self, ids: Iterable[str]) -> list[tuple[str, str, str]]:
        """See :meth:`GraphView.importers`."""
        return [
            (t, e.source_id, self._nodes[e.source_id].file_path or "")
            for t in dict.fromkeys(ids)
            for e in self._into.get(t, ())
            if _value(e.type) == "IMPORTS"
        ]

    def reverse_edges(self, ids: Iterable[str], types: tuple[str, ...], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """See :meth:`GraphView.reverse_edges`."""
        ids = list(dict.fromkeys(ids))
        out = self._stored_into(ids, set(types), kinds)
        if "CALLS" in types:
            out += self._overrides_into(ids, kinds) + self._nested_into(ids, kinds)
        return out + self._constructions_into(ids, kinds)

    def calls_through(self, ids: Iterable[str], kinds: dict[str, str]) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
        """See :meth:`GraphView.calls_through`."""
        group, run, _asks, sure = groups_through(list(dict.fromkeys(ids)), self._fits)
        return through_interfaces(self._stored_into(list(group), {"CALLS"}, kinds), group, sure), run

    def _incoming(self, node_id: str, etype: str) -> Iterator[Edge]:
        return (e for e in self._into.get(node_id, ()) if _value(e.type) == etype)

    def _outgoing(self, node_id: str, etype: str) -> Iterator[Edge]:
        return (e for e in self._out.get(node_id, ()) if _value(e.type) == etype)

    def _stored_into(self, ids: list[str], wanted: set[str], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        out: list[tuple[str, str, EdgeInfo]] = []
        for dst in ids:
            for e in self._into.get(dst, ()):
                etype = _value(e.type)
                if etype in wanted:
                    kinds[e.source_id] = self._kind(e.source_id)
                    conf = 1.0 if e.confidence is None else float(e.confidence)
                    out.append((e.source_id, dst, EdgeInfo(_via(etype, e.metadata), conf, places_at(conf, e.metadata))))
        return out

    def _overrides_into(self, ids: list[str], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """trace's dispatch hop, reversed: a call to a base method may run an override of it in a subclass."""
        out: list[tuple[str, str, EdgeInfo]] = []
        for m2 in ids:
            name = self._nodes[m2].name if m2 in self._nodes else None
            if name is None:
                continue
            for d2 in self._incoming(m2, "DEFINES"):
                for ext in self._outgoing(d2.source_id, "EXTENDS"):
                    for d in self._outgoing(ext.target_id, "DEFINES"):
                        m = self._nodes[d.target_id]
                        if m.name == name and m.id != m2:
                            kinds[m.id] = _value(m.kind) or ""
                            out.append((m.id, m2, EdgeInfo(_OVERRIDE, OVERRIDE_CONFIDENCE, None)))
        return out

    def _nested_into(self, ids: list[str], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """trace's nested hop, reversed: a def reaches the functions nested in it, so a nested function is reached
        from the def that holds it."""
        weight = dependent_weight("DEFINES")
        out: list[tuple[str, str, EdgeInfo]] = []
        for b in ids:
            if b not in self._nodes or self._kind(b) != "Function":
                continue
            for d in self._incoming(b, "DEFINES"):
                if self._kind(d.source_id) in _DEF_KINDS:
                    kinds[d.source_id] = self._kind(d.source_id)
                    out.append((d.source_id, b, EdgeInfo(_NESTED, weight, None)))
        return out

    def _constructions_into(self, ids: list[str], kinds: dict[str, str]) -> list[tuple[str, str, EdgeInfo]]:
        """A call to a class reaches its constructor: reversed, the constructor is reached from the class."""
        out: list[tuple[str, str, EdgeInfo]] = []
        for b in ids:
            if b not in self._nodes or self._nodes[b].name not in _CONSTRUCTORS:
                continue
            for d in self._incoming(b, "DEFINES"):
                if self._kind(d.source_id) in _CLASS_KINDS:
                    kinds[d.source_id] = self._kind(d.source_id)
                    out.append((d.source_id, b, EdgeInfo(_CONSTRUCTS, 1.0, None)))
        return out


def _via(etype: str, metadata: Any) -> str:
    """trace's label for a stored edge (:func:`code_intel.advanced.trace._call_via`): a CALLS edge of tier
    override_dispatch is a dispatch hop, one of tier constructor_init a constructor hop. Tested on the metadata as the
    loader stores it, as trace tests it."""
    return _call_via(etype, json.dumps(metadata) if metadata else None)


def _value(enum_or_str: Any) -> Any:
    """An enum's value (``EdgeType.CALLS`` -> "CALLS"); a plain value as it is."""
    return getattr(enum_or_str, "value", enum_or_str)
