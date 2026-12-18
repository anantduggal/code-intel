"""What a build changed in the stored graph: the hand-off from incremental builds to delta writers.

An incremental build fingerprints the stored form of the graph it starts from
(:func:`storage_fingerprint`). After the graph has been updated and normalised for storage,
it computes a :class:`StorageDelta` against that fingerprint (:func:`compute_storage_delta`).
Writers (the graph database, the search indexes) apply the delta to the base revision's
copies instead of rewriting everything.

The delta is exact by construction. Every node and edge whose stored row differs from the
base is in it, and nothing else is. ``search_dirty`` names every node whose search documents
may differ: its metadata text, its body record (header with file, class, signature, top
callers/callees and community, then source lines) and its symbol row. This holds as long as
the documents depend only on:
- the node itself;
- its file's source text;
- its CALLS neighbours and its community, through edges.
That is what ``search/text_repr.py`` and ``search/symbols.py`` read today.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

EdgeKey = tuple[str, str, str]

#: Bump when the stored form changes, so a base written by older code is rewritten in full.
STORAGE_FORMAT = 1


def _node_row(n: Node) -> int:
    return hash(
        (
            n.name,
            n.kind,
            n.file_path,
            n.start_line,
            n.end_line,
            n.docstring,
            n.size_bytes,
            n.line_count,
            n.qualified_name,
            repr(n.decorators),
            n.parameters,
            n.is_async,
            n.is_test,
            n.source,
            repr(n.metadata),
        )
    )


def _edge_row(e: Edge) -> int:
    return hash((e.confidence, repr(e.metadata)))


@dataclass
class StorageFingerprint:
    """One hash per stored node row and per stored edge row (key ``(source, target, type)``), plus node names.

    Names are kept apart because a neighbour's search header shows them: a name change under the same id
    dirties the node's callers and callees even though no edge changed.
    """

    nodes: dict[str, int] = field(default_factory=dict)
    edges: dict[EdgeKey, int] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)


def _stored_edges(graph: KnowledgeGraph) -> dict[EdgeKey, Edge]:
    """The edges as the database keeps them: one per key, highest confidence (first on ties), none dangling."""
    ids = graph.node_ids()
    kept: dict[EdgeKey, Edge] = {}
    for e in graph.iter_edges():
        if e.source_id not in ids or e.target_id not in ids:
            continue
        key = (e.source_id, e.target_id, e.type.value)
        old = kept.get(key)
        if old is None or e.confidence > old.confidence:
            kept[key] = e
    return kept


def storage_fingerprint(graph: KnowledgeGraph, *, normalized: bool = False) -> StorageFingerprint:
    """Fingerprint the stored form of ``graph`` (take it before an incremental build mutates the graph)."""
    # Both build paths normalize before serializing. A trusted pickle already has
    # one live edge per key, so it needs no second map of keys to Edge objects.
    edges = graph.iter_edges() if normalized else _stored_edges(graph).values()
    return StorageFingerprint(
        nodes={n.id: _node_row(n) for n in graph.iter_nodes()},
        edges={(e.source_id, e.target_id, e.type.value): _edge_row(e) for e in edges},
        names={n.id: n.name for n in graph.iter_nodes()},
    )


def _method_owner(node_id: str, kind: NodeKind | str, file_path: str | None) -> str | None:
    """The Class whose body record skips this method's lines (search/text_repr.py's ``method_spans``)."""
    if kind not in (NodeKind.METHOD, NodeKind.METHOD.value) or node_id.count(":") < 2:
        return None
    key = node_id.rsplit(":", 2)[1]
    return f"{file_path}:{key.rsplit('.', 1)[0]}:{NodeKind.CLASS.value}" if "." in key else None


@dataclass(frozen=True)
class StorageDelta:
    """The difference between the base revision's stored graph and the new one.

    ``full`` means the writers must rewrite everything (a full build, a fallback, no usable base).
    """

    base_rev: str | None
    full: bool
    nodes_upsert: tuple[Node, ...] = ()
    nodes_delete: tuple[str, ...] = ()
    edges_upsert: tuple[Edge, ...] = ()
    edges_delete: tuple[EdgeKey, ...] = ()
    search_dirty: frozenset[str] = frozenset()  # writers needing graph order iterate graph.iter_nodes() filtered by it
    search_delete: frozenset[str] = frozenset()
    files_changed: tuple[str, ...] = ()

    @classmethod
    def full_rewrite(cls, base_rev: str | None = None) -> StorageDelta:
        return cls(base_rev=base_rev, full=True)

    @property
    def empty(self) -> bool:
        return not self.full and not (
            self.nodes_upsert or self.nodes_delete or self.edges_upsert or self.edges_delete or self.search_dirty or self.search_delete
        )

    def summary(self) -> str:
        if self.full:
            return "full rewrite"
        return (
            f"nodes +{len(self.nodes_upsert)}/-{len(self.nodes_delete)}, "
            f"edges +{len(self.edges_upsert)}/-{len(self.edges_delete)}, "
            f"search docs {len(self.search_dirty)} regenerate/{len(self.search_delete)} delete"
        )


def compute_storage_delta(
    before: StorageFingerprint,
    graph: KnowledgeGraph,
    files_changed: Iterable[str] = (),
    base_rev: str | None = None,
) -> tuple[StorageDelta, StorageFingerprint]:
    """Diff the stored form of ``graph`` against ``before``.

    Returns the delta and the new fingerprint, which a resident watcher keeps as the next build's ``before``.
    """
    after = StorageFingerprint()
    return _diff(before, graph, files_changed, base_rev, after), after


def consume_normalized_delta(before: StorageFingerprint, graph: KnowledgeGraph, files_changed: Iterable[str]) -> StorageDelta:
    """One-shot refresh only. Consume the private base fingerprint against a normalized graph.

    Each live key occurs exactly once after normalize_for_storage. Removing it from
    the base leaves precisely the deleted keys, without another graph-sized map.
    """
    return _diff(before, graph, files_changed, None, None)


def _diff(
    before: StorageFingerprint,
    graph: KnowledgeGraph,
    files_changed: Iterable[str],
    base_rev: str | None,
    after: StorageFingerprint | None,
) -> StorageDelta:
    files = set(files_changed)
    dirty: set[str] = set()
    nodes_upsert: list[Node] = []
    renamed: set[str] = set()
    for n in graph.iter_nodes():
        h = _node_row(n)
        if after is not None:
            after.nodes[n.id] = h
            after.names[n.id] = n.name
        if before.nodes.get(n.id) != h:
            nodes_upsert.append(n)
            dirty.add(n.id)
            old_name = before.names.get(n.id)
            if old_name is not None and old_name != n.name:
                renamed.add(n.id)
        if n.file_path and n.file_path in files:
            dirty.add(n.id)
    nodes_delete = tuple(sorted(i for i in before.nodes if graph.get_node(i) is None))
    for n in nodes_upsert:  # a class's body record skips its methods' lines
        owner = _method_owner(n.id, n.kind, n.file_path)
        if owner:
            dirty.add(owner)
    for node_id in nodes_delete:
        owner = _method_owner(node_id, node_id.rsplit(":", 1)[-1], node_id.rsplit(":", 2)[0])
        if owner:
            dirty.add(owner)
    groups = {n.id for n in nodes_upsert if n.kind in (NodeKind.COMMUNITY, NodeKind.PROCESS)}
    groups.update(i for i in nodes_delete if i.endswith((f":{NodeKind.COMMUNITY.value}", f":{NodeKind.PROCESS.value}")))
    member_types = (EdgeType.MEMBER_OF, EdgeType.STEP_IN_PROCESS)
    edges_upsert: list[Edge] = []
    edges = graph.iter_edges() if after is None else _stored_edges(graph).values()
    for e in edges:
        key = (e.source_id, e.target_id, e.type.value)
        h = _edge_row(e)
        if after is None:
            old = before.edges.pop(key, None)
        else:
            after.edges[key] = h
            old = before.edges.get(key)
        if old != h:
            edges_upsert.append(e)
            dirty.update((e.source_id, e.target_id))
        if renamed:  # headers name the top callers and callees
            if e.source_id in renamed:
                dirty.add(e.target_id)
            if e.target_id in renamed:
                dirty.add(e.source_id)
        if groups and e.type in member_types and e.target_id in groups:
            dirty.add(e.source_id)
    deleted = before.edges.keys() if after is None else before.edges.keys() - after.edges.keys()
    edges_delete = tuple(sorted(deleted))
    for s, t, _ in edges_delete:
        dirty.update((s, t))

    return StorageDelta(
        base_rev=base_rev,
        full=False,
        nodes_upsert=tuple(nodes_upsert),
        nodes_delete=nodes_delete,
        edges_upsert=tuple(edges_upsert),
        edges_delete=edges_delete,
        search_dirty=frozenset(i for i in dirty if graph.get_node(i) is not None),
        search_delete=frozenset(nodes_delete),
        files_changed=tuple(sorted(files)),
    )
