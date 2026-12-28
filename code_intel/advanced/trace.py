"""``trace``: how does A reach B? The call paths from one symbol to another, shortest first.

Search: a bidirectional breadth-first search over CALLS edges (one batched query per level, always growing
the smaller frontier), stopped once the explored radius covers the shortest path plus ``slack`` hops or
``max_hops``. Every path of that length or less lies in the edges it saw, so the paths listed are exact for that
bound. They are then listed by a best-first walk over those edges: fewest hops first, then highest confidence.

A class or file stands for its members (calling ``Cart.total`` reaches ``Cart``), and a call to a class reaches its
constructor (``__init__`` / ``__new__`` / ``__post_init__`` / ``constructor``), so paths go through object creation.
A method may also step to the same-named method of a subclass (an ``override`` hop, confidence 0.6): ``self.invoke()``
in a base class resolves to the base method, but at run time it reaches the overrides. A call to an interface's method
steps to each method that fits it (an ``interface`` hop, confidence 0.6 at most). Each hop names the definition
(``path:line``) and the line of the call that leads to it.
"""

from __future__ import annotations

import heapq
import json
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import (
    NodeInfo,
    Resolution,
    describe_candidates,
    members,
    node_infos,
    not_found_text,
    resolution_note,
    resolve,
)
from code_intel.constants import ASIDE_EDGES, INSTALLED_FUNCTION_BODY, MAY_RUN, EdgeType
from code_intel.db import LINKS, GraphStore, among
from code_intel.dispatch import StoredFits, groups_through, may_run
from code_intel.graph import Place, each_call, joined_places, places_at, places_of, sure_places
from code_intel.mcp.formatting import format_places, qualified_name_of
from code_intel.mcp.tools.impact import NESTED_KINDS, dependent_weight, no_surer
from code_intel.models import Edge

DEFAULT_MAX_HOPS = 6
DEFAULT_MAX_PATHS = 5
#: Paths up to this many hops longer than the shortest are listed too (alternatives, not detours).
DEFAULT_SLACK = 2
#: Most partial paths the listing step expands: their number can grow with every hop, unlike that of the symbols. The
#: result says when it stopped there.
_MAX_EXPANSIONS = 50_000
_STOPPED = f"The listing stopped after {_MAX_EXPANSIONS:,} partial paths"
_CONSTRUCTORS = ("__init__", "__new__", "__post_init__", "constructor")
_CLASS_KINDS = ("Class", "Interface")
_CONSTRUCTS = "constructs"
_OVERRIDE = "override"
_NESTED = "nested"
_INSTALLED = "installed function"
#: One step for two links: a call to an interface's method, which may run this method of a type that fits it.
_INTERFACE = "interface"
#: A CALLS edge of tier override_dispatch: the call may run this subclass's method, or build the class that an attribute
#: holds there.
_DISPATCH = "dispatch"
_DEF_KINDS = ("Function", "Method")
#: Confidence of an override hop: the base call may reach this subclass's method, or another one.
OVERRIDE_CONFIDENCE = 0.6
#: Edge types a trace may follow (CALLS by default). Dependency edges answer "how does A depend on B".
TRACE_EDGE_TYPES = ("CALLS", "REFERENCES", "IMPORTS", "EXTENDS", "IMPLEMENTS", "USES_TYPE", "RENDERS", "USES_HOOK",
                    "CALLS_ENDPOINT", "ROUTES_TO")


def _call_via(etype: str, meta: str | None) -> str:
    """How a trace names a hop along an edge: a CALLS edge of the ``override_dispatch`` tier is a dispatch hop, one of
    the ``constructor_init`` tier (a constructed class to the ``__init__`` it runs) a constructor hop; any other edge,
    its type."""
    if etype != "CALLS" or not meta:
        return etype
    if '"override_dispatch"' in meta:
        return _DISPATCH
    return _CONSTRUCTS if '"constructor_init"' in meta else etype


@dataclass(frozen=True)
class EdgeInfo:
    type: str
    confidence: float
    called_at: list[Place] | None = field(hash=False)  # the places of its calls, in the file of the one who calls
    through: str | None = None  # the interface method called, when the link enters that one

    @property
    def call_line(self) -> int | None:
        return self.called_at[0][0] if self.called_at else None


