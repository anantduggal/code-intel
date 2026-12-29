"""Several repositories in one graph: each repository's own graph moves under its mount and joins the others.

A repository is built alone, with its paths inside it (TS/JS at its real paths: ``pipeline.ts_real_paths``). Merging
moves every graph path to ``<mount><path inside the repository>``. Ids that carry a path (``path:name:Kind``,
``apicall:...:path:line:column``) move with it. Scheme ids (``endpoint:``, ``<external>:``) stay as they are, so the same one
in two repositories is one node, stamped ``shared``: that node is the link between repositories.

The same move takes TS/JS that the TS stages built under ``frontend/`` to its real paths (``ts_under_frontend``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from code_intel.constants import LOADED_BY_TESTS, EdgeType, NodeKind
from code_intel.dispatch import DISPATCHES
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

FRONTEND = "frontend"  # where the TS stages build TS/JS
SHARED = "shared"  # metadata.repo of a node that several repositories have
ID_LISTS = ("dead_code_refs",)  # metadata keys that name other nodes by id (decision 0060): they move with those nodes
ID_KEYS = ("nested_in", "said_with", DISPATCHES)  # the same, for one node


@dataclass
class RepoGraph:
    """One repository's graph, built on its own, with the paths inside the repository."""

    name: str
    mount: str  # "" (the workspace root) or a folder path ending in "/"
    graph: KnowledgeGraph
    symtab: SymbolTable
    ts_under_frontend: bool = False  # its graph is TS/JS the TS stages built under frontend/, which the mount replaces


class WorkspaceGraph:
    """The merged graph of several repositories, and which repository each of its nodes came from."""

    def __init__(self, *, stamp_repo: bool = True) -> None:
        self.graph = KnowledgeGraph()
        self._stamp_repo = stamp_repo  # False joins the parts of one repository: no node gets a repository name
        self.symtab = SymbolTable()
        self._owner: dict[str, str] = {}
        self._contains: set[tuple[str, str]] = set()  # CONTAINS edges added so far, as (folder id, child id)

    def add(self, repo: RepoGraph) -> None:
        """Move ``repo`` under its mount and merge it in, stamping ``metadata.repo`` with its name.

        Mounts never overlap (``Workspace.validate``), so an id another repository already added is a scheme id both
        have; it stays one node, stamped ``shared``. An id the same repository added twice is one file that two
        plug-in walks both emitted (a folder); the first copy stays."""
        move = _Move(repo.mount, fold_frontend=repo.ts_under_frontend)
        moved = [node for node in map(move.node, list(repo.graph.iter_nodes())) if node is not None]
        # every id has moved now, so a use may name a node declared after it
        added = [node.id for node in moved if self._claim(move.uses(node), repo.name)]
        self._add_edges(repo.graph, move)
        self._add_mount_folders(repo)
        self._hang_top_level_under_mount(repo.mount, added)
        # a symbol follows its node to the mount, or is dropped with it
        for node in repo.symtab.definitions():
            kept = self.graph.get_node(move.ids.get(node.id, ""))
            if kept is not None:
                self.symtab.add(kept)

    def _claim(self, node: Node, repo: str) -> bool:
        """Add ``node`` for ``repo`` and say True, or say False for an id the graph already has."""
        prior = self._owner.get(node.id)
        if prior is None:
            self._owner[node.id] = repo
            self.graph.add_node(replace(node, metadata={**(node.metadata or {}), "repo": repo}) if self._stamp_repo else node)
            return True
        if prior != repo:
            self._owner[node.id] = SHARED
            kept = self.graph.get_node(node.id)
            before, tests = ((one.metadata or {}).get(LOADED_BY_TESTS) if one is not None else None for one in (kept, node))
            if kept is not None and before and tests:
                kept.metadata = {**(kept.metadata or {}), LOADED_BY_TESTS: sorted({*before, *tests})}
            elif before:  # tests alone load what serves it in the repositories before, and the application does in this one
                kept = replace(node)
                self.graph.add_node(kept)
            if kept is not None:
                kept.metadata = {**(kept.metadata or {}), "repo": SHARED}
        return False

    def _add_edges(self, part: KnowledgeGraph, move: _Move) -> None:
        for edge in part.iter_edges():
            ends = move.edge(edge)
            if ends is None or (edge.type == EdgeType.CONTAINS and ends in self._contains):
                continue  # one folder edge that two plug-in walks both emitted is one edge
            if edge.type == EdgeType.CONTAINS:
                self._contains.add(ends)
            self.graph.add_edge(replace(edge, source_id=ends[0], target_id=ends[1], metadata=dict(move.tests(edge.metadata) or {})))

    def _add_mount_folders(self, repo: RepoGraph) -> None:
        """Folders for the mount itself (``a`` and ``a/b`` for ``a/b/``), so nested paths keep a CONTAINS parent. A
        folder that holds two repositories' mounts (``svc`` for ``svc/a/`` and ``svc/b/``) is one node, shared."""
        for path, parent in mount_folders(repo.mount):
            folder = folder_id(path)
            self._claim(Node(id=folder, name=PurePosixPath(path).name, kind=NodeKind.FOLDER, file_path=path), repo.name)
            if parent:
                self._contain(folder_id(parent), folder)

    def _hang_top_level_under_mount(self, mount: str, added: list[str]) -> None:
        """The repository's top-level files and folders get the mount folder as their CONTAINS parent."""
        top = mount.rstrip("/")
        if not top:
            return
        has_parent = {child for _folder, child in self._contains}
        for node_id in added:
            node = self.graph.get_node(node_id)
            if node is not None and node_id not in has_parent and _is_top_level(node, top):
                self._contain(folder_id(top), node_id)

    def _contain(self, folder: str, child: str) -> None:
        if (folder, child) not in self._contains:
            self._contains.add((folder, child))
            self.graph.add_edge(Edge(source_id=folder, target_id=child, type=EdgeType.CONTAINS))


