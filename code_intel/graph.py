from __future__ import annotations

import functools
import json
import logging
import operator
import pickle
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple, cast

from code_intel.constants import ASIDE_EDGES, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

# Language plug-ins write these during tracing (decision 0060). They are inputs to global analysis.
_DEAD_CODE_INPUTS = frozenset({"dead_code_root", "dead_code_roots", "dead_code_refs", "dead_code_unsure", "dead_code_unplaced", "dead_code_uses"})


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


def is_derived(edge: Edge) -> bool:
    """Whether every update of Python drops the link and derives it again for the whole graph (``call_tracer._add_override_dispatch``,
    ``used_values.link_used_values``), which marks it. One of the same tier that another language made is made again with its calls."""
    return bool((edge.metadata or {}).get("derived"))


#: A call that is less sure than this is only possible, and every answer says so.
CONFIDENT = 0.8

#: ``[line, column]`` of the name that is written there, line from 1 and column from 0 in characters, or ``[line]`` where only
#: that is known; a third value, ``[line, column or None, 0.5]``, is its own confidence. In the store a place has one where it is
#: less sure than its link, in an answer where the call there is only possible: who shows a place needs to know no more than it.
Place = list[Any]
#: A place with its confidence, whatever that is.
SurePlace = tuple[int, int | None, float]


def without_the_name(places: Iterable[tuple[int, int | None]]) -> dict[str, list[int]]:
    """For the metadata of a link to a field: the lines where a value gets into it by its position alone, with no column for its name. No
    word there is a use of the field: the ``size`` in ``Box(x.size)`` is another object's."""
    lines = sorted({line for line, column in places if column is None})
    return {"unnamed": lines} if lines else {}


def places_of(metadata: Mapping[str, Any] | None) -> list[Place]:
    """Where the source of a link calls or uses its target, in the order of the text."""
    found = metadata or {}
    if "places" in found:
        return found["places"]
    if "lines" in found:
        return [[line] for line in found["lines"]]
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


def nth_base(nth: int) -> dict[str, int]:
    """What the link of a class to one of its bases says of where that one stands in the head of the class; the first says nothing."""
    return {"nth_base": nth} if nth else {}


def add_places(kept: Edge, other: Edge) -> None:
    """*kept* stands for *other*, too, a link between the same two that is not written: each place as sure as its own link."""
    where = [at for edge in (kept, other) for at in sure_places(edge.confidence, places_of(edge.metadata))]
    kept.metadata["places"] = joined_places(where, below=max(kept.confidence, other.confidence))


def places_at(confidence: float | None, metadata: str | Mapping[str, Any] | None) -> list[Place]:
    """The places of one stored link for an answer."""
    return joined_places(sure_places(confidence, places_of(json.loads(metadata) if isinstance(metadata, str) else metadata)))


#: Which link it is in the store, which has one for each source, target and type.
Pair = tuple[str, str, EdgeType]
_NO_LINKS: Mapping[Pair, Edge] = MappingProxyType({})


class _Joined(NamedTuple):
    """The links as they are stored, and the symbols at their ends. ``of`` is the graph's list of links, which they were when this was made.
    What was added since stands in it behind them; after any other change the graph has another list."""

    of: list[Edge]
    links: dict[Pair, Edge]
    ends: set[str]


def one_for_each_pair(
    edges: Iterable[Edge],
    node_ids: Container[str],
    opened: Mapping[Pair, Edge] = _NO_LINKS,
    beside: Mapping[Pair, Edge] = _NO_LINKS,
) -> tuple[dict[Pair, Edge], int, int]:
    """The links that are stored, by source, target and type, and how many had an end that is no symbol or stood beside
    another one. Of several the one that :func:`outranks` stays, with the places of all of them as ``places``, and with what each of them said
    as ``calls`` (:func:`each_call`). ``opened``: the stored links that some of them were opened from. One whose calls
    say the same as before stays, also where a stage has followed them again: who changes what this gives adds a marker
    (``pipeline/graph_changes``), or an update keeps the old. ``beside``: what this gave for the links before these."""
    best: dict[Pair, Edge] = {**beside}
    several: dict[Pair, list[Edge]] = {}
    dangling = duplicates = 0
    for edge in edges:
        if edge.source_id not in node_ids or edge.target_id not in node_ids:
            dangling += 1
            continue
        key = (edge.source_id, edge.target_id, edge.type)
        if (first := best.setdefault(key, edge)) is not edge:
            duplicates += 1
            several.setdefault(key, [first]).append(edge)
    for key, links in several.items():
        if (stored := opened.get(key)) is not None and _said_by_each(stored) == [(link.confidence, link.metadata) for link in links]:
            best[key] = stored
            continue
        joined = sorted((call for link in links for call in each_call(link)), key=_by_place)
        kept = functools.reduce(lambda kept, edge: edge if outranks(edge, kept) else kept, sorted(joined, key=_by_pass))
        each = joined_places((at for e in joined for at in sure_places(e.confidence, places_of(e.metadata))), below=kept.confidence)
        more: dict[str, Any] = {"places": each} if each != places_of(kept.metadata) else {}  # it does not say all of them
        if lacking := {name for e in joined for name in e.metadata.get("lacks", "").split(", ") if name}:
            more["lacks"] = ", ".join(sorted(lacking))
        whole = replace(kept, metadata={**kept.metadata, **more})
        best[key] = replace(whole, metadata={**whole.metadata, "calls": _each_call(whole, joined)})
    return best, dangling, duplicates


