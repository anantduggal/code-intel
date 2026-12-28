"""Post-build graph invariants.

Cheap structural checks that any correct build must satisfy, plus optional
comparison against a baseline graph (normally a fresh full build of the same
commit). Used by ``code-intel check`` and by the incremental == full
differential tests.

A clean full build has zero violations. An incremental build that drifted
(lost edges, left orphans or ghosts) shows violations without needing a full
rebuild to compare against; with a baseline the count bands catch silent
edge loss.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import SUBCLASS_HOOK, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph

# "scip": an edge an external compiler-grade index resolved (precise mode, `code-intel build --scip`; code_intel/scip).
# "test_client": a test's request to the route handler it names (pipeline/frameworks/test_clients.py).
# "request": a frontend's HTTP request to the handler of the route it reaches (pipeline/api_client_mapper.py).
# "unwrap": a call past a decorator, through __wrapped__ or inspect.unwrap (pipeline/frameworks/wrapped_calls.py).
# "constructor_init": a constructed class to each method that making it runs (pipeline/call_tracer.py, _add_constructor_inits).
# "checker": what the language's own type checker says (pipeline/checker.py).
# "fixture": a test to the fixtures that pytest runs for it (pipeline/py_fixtures.py).
# "used_on_value": the classes that have everything the code uses on a value without a type (pipeline/used_values.py).
# A step that adds a new tier registers it here, or `code-intel check` fails every graph that has one.
CALL_RESOLUTION_TIERS = frozenset(
    {"same_file", "import_resolved", "receiver_method", "override_dispatch", "global_fuzzy", "scip", "test_client",
     "request", "unwrap", "constructor_init", "checker", "fixture", "used_on_value", "text_protocol", "click_parameter_conversion", SUBCLASS_HOOK}
)

# Node kinds that are not tied to a source file.
_FILELESS_KINDS = frozenset(
    {NodeKind.FOLDER, NodeKind.EXTERNAL_MODULE, NodeKind.COMMUNITY, NodeKind.PROCESS}
)


@dataclass
class Violation:
    check: str
    message: str
    count: int
    examples: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        ex = f" e.g. {self.examples}" if self.examples else ""
        return f"{self.check}: {self.message} ({self.count}){ex}"


Check = Callable[[KnowledgeGraph], "Violation | None"]
_CHECKS: list[tuple[str, Check]] = []


def register_invariant(name: str) -> Callable[[Check], Check]:
    """Register an extra invariant (e.g. from a language plug-in)."""

    def deco(fn: Check) -> Check:
        _CHECKS.append((name, fn))
        return fn

    return deco


def _examples(items: Iterable[str], n: int = 5) -> list[str]:
    out = []
    for i, x in enumerate(sorted(items)):
        if i >= n:
            break
        out.append(x)
    return out


@register_invariant("no_dangling_edges")
def _no_dangling_edges(graph: KnowledgeGraph) -> Violation | None:
    ids = graph.node_ids()
    bad = [f"{e.source_id} -{e.type.value}-> {e.target_id}" for e in graph.iter_edges()
           if e.source_id not in ids or e.target_id not in ids]
    if bad:
        return Violation("no_dangling_edges", "edges whose source or target node is missing", len(bad), _examples(bad))
    return None


@register_invariant("nested_paths_have_folder_parent")
def _folder_parent(graph: KnowledgeGraph) -> Violation | None:
    has_parent = {e.target_id for e in graph.iter_edges() if e.type == EdgeType.CONTAINS}
    bad = [n.id for n in graph.iter_nodes()
           if n.kind in (NodeKind.FILE, NodeKind.FOLDER) and "/" in n.file_path and n.id not in has_parent]
    if bad:
        return Violation("nested_paths_have_folder_parent", "files/folders below the root with no CONTAINS parent",
                         len(bad), _examples(bad))
    return None


@register_invariant("community_has_member")
def _community_has_member(graph: KnowledgeGraph) -> Violation | None:
    with_members = {e.target_id for e in graph.iter_edges() if e.type == EdgeType.MEMBER_OF}
    bad = [n.id for n in graph.iter_nodes() if n.kind == NodeKind.COMMUNITY and n.id not in with_members]
    if bad:
        return Violation("community_has_member", "Community nodes with no MEMBER_OF member", len(bad), _examples(bad))
    return None


@register_invariant("process_has_step")
def _process_has_step(graph: KnowledgeGraph) -> Violation | None:
    with_steps = {e.target_id for e in graph.iter_edges() if e.type == EdgeType.STEP_IN_PROCESS}
    bad = [n.id for n in graph.iter_nodes() if n.kind == NodeKind.PROCESS and n.id not in with_steps]
    if bad:
        return Violation("process_has_step", "Process nodes with no STEP_IN_PROCESS step", len(bad), _examples(bad))
    return None


@register_invariant("symbols_have_file_node")
def _symbols_have_file(graph: KnowledgeGraph) -> Violation | None:
    files = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
    bad = [n.id for n in graph.iter_nodes()
           if n.kind not in _FILELESS_KINDS and n.kind != NodeKind.FILE and n.file_path and n.file_path not in files]
    if bad:
        return Violation("symbols_have_file_node", "symbols whose file has no File node (ghosts)", len(bad),
                         _examples(bad))
    return None


@register_invariant("external_nodes_are_referenced")
def _external_referenced(graph: KnowledgeGraph) -> Violation | None:
    touched = {e.source_id for e in graph.iter_edges()} | {e.target_id for e in graph.iter_edges()}
    bad = [n.id for n in graph.iter_nodes() if n.kind == NodeKind.EXTERNAL_MODULE and n.id not in touched]
    if bad:
        return Violation("external_nodes_are_referenced", "ExternalModule placeholders with no edge (ghosts)",
                         len(bad), _examples(bad))
    return None


@register_invariant("confidence_in_range")
def _confidence(graph: KnowledgeGraph) -> Violation | None:
    bad = [f"{e.source_id} -{e.type.value}-> {e.target_id} ({e.confidence})" for e in graph.iter_edges()
           if not (0.0 <= float(e.confidence) <= 1.0)]
    if bad:
        return Violation("confidence_in_range", "edge confidence outside [0, 1]", len(bad), _examples(bad))
    return None


@register_invariant("calls_have_known_tier")
def _calls_tier(graph: KnowledgeGraph) -> Violation | None:
    bad = [f"{e.source_id} -> {e.target_id} ({(e.metadata or {}).get('resolution_tier')})"
           for e in graph.iter_edges()
           if e.type == EdgeType.CALLS and (e.metadata or {}).get("resolution_tier") not in CALL_RESOLUTION_TIERS]
    if bad:
        return Violation("calls_have_known_tier", "CALLS edges without a known resolution_tier", len(bad),
                         _examples(bad))
    return None


def _band(check: str, label: str, cand: int, base: int, tolerance: float, slack: int) -> Violation | None:
    if abs(cand - base) <= max(tolerance * base, slack):
        return None
    ratio = f"{cand / base:.2f}x" if base else "inf"
    return Violation(check, f"{label}: {cand} vs baseline {base} ({ratio})", abs(cand - base))


def check_invariants(
    graph: KnowledgeGraph,
    *,
    baseline: KnowledgeGraph | None = None,
    tracked_files: set[str] | None = None,
    tolerance: float = 0.10,
    slack: int = 2,
) -> list[Violation]:
    """Run every registered invariant; with ``baseline``, also count bands.

    Args:
        graph: The graph to check.
        baseline: Optional reference graph of the same commit (a full build).
            Node counts per kind and edge counts per type must be within
            ``max(tolerance * baseline, slack)``.
        tracked_files: Optional set of repo-relative paths that exist at the
            built commit. File nodes outside it are ghosts.
    """
    out: list[Violation] = []
    for _name, fn in _CHECKS:
        v = fn(graph)
        if v is not None:
            out.append(v)

    if tracked_files is not None:
        ghosts = [n.id for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path not in tracked_files]
        if ghosts:
            out.append(Violation("file_nodes_are_tracked", "File nodes for paths not in the commit", len(ghosts),
                                 _examples(ghosts)))

    if baseline is not None:
        kinds_c = Counter(n.kind.value for n in graph.iter_nodes())
        kinds_b = Counter(n.kind.value for n in baseline.iter_nodes())
        for k in sorted(set(kinds_c) | set(kinds_b)):
            v = _band(f"node_count_band:{k}", f"{k} nodes", kinds_c[k], kinds_b[k], tolerance, slack)
            if v:
                out.append(v)
        types_c = Counter(e.type.value for e in graph.iter_edges())
        types_b = Counter(e.type.value for e in baseline.iter_edges())
        for t in sorted(set(types_c) | set(types_b)):
            v = _band(f"edge_count_band:{t}", f"{t} edges", types_c[t], types_b[t], tolerance, slack)
            if v:
                out.append(v)
    return out


# ---------------------------------------------------------------------------
# Layer-1 comparison (incremental vs full)
# ---------------------------------------------------------------------------

# Layer 2: global analytics recomputed over the whole graph. Community and
# process assignment is not deterministic between runs, and co-change coupling
# reads git history, so these are checked by invariants, not by identity.
LAYER2_EDGE_TYPES = frozenset({EdgeType.MEMBER_OF, EdgeType.STEP_IN_PROCESS, EdgeType.COUPLED_WITH})
LAYER2_NODE_KINDS = frozenset({NodeKind.COMMUNITY, NodeKind.PROCESS})

EdgeKey = tuple[str, str, str, float, str]
NodeKey = tuple[str, str, str, "int | None", "int | None"]


def layer1_edges(graph: KnowledgeGraph) -> Counter[EdgeKey]:
    """Multiset of Layer-1 edges: (source, target, type, confidence, resolution_tier)."""
    return Counter(
        (e.source_id, e.target_id, e.type.value, round(float(e.confidence), 3),
         str((e.metadata or {}).get("resolution_tier", "")))
        for e in graph.iter_edges()
        if e.type not in LAYER2_EDGE_TYPES
    )


def layer1_nodes(graph: KnowledgeGraph) -> set[NodeKey]:
    """Layer-1 nodes with their spans (a stale span is a wrong `context` answer)."""
    return {
        (n.id, n.kind.value, n.file_path, n.start_line, n.end_line)
        for n in graph.iter_nodes()
        if n.kind not in LAYER2_NODE_KINDS
    }


@dataclass
class Layer1Diff:
    missing_edges: Counter[EdgeKey]  # in full, not in candidate
    stale_edges: Counter[EdgeKey]  # in candidate, not in full
    missing_nodes: set[NodeKey]
    stale_nodes: set[NodeKey]

    @property
    def empty(self) -> bool:
        return not (self.missing_edges or self.stale_edges or self.missing_nodes or self.stale_nodes)

    def summary(self) -> dict[str, dict[str, int]]:
        def by_type(c: Counter[EdgeKey]) -> dict[str, int]:
            out: dict[str, int] = defaultdict(int)
            for k, n in c.items():
                out[k[2]] += n
            return dict(out)

        return {
            "missing_edges": by_type(self.missing_edges),
            "stale_edges": by_type(self.stale_edges),
            "missing_nodes": dict(Counter(k[1] for k in self.missing_nodes)),
            "stale_nodes": dict(Counter(k[1] for k in self.stale_nodes)),
        }


def diff_layer1(candidate: KnowledgeGraph, full: KnowledgeGraph) -> Layer1Diff:
    ce, fe = layer1_edges(candidate), layer1_edges(full)
    cn, fn = layer1_nodes(candidate), layer1_nodes(full)
    return Layer1Diff(missing_edges=fe - ce, stale_edges=ce - fe, missing_nodes=fn - cn, stale_nodes=cn - fn)


# ---------------------------------------------------------------------------
# Strict comparison (exact, for gates) and search-sidecar ghosts
# ---------------------------------------------------------------------------

# Node metadata written by global (Layer-2) analysis, compared in the Layer-2 report instead.
_GLOBAL_META_PREFIXES = ("dead_", "alive_")


def _digest(value: object) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def node_key_attrs(node) -> tuple:
    """Attributes the query tools return for a node, beyond its id, kind, path and span."""
    meta = {k: v for k, v in (node.metadata or {}).items() if not k.startswith(_GLOBAL_META_PREFIXES)}
    return (
        node.name,
        node.qualified_name,
        node.parameters,
        tuple(node.decorators or ()),
        node.is_async,
        node.is_test,
        _digest(node.docstring),
        _digest(node.source),
        _digest(meta),
    )


#: Every column the database stores for a node (GraphStore's node rows; ``repo`` is derived from id, kind and metadata).
STORED_NODE_COLUMNS = ("name", "kind", "file_path", "start_line", "end_line", "docstring", "size_bytes", "line_count",
                       "qualified_name", "decorators", "parameters", "is_async", "is_test", "source", "metadata")


def _stored_value(value: object) -> object:
    value = getattr(value, "value", value)  # enums are stored by value
    return json.dumps(value) if isinstance(value, (dict, list, tuple)) else value  # JSON as stored, key order kept


def stored_node_row(node) -> tuple:
    """The node's database row, column by column (:data:`STORED_NODE_COLUMNS`)."""
    return tuple(_stored_value(getattr(node, c, None)) for c in STORED_NODE_COLUMNS)