def _surer(new: EdgeInfo, old: EdgeInfo | None) -> bool:
    """Whether a path takes ``new`` rather than ``old``, a step between the same two symbols."""
    return old is None or _order(new) < _order(old)


def _order(info: EdgeInfo) -> tuple[float, str, int, str]:
    """The surest step first. Of equally sure ones always the same, whatever order the graph was stored in: a stored link
    (its type is in capitals) before a step worked out here, then the first line of the file."""
    return -info.confidence, info.type, info.call_line or 0, info.through or ""


@dataclass
class Hop:
    node: NodeInfo
    via: str | None = None  # edge type into this node (None for the first hop)
    called_at: list[Place] | None = None  # places, in the previous hop's file, of the calls into this node
    confidence: float = 1.0
    through: str | None = None  # the interface method that the call names, when this one may only be what it runs

    @property
    def call_line(self) -> int | None:
        return self.called_at[0][0] if self.called_at else None


@dataclass
class TracePath:
    hops: list[Hop]
    confidence: float

    @property
    def length(self) -> int:
        return len(self.hops) - 1


@dataclass
class TraceResult:
    source: Resolution
    target: Resolution
    paths: list[TracePath] = field(default_factory=list)
    max_hops: int = DEFAULT_MAX_HOPS
    searched_hops: int = 0
    edge_types: tuple[str, ...] = ("CALLS",)
    truncated: bool = False  # the listing stopped: beside the paths given there may be more
    reverse: TracePath | None = None  # when there is no path, the shortest path the other way, if any
    elapsed_ms: float = 0.0
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        def path_dict(p: TracePath) -> dict[str, Any]:
            return {
                "hops": p.length,
                "confidence": round(p.confidence, 3),
                "steps": [
                    {**h.node.as_dict(), "via": h.via, "call_line": h.call_line, "called_at": h.called_at or [], "edge_confidence": round(h.confidence, 3),
                     **({"through": h.through} if h.through else {})}
                    for h in p.hops
                ],
            }

        return {
            "source": {"query": self.source.query, "matches": [c.as_dict() for c in self.source.candidates]},
            "target": {"query": self.target.query, "matches": [c.as_dict() for c in self.target.candidates]},
            "paths": [path_dict(p) for p in self.paths],
            "max_hops": self.max_hops,
            "searched_hops": self.searched_hops,
            "edge_types": list(self.edge_types),
            "truncated": self.truncated,
            "reverse": path_dict(self.reverse) if self.reverse else None,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _expand(
    adapter: GraphStore, ids: set[str], forward: bool, edge_types: tuple[str, ...], kinds: dict[str, str]
) -> list[tuple[str, str, EdgeInfo]]:
    """Edges leaving (``forward``) or entering the frontier ``ids``, as (src, dst, info). Without the calls through an
    interface (``calls_through``, ``_calls_out``)."""
    if not ids:
        return []
    near, far = ("a", "b") if forward else ("b", "a")
    types = f"r.type {among('types')}"
    params: dict[str, Any] = {"ids": list(ids), "types": list(edge_types)}
    if "CALLS" in edge_types and "REFERENCES" not in edge_types:
        types = f"({types} OR (r.type = 'REFERENCES' AND r.metadata LIKE :installed))"
        params["installed"] = f'%"{INSTALLED_FUNCTION_BODY}"%'
    rows = adapter.query(
        f"SELECT a.id, b.id, r.type, r.confidence, r.metadata, {far}.kind FROM {LINKS} "
        f"WHERE {near}.id {among('ids')} AND {types}",
        params,
    )
    out: list[tuple[str, str, EdgeInfo]] = []
    for src, dst, etype, conf, meta, far_kind in rows:
        kinds[dst if forward else src] = far_kind or ""
        confidence = 1.0 if conf is None else float(conf)
        if etype in edge_types:
            out.append((src, dst, EdgeInfo(_call_via(etype, meta), confidence, places_at(conf, meta))))
            continue
        edge = Edge(src, dst, EdgeType.REFERENCES, confidence, json.loads(meta))
        installed = [place for use in each_call(edge) if use.metadata.get(INSTALLED_FUNCTION_BODY) for place in places_of(use.metadata)]
        if installed:
            weight = dependent_weight("DEFINES")
            out.append((src, dst, EdgeInfo(_INSTALLED, weight, joined_places(sure_places(weight, installed)))))

    # A method reaches the same-named methods of its class's direct subclasses (dynamic dispatch).
    if "CALLS" in edge_types:
        if forward:
            rows = adapter.query(
                # a method, its class, the classes that extend it, their methods
                "SELECT m.id, m2.id, m2.kind FROM CodeNode m JOIN Link d ON d.target = m.num AND d.type = 'DEFINES' "
                "JOIN Link e ON e.target = d.source AND e.type = 'EXTENDS' "
                "JOIN Link d2 ON d2.source = e.source AND d2.type = 'DEFINES' JOIN CodeNode m2 ON m2.num = d2.target "
                f"WHERE m.id {among('ids')} AND m2.name = m.name AND m2.num <> m.num",
                {"ids": list(ids)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_OVERRIDE, OVERRIDE_CONFIDENCE, None)))
        else:
            rows = adapter.query(
                # a method, its class, the classes it extends, their methods
                "SELECT m.id, m2.id, m.kind FROM CodeNode m2 JOIN Link d2 ON d2.target = m2.num AND d2.type = 'DEFINES' "
                "JOIN Link e ON e.source = d2.source AND e.type = 'EXTENDS' "
                "JOIN Link d ON d.source = e.target AND d.type = 'DEFINES' JOIN CodeNode m ON m.num = d.target "
                f"WHERE m2.id {among('ids')} AND m.name = m2.name AND m2.num <> m.num",
                {"ids": list(ids)},
            )
            for src, dst, kind in rows:
                kinds[src] = kind or ""
                out.append((src, dst, EdgeInfo(_OVERRIDE, OVERRIDE_CONFIDENCE, None)))

    # A def reaches the defs and classes nested in it: the owner returns, registers or calls them, and their calls
    # are theirs (``outer.inner`` nodes, DEFINES owner -> inner), so a path through a closure goes owner -> closure
    # -> callee.
    if "CALLS" in edge_types:
        weight = dependent_weight("DEFINES")  # the weight impact gives the same link
        if forward:
            rows = adapter.query(
                f"SELECT a.id, b.id, b.kind FROM {LINKS} WHERE a.id {among('ids')} AND r.type = 'DEFINES' "
                f"AND a.kind {among('def_kinds')} AND b.kind {among('nested_kinds')}",
                {"ids": list(ids), "def_kinds": list(_DEF_KINDS), "nested_kinds": list(NESTED_KINDS)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_NESTED, weight, None)))
        else:
            rows = adapter.query(
                f"SELECT a.id, b.id, a.kind FROM {LINKS} WHERE b.id {among('ids')} AND r.type = 'DEFINES' "
                f"AND a.kind {among('def_kinds')} AND b.kind {among('nested_kinds')}",
                {"ids": list(ids), "def_kinds": list(_DEF_KINDS), "nested_kinds": list(NESTED_KINDS)},
            )
            for src, dst, kind in rows:
                kinds[src] = kind or ""
                out.append((src, dst, EdgeInfo(_NESTED, weight, None)))

    # A call to a class reaches its constructor.
    if forward:
        classes = [i for i in ids if kinds.get(i) in _CLASS_KINDS]
        if classes:
            rows = adapter.query(
                f"SELECT a.id, b.id, b.kind FROM {LINKS} WHERE a.id {among('ids')} AND r.type = 'DEFINES' AND b.name {among('ctors')}",
                {"ids": classes, "ctors": list(_CONSTRUCTORS)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_CONSTRUCTS, 1.0, None)))
    else:
        rows = adapter.query(
            f"SELECT a.id, b.id, a.kind FROM {LINKS} WHERE b.id {among('ids')} AND r.type = 'DEFINES' "
            f"AND b.name {among('ctors')} AND a.kind {among('class_kinds')}",
            {"ids": list(ids), "ctors": list(_CONSTRUCTORS), "class_kinds": list(_CLASS_KINDS)},
        )
        for src, dst, kind in rows:
            kinds[src] = kind or ""
            out.append((src, dst, EdgeInfo(_CONSTRUCTS, 1.0, None)))
    return out