#: What a stored link says of all the calls that it stands for, and none of them by itself.
_OF_ALL = ("places", "calls")


def _by_place(edge: Edge) -> tuple[int, int, float]:
    line, column, *_ = (*next(iter(places_of(edge.metadata)), (0,)), 0)
    return line or 0, column or 0, -(edge.confidence or 0.0)


def _by_pass(edge: Edge) -> tuple[bool, bool, bool]:
    """In the order in which a build finds them: what the file says, what is used on a value, what a call may run besides. Of what the file says
    a place that names the symbol goes first: one that reads a value made with it (``by_another``) says nothing of how the symbol is used."""
    return is_derived(edge), edge.metadata.get("resolution_tier") != USED_ON_VALUE, "by_another" in edge.metadata


def _each_call(kept: Edge, joined: list[Edge]) -> list[list[Any]]:
    """Each of the calls that *kept* stands for, in the order of the text: its confidence, what it says other than *kept*, and what it does
    not say."""
    said = {key: value for key, value in kept.metadata.items() if key not in _OF_ALL}
    out: list[list[Any]] = []
    for call in joined:
        own = {key: value for key, value in call.metadata.items() if key not in said or said[key] != value}
        lacks = [key for key in said if key not in call.metadata]
        out.append([call.confidence, own, lacks] if lacks else [call.confidence, own])
    return out


def _said_by_each(edge: Edge) -> list[tuple[float, dict[str, Any]]]:
    """The confidence and the metadata of each of the calls that *edge*, which has ``calls``, stands for."""
    said = {key: value for key, value in edge.metadata.items() if key not in _OF_ALL}
    return [
        (confidence, {key: value for key, value in said.items() if key not in lacks} | own)
        for confidence, own, *more in edge.metadata["calls"]
        for lacks in [more[0] if more else ()]
    ]


def each_call(edge: Edge) -> list[Edge]:
    """The calls that a stored link stands for, as they were before :func:`one_for_each_pair` joined them: for who asks what one of
    them says. Any other link is itself."""
    if edge.metadata.get("calls") is None:
        return [edge]
    return [Edge(edge.source_id, edge.target_id, edge.type, confidence, said) for confidence, said in _said_by_each(edge)]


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


_ByKind = tuple[list[Edge], int, dict[EdgeType, list[Edge]]]


