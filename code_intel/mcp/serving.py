"""Read the core MCP graph tools from one immutable database revision.

Scan the stored rows once per server, after the writer has deduplicated edges.
This works with old revisions, adds no build step and never unpickles a checkout.
Other questions go to the store. The revision owner retires the entire
server (including its indexes and any in-flight calls) on a swap.
"""

from __future__ import annotations

import functools
import logging
import math
from collections.abc import Callable, Container, Iterable, Iterator
from typing import Any, NamedTuple, TypeVar

from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, CONSTRUCTOR_INIT, FIELD_OVERRIDE_READ, FIELD_RUNTIME_FALLBACK, GIVES_OUT, MAY_RUN
from code_intel.db import GraphStore
from code_intel.dispatch import Dependent, HeldFits, StoredFits, called_through
from code_intel.graph import places_at
from code_intel.mcp.given_out import Given, names_given_out
from code_intel.mcp.scope import SCOPE_VALUES, ScopeType

logger = logging.getLogger(__name__)

# The first five columns are the symbol reference used by all three tools.
# Use the same row layout as find_node. Reuse node references in both directions.
Row = list[Any]
_T = TypeVar("_T")
_ID, _NAME, _KIND, _PATH, _LINE = range(5)
_TEST, _REPO, METADATA = 13, 15, 16
QUALIFIED_NAME = 9
DECORATORS = 10


class _ImpactSymbol(NamedTuple):
    """Only the fields used while traversing dependencies."""

    id: str
    name: str
    kind: str
    path: str
    line: int | None
    is_test: bool | None


def _location(node: Row):
    return node[_PATH] or "", node[_LINE] is None, node[_LINE] or 0, node[_ID]


def _entry(node: Row):
    return dict(zip(("id", "name", "kind", "file_path", "start_line"), node))


def _contiguous(column):
    return column.chunk(0) if column.num_chunks == 1 else column.combine_chunks()


def _numbers(array):
    """View Arrow's fixed-width integer and double buffers without importing pandas."""
    import numpy as np

    dtype = np.dtype(str(array.type))
    if array.null_count:
        # Our only nullable numeric input is confidence.
        array = array.fill_null(math.nan)
    return np.frombuffer(array.buffers()[1], dtype=dtype, count=len(array), offset=array.offset * dtype.itemsize)


class _Adjacency:
    """Each node owns a contiguous range of edges, including an empty range for leaves."""

    def __init__(self, starts, ends, kinds, confidence, size):
        import numpy as np

        order = np.argsort(starts, kind="stable")
        self.edges = order
        self.offsets = memoryview(np.cumsum(np.bincount(starts, minlength=size)))
        self.ends = memoryview(ends[order])
        self.kinds = memoryview(kinds[order])
        self.confidence = memoryview(confidence[order])

    def neighbors(self, index):
        start = self.offsets[index - 1] if index else 0
        for i in range(start, self.offsets[index]):
            yield self.ends[i], self.kinds[i], self.confidence[i], int(self.edges[i])