def _calls_out(
    adapter: GraphStore, links: Iterable[tuple[str, str, EdgeInfo]], kinds: dict[str, str]
) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
    """As ``calls_through``, in the other direction: of the calls in ``links``, those to an interface's method, and what
    these may run."""
    fits = StoredFits(adapter)
    group = fits.marks({dst for _, dst, _ in links})
    run, sure = may_run(sorted(set(group.values())), fits) if group else ({}, {})
    kinds.update((x, "Method") for methods in run.values() for x in methods)
    return through_interfaces(links, {dst: g for dst, g in group.items() if g in run}, sure), run


def calls_through(
    adapter: GraphStore, ids: Collection[str], kinds: dict[str, str]
) -> tuple[list[tuple[str, str, EdgeInfo]], dict[str, list[str]]]:
    """See :meth:`GraphView.calls_through`."""
    group, run, _asks, sure = groups_through(ids, StoredFits(adapter))
    links = []
    for src, dst, conf, meta, kind in adapter.query(
        f"SELECT a.id, b.id, r.confidence, r.metadata, a.kind FROM {LINKS} WHERE b.id {among('ids')} AND r.type = 'CALLS'",
        {"ids": list(group)},
    ) if group else ():
        kinds[src] = kind or ""
        links.append((src, dst, EdgeInfo(_call_via("CALLS", meta), 1.0 if conf is None else float(conf), places_at(conf, meta))))
    return through_interfaces(links, group, sure), run


