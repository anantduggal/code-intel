from __future__ import annotations

import hashlib
import json
import os
import pickle
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, GraphDelta, Node
from pipeline.symbol_table import SymbolTable

# Language plug-ins write these during tracing (decision 0060). They are inputs to global analysis.
_DEAD_CODE_INPUTS = frozenset({"dead_code_root", "dead_code_roots", "dead_code_refs", "dead_code_unsure", "dead_code_uses"})


def _clear_dead_code_results(node: Node) -> None:
    metadata = node.metadata
    if not metadata:
        return
    for key in list(metadata):
        if key.startswith(("dead_", "alive_")) and key not in _DEAD_CODE_INPUTS:
            del metadata[key]
    if not metadata:
        # Global analysis may have created this dict. An empty dict and NULL persist differently.
        node.metadata = None


def outranks(edge: Edge, kept: Edge) -> bool:
    """Whether storage keeps edge instead of kept, two edges of one (source, target, type): the higher confidence; on
    a tie, a call edge with an override-dispatch mark (``dispatch_from``); else the first. A refresh derives dispatch
    again from the stored edges, so a method calling its target twice, first unmarked (``source.m()``) then marked
    (``self._remote.m()``), must store the marked call: storing the first lost its dispatch edges at every refresh
    (dify: 24 on ``RecommendedAppCatalogRouter``)."""
    if edge.confidence != kept.confidence:
        return edge.confidence > kept.confidence
    return "dispatch_from" in edge.metadata and "dispatch_from" not in kept.metadata


#: A call that is less sure than this is only possible, and every answer says so.
CONFIDENT = 0.8

#: ``[line, column]`` of the name that is written there, line from 1 and column from 0 in characters, or ``[line]`` where only
#: that is known; a third value, ``[line, column or None, 0.5]``, is its own confidence. In the store a place has one where it is
#: less sure than its link, in an answer where the call there is only possible: who shows a place needs to know no more than it.
Place = list[Any]
#: A place with its confidence, whatever that is.
SurePlace = tuple[int, int | None, float]


def places_of(metadata: Mapping[str, Any] | None) -> list[Place]:
    """Where the source of a link calls or uses its target, in the order of the text."""
    found = metadata or {}
    if "places" in found:
        return found["places"]
    line = found.get("call_line") or found.get("source_line") or found.get("line")
    return [found["call_at"]] if found.get("call_at") else [[line]] if line else []


def in_order(places: Iterable[Sequence[Any]]) -> list[Place]:
    """Each of the places once, in the order of the text."""
    return [list(at) for at in sorted({tuple(at) for at in places}, key=lambda at: (at[0], *(value or 0 for value in at[1:])))]


def sure_places(confidence: float | None, places: Iterable[Place]) -> list[SurePlace]:
    """How sure each place of a link is: by its own confidence, else by that of its link."""
    of_link = 1.0 if confidence is None else confidence
    return [(at[0], at[1] if len(at) > 1 else None, at[2] if len(at) > 2 else of_link) for at in places]


def joined_places(places: Iterable[SurePlace], below: float = CONFIDENT) -> list[Place]:
    """The places of one link or of several, each once and as sure as the surest link there; it says its confidence where that is
    lower than *below*."""
    surest: dict[tuple[int, int | None], float] = {}
    for line, column, confidence in places:
        if confidence > surest.get((line, column), -1.0):
            surest[line, column] = confidence
    in_text = sorted(surest, key=lambda at: (at[0], at[1] or 0, at[1] is not None))
    return [[*at, surest[at]] if surest[at] < below else [at[0]] if at[1] is None else [*at] for at in in_text]


def places_at(confidence: float | None, metadata: str | Mapping[str, Any] | None) -> list[Place]:
    """The places of one stored link for an answer."""
    return joined_places(sure_places(confidence, places_of(json.loads(metadata) if isinstance(metadata, str) else metadata)))