class ServingGraph:
    """Resolve IDs once and walk compact integer adjacency lists in either direction."""

    def __init__(self, db: GraphStore):
        import pyarrow.compute as pc

        self.impact_hubs = getattr(db, "impact_hubs", None)
        self.process_names = getattr(db, "process_names", None)
        nodes = db.symbol_table()
        offsets = nodes.column(0)
        self.columns = [_contiguous(col) for col in nodes.columns[1:]]
        # String to_numpy imports pandas on a cold server. Decode IDs directly.
        self.ids = self.columns[_ID].to_pylist()
        self.index = {sid: i for i, sid in enumerate(self.ids)}
        self.rows: list[Row | _ImpactSymbol | None] = [None] * len(nodes)
        del nodes
        edges = db.link_table()
        # The symbols' numbers can have holes after deletes. Densify both endpoints
        # against this scan rather than assuming scan order or allocating max(id).
        sources, targets = (pc.index_in(edges.column(i), value_set=offsets) for i in (0, 1))
        if sources.null_count or targets.null_count:
            raise ValueError("Relationship endpoint is absent from the node scan")
        starts, ends = _numbers(_contiguous(sources)), _numbers(_contiguous(targets))
        types = _contiguous(edges.column(2)).dictionary_encode()
        self.types = types.dictionary.to_pylist()
        kinds = _numbers(types.indices)
        confidence = _numbers(_contiguous(edges.column(3)))
        self.metadata = _contiguous(edges.column(4))  # of each edge, read when an answer names its places
        self.outgoing = _Adjacency(starts, ends, kinds, confidence, len(self.ids))
        self.incoming = _Adjacency(ends, starts, kinds, confidence, len(self.ids))
        built = db.query(
            # CROSS JOIN: classes first, few of them; SQLite by itself reads every CALLS link of the graph
            "SELECT a.id, b.id FROM CodeNode a CROSS JOIN Link r ON r.source = a.num JOIN CodeNode b ON b.num = r.target "
            f"WHERE a.kind = 'Class' AND r.type = 'CALLS' AND instr(r.metadata, '{CONSTRUCTOR_INIT}') > 0"
        )
        self.constructs = {(a, b) for a, b in built}
        fits = (kinds == self.types.index("IMPLEMENTS")).nonzero()[0] if "IMPLEMENTS" in self.types else ()
        links = [(self.ids[starts[i]], self.ids[ends[i]], None if math.isnan(confidence[i]) else float(confidence[i])) for i in fits]
        methods = sorted({i for link in links for i in link[:2]})
        marks, others = StoredFits(db).marked(methods) if methods else ({}, frozenset())
        self.fits = HeldFits(marks, links, others)

    def _row(self, index: int) -> Row:
        # The starting symbol of a query may have been reached as a neighbour
        # first. Keep those decoded fields and fill only the missing columns.
        row = self.rows[index]
        if isinstance(row, list):
            return row
        if row is None:
            result = [self.ids[index], *(col[index].as_py() for col in self.columns[1:])]
        else:
            result = list(row[:5])
            result.extend(col[index].as_py() for col in self.columns[5:_TEST])
            result.append(row.is_test)
            result.extend(col[index].as_py() for col in self.columns[_TEST + 1 :])
        self.rows[index] = result
        return result

    def _impact_symbol(self, index: int) -> _ImpactSymbol:
        # Avoid retaining source, docstrings and metadata for an entire traversal.
        row = self.rows[index]
        if row is None:
            cols = self.columns
            row = _ImpactSymbol(
                self.ids[index],
                cols[_NAME][index].as_py(),
                cols[_KIND][index].as_py(),
                cols[_PATH][index].as_py(),
                cols[_LINE][index].as_py(),
                cols[_TEST][index].as_py(),
            )
            self.rows[index] = row
        if isinstance(row, list):
            return _ImpactSymbol(row[_ID], row[_NAME], row[_KIND], row[_PATH], row[_LINE], row[_TEST])
        return row

    def _edges(
        self, sid: str, direction: _Adjacency, include: Container[str] | None = None, *, project: Callable[[int], _T]
    ) -> Iterator[tuple[_T, str, float | None, int]]:
        """Filter by relationship type before decoding the requested fields."""
        index = self.index.get(sid)
        if index is None:
            return
        for other, code, confidence, edge in direction.neighbors(index):
            kind = self.types[code]
            if include is None or kind in include:
                # Arrow exports nullable floats as NaN in a NumPy array.
                yield project(other), kind, None if math.isnan(confidence) else confidence, edge

    def links_into(self, ids: Iterable[str], user: str | None = None) -> list[tuple[str, str, str, float | None, str]]:
        """Every edge into one of ``ids``, or those that ``user`` has: source, target, type, confidence and its metadata as it is stored."""
        return [
            (source, sid, kind, confidence, self.metadata[edge].as_py())
            for sid in ids
            for source, kind, confidence, edge in self._edges(sid, self.incoming, project=self.ids.__getitem__)
            if user in (None, source)
        ]

    def find_node(self, node_id: str):
        """The node's row (``n.*``, as :meth:`GraphStore.find_node` returns it), or None for an id the graph does not
        have."""
        index = self.index.get(node_id)
        return self._row(index) if index is not None else None

    def named(self, name: str):
        """The ids of the nodes named exactly ``name``, Files and `ASIDE_KINDS` left out, sorted. Name resolution uses this
        only when it has no symbol index: no search index was loaded, or neither symbols.json nor graph.pickle could be
        read."""
        return [node_id for node_id, kind in self._called(name) if kind not in {"File", *ASIDE_KINDS}]

    def fields(self, name: str) -> list[str]:
        """The same for the nodes of `ASIDE_KINDS`, which no symbol index has."""
        return [node_id for node_id, kind in self._called(name) if kind in ASIDE_KINDS]

    @functools.cached_property
    def given_out(self) -> dict[str, list[Given]]:
        """What the modules of Rust give out, by name; read once, when a path asks for it."""
        metadata = self.columns[METADATA]
        files = [metadata[i].as_py() or "" for i, kind in enumerate(self.columns[_KIND].to_pylist()) if kind == "File"]
        return names_given_out([said for said in files if f'"{GIVES_OUT}"' in said])

    def _called(self, name: str) -> list[tuple[str, str]]:
        import pyarrow.compute as pc

        matches = pc.indices_nonzero(pc.equal(self.columns[_NAME], name)).to_pylist()
        return sorted((self.ids[i], self._row(i)[_KIND]) for i in matches)

    def processes(self, ids):
        """For each of ``ids`` that is a step of a process, the names of its processes: from the stored process-name map
        when there is one, else from its STEP_IN_PROCESS edges."""
        if self.process_names is not None:
            return {sid: self.process_names[sid] for sid in ids if sid in self.process_names}
        result: dict[str, list[str]] = {}
        for sid in ids:
            for node, *_ in self._edges(sid, self.outgoing, {"STEP_IN_PROCESS"}, project=self._row):
                result.setdefault(sid, []).append(node[_NAME])
        return result

    def seed_info(self, sid):
        """``(is_test, file_path, metadata)`` of a node the graph has (KeyError for any other id)."""
        row = self._row(self.index[sid])
        return row[_TEST], row[_PATH], row[METADATA]

    def calls(self, sid, *, incoming: bool, scope: ScopeType = None):
        """The node's callers (``incoming``) or callees as ``(row, confidence, metadata)``, the edge's own metadata as it is stored; when ``scope`` is one of SCOPE_VALUES,
        only the neighbours whose ``repo`` is ``scope``. Edges without a confidence come first, then the rest from the
        highest confidence down; ties by path, known lines before unknown, line, then id."""
        edges = self.incoming if incoming else self.outgoing
        matches = [
            (n, conf, self.metadata[edge].as_py())
            for n, _, conf, edge in self._edges(sid, edges, {"CALLS"}, project=self._row)
            if scope not in SCOPE_VALUES or n[_REPO] == scope
        ]
        matches.sort(key=lambda x: (x[1] is not None, -(x[1] or 0), *_location(x[0])))
        return matches

    def context_calls(self, sid, limit, scope):
        """The context tool's call sections: ``(callers, callees, number of callers, number of callees)``, each list the
        first ``limit`` of :meth:`calls` as entries carrying their confidence, each number the total in scope before the
        limit."""

        def select(incoming):
            rows = self.calls(sid, incoming=incoming, scope=scope)
            return [{**_entry(n), "confidence": c, "called_at": places_at(c, metadata)} for n, c, metadata in rows[:limit]], len(rows)

        callers, n_callers = select(True)
        callees, n_callees = select(False)
        return callers, callees, n_callers, n_callees

    def relations(self, sid, scope):
        """The node's outgoing edges other than CALLS and `ASIDE_EDGES`, grouped by edge type, the types in alphabetical order; scope as
        in :meth:`calls`. Each target is ``{id, name, kind, file_path, rel_type, metadata}``, with the target node's
        metadata; within a type, by path, known lines before unknown, line, then id."""
        result: dict[str, list] = {}
        for n, kind, *_ in sorted(self._edges(sid, self.outgoing, project=self._row), key=lambda x: (x[1], *_location(x[0]))):
            if kind != "CALLS" and kind not in ASIDE_EDGES and (scope not in SCOPE_VALUES or n[_REPO] == scope):
                result.setdefault(kind, []).append(
                    {"id": n[0], "name": n[1], "kind": n[2], "file_path": n[3], "rel_type": kind, "metadata": n[METADATA]}
                )
        return result

    def children(self, sid):
        """The nodes that EXTEND or IMPLEMENT this one, as ``{id, name, kind, rel_type}``; by edge type (alphabetical),
        then by path, known lines before unknown, line, then id. No scope filter."""
        edges = [(n, kind) for n, kind, *_ in self._edges(sid, self.incoming, {"EXTENDS", "IMPLEMENTS"}, project=self._row)]
        return [
            {"id": n[0], "name": n[1], "kind": n[2], "rel_type": kind} for n, kind in sorted(edges, key=lambda x: (x[1], *_location(x[0])))
        ]

    def peer_count(self, community, sid, limit):
        """The compact formatter displays the size of a capped sample.

        Count up to the cap without decoding or sorting the whole community.
        The expanded formatter still needs the deterministic top peers.
        """
        count = 0
        exclude = self.index[sid]
        for peer, code, *_ in self.incoming.neighbors(self.index[community]):
            if self.types[code] == "MEMBER_OF" and peer != exclude:
                count += 1
                if count == limit:
                    break
        return count

    def peers(self, community, sid, limit):
        """The first ``limit`` members of ``community`` other than ``sid``, ordered by path, known lines before unknown, line, then id."""
        members = (n for n, *_ in self._edges(community, self.incoming, {"MEMBER_OF"}, project=self._row) if n[0] != sid)
        return [{"id": n[0], "name": n[1], "kind": n[2], "file_path": n[3]} for n in sorted(members, key=_location)[:limit]]

    def dependents(self, targets, weights) -> list[Dependent]:
        """One entry per incoming edge of a type in ``weights`` into each of ``targets``, in that order. Its confidence is
        the edge's (1.0 when it has none) times the weight of its type."""
        rows: list[Dependent] = []
        for sid in targets:
            for n, kind, conf, edge in self._edges(sid, self.incoming, weights, project=self._impact_symbol):
                row: Dependent = {
                    "id": n.id,
                    "name": n.name,
                    "kind": n.kind,
                    "file_path": n.path,
                    "start_line": n.line,
                    "target_id": sid,
                    "via": kind,
                    "is_test": bool(n.is_test),
                    "confidence": (1.0 if conf is None else conf) * weights[kind],
                    "constructs": (n.id, sid) in self.constructs,
                }
                if self._possible_field_route(kind, conf, edge):
                    row["possible_field_route"] = True
                rows.append(row)
        return rows

    def _possible_field_route(self, kind: str, confidence: float | None, edge: int) -> bool:
        if kind in ("READS", "REFERENCES") and confidence is not None and confidence <= MAY_RUN:
            metadata = self.metadata[edge].as_py() or ""
            return FIELD_OVERRIDE_READ in metadata or FIELD_RUNTIME_FALLBACK in metadata
        return False

    def defines(self, ids):
        """``(id, kind)`` of every node that one of ``ids`` DEFINES, each of ``ids`` taken once, in order."""

        def identity(index: int) -> tuple[str, str]:
            return self.ids[index], self.columns[_KIND][index].as_py()

        return [item for sid in dict.fromkeys(ids) for item, *_ in self._edges(sid, self.outgoing, {"DEFINES"}, project=identity)]

    def callees(self, seeds):
        """``(id, name, kind, file_path, start_line, confidence)`` per CALLS edge out of each seed (each seed taken once).
        The confidence is the edge's own: None when it has none."""
        return [
            (*n[:5], conf)
            for sid in dict.fromkeys(seeds)
            for n, _, conf, _ in self._edges(sid, self.outgoing, {"CALLS"}, project=self._impact_symbol)
        ]

    def more_callers(self, frontier, seen):
        """True when a node in ``frontier`` has a caller that is not in ``seen``."""
        return any(
            caller not in seen
            for sid in {*frontier, *called_through(frontier, self.fits)}
            for caller, *_ in self._edges(sid, self.incoming, {"CALLS"}, project=self.ids.__getitem__)
        )


def serving_graph(db: GraphStore) -> ServingGraph | GraphStore:
    """A :class:`ServingGraph` over a read-only database; else ``db`` itself. Embedded users may pass a writer and change
    it between calls. A projection that fails with RuntimeError, ValueError, KeyError or IndexError is logged, and
    ``db`` is returned."""
    if not isinstance(db, GraphStore) or db.read_only is not True:
        return db
    try:
        return ServingGraph(db)
    except (RuntimeError, ValueError, KeyError, IndexError):
        logger.warning("Graph projection unavailable, keeping database reads", exc_info=True)
        return db