def through_interfaces(
    links: Iterable[tuple[str, str, EdgeInfo]], group: dict[str, str], sure: dict[str, float]
) -> list[tuple[str, str, EdgeInfo]]:
    """The calls in ``links`` to an interface's method, each as a step to what stands for the methods that it may run. Its places
    are no surer than the step."""
    steps = []
    for src, dst, info in links:
        if info.type == "CALLS" and dst in group:
            most = sure[group[dst]]
            at = joined_places(no_surer(sure_places(info.confidence, info.called_at or []), most))
            steps.append((src, group[dst], EdgeInfo(_INTERFACE, min(info.confidence, most), at, dst)))
    return steps


def _seeds(adapter: GraphStore, res: Resolution) -> set[str]:
    out: set[str] = set()
    for node in res.candidates:
        out.add(node.id)
        out.update(members(adapter, node))
    return out


def find_paths(
    adapter: GraphStore,
    sources: set[str],
    targets: set[str],
    *,
    max_hops: int = DEFAULT_MAX_HOPS,
    max_paths: int = DEFAULT_MAX_PATHS,
    slack: int = DEFAULT_SLACK,
    edge_types: tuple[str, ...] = ("CALLS",),
) -> tuple[list[tuple[list[str], list[EdgeInfo]]], int, bool]:
    """Paths (node ids and the edges between them) from ``sources`` to ``targets``, shortest first.

    Returns ``(paths, searched_hops, truncated)``; truncated: more paths of the allowed length may exist than were looked at.
    """
    if not sources or not targets or max_hops < 1:
        return [], 0, False
    kinds: dict[str, str] = {}
    edges: dict[tuple[str, str], EdgeInfo] = {}
    steps = _Steps()
    dist_f = dict.fromkeys(sources, 0)
    dist_b = dict.fromkeys(targets, 0)
    front_f, front_b = set(sources), set(targets)
    rf = rb = 0
    bound = max_hops
    shortest: int | None = None

    def meet() -> int | None:
        both = dist_f.keys() & dist_b.keys()
        return min((dist_f[n] + dist_b[n] for n in both), default=None)

    while rf + rb < bound and (front_f or front_b):
        forward = bool(front_f) and (not front_b or len(front_f) <= len(front_b))
        front = front_f if forward else front_b
        found = _expand(adapter, front, forward, edge_types, kinds)
        nxt: set[str] = set()
        dist, radius = (dist_f, rf) if forward else (dist_b, rb)
        reached = [dst if forward else src for src, dst, _ in found]
        for src, dst, info in found:
            key = (src, dst)
            if _surer(info, edges.get(key)):
                edges[key] = info
        if "CALLS" in edge_types:
            calls, run = _calls_out(adapter, found, kinds) if forward else calls_through(adapter, front, kinds)
            steps.add(forward, calls, run)
            reached += [x for g in dict.fromkeys(g for _, g, _ in calls) for x in run[g]] if forward else [src for src, _, _ in calls]
        for new in reached:
            if new not in dist:
                dist[new] = radius + 1
                if kinds.get(new) != "ExternalModule":
                    nxt.add(new)
        if forward:
            rf, front_f = rf + 1, nxt
        else:
            rb, front_b = rb + 1, nxt
        if shortest is None:
            shortest = meet()
            if shortest is not None:
                bound = min(max_hops, shortest + slack)

    if shortest is None:
        shortest = meet()
    if shortest is None:
        return [], rf + rb, False
    paths, truncated = _list_paths(edges, steps, sources, targets, bound, max_paths)
    return paths, rf + rb, truncated


