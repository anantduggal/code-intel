"""What an update changed in the stored graph, and which search records have to be made again for it."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

EdgeKey = tuple[str, str, EdgeType]


@dataclass(frozen=True)
class RowChanges:
    """The rows that :meth:`code_intel.db.GraphStore.update` changed: those that differ from the graph it had read, and no other."""

    nodes: tuple[Node, ...]  # new, or with another value
    renamed: frozenset[str]  # of these, the ids whose name is another one
    nodes_gone: tuple[str, ...]
    links: tuple[Edge, ...]
    links_gone: tuple[EdgeKey, ...]

    def summary(self) -> str:
        return f"nodes +{len(self.nodes)}/-{len(self.nodes_gone)}, edges +{len(self.links)}/-{len(self.links_gone)}"


def _method_owner(node_id: str, kind: NodeKind | str, file_path: str | None) -> str | None:
    """The Class whose body record skips this method's lines (search/text_repr.py's ``method_spans``)."""
    if kind not in (NodeKind.METHOD, NodeKind.METHOD.value) or node_id.count(":") < 2:
        return None
    key = node_id.rsplit(":", 2)[1]
    return f"{file_path}:{key.rsplit('.', 1)[0]}:{NodeKind.CLASS.value}" if "." in key else None


def stale_records(graph: KnowledgeGraph, changes: RowChanges, files_changed: Collection[str]) -> frozenset[str]:
    """Every symbol whose search records may differ: its metadata text, its body record (header with file, class, signature,
    top callers and callees and community, then source lines) and its symbol row. This holds as long as these depend only on

    - the symbol itself and its file's source text;
    - the symbols at the other ends of its links, and its community.

    That is what ``search/text_repr.py`` and ``search/symbols.py`` read."""
    stale = {n.id for n in changes.nodes}
    stale.update(n.id for n in graph.iter_nodes() if n.file_path in files_changed)
    # a class's body record skips its methods' lines
    owners = [_method_owner(n.id, n.kind, n.file_path) for n in changes.nodes]
    owners += [_method_owner(i, i.rsplit(":", 1)[-1], i.rsplit(":", 2)[0]) for i in changes.nodes_gone]
    stale.update(owner for owner in owners if owner)
    for edge in changes.links:
        stale.update((edge.source_id, edge.target_id))
    for source, target, _ in changes.links_gone:
        stale.update((source, target))
    # headers name the top callers and callees, and the community
    groups = {n.id for n in changes.nodes if n.kind in (NodeKind.COMMUNITY, NodeKind.PROCESS)}
    groups.update(i for i in changes.nodes_gone if i.endswith((f":{NodeKind.COMMUNITY.value}", f":{NodeKind.PROCESS.value}")))
    if changes.renamed or groups:
        stale.update(_beside(graph.iter_edges(), changes.renamed, groups))
    return frozenset(i for i in stale if graph.get_node(i) is not None)


def _beside(edges: Iterable[Edge], renamed: Collection[str], groups: Collection[str]) -> Iterable[str]:
    members = (EdgeType.MEMBER_OF, EdgeType.STEP_IN_PROCESS)
    for edge in edges:
        if edge.source_id in renamed:
            yield edge.target_id
        if edge.target_id in renamed or (edge.type in members and edge.target_id in groups):
            yield edge.source_id