def _dispatched(metadata: dict[str, Any]) -> list[Place]:
    return metadata.get("dispatch_places") or (places_of(metadata) if "dispatch_from" in metadata else [])


def one_for_each_pair(edges: Iterable[Edge], node_ids: Container[str]) -> tuple[dict[tuple[str, str, EdgeType], Edge], int, int]:
    """The links that are stored, by source, target and type, and how many had an end that is no symbol or stood beside
    another one. Of several the one that :func:`outranks` stays, with the places of all of them as ``places``. A refresh
    derives the links to overrides from the stored ones, so ``dispatch_places`` says which of them have the mark, if not all."""
    best: dict[tuple[str, str, EdgeType], Edge] = {}
    several: dict[tuple[str, str, EdgeType], list[Edge]] = {}
    dangling = duplicates = 0
    for edge in edges:
        if edge.source_id not in node_ids or edge.target_id not in node_ids:
            dangling += 1
            continue
        key = (edge.source_id, edge.target_id, edge.type)
        kept = best.setdefault(key, edge)
        if kept is edge:
            continue
        duplicates += 1
        several.setdefault(key, [kept]).append(edge)
        if outranks(edge, kept):
            best[key] = edge
    for key, joined in several.items():
        kept = best[key]
        each = joined_places((at for e in joined for at in sure_places(e.confidence, places_of(e.metadata))), below=kept.confidence)
        if each != places_of(kept.metadata):  # it does not say all of them
            marked = [e for e in joined if _dispatched(e.metadata)]
            some = joined_places((at for e in marked for at in sure_places(e.confidence, _dispatched(e.metadata))), below=kept.confidence)
            more = {"places": each} | ({"dispatch_places": some} if some and some != each else {})
            best[key] = replace(kept, metadata={**kept.metadata, **more})
    return best, dangling, duplicates


def _record(table: dict[str, frozenset[str]], file_path: str, sources: Iterable[str]) -> None:
    """Replace what ``table`` holds for ``file_path`` with the other files in ``sources``; none: drop the entry."""
    found = frozenset(sources) - {file_path}
    if found:
        table[file_path] = found
    else:
        table.pop(file_path, None)


def _readers(table: dict[str, frozenset[str]], file_paths: set[str]) -> set[str]:
    """The files ``table`` records as having read one of ``file_paths``."""
    return {f for f, sources in table.items() if not sources.isdisjoint(file_paths)}