class _Steps:
    """The calls through an interface that a search has seen, each once, however many methods it may run: (caller, key), and
    the key's methods. Those seen from the caller may run every method that fits, those seen from a method only the ones
    that the search asked about, so each direction has keys of its own."""

    def __init__(self) -> None:
        self.callers: dict[tuple[bool, str], dict[str, EdgeInfo]] = {}
        self.methods: dict[tuple[bool, str], set[str]] = {}
        self.keys_of: dict[str, set[tuple[bool, str]]] = {}  # method -> its keys
        self.calls: dict[str, set[tuple[bool, str]]] = {}  # caller -> the keys that it calls

    def add(self, forward: bool, calls: list[tuple[str, str, EdgeInfo]], run: dict[str, list[str]]) -> None:
        for g, methods in run.items():
            self.methods.setdefault((forward, g), set()).update(methods)
            for method in methods:
                self.keys_of.setdefault(method, set()).add((forward, g))
        for src, g, info in calls:
            by = self.callers.setdefault((forward, g), {})
            if _surer(info, by.get(src)):
                by[src] = info
            self.calls.setdefault(src, set()).add((forward, g))

    def out_of(self, src: str, direct: dict[str, EdgeInfo]) -> list[tuple[str, EdgeInfo]]:
        """What ``src`` leads to, by id: along its ``direct`` edges and these calls, the surer where it is both."""
        out = dict(direct)
        for key in sorted(self.calls.get(src, ())):
            info = self.callers[key][src]
            for method in self.methods[key]:
                if _surer(info, out.get(method)):
                    out[method] = info
        return sorted(out.items(), key=lambda edge: edge[0])


def _list_paths(
    edges: dict[tuple[str, str], EdgeInfo], steps: _Steps, sources: set[str], targets: set[str], bound: int, max_paths: int
) -> tuple[list[tuple[list[str], list[EdgeInfo]]], bool]:
    """Best-first listing of simple paths of at most ``bound`` hops: fewest hops, then highest confidence. And whether it
    stopped at ``_MAX_EXPANSIONS``, which only ever cuts paths after the first: each step knows the hops that are left and
    the confidence that they can have at best, so the best path is finished before any other is begun."""
    direct: dict[str, dict[str, EdgeInfo]] = {}
    in_adj: dict[str, list[tuple[str, float]]] = {}
    for (src, dst), info in edges.items():
        direct.setdefault(src, {})[dst] = info
        in_adj.setdefault(dst, []).append((src, info.confidence))
    out_adj: dict[str, list[tuple[str, EdgeInfo]]] = {}  # filled when a path gets there; by id: equal paths come in one order
    # Hops to a target over the edges seen, and the best confidence of a way there in so many hops.
    h = dict.fromkeys(targets, 0)
    best = dict.fromkeys(targets, 1.0)
    level = list(targets)
    while level:
        nxt = []
        hops = h[level[0]] + 1
        into = [(prev, conf * best[node]) for node in level for prev, conf in in_adj.get(node, ())]
        surest: dict[tuple[bool, str], float] = {}  # of the methods in this level that a call may run
        for node in level:
            for key in steps.keys_of.get(node, ()):
                surest[key] = max(surest.get(key, 0.0), best[node])
        into += [(prev, info.confidence * sure) for key, sure in surest.items() for prev, info in steps.callers.get(key, {}).items()]
        for prev, conf in into:
            if prev not in h:
                h[prev] = hops
                if prev not in sources:  # a path through another source is a longer copy of that source's own path
                    nxt.append(prev)
            if h[prev] == hops:
                best[prev] = max(best.get(prev, 0.0), conf)
        level = nxt

    # (hops in all, -confidence at best, hops left, order, nodes, edges, confidence so far)
    heap: list[tuple[int, float, int, int, list[str], list[EdgeInfo], float]] = []
    tie = 0
    for s in sorted(sources):
        if s in h and h[s] <= bound and s not in targets:
            heapq.heappush(heap, (h[s], -round(best[s], 9), h[s], tie, [s], [], 1.0))
            tie += 1
    paths: list[tuple[list[str], list[EdgeInfo]]] = []
    seen_paths: set[tuple[str, ...]] = set()
    expansions = 0
    while heap and len(paths) < max_paths and expansions < _MAX_EXPANSIONS:
        _, _, _, _, nodes, infos, conf = heapq.heappop(heap)
        last = nodes[-1]
        if last in targets and infos:
            key = tuple(nodes)
            if key not in seen_paths:
                seen_paths.add(key)
                paths.append((nodes, infos))
            continue
        expansions += 1
        if last not in out_adj:
            out_adj[last] = steps.out_of(last, direct.get(last, {}))
        for nxt, info in out_adj[last]:
            if nxt in nodes or nxt not in h:
                continue
            if nxt in sources and nxt not in targets:
                continue
            length = len(infos) + 1
            if length + h[nxt] > bound:
                continue
            c = conf * info.confidence
            heapq.heappush(heap, (length + h[nxt], -round(c * best[nxt], 9), h[nxt], tie, [*nodes, nxt], [*infos, info], c))
            tie += 1
    return paths, bool(heap) and len(paths) < max_paths


