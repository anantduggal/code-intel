"""``trace``: how does A reach B? The call paths from one symbol to another, shortest first.

Search: a bidirectional breadth-first search over CALLS edges (one batched Cypher query per level, always growing
the smaller frontier), stopped once the explored radius covers the shortest path plus ``slack`` hops or
``max_hops``. Every path of that length or less lies in the edges it saw, so the paths listed are exact for that
bound. They are then listed by a best-first walk over those edges: fewest hops first, then highest confidence.

A class or file stands for its members (calling ``Cart.total`` reaches ``Cart``), and a call to a class reaches its
constructor (``__init__`` / ``__new__`` / ``__post_init__`` / ``constructor``), so paths go through object creation.
A method may also step to the same-named method of a subclass (an ``override`` hop, confidence 0.6): ``self.invoke()``
in a base class resolves to the base method, but at run time it reaches the overrides. Each hop names the definition
(``path:line``) and the line of the call that leads to it.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass, field
from typing import Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import (
    NodeInfo,
    Resolution,
    describe_candidates,
    edge_line,
    members,
    node_infos,
    not_found_text,
    resolution_note,
    resolve,
)
from code_intel.db import KuzuAdapter
from code_intel.mcp.tools.impact import NESTED_KINDS, dependent_weight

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
    call_line: int | None


@dataclass
class Hop:
    node: NodeInfo
    via: str | None = None  # edge type into this node (None for the first hop)
    call_line: int | None = None  # line, in the previous hop's file, of the call into this node
    confidence: float = 1.0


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
                    {**h.node.as_dict(), "via": h.via, "call_line": h.call_line, "edge_confidence": round(h.confidence, 3)}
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
    adapter: KuzuAdapter, ids: set[str], forward: bool, edge_types: tuple[str, ...], kinds: dict[str, str]
) -> list[tuple[str, str, EdgeInfo]]:
    """Edges leaving (``forward``) or entering the frontier ``ids``, as (src, dst, info)."""
    if not ids:
        return []
    near, far = ("a", "b") if forward else ("b", "a")
    rows = adapter.query(
        f"MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE {near}.id IN $ids AND r.type IN $types "
        f"RETURN a.id, b.id, r.type, r.confidence, r.metadata, {far}.kind",
        {"ids": list(ids), "types": list(edge_types)},
    )
    out: list[tuple[str, str, EdgeInfo]] = []
    for src, dst, etype, conf, meta, far_kind in rows:
        kinds[dst if forward else src] = far_kind or ""
        via = _call_via(etype, meta)
        out.append((src, dst, EdgeInfo(via, 1.0 if conf is None else float(conf), edge_line(meta))))

    # A method reaches the same-named methods of its class's direct subclasses (dynamic dispatch).
    if "CALLS" in edge_types:
        if forward:
            rows = adapter.query(
                "MATCH (c:CodeNode)-[d:CodeRelation]->(m:CodeNode), (sub:CodeNode)-[e:CodeRelation]->(c), "
                "(sub)-[d2:CodeRelation]->(m2:CodeNode) WHERE m.id IN $ids AND d.type = 'DEFINES' AND "
                "e.type = 'EXTENDS' AND d2.type = 'DEFINES' AND m2.name = m.name AND m2.id <> m.id "
                "RETURN m.id, m2.id, m2.kind",
                {"ids": list(ids)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_OVERRIDE, OVERRIDE_CONFIDENCE, None)))
        else:
            rows = adapter.query(
                "MATCH (sub:CodeNode)-[d2:CodeRelation]->(m2:CodeNode), (sub)-[e:CodeRelation]->(c:CodeNode), "
                "(c)-[d:CodeRelation]->(m:CodeNode) WHERE m2.id IN $ids AND d2.type = 'DEFINES' AND "
                "e.type = 'EXTENDS' AND d.type = 'DEFINES' AND m.name = m2.name AND m2.id <> m.id "
                "RETURN m.id, m2.id, m.kind",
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
                "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE a.id IN $ids AND r.type = 'DEFINES' "
                "AND a.kind IN $def_kinds AND b.kind IN $nested_kinds RETURN a.id, b.id, b.kind",
                {"ids": list(ids), "def_kinds": list(_DEF_KINDS), "nested_kinds": list(NESTED_KINDS)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_NESTED, weight, None)))
        else:
            rows = adapter.query(
                "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE b.id IN $ids AND r.type = 'DEFINES' "
                "AND a.kind IN $def_kinds AND b.kind IN $nested_kinds RETURN a.id, b.id, a.kind",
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
                "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE a.id IN $ids AND r.type = 'DEFINES' "
                "AND b.name IN $ctors RETURN a.id, b.id, b.kind",
                {"ids": classes, "ctors": list(_CONSTRUCTORS)},
            )
            for src, dst, kind in rows:
                kinds[dst] = kind or ""
                out.append((src, dst, EdgeInfo(_CONSTRUCTS, 1.0, None)))
    else:
        rows = adapter.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE b.id IN $ids AND r.type = 'DEFINES' "
            "AND b.name IN $ctors AND a.kind IN $class_kinds RETURN a.id, b.id, a.kind",
            {"ids": list(ids), "ctors": list(_CONSTRUCTORS), "class_kinds": list(_CLASS_KINDS)},
        )
        for src, dst, kind in rows:
            kinds[src] = kind or ""
            out.append((src, dst, EdgeInfo(_CONSTRUCTS, 1.0, None)))
    return out


def _seeds(adapter: KuzuAdapter, res: Resolution) -> set[str]:
    out: set[str] = set()
    for node in res.candidates:
        out.add(node.id)
        out.update(members(adapter, node))
    return out


def find_paths(
    adapter: KuzuAdapter,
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
        found = _expand(adapter, front_f if forward else front_b, forward, edge_types, kinds)
        nxt: set[str] = set()
        dist, radius = (dist_f, rf) if forward else (dist_b, rb)
        for src, dst, info in found:
            key = (src, dst)
            old = edges.get(key)
            if old is None or info.confidence > old.confidence:
                edges[key] = info
            new = dst if forward else src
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
    paths, truncated = _list_paths(edges, sources, targets, bound, max_paths)
    return paths, rf + rb, truncated


def _list_paths(
    edges: dict[tuple[str, str], EdgeInfo], sources: set[str], targets: set[str], bound: int, max_paths: int
) -> tuple[list[tuple[list[str], list[EdgeInfo]]], bool]:
    """Best-first listing of simple paths of at most ``bound`` hops: fewest hops, then highest confidence. And whether it
    stopped at ``_MAX_EXPANSIONS``, which only ever cuts paths after the first: each step knows the hops that are left and
    the confidence that they can have at best, so the best path is finished before any other is begun."""
    out_adj: dict[str, list[tuple[str, EdgeInfo]]] = {}
    in_adj: dict[str, list[str]] = {}
    for (src, dst), info in sorted(edges.items(), key=lambda edge: edge[0]):  # equal paths come in the same order every time
        out_adj.setdefault(src, []).append((dst, info))
        in_adj.setdefault(dst, []).append(src)
    # Hops to a target over the edges seen, and the best confidence of a way there in so many hops.
    h = dict.fromkeys(targets, 0)
    best = dict.fromkeys(targets, 1.0)
    level = list(targets)
    while level:
        nxt = []
        for node in level:
            for prev in in_adj.get(node, ()):
                if prev not in h:
                    h[prev] = h[node] + 1
                    if prev not in sources:  # a path through another source is a longer copy of that source's own path
                        nxt.append(prev)
                if h[prev] == h[node] + 1:
                    best[prev] = max(best.get(prev, 0.0), edges[prev, node].confidence * best[node])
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
        for nxt, info in out_adj.get(last, ()):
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
    adapter: KuzuAdapter,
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
    bad = [t for t in types if t not in TRACE_EDGE_TYPES]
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
        hops.append(Hop(info(nid), via=edge.type, call_line=edge.call_line, confidence=edge.confidence))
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
        elif hop.via == _DISPATCH:
            may = "build this class" if hop.node.kind in _CLASS_KINDS else "dispatch to this override"
            notes.append(f"called at {prev.file_path}:{hop.call_line}, may {may}")
        elif hop.call_line:
            notes.append(f"called at {prev.file_path}:{hop.call_line}")
        if hop.via and hop.via not in ("CALLS", _CONSTRUCTS, _OVERRIDE, _NESTED, _DISPATCH):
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