def movable_path(path: str) -> bool:
    """Whether a path belongs to a repository mount. External names stay outside it."""
    return bool(path) and not path.startswith("<")


class _Move:
    """Graph paths and node ids of one repository, from its own layout to its mount."""

    def __init__(self, mount: str, fold_frontend: bool) -> None:
        self.mount = mount
        self.fold_frontend = fold_frontend  # the repository's TS/JS sits under frontend/, which the mount replaces
        self.ids: dict[str, str] = {}  # old id -> new id, for every node moved or kept
        self.dropped: set[str] = set()  # ids with no node at the mount (the TS root folder at the root mount)

    def path(self, path: str) -> str:
        if not movable_path(path):
            return path
        if self.fold_frontend and (path == FRONTEND or path.startswith(FRONTEND + "/")):
            path = path[len(FRONTEND) + 1 :]
            if not path:
                return self.mount.rstrip("/")
        return self.mount + path

    def node(self, node: Node) -> Node | None:
        """``node`` at the mount, or None for the TS walk's root folder, which is the repository itself."""
        old = node.file_path or ""
        new = self.path(old)
        if self.fold_frontend and old == FRONTEND and node.kind == NodeKind.FOLDER:
            self._fold_ts_root(node.id, new)
            return None
        if new == old:
            self.ids[node.id] = node.id
            return node if LOADED_BY_TESTS not in (node.metadata or {}) else replace(node, metadata=self.tests(node.metadata))
        if node.kind == NodeKind.FOLDER:
            node_id, name = folder_id(new), PurePosixPath(new).name
        else:
            node_id, name = _moved_id(node, old, new), node.name
        self.ids[node.id] = node_id
        return replace(
            node,
            id=node_id,
            name=name,
            file_path=new,
            qualified_name=_reprefix(node.qualified_name, old, new),
            metadata=self._metadata(node),
        )

    def uses(self, node: Node) -> Node:
        """``node`` with the ids its metadata names (``ID_LISTS``, ``ID_KEYS``) moved too; a use of a node with no place at the mount
        (the TS root folder) goes."""
        metadata = node.metadata or {}
        lists = {key: refs for key in ID_LISTS if (refs := metadata.get(key))}
        keys = (*ID_KEYS, "owner") if node.kind == NodeKind.FIELD else ID_KEYS  # in Rust's functions ``owner`` is a name
        single = {key: self._end(ref) for key in keys if (ref := metadata.get(key))}
        if not lists and not single:
            return node
        moved = {key: [end for ref in refs if (end := self._end(ref)) is not None] for key, refs in lists.items()}
        return replace(node, metadata={**metadata, **moved, **single})

    def _metadata(self, node: Node) -> dict | None:
        """TS/JS leaving ``frontend/`` leaves behind the side that layout marked it with (``repo: fe``): at its real
        paths it is the repository's own, like every other language."""
        metadata = self.tests(node.metadata)
        if not self.fold_frontend or not metadata or "repo" not in metadata:
            return metadata
        return {key: value for key, value in metadata.items() if key != "repo"} or None  # none, as dead code leaves it

    def tests(self, metadata: dict | None) -> dict | None:
        """The files that serve a route where tests alone load them, at the mount."""
        if not metadata or LOADED_BY_TESTS not in metadata:
            return metadata
        return {**metadata, LOADED_BY_TESTS: [self.path(file) for file in metadata[LOADED_BY_TESTS]]}

    def edge(self, edge: Edge) -> tuple[str, str] | None:
        """The moved (source, target), or None when an end has no node or the move folded two nodes into one.

        A self-edge the repository already had (recursion) stays."""
        src, tgt = self._end(edge.source_id), self._end(edge.target_id)
        if src is None or tgt is None or (src == tgt and edge.source_id != edge.target_id):
            return None
        return src, tgt

    def _end(self, node_id: str) -> str | None:
        return None if node_id in self.dropped else self.ids.get(node_id, node_id)

    def _fold_ts_root(self, node_id: str, new: str) -> None:
        if new:
            self.ids[node_id] = folder_id(new)
        else:
            self.dropped.add(node_id)