def trace(
    adapter: GraphStore,
    source: str,
    target: str,
    *,
    max_hops: int = DEFAULT_MAX_HOPS,
    max_paths: int = DEFAULT_MAX_PATHS,
    edge_types: tuple[str, ...] | list[str] | None = None,
) -> TraceResult:
    """The call paths from ``source`` to ``target`` (names, ``path:name`` or ids), shortest first."""
    start = time.perf_counter()
    types = tuple(t.upper() for t in edge_types) if edge_types else ("CALLS",)
    src_res, dst_res = resolve(adapter, source), resolve(adapter, target)
    result = TraceResult(source=src_res, target=dst_res, max_hops=max_hops, edge_types=types)
    bad = [t for t in types if t not in (*TRACE_EDGE_TYPES, *ASIDE_EDGES)]  # those lead to a field alone: no other question follows them
    if bad:
        result.error = f"unknown edge type(s) {', '.join(bad)}; use any of {', '.join(TRACE_EDGE_TYPES)}"
        return result
    if not src_res.found or not dst_res.found:
        result.elapsed_ms = (time.perf_counter() - start) * 1000
        return result

    sources, targets = _seeds(adapter, src_res), _seeds(adapter, dst_res)
    overlap = sources & targets
    if overlap and src_res.best and dst_res.best and src_res.best.id == dst_res.best.id:
        result.error = "source and target are the same symbol"
        result.elapsed_ms = (time.perf_counter() - start) * 1000
        return result
    sources -= overlap if overlap != sources else set()

    raw, searched, truncated = find_paths(
        adapter, sources, targets, max_hops=max_hops, max_paths=max_paths, edge_types=types
    )
    result.searched_hops, result.truncated = searched, truncated
    if not raw:
        back, _, _ = find_paths(adapter, targets, sources, max_hops=max_hops, max_paths=1, slack=0, edge_types=types)
        raw_rev = back[0] if back else None
    else:
        raw_rev = None

    wanted = {n for nodes, _ in raw for n in nodes} | (set(raw_rev[0]) if raw_rev else set())
    infos = node_infos(adapter, sorted(wanted))
    result.paths = [_to_path(nodes, edges, infos) for nodes, edges in raw]
    result.reverse = _to_path(*raw_rev, infos) if raw_rev else None
    result.elapsed_ms = (time.perf_counter() - start) * 1000
    return result


def _to_path(nodes: list[str], edges: list[EdgeInfo], infos: dict[str, NodeInfo]) -> TracePath:
    def info(nid: str) -> NodeInfo:
        return infos.get(nid) or NodeInfo(nid, nid.rsplit(":", 2)[0], "", "", None, None, False)

    hops = [Hop(info(nodes[0]))]
    conf = 1.0
    for nid, edge in zip(nodes[1:], edges):
        conf *= edge.confidence
        hops.append(Hop(info(nid), via=edge.type, called_at=edge.called_at, confidence=edge.confidence, through=edge.through))
    return TracePath(hops=hops, confidence=conf)


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------