def stored_edge_rows(graph: KnowledgeGraph) -> dict[tuple[str, str, str], tuple]:
    """The edge rows the database keeps: one per (source, target, type), highest confidence first on ties, none dangling."""
    ids = graph.node_ids()
    kept: dict[tuple[str, str, str], object] = {}
    for e in graph.iter_edges():
        if e.source_id not in ids or e.target_id not in ids:
            continue
        key = (e.source_id, e.target_id, e.type.value)
        old = kept.get(key)
        if old is None or e.confidence > old.confidence:  # type: ignore[attr-defined]
            kept[key] = e
    return {k: (e.confidence, json.dumps(e.metadata)) for k, e in kept.items()}  # type: ignore[attr-defined]


def stored_rows_violations(graph: KnowledgeGraph, baseline: KnowledgeGraph, *, examples: int = 5) -> list[Violation]:
    """Every stored node and edge column equals the baseline's, Layer 2 included (what a full write would store)."""
    out: list[Violation] = []
    nodes, base = {n.id: n for n in graph.iter_nodes()}, {n.id: n for n in baseline.iter_nodes()}
    for check, ids in (("strict_stored_missing_nodes", base.keys() - nodes.keys()),
                       ("strict_stored_extra_nodes", nodes.keys() - base.keys())):
        if ids:
            out.append(Violation(check, "stored node rows (any kind) present on one side only", len(ids),
                                 sorted(ids)[:examples]))
    columns: Counter = Counter()
    differing: list[str] = []
    for node_id in sorted(nodes.keys() & base.keys()):
        a, b = stored_node_row(nodes[node_id]), stored_node_row(base[node_id])
        if a != b:
            cols = [c for c, x, y in zip(STORED_NODE_COLUMNS, a, b) if x != y]
            columns.update(cols)
            differing.append(f"{node_id} [{', '.join(cols)}]")
    if differing:
        out.append(Violation("strict_stored_columns", f"stored node columns differ, by column {dict(columns)}",
                             len(differing), differing[:examples]))
    ge, be = stored_edge_rows(graph), stored_edge_rows(baseline)
    keys = (be.keys() - ge.keys()) | (ge.keys() - be.keys())
    changed = sorted(k for k in ge.keys() & be.keys() if ge[k] != be[k])
    if keys or changed:
        types = dict(Counter(k[2] for k in (*keys, *changed)))
        sample = [f"{s} -[{t}]-> {d}" for s, d, t in sorted(keys | set(changed))[:examples]]
        out.append(Violation("strict_stored_edges", f"stored edge rows (key, confidence, metadata) differ by type {types}",
                             len(keys) + len(changed), sample))
    return out


