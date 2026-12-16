"""Read the core MCP graph tools from one immutable database revision.

Scan the stored rows once per server, after the writer has deduplicated edges.
This works with old revisions, adds no build step and never unpickles a checkout.
Keep Cypher on the original connection. The revision owner retires the entire
server (including its indexes and any in-flight calls) on a swap.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.scope import SCOPE_VALUES, ScopeType

logger = logging.getLogger(__name__)

# The first five columns are the symbol reference used by all three tools.
# Use the same row layout as find_node. Reuse node references in both directions.
Row = list[Any]
_ID, _NAME, _KIND, _PATH, _LINE = range(5)
_TEST, _REPO, _META = 13, 15, 16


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
        self.offsets = memoryview(np.cumsum(np.bincount(starts, minlength=size)))
        self.ends = memoryview(ends[order])
        self.kinds = memoryview(kinds[order])
        self.confidence = memoryview(confidence[order])

    def neighbors(self, index):
        start = self.offsets[index - 1] if index else 0
        for i in range(start, self.offsets[index]):
            yield self.ends[i], self.kinds[i], self.confidence[i]


class ServingGraph:
    """Resolve IDs once and walk compact integer adjacency lists in either direction."""

    def __init__(self, db: KuzuAdapter):
        import pyarrow.compute as pc

        self.impact_hubs = getattr(db, "impact_hubs", None)
        self.process_names = getattr(db, "process_names", None)
        nodes = db.read_columns("MATCH (n:CodeNode) RETURN offset(id(n)), n.*")
        offsets = nodes.column(0)
        self.columns = [_contiguous(col) for col in nodes.columns[1:]]
        # String to_numpy imports pandas on a cold server. Decode IDs directly.
        self.ids = self.columns[_ID].to_pylist()
        self.index = {sid: i for i, sid in enumerate(self.ids)}
        self.rows: list[Row | None] = [None] * len(nodes)
        del nodes
        edges = db.read_columns(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) RETURN offset(id(a)), offset(id(b)), r.type, r.confidence"
        )
        # Database offsets can have holes after deletes. Densify both endpoints
        # against this scan rather than assuming scan order or allocating max(id).
        sources, targets = (pc.index_in(edges.column(i), value_set=offsets) for i in (0, 1))
        if sources.null_count or targets.null_count:
            raise ValueError("Relationship endpoint is absent from the node scan")
        starts, ends = _numbers(_contiguous(sources)), _numbers(_contiguous(targets))
        types = _contiguous(edges.column(2)).dictionary_encode()
        self.types = types.dictionary.to_pylist()
        kinds = _numbers(types.indices)
        confidence = _numbers(_contiguous(edges.column(3)))
        self.outgoing = _Adjacency(starts, ends, kinds, confidence, len(self.ids))
        self.incoming = _Adjacency(ends, starts, kinds, confidence, len(self.ids))

    def _row(self, index: int) -> Row:
        # Keep large strings in Arrow until a formatter actually needs the node.
        row = self.rows[index]
        if row is None:
            row = [col[index].as_py() for col in self.columns]
            row[_ID] = self.ids[index]
            self.rows[index] = row
        return row

    def _edges(self, sid: str, direction: _Adjacency, include=None):
        index = self.index.get(sid)
        if index is None:
            return
        for other, code, confidence in direction.neighbors(index):
            kind = self.types[code]
            if include is None or kind in include:
                # Arrow exports nullable floats as NaN in a NumPy array.
                yield self._row(other), kind, None if math.isnan(confidence) else confidence

    def find_node(self, node_id: str):
        index = self.index.get(node_id)
        return self._row(index) if index is not None else None

    def named(self, name: str):
        # Only legacy indexes without symbols.json need this fallback.
        import pyarrow.compute as pc

        matches = pc.indices_nonzero(pc.equal(self.columns[_NAME], name)).to_pylist()
        return sorted(self.ids[i] for i in matches if self._row(i)[_KIND] != "File")[:50]

    def processes(self, ids):
        if self.process_names is not None:
            return {sid: self.process_names[sid] for sid in ids if sid in self.process_names}
        result: dict[str, list[str]] = {}
        for sid in ids:
            for node, _, _ in self._edges(sid, self.outgoing, {"STEP_IN_PROCESS"}):
                result.setdefault(sid, []).append(node[_NAME])
        return result

    def seed_info(self, sid):
        row = self._row(self.index[sid])
        return row[_TEST], row[_PATH], row[_META]

    def calls(self, sid, *, incoming: bool, scope: ScopeType = None):
        edges = self.incoming if incoming else self.outgoing
        matches = [(n, conf) for n, _, conf in self._edges(sid, edges, {"CALLS"}) if scope not in SCOPE_VALUES or n[_REPO] == scope]
        matches.sort(key=lambda x: (x[1] is not None, -(x[1] or 0), *_location(x[0])))
        return matches

    def context_calls(self, sid, limit, scope):
        def select(incoming):
            rows = self.calls(sid, incoming=incoming, scope=scope)
            return [dict(_entry(n), confidence=c) for n, c in rows[:limit]], len(rows)

        callers, n_callers = select(True)
        callees, n_callees = select(False)
        return callers, callees, n_callers, n_callees

    def relations(self, sid, scope):
        result: dict[str, list] = {}
        for n, kind, _ in sorted(self._edges(sid, self.outgoing), key=lambda x: (x[1], *_location(x[0]))):
            if kind != "CALLS" and (scope not in SCOPE_VALUES or n[_REPO] == scope):
                result.setdefault(kind, []).append(
                    {"id": n[0], "name": n[1], "kind": n[2], "file_path": n[3], "rel_type": kind, "metadata": n[_META]}
                )
        return result

    def children(self, sid):
        edges = [(n, kind) for n, kind, _ in self._edges(sid, self.incoming, {"EXTENDS", "IMPLEMENTS"})]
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
        for peer, code, _ in self.incoming.neighbors(self.index[community]):
            if self.types[code] == "MEMBER_OF" and peer != exclude:
                count += 1
                if count == limit:
                    break
        return count

    def peers(self, community, sid, limit):
        members = (n for n, _, _ in self._edges(community, self.incoming, {"MEMBER_OF"}) if n[0] != sid)
        return [{"id": n[0], "name": n[1], "kind": n[2], "file_path": n[3]} for n in sorted(members, key=_location)[:limit]]

    def dependents(self, targets, weights):
        return [
            dict(_entry(n), target_id=sid, via=kind, is_test=bool(n[_TEST]), confidence=(1.0 if conf is None else conf) * weights[kind])
            for sid in targets
            for n, kind, conf in self._edges(sid, self.incoming, weights)
        ]

    def defines(self, ids):
        return [(n[0], n[2]) for sid in dict.fromkeys(ids) for n, _, _ in self._edges(sid, self.outgoing, {"DEFINES"})]

    def callees(self, seeds):
        return [
            (*n[:5], conf)
            for sid in dict.fromkeys(seeds)
            for n, _, conf in self._edges(sid, self.outgoing, {"CALLS"})
            if n[_KIND] != "ExternalModule"
        ]

    def more_callers(self, frontier, seen):
        return any(n[0] not in seen for sid in frontier for n, _, _ in self._edges(sid, self.incoming, {"CALLS"}))


def serving_graph(db: KuzuAdapter) -> ServingGraph | KuzuAdapter:
    # Embedded users may supply a writer and mutate it between calls.
    if not isinstance(db, KuzuAdapter) or db.read_only is not True:
        return db
    try:
        return ServingGraph(db)
    except (RuntimeError, ValueError, KeyError, IndexError):
        logger.warning("Graph projection unavailable, keeping database reads", exc_info=True)
        return db