def _hop_lines(path: TracePath) -> list[str]:
    lines = []
    width = min(40, max(len(h.node.qualified) for h in path.hops) + 2)
    for i, hop in enumerate(path.hops):
        name = hop.node.qualified
        tag = " (test)" if hop.node.is_test else ""
        if i == 0:
            lines.append(f"  {name:<{width}} {hop.node.location}{tag}")
            continue
        prev = path.hops[i - 1].node
        notes = []
        if hop.via == _CONSTRUCTS:
            notes.append("constructor")
        elif hop.via == _OVERRIDE:
            notes.append(f"override of {prev.qualified}: dynamic dispatch")
        elif hop.via == _NESTED:
            notes.append(f"nested def in {prev.qualified}")
        elif hop.via == _INSTALLED:
            notes.append(f"function installed at {prev.file_path}:{format_places(hop.called_at or [])}")
        elif hop.via == _INTERFACE:
            runs = "may run" if hop.confidence <= MAY_RUN else "runs"
            notes.append(f"called at {prev.file_path}:{format_places(hop.called_at or [])} as {qualified_name_of(hop.through or '')}, {runs} this one")
        elif hop.via == _DISPATCH:
            may = "build this class" if hop.node.kind in _CLASS_KINDS else "dispatch to this override"
            notes.append(f"called at {prev.file_path}:{format_places(hop.called_at or [])}, may {may}")
        elif hop.called_at:
            notes.append(f"called at {prev.file_path}:{format_places(hop.called_at)}")
        if hop.via and hop.via not in ("CALLS", _CONSTRUCTS, _OVERRIDE, _NESTED, _INSTALLED, _DISPATCH, _INTERFACE):
            notes.append(f"via {hop.via}")
        if hop.confidence < 0.999 and hop.via != _OVERRIDE:
            notes.append(f"conf {hop.confidence:.2f}")
        note = f"  ({', '.join(notes)})" if notes else ""
        lines.append(f"  → {name:<{width - 2}} {hop.node.location}{tag}{note}")
    return lines


def format_trace(result: TraceResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
    """Markdown answer, cut to ``token_budget`` (whole paths only)."""
    src, dst = result.source, result.target
    title = f"# trace: {src.query} → {dst.query}"
    budget = Budget(token_budget)
    budget.add(title)
    if result.error:
        budget.add(f"Error: {result.error}.")
        return budget.text()
    for label, res in (("source", src), ("target", dst)):
        if not res.found:
            budget.add(not_found_text(label, res))
    if not (src.found and dst.found):
        return budget.text()

    for note in (resolution_note("Source", src), resolution_note("Target", dst)):
        if note:
            budget.add(note)
    via = "/".join(result.edge_types)
    if not result.paths:
        budget.add(f"No {via} path from `{src.best.qualified}` to `{dst.best.qualified}` within {result.max_hops} hops.")
        if result.reverse:
            budget.add(f"\nThe other way, `{dst.best.qualified}` reaches `{src.best.qualified}` in "
                       f"{result.reverse.length} hops:")
            budget.add("\n".join(_hop_lines(result.reverse)))
        else:
            budget.add("No path the other way either. Calls through callbacks, registries, getattr or framework "
                       "dispatch are not CALLS edges; `impact` lists every dependent.")
        return budget.text()

    n, shortest = len(result.paths), result.paths[0].length
    budget.add(f"{n} path{'s' if n != 1 else ''}, shortest {shortest} hop{'s' if shortest != 1 else ''} "
               f"(over {via}, up to {result.max_hops} hops; {result.elapsed_ms:.0f} ms)."
               + (f" {_STOPPED}: more paths may exist." if result.truncated else ""))
    shown = 0
    for i, path in enumerate(result.paths, 1):
        block = f"\n{i}. {path.length} hop{'s' if path.length != 1 else ''}" + (
            f", confidence {path.confidence:.2f}" if path.confidence < 0.999 else "") + "\n" + "\n".join(_hop_lines(path))
        if not budget.add(block):
            break
        shown += 1
    if shown < n:
        budget.force(f"\n…{n - shown} more path(s) cut to stay within ~{token_budget} tokens (raise token_budget).")
    first, last = result.paths[0].hops[0].node, result.paths[0].hops[-1].node
    budget.add(f"\nIds: `{first.id}` → `{last.id}`")
    return budget.text()


__all__ = ["Hop", "TracePath", "TraceResult", "describe_candidates", "find_paths", "format_trace", "trace"]
