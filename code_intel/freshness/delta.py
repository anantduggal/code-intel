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


def storage_fingerprint(graph: KnowledgeGraph) -> StorageFingerprint:
    """Fingerprint the stored form of ``graph`` (take it before an incremental build mutates the graph)."""
    return StorageFingerprint(
        nodes={n.id: _node_row(n) for n in graph.iter_nodes()},
        edges={k: _edge_row(e) for k, e in _stored_edges(graph).items()},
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
    after_nodes: dict[str, int] = {}
    after_names: dict[str, str] = {}
    nodes_upsert: list[Node] = []
    renamed: set[str] = set()  # same id, new name
    by_file: dict[str, list[str]] = {}
    for n in graph.iter_nodes():
        h = _node_row(n)
        after_nodes[n.id] = h
        after_names[n.id] = n.name
        if before.nodes.get(n.id) != h:
            nodes_upsert.append(n)
            old_name = before.names.get(n.id)
            if old_name is not None and old_name != n.name:
                renamed.add(n.id)
        if n.file_path:
            by_file.setdefault(n.file_path, []).append(n.id)
    nodes_delete = tuple(sorted(before.nodes.keys() - after_nodes.keys()))

    stored = _stored_edges(graph)
    after_edges = {k: _edge_row(e) for k, e in stored.items()}
    edges_upsert = tuple(stored[k] for k, h in after_edges.items() if before.edges.get(k) != h)
    edges_delete = tuple(sorted(before.edges.keys() - after_edges.keys()))

    files = tuple(sorted(set(files_changed)))
    dirty: set[str] = {n.id for n in nodes_upsert}
    for f in files:
        dirty.update(by_file.get(f, ()))
    for e in edges_upsert:
        dirty.update((e.source_id, e.target_id))
    for s, t, _ in edges_delete:
        dirty.update((s, t))
    for n in nodes_upsert:  # a class's body record skips its methods' lines
        owner = _method_owner(n.id, n.kind, n.file_path)
        if owner:
            dirty.add(owner)
    for node_id in nodes_delete:
        owner = _method_owner(node_id, node_id.rsplit(":", 1)[-1], node_id.rsplit(":", 2)[0])
        if owner:
            dirty.add(owner)
    if renamed:  # headers name the top callers and callees
        dirty.update(t for (s, t, _) in stored if s in renamed)
        dirty.update(s for (s, t, _) in stored if t in renamed)
    groups = {n.id for n in nodes_upsert if n.kind in (NodeKind.COMMUNITY, NodeKind.PROCESS)}
    groups.update(i for i in nodes_delete if i.endswith((f":{NodeKind.COMMUNITY.value}", f":{NodeKind.PROCESS.value}")))
    if groups:  # a member's body record names its community
        member_types = (EdgeType.MEMBER_OF.value, EdgeType.STEP_IN_PROCESS.value)
        dirty.update(s for (s, t, kind) in stored if kind in member_types and t in groups)
    dirty &= after_nodes.keys()

    delta = StorageDelta(
        base_rev=base_rev,
        full=False,
        nodes_upsert=tuple(nodes_upsert),
        nodes_delete=nodes_delete,
        edges_upsert=edges_upsert,
        edges_delete=edges_delete,
        search_dirty=frozenset(dirty),
        search_delete=frozenset(nodes_delete),
        files_changed=files,
    )
    return delta, StorageFingerprint(nodes=after_nodes, edges=after_edges, names=after_names)