def _coupling_pairs(graph: KnowledgeGraph) -> Counter:
    return Counter(
        (*sorted((e.source_id, e.target_id)), (e.metadata or {}).get("co_change_count"))
        for e in graph.iter_edges()
        if e.type == EdgeType.COUPLED_WITH
    )


def _edge_example(k: tuple) -> str:
    src, tgt, etype, conf, tier = k
    return f"{src} -[{etype} {conf} {tier}]-> {tgt}"


def strict_violations(graph: KnowledgeGraph, baseline: KnowledgeGraph, *, examples: int = 5) -> list[Violation]:
    """Exact comparison against a baseline of the same commit (normally a full build).

    Fails on any difference in Layer-1 nodes (id, kind, path, span), their key attributes,
    the Layer-1 edge multiset (with confidence and resolution tier), co-change coupling
    (pairs and counts; deterministic from git history), and -- the final word -- every stored
    column of every node and edge row, Layer 2 included (:func:`stored_rows_violations`).
    :func:`layer2_report` adds Layer-2 counts for diagnosis.
    """
    out: list[Violation] = []
    d = diff_layer1(graph, baseline)
    for check, keys in (("strict_missing_nodes", d.missing_nodes), ("strict_stale_nodes", d.stale_nodes)):
        if keys:
            kinds = dict(Counter(k[1] for k in keys))
            out.append(Violation(check, f"Layer-1 nodes (id, kind, path, span) by kind {kinds}", len(keys),
                                 sorted(k[0] for k in keys)[:examples]))
    for check, c in (("strict_missing_edges", d.missing_edges), ("strict_stale_edges", d.stale_edges)):
        if c:
            types = dict(Counter(k[2] for k in c.elements()))
            out.append(Violation(check, f"Layer-1 edges (source, target, type, confidence, tier) by type {types}",
                                 sum(c.values()), [_edge_example(k) for k in sorted(c)[:examples]]))

    base_nodes = {n.id: n for n in baseline.iter_nodes() if n.kind not in LAYER2_NODE_KINDS}
    changed = sorted(
        n.id for n in graph.iter_nodes()
        if n.id in base_nodes and n.kind not in LAYER2_NODE_KINDS
        and node_key_attrs(n) != node_key_attrs(base_nodes[n.id])
    )
    if changed:
        out.append(Violation("strict_node_attrs", "node attributes (name, signature, decorators, flags, "
                             "docstring, source, metadata) differ", len(changed), changed[:examples]))

    gc, bc = _coupling_pairs(graph), _coupling_pairs(baseline)
    if gc != bc:
        diff = (bc - gc) + (gc - bc)
        out.append(Violation("strict_coupling", "COUPLED_WITH pairs or co-change counts differ",
                             sum(diff.values()), [f"{a} ~ {b} ({n})" for a, b, n in sorted(diff, key=str)[:examples]]))
    out.extend(stored_rows_violations(graph, baseline, examples=examples))
    return out