@dataclass
class KnowledgeGraph:
    """In-memory accumulator for code knowledge graph nodes and edges.

    Single-threaded pipeline accumulator: writes during parsing, read-once at flush.
    No threading, locking, or index structures needed.
    """

    _nodes: dict[str, Node] = field(default_factory=dict)
    _edges: list[Edge] = field(default_factory=list)
    # What an incremental build must redo a file for: kept in the database beside the graph (:meth:`kept_for_updates`). File ->
    # the other files
    # - its imports were looked up in: a package's ``__init__.py`` (``from stock import Cart`` follows a re-export
    #   there), or a module whose own import binds the name (``from api import n``, api.py: ``from .sub import n``);
    # - whose declarations or imports typed its calls (an attribute's or a return's annotation, a base class).
    _import_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    _type_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    # File -> a digest of what its imports resolved to. Its edges cannot tell: storage keeps one per (file, target).
    _import_digests: dict[str, str] = field(default_factory=dict)
    # File -> what a type checker said of it, as two digests: what it declares, and where its names lead (pipeline.checker).
    _checked: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Whether a type of Python can be a value, by what the code uses on it (pipeline.used_values), and for which modules that is.
    _python_fits: tuple[str, dict[str, bool]] | None = None
    # The languages whose type checker was asked and gave no answer: the links of their code are those of our own rules alone.
    _unanswered: frozenset[str] = frozenset()
    # Language id -> what its phases want to find again at the next update: text, numbers, lists and mappings by text, theirs to choose.
    kept: dict[str, Any] = field(default_factory=dict)
    # No fields, for those are all stored. The links by kind, for ``get_edges``: of which list, how many of it are sorted in, and they.
    _by_kind = None
    # The stored links that stand for several calls, which :meth:`open_links` took apart.
    _opened = _NO_LINKS
    # What :meth:`normalize_for_storage` made of the links.
    _joined = None

    def __getstate__(self) -> dict[str, object]:
        return {name: held for name, held in vars(self).items() if name not in ("_by_kind", "_opened", "_joined")}

    def kept_for_updates(self) -> dict[str, Any]:
        """All that this object holds beside its symbols and links, as values that JSON knows, by the field's name."""
        read = {name: {path: sorted(of) for path, of in getattr(self, name).items()} for name in ("_import_sources", "_type_sources")}
        return {
            **read,
            "_import_digests": self._import_digests,
            "_checked": self._checked,
            "_python_fits": self._python_fits,
            "_unanswered": sorted(self._unanswered),
            "kept": self.kept,
        }

    @classmethod
    def as_stored(cls, nodes: dict[str, Node], edges: list[Edge], kept: dict[str, Any]) -> KnowledgeGraph:
        """The graph of these symbols and links, with what :meth:`kept_for_updates` gave."""
        imports, types = ({path: frozenset(of) for path, of in kept[name].items()} for name in ("_import_sources", "_type_sources"))
        return cls(
            nodes,
            edges,
            _import_sources=imports,
            _type_sources=types,
            _import_digests=kept["_import_digests"],
            _checked={path: (declares, leads) for path, (declares, leads) in kept["_checked"].items()},
            _python_fits=(kept["_python_fits"][0], kept["_python_fits"][1]) if kept["_python_fits"] is not None else None,
            _unanswered=frozenset(kept["_unanswered"]),
            kept=kept.get("kept", {}),  # none in a graph of the version before, which can still be compared
        )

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
        result = self._edges if edge_type is None else self._of_kind(edge_type)
        if source_id is not None:
            result = [e for e in result if e.source_id == source_id]
        return result

    def _of_kind(self, edge_type: EdgeType) -> list[Edge]:
        """The links of a kind, as a list of the caller's own. A pass over the graph asks for one kind after another, that for dead code 47
        times, and each question went through all links, a million in a large project. They are sorted by kind once, after that only
        what is added. Who takes links away puts another list in place of ``_edges``, also from outside this class: then it is done again.
        Another order in the same list has to be told (``_order``)."""
        kept: _ByKind | None = self._by_kind
        if kept is None or kept[0] is not self._edges or kept[1] > len(self._edges):
            kept = (self._edges, 0, {})
        of, done, by_kind = kept
        if done < len(of):
            for edge in islice(of, done, None):
                by_kind.setdefault(edge.type, []).append(edge)
            self._by_kind = (of, len(of), by_kind)
        return list(by_kind.get(edge_type, ()))

    def _order(self, key: Callable[[Edge], Any]) -> None:
        self._edges.sort(key=key)
        self._by_kind = self._joined = None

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

    def python_fits(self, modules: str) -> dict[str, bool]:
        """What ``keep_python_fits`` kept for these modules."""
        kept = self._python_fits
        return kept[1] if kept and kept[0] == modules else {}

    def keep_python_fits(self, modules: str, answers: dict[str, bool]) -> None:
        """Keep whether a type of one of ``modules`` can be a value, by what is used on it: an update need not import them again."""
        self._python_fits = modules, answers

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

    def files_reading(self, file_paths: set[str]) -> set[str]:
        """Files to redo when ``file_paths`` change: those whose imports were looked up there, and those whose calls
        were typed there or through the imports of a file redone."""
        imports = self.files_importing_through(file_paths)
        return imports | self.files_typed_by(file_paths | imports)

    def read_by(self) -> dict[str, set[str]]:
        """Each file with those that read it: that import, call or name something of it, whose imports were looked up there, or whose calls
        were typed there."""
        found: dict[str, set[str]] = {}
        for edge in self._edges:
            if edge.type in (EdgeType.IMPORTS, EdgeType.CALLS, EdgeType.REFERENCES, *ASIDE_EDGES):
                found.setdefault(edge.target_id.partition(":")[0], set()).add(edge.source_id.partition(":")[0])
        for kept in (self._import_sources, self._type_sources):
            for reader, sources in kept.items():
                for source in sources:
                    found.setdefault(source, set()).add(reader)
        return found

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
            joined = self._stored()
            # Storage keeps one edge per triple. Confidence and metadata cannot break any more ties.
            self._keep(dict(sorted(joined.links.items(), key=operator.itemgetter(0))), joined.ends)
            return
        self._order(lambda e: (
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
        Afterwards counts, `check` and the database describe the served graph.

        Returns:
            (dangling edges removed, duplicate edges removed, unreferenced externals removed)
        """
        done: _Joined | None = self._joined
        if done is None or done.of is not self._edges or not done.ends <= self._nodes.keys():
            done = _Joined([], {}, set())
        kept, dangling, duplicates = one_for_each_pair(islice(self._edges, len(done.links), None), self._nodes, self._opened, done.links)
        ends = done.ends.union(end for source, target, _ in islice(kept, len(done.links), None) for end in (source, target))
        self._keep(kept, ends)
        self._opened = _NO_LINKS
        externals = [nid for nid, n in self._nodes.items() if n.kind == NodeKind.EXTERNAL_MODULE and nid not in ends]
        for nid in externals:
            del self._nodes[nid]
        return dangling, duplicates, len(externals)

    def _keep(self, links: dict[Pair, Edge], ends: set[str]) -> None:
        self._edges = list(links.values())
        self._joined = _Joined(self._edges, links, ends)

    def _stored(self) -> _Joined:
        """What :meth:`normalize_for_storage` made, or the same made now where a stage has added or taken away since."""
        done: _Joined | None = self._joined
        if done is None or done.of is not self._edges or len(done.links) != len(self._edges) or not done.ends <= self._nodes.keys():
            links, dangling, _ = one_for_each_pair(self._edges, self._nodes)
            if dangling:
                logger.warning("Filtered %d dangling edges (unresolved/external targets)", dangling)
            return _Joined(self._edges, links, set())
        return done

    def stored_links(self) -> dict[Pair, Edge]:
        """The links that are stored, by source, target and type: both ends are there, and one for each (:func:`one_for_each_pair`)."""
        return self._stored().links

    def open_links(self) -> None:
        """Each call has a link of its own again, as before :meth:`normalize_for_storage`, which joins only those that are other ones by then."""
        self._opened = {(link.source_id, link.target_id, link.type): link for link in self._edges if "calls" in link.metadata}
        self._edges = [call for link in self._edges for call in each_call(link)]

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

    @classmethod
    def of_an_older_version(cls, path: Path) -> KnowledgeGraph:
        """The graph that versions before the store in SQLite kept in ``graph.pickle``, read as data: the file runs nothing."""
        with open(path, "rb") as f:
            try:
                stored: object = GraphReader(f).load()
            except (pickle.UnpicklingError, EOFError, ArithmeticError, AttributeError, ImportError, LookupError, TypeError, ValueError) as exc:
                raise UnreadableGraph(str(exc) or type(exc).__name__) from exc
        graph = cast("tuple[object, ...]", stored)[0] if isinstance(stored, tuple) and stored else None
        nodes, edges = (vars(graph).get(name) for name in ("_nodes", "_edges")) if isinstance(graph, cls) else (None, None)
        if not isinstance(nodes, dict) or not isinstance(edges, list):
            raise UnreadableGraph("it holds no graph")
        return cls(cast("dict[str, Node]", nodes), cast("list[Edge]", edges))


class UnreadableGraph(pickle.UnpicklingError):
    """A stored graph that is damaged, or none that code-intel wrote."""


class GraphReader(pickle.Unpickler):
    """Reads the graph of a review's cache, or of an older version, as data. A pickle can name any function and have it called, and the folder it lies in belongs to
    the repository, which can bring one of its own. Only the classes that a graph is made of are let in."""

    _ours = frozenset((cls.__module__, cls.__qualname__) for cls in (KnowledgeGraph, Node, Edge, NodeKind, EdgeType, SymbolTable))

    def find_class(self, module: str, name: str) -> type:
        if (module, name) not in self._ours:
            raise pickle.UnpicklingError(f"it names {module}.{name}, which is no part of a graph")
        return super().find_class(module, name)