def stamp_derived(graph: KnowledgeGraph) -> None:
    """Nodes the whole-graph stages add (communities, processes) take the repository of the nodes they link, or
    ``shared`` when those come from several: the merge stamped every other node already."""
    derived = {node.id: node for node in graph.iter_nodes() if not _repo_of(node)}
    owners = _repos_linked(graph, derived.keys())
    for node_id, node in derived.items():
        repos = owners.get(node_id, set())
        node.metadata = {**(node.metadata or {}), "repo": repos.pop() if len(repos) == 1 else SHARED}


def _repos_linked(graph: KnowledgeGraph, ids: Collection[str]) -> dict[str, set[str]]:
    """For each of ``ids``, the repositories of the nodes its edges reach, either way."""
    linked: dict[str, set[str]] = defaultdict(set)
    for edge in graph.iter_edges():
        for end, other in ((edge.source_id, edge.target_id), (edge.target_id, edge.source_id)):
            repo = _repo_of(graph.get_node(other)) if end in ids else None
            if repo:
                linked[end].add(repo)
    return linked


def _repo_of(node: Node | None) -> str | None:
    return (node.metadata or {}).get("repo") if node is not None else None


def mount_folders(mount: str) -> list[tuple[str, str]]:
    """``a/b/`` -> [("a", ""), ("a/b", "a")]: (folder path, parent folder path) for each folder of the mount."""
    parts = [p for p in mount.split("/") if p]
    return [("/".join(parts[: i + 1]), "/".join(parts[:i])) for i in range(len(parts))]


def folder_id(path: str) -> str:
    """The id a Folder node at graph path ``path`` has in every build."""
    return f"{path}:{PurePosixPath(path).name}:{NodeKind.FOLDER}"


def _moved_id(node: Node, old: str, new: str) -> str:
    """``node``'s id with its path moved, if it has one. An APICall id holds the path inside the repository, without
    the ``frontend/`` its file_path has (``apicall:GET:/orders:src/api.ts:12:3``); scheme ids hold none."""
    before = old.removeprefix(FRONTEND + "/") if node.kind == NodeKind.API_CALL else old
    return node.id.replace(before, new, 1) if before in node.id else node.id


def _is_top_level(node: Node, top: str) -> bool:
    return node.kind in (NodeKind.FILE, NodeKind.FOLDER) and PurePosixPath(node.file_path).parent.as_posix() == top


def _reprefix(qualified_name: str | None, old: str, new: str) -> str | None:
    if old and qualified_name and qualified_name.startswith(old):
        return new + qualified_name[len(old) :]
    return qualified_name