def layer2_report(graph: KnowledgeGraph, baseline: KnowledgeGraph) -> dict[str, tuple[int, int]]:
    """Layer-2 counts (candidate, baseline) that differ: communities, processes, memberships, dead status."""
    def counts(g: KnowledgeGraph) -> Counter:
        c: Counter = Counter()
        for n in g.iter_nodes():
            if n.kind in LAYER2_NODE_KINDS:
                c[f"nodes:{n.kind.value}"] += 1
            status = (n.metadata or {}).get("dead_status")
            if status:
                c[f"dead_status:{status}"] += 1
        for e in g.iter_edges():
            if e.type in (EdgeType.MEMBER_OF, EdgeType.STEP_IN_PROCESS):
                c[f"edges:{e.type.value}"] += 1
        return c

    gc, bc = counts(graph), counts(baseline)
    return {k: (gc[k], bc[k]) for k in sorted(set(gc) | set(bc)) if gc[k] != bc[k]}


def search_ghosts(graph: KnowledgeGraph, index_dir: Path) -> Violation | None:
    """Search sidecars (text representations, BM25 documents) must only name nodes of this graph."""
    ids: set[str] = set()
    text_path, bm25_path = index_dir / "text_representations.json", index_dir / "bm25_index.json"
    if text_path.exists():
        ids |= set(json.loads(text_path.read_text()))
    if bm25_path.exists():
        ids |= set(json.loads(bm25_path.read_text()).get("doc_ids", []))
    node_ids = {n.id for n in graph.iter_nodes()}
    ghosts = sorted(ids - node_ids)
    if not ghosts:
        return None
    return Violation("search_ghosts", "search results that are not nodes of the graph", len(ghosts), ghosts[:5])