@dataclass
class KnowledgeGraph:
    """In-memory accumulator for code knowledge graph nodes and edges.

    Single-threaded pipeline accumulator: writes during parsing, read-once at flush.
    No threading, locking, or index structures needed.
    """

    _nodes: dict[str, Node] = field(default_factory=dict)
    _edges: list[Edge] = field(default_factory=list)
    # What an incremental build must redo a file for. Build state: pickled, never stored. File -> the other files
    # - its imports were looked up in: a package's ``__init__.py`` (``from stock import Cart`` follows a re-export
    #   there), or a module whose own import binds the name (``from api import n``, api.py: ``from .sub import n``);
    # - whose declarations or imports typed its calls (an attribute's or a return's annotation, a base class).
    _import_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    _type_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    # File -> a digest of what its imports resolved to. Its edges cannot tell: storage keeps one per (file, target).
    _import_digests: dict[str, str] = field(default_factory=dict)
    # File -> what a type checker said of it, as two digests: what it declares, and where its names lead (pipeline.checker).
    _checked: dict[str, tuple[str, str]] = field(default_factory=dict)
    # The languages whose type checker was asked and gave no answer: the links of their code are those of our own rules alone.
    _unanswered: frozenset[str] = frozenset()
    _sources_kept: bool = True  # False: unpickled from a build made before both were kept

    def __setstate__(self, state: dict[str, object]) -> None:
        if "_import_sources" not in state:  # a pickle written before both were kept
            state.pop("_type_sources_kept", None)
            state.update(_import_sources={}, _type_sources={}, _sources_kept=False)
        state.setdefault("_checked", {})
        state.setdefault("_unanswered", frozenset[str]())
        state.setdefault("_import_digests", {})  # none kept: every import counts as moved
        self.__dict__.update(state)

    def add_node(self, node: Node) -> None:
        """Store node by ID. Last-write-wins for dedup (same ID overwrites)."""
        self._nodes[node.id] = node

    def add_edge(self, edge: Edge) -> None:
        """Append edge. No dedup at accumulator level."""
        self._edges.append(edge)

    def get_node(self, node_id: str) -> Node | None:
        """Look up node by ID. Returns None if not found."""
        return self._nodes.get(node_id)

    def get_edges(self, edge_type: EdgeType | None = None, source_id: str | None = None) -> list[Edge]:
        """Filter edges by type and/or source. Both filters optional. Returns all edges if no filters."""
        result = self._edges
        if edge_type is not None:
            result = [e for e in result if e.type == edge_type]
        if source_id is not None:
            result = [e for e in result if e.source_id == source_id]
        return result

    def iter_nodes(self) -> Iterable[Node]:
        """Iterate nodes without copying. Use in read-only loops."""
        return self._nodes.values()

    def iter_edges(self) -> Iterator[Edge]:
        """Iterate edges without copying."""
        return iter(self._edges)

    def node_ids(self) -> set[str]:
        """Return the set of all node IDs (O(1) membership test)."""
        return set(self._nodes.keys())

    def nodes(self) -> list[Node]:
        """Return all nodes as a new list (snapshot). Prefer iter_nodes() for loops."""
        return list(self._nodes.values())

    def edges(self) -> list[Edge]:
        """Return all edges as a new list (snapshot). Prefer iter_edges() for loops."""
        return list(self._edges)

    @property
    def node_count(self) -> int:
        """Number of nodes in the graph."""
        return len(self._nodes)

    @property
    def edge_count(self) -> int:
        """Number of edges in the graph."""
        return len(self._edges)

    # ------------------------------------------------------------------
    # Graph mutation (Phase 46 — incremental pipeline)
    # ------------------------------------------------------------------

    def set_import_sources(self, file_path: str, sources: Iterable[str]) -> None:
        """Record the files ``file_path``'s imports were looked up in, and each folder that they depend on being a package or
        none (replacing what was recorded)."""
        _record(self._import_sources, file_path, sources)

    def set_import_digest(self, file_path: str, digest: str) -> None:
        """Record what ``file_path``'s imports resolved to."""
        self._import_digests[file_path] = digest

    def import_digests(self, file_paths: Iterable[str]) -> dict[str, str | None]:
        """What the imports of each file resolved to; None: not known."""
        return {f: self._import_digests.get(f) for f in file_paths}

    def set_checked(self, file_path: str, digests: tuple[str, str] | None) -> None:
        """Record what a type checker said of a file (None: nothing any more). Kept when the file's nodes are removed to be
        parsed again: the next answers are compared with it."""
        if digests is None:
            self._checked.pop(file_path, None)
        else:
            self._checked[file_path] = digests

    def checked(self) -> Mapping[str, tuple[str, str]]:
        """File -> the digests of what it declares and of where its names lead, as a type checker said last."""
        return self._checked

    def set_answered(self, language: str, answered: bool) -> None:
        """Record whether the type checker of a language gave an answer when it was asked last."""
        self._unanswered = self._unanswered - {language} if answered else self._unanswered | {language}

    @property
    def unanswered(self) -> frozenset[str]:
        """The languages whose type checker was asked and gave no answer. A build of the same files can still give more links, so
        such a graph is never kept as what it would give."""
        return self._unanswered

    def set_type_sources(self, file_path: str, sources: Iterable[str]) -> None:
        """Record the other files whose declarations or imports typed ``file_path``'s calls (replacing what was
        recorded)."""
        _record(self._type_sources, file_path, sources)

    def add_type_sources(self, file_path: str, sources: Iterable[str]) -> None:
        """Add to what ``set_type_sources`` recorded for ``file_path``: the files a later stage read to name its base
        classes and annotations (pipeline.type_names), which run over the same files right after call tracing."""
        found = frozenset(sources) - {file_path}
        if found:
            self._type_sources[file_path] = self._type_sources.get(file_path, frozenset()) | found

    @property
    def sources_kept(self) -> bool:
        """False for a graph unpickled from a build made before its files' sources were kept: ``files_reading``
        cannot tell, so it is no base for an incremental build."""
        return self._sources_kept

    def files_reading(self, file_paths: set[str]) -> set[str]:
        """Files to redo when ``file_paths`` change: those whose imports were looked up there, and those whose calls
        were typed there or through the imports of a file redone."""
        imports = self.files_importing_through(file_paths)
        return imports | self.files_typed_by(file_paths | imports)

    def files_importing_through(self, file_paths: set[str]) -> set[str]:
        """The files whose imports were looked up in ``file_paths``."""
        return _readers(self._import_sources, file_paths)

    def files_typed_by(self, file_paths: set[str]) -> set[str]:
        """The files whose calls were typed with the declarations or the imports of ``file_paths``."""
        return _readers(self._type_sources, file_paths)

    def remove_nodes_for_files(self, file_paths: set[str]) -> list[str]:
        """Remove all nodes whose file_path is in file_paths, and what was recorded for those files. Returns removed
        node IDs."""
        for path in file_paths:
            self._import_sources.pop(path, None)
            self._type_sources.pop(path, None)
            self._import_digests.pop(path, None)
        removed_ids: list[str] = []
        for nid in list(self._nodes.keys()):
            if self._nodes[nid].file_path in file_paths:
                removed_ids.append(nid)
                del self._nodes[nid]
        return removed_ids

    def remove_nodes(self, node_ids: set[str]) -> int:
        """Remove these nodes (their edges stay: see ``remove_edges_for_sources`` / ``_targets``). Returns count
        removed."""
        return sum(self._nodes.pop(nid, None) is not None for nid in node_ids)

    def remove_edges_for_sources(self, source_ids: set[str], *, recheck_files: set[str] | None = None) -> int:
        """Drop removed sources' edges and recheck unchanged files without losing their parsed definitions."""
        before = len(self._edges)
        if recheck_files:
            # Look up the source in place. A broad cascade can cover almost every node.
            nodes = self._nodes
            self._edges = [
                e
                for e in self._edges
                if e.source_id not in source_ids
                and (e.type == EdgeType.DEFINES or (src := nodes.get(e.source_id)) is None or src.file_path not in recheck_files)
            ]
        else:
            self._edges = [e for e in self._edges if e.source_id not in source_ids]
        return before - len(self._edges)

    def remove_edges(self, edges: list[Edge]) -> int:
        """Remove these edge objects (by identity, not by value: two calls to one callee are two edges). Returns count
        removed."""
        drop = {id(e) for e in edges}
        before = len(self._edges)
        self._edges = [e for e in self._edges if id(e) not in drop]
        return before - len(self._edges)

    def remove_edges_for_targets(self, target_ids: set[str]) -> int:
        """Remove all edges whose target_id is in target_ids. Returns count removed."""
        before = len(self._edges)
        self._edges = [e for e in self._edges if e.target_id not in target_ids]
        return before - len(self._edges)

    def get_members_by_community(self) -> dict[str, frozenset[str]]:
        """Build mapping of community node ID → frozenset of member symbol IDs.

        Reads existing MEMBER_OF edges to reconstruct community membership.
        Used by membership-aware detect_communities to avoid duplicates.
        """
        from code_intel.constants import EdgeType

        community_members: dict[str, set[str]] = {}
        for edge in self._edges:
            if edge.type == EdgeType.MEMBER_OF:
                community_members.setdefault(edge.target_id, set()).add(edge.source_id)
        return {cid: frozenset(members) for cid, members in community_members.items()}

    def canonicalize_order(self, *, normalize: bool = False) -> None:
        """Sort nodes by ID and edges by their full key.

        Order-sensitive stages (Leiden's vertex order, first-on-ties choices) then
        see the same input for the same graph content, whether the graph came from
        a full build or from an incremental one that appended re-resolved edges.
        With normalize=True, resolve duplicates in insertion order before sorting.
        """
        self._nodes = dict(sorted(self._nodes.items()))
        if normalize:
            self.normalize_for_storage()
            # Storage keeps one edge per triple. Confidence and metadata cannot break any more ties.
            self._edges.sort(key=lambda e: (e.source_id, e.target_id, e.type))
            return
        self._edges.sort(key=lambda e: (
            e.source_id, e.target_id, e.type.value, -float(e.confidence),
            json.dumps(e.metadata or {}, sort_keys=True, default=str),
        ))

    def clear_layer2(self) -> tuple[int, int]:
        """Remove what global analysis derived, so it can be recomputed from scratch.

        Community and Process nodes, MEMBER_OF and STEP_IN_PROCESS edges, and the
        dead-code results. Preserve language roots, safeguards and non-call uses on unchanged symbols.

        Returns:
            (Layer-2 nodes removed, Layer-2 edges removed)
        """
        layer2_kinds = (NodeKind.COMMUNITY, NodeKind.PROCESS)
        layer2_edges = (EdgeType.MEMBER_OF, EdgeType.STEP_IN_PROCESS)
        gone = {nid for nid, n in self._nodes.items() if n.kind in layer2_kinds}
        for nid in gone:
            del self._nodes[nid]
        before = len(self._edges)
        self._edges = [e for e in self._edges
                       if e.type not in layer2_edges and e.source_id not in gone and e.target_id not in gone]
        for node in self._nodes.values():
            _clear_dead_code_results(node)
        return len(gone), before - len(self._edges)

    def normalize_for_storage(self) -> tuple[int, int, int]:
        """Make the graph exactly what the database stores.

        Drops edges whose source or target is not a node (unresolved or external
        targets), and keeps one edge per (source, target, type) (``one_for_each_pair``).
        Then drops ExternalModule placeholders that no edge references any more:
        a full build only creates them when referenced, so an incremental build
        must not keep them after the last reference goes.
        Afterwards counts, `check` and the pickle describe the served graph.

        Returns:
            (dangling edges removed, duplicate edges removed, unreferenced externals removed)
        """
        kept, dangling, duplicates = one_for_each_pair(self._edges, self._nodes)
        self._edges = list(kept.values())
        touched = {end for source, target, _ in kept for end in (source, target)}
        externals = [nid for nid, n in self._nodes.items() if n.kind == NodeKind.EXTERNAL_MODULE and nid not in touched]
        for nid in externals:
            del self._nodes[nid]
        return dangling, duplicates, len(externals)

    def remove_edges_of_type(self, edge_type: EdgeType) -> int:
        """Remove every edge of ``edge_type``. Returns the count removed."""
        before = len(self._edges)
        self._edges = [e for e in self._edges if e.type != edge_type]
        return before - len(self._edges)

    def remove_orphan_layer2_nodes(self) -> tuple[int, int]:
        """Remove Community nodes with no MEMBER_OF and Process nodes with no STEP_IN_PROCESS.

        Membership can vanish without the community being visited: an incremental
        build removes the MEMBER_OF edges of changed symbols, and a community found
        only through its edges is then invisible. This scans by node kind instead.
        Also drops edges that still point at the removed nodes.

        Returns:
            (communities_removed, processes_removed)
        """
        from code_intel.constants import EdgeType, NodeKind

        with_members = {e.target_id for e in self._edges if e.type == EdgeType.MEMBER_OF}
        with_steps = {e.target_id for e in self._edges if e.type == EdgeType.STEP_IN_PROCESS}
        orphan_communities = {
            nid for nid, n in self._nodes.items() if n.kind == NodeKind.COMMUNITY and nid not in with_members
        }
        orphan_processes = {
            nid for nid, n in self._nodes.items() if n.kind == NodeKind.PROCESS and nid not in with_steps
        }
        gone = orphan_communities | orphan_processes
        if gone:
            for nid in gone:
                del self._nodes[nid]
            self._edges = [e for e in self._edges if e.source_id not in gone and e.target_id not in gone]
        return len(orphan_communities), len(orphan_processes)

    def remove_community(self, community_id: str) -> None:
        """Remove a community node and all its MEMBER_OF edges."""
        from code_intel.constants import EdgeType

        self._nodes.pop(community_id, None)
        self._edges = [
            e for e in self._edges
            if not (e.target_id == community_id and e.type == EdgeType.MEMBER_OF)
        ]

    # ------------------------------------------------------------------
    # Delta computation (Phase 45)
    # ------------------------------------------------------------------

    def diff(self, old: KnowledgeGraph, changed_files: set[str] | None = None) -> GraphDelta:
        """Compute structural diff between this (new) graph and an old graph.

        Args:
            old: Previous graph snapshot.
            changed_files: Files that changed between builds. Nodes in these files
                are treated as remove+add (D-11: no field-level comparison).

        Returns:
            GraphDelta with all classification lists populated.
        """
        old_ids = old.node_ids()
        new_ids = self.node_ids()
        changed_files = changed_files or set()

        # Pure additions and removals
        added_ids = new_ids - old_ids
        removed_ids = old_ids - new_ids

        # Changed-file nodes (D-11): nodes in both graphs whose file changed
        # are treated as delete + reinsert
        changed_file_ids: set[str] = set()
        common_ids = old_ids & new_ids
        for nid in common_ids:
            old_node = old.get_node(nid)
            if old_node and old_node.file_path in changed_files:
                changed_file_ids.add(nid)

        # Merge changed-file nodes into added/removed sets
        effective_removed_ids = removed_ids | changed_file_ids
        effective_added_ids = added_ids | changed_file_ids

        # Modified metadata (D-12, D-13): same file, different metadata
        modified_nodes: list[Node] = []
        stable_ids = common_ids - changed_file_ids
        for nid in stable_ids:
            old_node = old.get_node(nid)
            new_node = self.get_node(nid)
            if old_node and new_node:
                old_meta = json.dumps(old_node.metadata, sort_keys=True)
                new_meta = json.dumps(new_node.metadata, sort_keys=True)
                if old_meta != new_meta:
                    modified_nodes.append(new_node)

        # Build added_nodes list
        added_nodes = [self.get_node(nid) for nid in effective_added_ids]
        added_nodes = [n for n in added_nodes if n is not None]

        # Edge delta (D-15)
        old_edge_keys = {(e.source_id, e.target_id, e.type.value) for e in old.iter_edges()}

        # Removed edges: old edges where source or target is in removed set
        removed_edge_keys = [k for k in old_edge_keys if k[0] in effective_removed_ids or k[1] in effective_removed_ids]

        # Added edges: new edges whose key is not in old OR whose source/target is in added set
        added_edges: list[Edge] = []
        for edge in self.iter_edges():
            key = (edge.source_id, edge.target_id, edge.type.value)
            if key not in old_edge_keys or edge.source_id in effective_added_ids or edge.target_id in effective_added_ids:
                added_edges.append(edge)

        edge_delta_count = len(added_edges) + len(removed_edge_keys)

        # Entry point detection
        entry_point_changed = False
        for node in added_nodes:
            if node.kind == NodeKind.ENDPOINT:
                entry_point_changed = True
                break
        if not entry_point_changed:
            for nid in effective_removed_ids:
                old_node = old.get_node(nid)
                if old_node and old_node.kind == NodeKind.ENDPOINT:
                    entry_point_changed = True
                    break

        return GraphDelta(
            added_nodes=added_nodes,
            removed_node_ids=list(effective_removed_ids),
            modified_nodes=modified_nodes,
            added_edges=added_edges,
            removed_edge_keys=removed_edge_keys,
            edge_delta_count=edge_delta_count,
            entry_point_changed=entry_point_changed,
        )

    # ------------------------------------------------------------------
    # Pickle persistence (Phase 45)
    # ------------------------------------------------------------------

    @classmethod
    def serialize(cls, graph: KnowledgeGraph, symbol_table: SymbolTable, path: Path) -> str:
        """Serialize (graph, symbol_table) to a pickle file with atomic write.

        Writes to a .tmp file first, computes SHA-256 checksum, then renames
        atomically (D-08) to prevent corruption on crash.

        Args:
            graph: The knowledge graph to persist.
            symbol_table: The symbol table to persist alongside the graph.
            path: Destination path for the pickle file.

        Returns:
            SHA-256 hex digest of the written file.
        """
        tmp_path = str(path) + ".tmp"

        with open(tmp_path, "wb") as f:
            pickle.dump((graph, symbol_table), f, protocol=5)

        # Compute SHA-256 checksum
        h = hashlib.sha256()
        with open(tmp_path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
        checksum = h.hexdigest()

        # Atomic rename
        os.rename(tmp_path, str(path))

        return checksum

    @classmethod
    def deserialize(cls, path: Path) -> tuple[KnowledgeGraph, SymbolTable]:
        """Read (graph, symbol_table) from a stored file, as data: the file runs nothing (:class:`GraphReader`).

        Does NOT catch exceptions -- caller handles fallback to full rebuild (D-19).

        Args:
            path: Path to the pickle file.

        Returns:
            Tuple of (KnowledgeGraph, SymbolTable).

        Raises:
            FileNotFoundError: If path does not exist.
            UnreadableGraph: If it holds anything but the two.
        """
        with open(path, "rb") as f:
            try:
                stored: object = GraphReader(f).load()
            except (pickle.UnpicklingError, EOFError, ArithmeticError, AttributeError, ImportError, LookupError, TypeError, ValueError) as exc:
                raise UnreadableGraph(str(exc) or type(exc).__name__) from exc
        parts = cast("tuple[object, ...]", stored) if isinstance(stored, tuple) else ()
        graph, symbols = parts if len(parts) == 2 else (None, None)
        if isinstance(graph, KnowledgeGraph) and isinstance(symbols, SymbolTable):
            if _has(graph, _nodes=dict, _edges=list) and _has(symbols, _symbols=dict, _by_name=dict, _by_file=dict):
                return graph, symbols
        raise UnreadableGraph("it holds no graph with its symbols")


def _has(stored: object, **kinds: type) -> bool:
    return all(isinstance(vars(stored).get(name), kind) for name, kind in kinds.items())


class UnreadableGraph(pickle.UnpicklingError):
    """A stored graph that is damaged, of another version, or none that code-intel wrote. It is built new."""


class GraphReader(pickle.Unpickler):
    """Reads a stored graph as data. A pickle can name any function and have it called, and the folder it lies in belongs to
    the repository, which can bring one of its own. Only the classes that a graph is made of are let in."""

    _ours = frozenset((cls.__module__, cls.__qualname__) for cls in (KnowledgeGraph, Node, Edge, NodeKind, EdgeType, SymbolTable))

    def find_class(self, module: str, name: str) -> type:
        if (module, name) not in self._ours:
            raise pickle.UnpicklingError(f"it names {module}.{name}, which is no part of a graph")
        return super().find_class(module, name)
