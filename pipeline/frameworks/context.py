"""What a framework plug-in reads: the graph, indexed once, plus cached sources and syntax trees.

Plug-ins never walk ``graph.get_edges`` per node (it is a linear scan); every index they need is built here once
per stage and shared by all plug-ins.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from functools import cached_property, partial
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.models import Node
from pipeline import repo_files
from pipeline.frameworks.pynotes import PyFile
from pipeline.languages.of_file import LANGUAGE, as_text_says
from pipeline.of_tests import FilesOfTests
from pipeline.parse_cache import cached_parse
from pipeline.py_fixtures import FIXTURE
from pipeline.source import read_source
from pipeline.ts_components import code_of

logger = logging.getLogger(__name__)

# Component / Hook: the TypeScript parser's kinds for React function components and hooks (a Next.js page's
# default export is a Component). Python graphs have neither, so their plug-ins see the same symbols as before.
#: File node metadata: what the readers of ``pynotes.py`` have found in the file, by the reader.
FRAMEWORK_NOTES = "framework_notes"

SYMBOL_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.METHOD, NodeKind.CONSTANT, NodeKind.COMPONENT,
                          NodeKind.HOOK})
_TS_PLAIN = (".ts", ".mts", ".cts")  # parsed with the TypeScript grammar; .tsx / .js / .jsx with TSX (JSX allowed)

# Extension -> language id, for languages whose plug-in may not be installed (a framework rule can still name them).
_EXT_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
    ".vue": "typescript",
    ".svelte": "typescript",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".rs": "rust",
    ".rb": "ruby",
    ".cs": "csharp",
    ".php": "php",
}


def language_for_path(path: str) -> str | None:
    # str.rfind, not PurePosixPath(path).suffix: called once per symbol per plug-in, and on Django the pathlib
    # version was 168k calls / 3.9 s of the alive stage (profiled). Same answer for every key of _EXT_LANG.
    dot = path.rfind(".")
    if dot <= path.rfind("/"):
        return None
    return _EXT_LANG.get(path[dot:])


def language_of_node(node: Node) -> str | None:
    """The language of a node's file: by its ending, or by the first line of a program without one."""
    return language_for_path(node.file_path) or (node.metadata or {}).get(LANGUAGE)


@dataclass
class FileCache:
    """What a build has read of its files, which no stage changes: its endpoint and alive stages share it (stage.py)."""

    sources: dict[str, bytes | None] = field(default_factory=dict)
    trees: dict[tuple[str, str], Any] = field(default_factory=dict)
    scans: dict[str, Mapping[str, object]] = field(default_factory=dict)  # plug-in id -> file -> what it found in the text


def _reader_name(read: Callable[[PyFile], object]) -> str:
    return f"{read.__module__}.{read.__qualname__}"


_T = TypeVar("_T")


class PreviousNotes:
    """Notes of the files about to be replaced. Never serve these as current answers in note()."""

    def __init__(self, graph: KnowledgeGraph, paths: Iterable[str]) -> None:
        ctx = FrameworkCtx(graph, [])
        self._notes = {path: ctx.noted(path).get(FRAMEWORK_NOTES, {}) for path in paths}

    def for_reader(self, read: Callable[[PyFile], _T]) -> dict[str, _T | None]:
        reader = _reader_name(read)
        return {path: notes.get(reader) for path, notes in self._notes.items()}


class FrameworkCtx:
    """One build's view for framework plug-ins.

    ``roots`` maps graph mounts to repository roots (``[("", repo)]`` for one repo; the legacy two-repo build
    adds ``("frontend/", fe_root)``).
    """

    def __init__(
        self,
        graph: KnowledgeGraph,
        roots: Sequence[tuple[str, Path]],
        config: Mapping[str, Any] | None = None,
        file_cache: FileCache | None = None,
        *,
        previous: PreviousNotes | None = None,
    ) -> None:
        self.graph = graph
        self.previous = previous
        self.roots = sorted(((m, Path(r)) for m, r in roots), key=lambda mr: len(mr[0]), reverse=True)
        self.config = config or {}
        # Everything derived from the graph below is per context.
        self.file_cache = file_cache if file_cache is not None else FileCache()
        self._sources, self._trees = self.file_cache.sources, self.file_cache.trees
        self._files_by_lang: dict[str, list[str]] = {}
        self._symbols_by_langs: dict[frozenset[str], list[Node]] = {}
        self._asked: dict[str, dict[str, Any]] = defaultdict(dict)  # file -> reader -> what it found

    # -- files ---------------------------------------------------------------------------------------------

    def _located(self, graph_path: str) -> tuple[Path, Path] | None:
        """The repository of a graph path and the file in it."""
        for mount, root in self.roots:
            if graph_path.startswith(mount):
                return root, root / graph_path[len(mount) :]
        return None

    def abs_path(self, graph_path: str) -> Path | None:
        found = self._located(graph_path)
        return found[1] if found is not None else None

    def has_project_file(self, graph_path: str) -> bool:
        """Whether the repository has this file, one that is no source code (``package.json``)."""
        found = self._located(graph_path)
        return found is not None and repo_files.is_file(*found)

    def project_file(self, graph_path: str) -> str | None:
        """Its text; None when the repository has none."""
        found = self._located(graph_path)
        return repo_files.read_text(*found) if found is not None and repo_files.is_file(*found) else None

    def source(self, graph_path: str) -> bytes | None:
        if graph_path not in self._sources:
            path = self.abs_path(graph_path)
            try:
                self._sources[graph_path] = read_source(path) if path is not None else None
            except OSError:
                self._sources[graph_path] = None
        return self._sources[graph_path]

    def tree(self, graph_path: str, language: str = "python"):
        """The tree-sitter tree of a file, or None (no source, no grammar, or a parse error at the root)."""
        key = (graph_path, language)
        if key not in self._trees:
            src = self.source(graph_path)
            # "<T>x" is a type assertion in .ts and a JSX element in .tsx: each file gets the grammar it is written in
            plain = language == "typescript" and as_text_says(graph_path, src or b"").endswith(_TS_PLAIN)
            if language == "typescript" and src is not None and (component := code_of(graph_path, src)) is not None:
                src, plain = component.source, component.language == "ts"
            parser = _parser("typescript-plain" if plain else language)
            tree = None
            if src is not None and parser is not None:
                tree = cached_parse(parser, src) if language == "typescript" else parser.parse(src)
            self._trees[key] = tree
        return self._trees[key]

    @cached_property
    def file_paths(self) -> list[str]:
        return sorted(n.file_path for n in self.graph.iter_nodes() if n.kind == NodeKind.FILE)

    def files(self, language: str) -> list[str]:
        """Graph paths of this language's files."""
        out = self._files_by_lang.get(language)
        if out is None:
            out = self._files_by_lang[language] = sorted(
                n.file_path for n in self.graph.iter_nodes() if n.kind == NodeKind.FILE and language_of_node(n) == language
            )
        return out

    @cached_property
    def _of_tests(self) -> FilesOfTests:
        return FilesOfTests(self.graph)

    def test(self, path: str) -> str:
        """The file, if it is a test's; "" for one of the application."""
        return path if path in self._of_tests.tests else ""

    def loaded_by_tests(self, path: str) -> str:
        """The file, if it is a test's or tests alone load it; "" for one of the application. For an app that code makes: what a framework finds
        by its place or name, a page of Next.js, URLs of Django, no file has to load."""
        return path if path in self._of_tests.loaded_by_tests_alone else self.test(path)

    def that_load(self, path: str) -> Set[str]:
        """The files that load a file, over any others between, and itself."""
        return self._of_tests.that_load(path)

    @staticmethod
    def language_of(path: str) -> str | None:
        return language_for_path(path)

    # -- symbols -------------------------------------------------------------------------------------------

    @cached_property
    def _symbols(self) -> list[Node]:
        return [n for n in self.graph.iter_nodes() if n.kind in SYMBOL_KINDS]

    def symbols(self) -> list[Node]:
        return self._symbols

    def symbols_in(self, languages: Iterable[str]) -> list[Node]:
        """Symbols in files of these languages (cached: every plug-in's alive() asks for its own)."""
        key = frozenset(languages)
        out = self._symbols_by_langs.get(key)
        if out is None:
            out = self._symbols_by_langs[key] = [n for n in self._symbols if language_of_node(n) in key]
        return out

    @cached_property
    def by_local(self) -> dict[tuple[str, str], Node]:
        """(file path, local name) -> symbol; the local name is the id's middle part (``Cls.method``)."""
        out: dict[tuple[str, str], Node] = {}
        for node in self._symbols:
            out.setdefault((node.file_path, local_name(node)), node)
        return out

    @cached_property
    def by_place(self) -> dict[tuple[str, int, int], Node]:
        """(file path, line, column) -> the function that is written there without a name of its own."""
        places = ((n, (n.metadata or {}).get("handed")) for n in self._symbols)
        return {(n.file_path, n.start_line, column): n for n, column in places if n.start_line and column is not None}

    def symbol(self, file_path: str, local: str, kinds: Iterable[NodeKind] | None = None) -> Node | None:
        node = self.by_local.get((file_path, local))
        if node is not None and kinds is not None and node.kind not in set(kinds):
            return None
        return node

    @cached_property
    def _children(self) -> dict[str, list[Node]]:
        out: dict[str, list[Node]] = defaultdict(list)
        for edge in self.graph.iter_edges():
            if edge.type == EdgeType.DEFINES:
                child = self.graph.get_node(edge.target_id)
                if child is not None and child.kind in SYMBOL_KINDS:
                    out[edge.source_id].append(child)
        return out

    @cached_property
    def _children_by_local(self) -> dict[tuple[str, str], list[Node]]:
        """(file, parent local name) -> symbols one level below it (``Cls.m`` under ``Cls``), in by_local order."""
        out: dict[tuple[str, str], list[Node]] = defaultdict(list)
        for (fp, loc), node in self.by_local.items():
            parent, dot, _ = loc.rpartition(".")
            if dot:
                out[(fp, parent)].append(node)
        return out

    def members_at(self, file: str, local: str) -> list[Node]:
        """Immediate members even when the object holding them has no symbol of its own."""
        return list(self._children_by_local.get((file, local), ()))

    def members(self, cls: Node) -> list[Node]:
        """Methods and inner classes a class defines (by DEFINES edge, else by local-name prefix).

        The prefix fallback is an index lookup: scanning by_local per class was 10.4 s of Django's alive stage.
        """
        found = self._children.get(cls.id)
        if found:
            return found
        return self.members_at(cls.file_path, local_name(cls))

    @cached_property
    def _classes_by_name(self) -> dict[str, list[Node]]:
        out: dict[str, list[Node]] = defaultdict(list)
        for node in self._symbols:
            if node.kind == NodeKind.CLASS:
                out[node.name.rsplit(".", 1)[-1]].append(node)
        return out

    def base_refs(self, cls: Node) -> list[tuple[str, str]]:
        """(simple name, as written) of a class's declared bases (``models.Model`` -> ("Model", "models.Model"))."""
        out = []
        for base in (cls.metadata or {}).get("base_classes") or ():
            written = str(base).split("[", 1)[0].split("(", 1)[0].strip()
            name = written.rsplit(".", 1)[-1]
            if name and name.isidentifier():
                out.append((name, written))
        return out

    def base_names(self, cls: Node) -> list[str]:
        """Simple names of a class's declared bases (``models.Model`` -> ``Model``, ``Generic[T]`` -> ``Generic``)."""
        return [name for name, _ in self.base_refs(cls)]

    @cached_property
    def _extends(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = defaultdict(list)
        for edge in self.graph.iter_edges():
            if edge.type in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS):
                out[edge.source_id].append(edge.target_id)
        return out

    def calls_to(self, node_id: str) -> dict[str, set[int]]:
        """The lines of each file with a call of a function, by its links."""
        return self._calls.get(node_id, {})

    def fixtures_of(self, node_id: str) -> list[Node]:
        """The fixtures that pytest runs for a test or for a fixture."""
        return self._fixtures.get(node_id, [])

    @cached_property
    def _fixtures(self) -> dict[str, list[Node]]:
        out: dict[str, list[Node]] = defaultdict(list)
        for edge in self.graph.get_edges(EdgeType.CALLS):
            if (edge.metadata or {}).get("resolution_tier") == FIXTURE and (node := self.graph.get_node(edge.target_id)) is not None:
                out[edge.source_id].append(node)
        return out

    @cached_property
    def _calls(self) -> dict[str, dict[str, set[int]]]:
        out: dict[str, dict[str, set[int]]] = defaultdict(dict)
        for edge in self.graph.get_edges(EdgeType.CALLS):
            if (node := self.graph.get_node(edge.source_id)) is not None:
                out[edge.target_id].setdefault(node.file_path, set()).update(place[0] for place in places_of(edge.metadata))
        return out

    def _in_repo_bases(self, cls: Node, name: str, written: str) -> list[Node]:
        """The in-repo classes a declared base names: by the heritage edge when there is one, else by name."""
        targets = self._extends.get(cls.id, ())
        found = []
        external_target = False
        for tid in targets:
            node = self.graph.get_node(tid)
            if node is None:
                continue
            if node.kind == NodeKind.CLASS and node.name.rsplit(".", 1)[-1] == name:
                found.append(node)
            elif node.kind == NodeKind.EXTERNAL_MODULE:
                external_target = True
        if found:
            return found
        if "." in written and external_target:  # ``models.Model`` through an imported external package
            return []
        return [c for c in self._classes_by_name.get(name, ()) if c.id != cls.id]

    def ancestry(self, cls: Node) -> set[str]:
        """Every framework (out-of-repo) base name a class derives from, through its in-repo bases.

        A base that names an in-repo class is followed, not counted: a repository's own ``BaseCommand`` is not
        Django's. Matching by simple name alone marked 6 click 8.1.8 classes "django: management command".
        Each class the walk reaches is read once, so shared mixins (diamonds) cost the hierarchy's size, not its
        number of paths, and a cycle ends; a class already answered lends its answer.
        """
        memo: dict[str, set[str]] = self.__dict__.setdefault("_ancestry_memo", {})
        if cls.id not in memo:
            memo[cls.id] = self._framework_bases(cls, memo)
        return memo[cls.id]

    def _framework_bases(self, cls: Node, memo: Mapping[str, set[str]]) -> set[str]:
        """The out-of-repo base names of every class reachable from ``cls`` through in-repo bases."""
        out: set[str] = set()
        seen, todo = {cls.id}, [cls]
        while todo:
            node = todo.pop()
            for name, written in self.base_refs(node):
                parents = self._in_repo_bases(node, name, written)
                if not parents:
                    out.add(name)
                for parent in parents:
                    if parent.id in memo:
                        out |= memo[parent.id]
                    elif parent.id not in seen:
                        seen.add(parent.id)
                        todo.append(parent)
        return out

    def classes_deriving(self, bases: Iterable[str], languages: Iterable[str] | None = None) -> Iterator[tuple[Node, str]]:
        """(class, matched base) for each class whose ancestry holds one of ``bases`` (first in order)."""
        wanted = list(bases)
        langs = set(languages) if languages is not None else None
        for node in self._symbols:
            if node.kind != NodeKind.CLASS:
                continue
            if langs is not None and language_of_node(node) not in langs:
                continue
            anc = self.ancestry(node)
            if not anc:
                continue
            for base in wanted:
                if base in anc:
                    yield node, base
                    break

    @cached_property
    def _external_modules(self) -> set[str]:
        return {n.name.split("/", 1)[0].split(".", 1)[0] for n in self.graph.iter_nodes() if n.kind == NodeKind.EXTERNAL_MODULE}

    def uses_package(self, package: str) -> bool:
        """An external import of the package anywhere, or the package's own source in the build."""
        if package in self._external_modules:
            return True
        return any(
            p in (f"{package}/__init__.py", f"src/{package}/__init__.py", f"{package}.py")
            for p in self._py_modules.get(package, ())
        )

    # -- TypeScript / JavaScript modules -------------------------------------------------------------------

    @cached_property
    def _ts_imports(self) -> dict[tuple[str, str], str]:
        """(importing file, specifier as written) -> imported file, from the TS import resolver's IMPORTS edges."""
        out: dict[tuple[str, str], str] = {}
        for edge in self.graph.iter_edges():
            if edge.type != EdgeType.IMPORTS:
                continue
            spec = (edge.metadata or {}).get("source_specifier")
            if not spec:
                continue
            src, dst = self.graph.get_node(edge.source_id), self.graph.get_node(edge.target_id)
            if src is not None and dst is not None and dst.kind == NodeKind.FILE:
                out.setdefault((src.file_path, spec), dst.file_path)
        return out

    def ts_module_file(self, specifier: str, near: str) -> str | None:
        """The graph path a TS/JS import or ``require`` specifier in *near* names, or None (a package, unresolved).

        The import resolver's answer when it recorded one (tsconfig paths, workspaces); else a relative specifier
        tried with the usual extensions and ``index`` files, as Node and bundlers do.
        """
        hit = self._ts_imports.get((near, specifier))
        if hit is not None:
            return hit
        if not specifier.startswith("."):
            return None
        base = PurePosixPath(near).parent
        for part in PurePosixPath(specifier).parts:
            base = base.parent if part == ".." else base if part == "." else base / part
        stem = str(base)
        known = self._file_set
        if stem in known:
            return stem
        for suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"):
            for cand in (stem + suffix, f"{stem}/index{suffix}" if stem != "." else f"index{suffix}"):
                if cand in known:
                    return cand
        if stem.endswith((".js", ".mjs", ".cjs")):  # "./orders.js" written for a .ts source (NodeNext)
            for suffix in (".ts", ".mts", ".cts", ".tsx"):
                cand = stem.rsplit(".", 1)[0] + suffix
                if cand in known:
                    return cand
        return None

    def noted(self, graph_path: str) -> Mapping[str, Any]:
        """What the parser has noted about a file: its ``imports``, and the names that it reads (``name_reads``)."""
        node = self.graph.get_node(f"{graph_path}:{PurePosixPath(graph_path).name}:File")
        return (node.metadata or {}) if node is not None else {}

    def note(self, graph_path: str, read: Callable[[PyFile], Any]) -> Any:
        """What a reader of ``pynotes.py`` finds in a Python file: taken from the File node, where the last build has noted it and
        the file is as it was (a changed file has a new node), else read now. It is kept under the reader's module and name, as a plug-in from
        outside may have a reader of the same name."""
        asked, reader = self._asked[graph_path], _reader_name(read)
        if reader not in asked:
            metadata = self.noted(graph_path)
            kept = metadata.get(FRAMEWORK_NOTES, {})
            if reader in kept:
                asked[reader] = kept[reader]
            else:
                tree = partial(self.tree, graph_path, "python")
                asked[reader] = read(
                    PyFile(
                        graph_path,
                        self.source(graph_path) or b"",
                        lambda: t.root_node if (t := tree()) else None,
                        metadata.get("py_imports", ()),
                    )
                )
        return asked[reader]

    def replace_notes(self, path: str, reader: str) -> tuple[Mapping[str, str], dict[str, str]]:
        """Replay only the variants requested this build. A removed installer can leave its target file unchanged."""
        kept = self.noted(path).get(FRAMEWORK_NOTES)
        old = kept.get(reader) if isinstance(kept, dict) else None
        current: dict[str, str] = {}
        self._asked[path][reader] = current
        return old if isinstance(old, dict) else {}, current

    def discard_unread_notes(self, read: Callable[[PyFile], object]) -> bool:
        """Drop this reader's notes for failed reads, including failures while resolving a previously noted file."""
        reader = _reader_name(read)
        dropped = False
        for path, source in self._sources.items():
            if source is None and reader in self._asked.get(path, {}):
                del self._asked[path][reader]
                dropped = True
        return dropped

    def keep_notes(self) -> None:
        """Note what was asked with each File node, and nothing else: so an update leaves what a build from nothing does."""
        for node in self.graph.iter_nodes():
            if node.kind == NodeKind.FILE and (node.file_path in self._asked or FRAMEWORK_NOTES in (node.metadata or {})):
                notes = {k: v for k, v in (node.metadata or {}).items() if k != FRAMEWORK_NOTES}
                asked = self._asked.get(node.file_path)
                node.metadata = notes | ({FRAMEWORK_NOTES: dict(sorted(asked.items()))} if asked else {})

    @cached_property
    def _file_set(self) -> frozenset[str]:
        return frozenset(self.file_paths)

    def ts_package_of(self, specifier: str, near: str) -> str | None:
        """The npm package an import specifier names: the bare name (``express``, ``@koa/router`` from
        ``@koa/router/lib/x``), or, for a relative specifier, the ``name`` in the ``package.json`` nearest above the
        file it resolves to (a package's own examples import it by path: ``require("../..")``)."""
        if not specifier.startswith("."):
            parts = specifier.split("/")
            return "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
        target = self.ts_module_file(specifier, near)
        if target is None:
            return None
        found = self._nearest_package(target)
        return found[1] if found is not None else None

    def _nearest_package(self, graph_path: str) -> tuple[str, str] | None:
        """(graph directory, package name) of the nearest named ``package.json`` above a file."""
        cache = self.__dict__.setdefault("_pkg_names", {})
        d = PurePosixPath(graph_path).parent
        while True:
            key = str(d)
            if key not in cache:
                cache[key] = _package_name(self, f"{key}/package.json" if key != "." else "package.json")
            if cache[key] is not None:
                return key, cache[key]
            if key in (".", "") or d.parent == d:
                return None
            d = d.parent

    # -- Python modules ------------------------------------------------------------------------------------

    @cached_property
    def _py_modules(self) -> dict[str, list[str]]:
        """Dotted module name (every suffix of the path, so ``src/`` layouts resolve) -> graph paths."""
        out: dict[str, list[str]] = defaultdict(list)
        for path in self.file_paths:
            if not path.endswith(".py"):
                continue
            parts = list(PurePosixPath(path).with_suffix("").parts)
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            for i in range(len(parts)):
                out[".".join(parts[i:])].append(path)
        return out

    def py_module_file(self, dotted: str, near: str | None = None) -> str | None:
        """The graph path of a Python module; among several candidates the one sharing most of *near*'s path."""
        cands = self._py_modules.get(dotted)
        if not cands:
            return None
        if len(cands) == 1 or near is None:
            return cands[0]
        near_parts = PurePosixPath(near).parts

        def shared(p: str) -> tuple[int, int]:
            parts = PurePosixPath(p).parts
            n = 0
            for a, b in zip(parts, near_parts):
                if a != b:
                    break
                n += 1
            return (n, -len(parts))

        return max(cands, key=shared)

    @staticmethod
    def py_package_of(graph_path: str) -> list[str]:
        """The package parts a file lives in (for relative imports)."""
        parts = list(PurePosixPath(graph_path).parent.parts)
        return parts

    def py_resolve_relative(self, from_file: str, level: int, module: str) -> str:
        """``from ..x import y`` inside *from_file* -> the dotted module path (graph-path based)."""
        pkg = self.py_package_of(from_file)
        if level > 1:
            pkg = pkg[: len(pkg) - (level - 1)] if level - 1 <= len(pkg) else []
        return ".".join([*pkg, *([module] if module else [])])


def _package_name(ctx: FrameworkCtx, graph_path: str) -> str | None:
    import json

    try:
        name = json.loads(ctx.project_file(graph_path) or "{}").get("name")
    except (OSError, ValueError, AttributeError):
        return None
    return name if isinstance(name, str) else None


def local_name(node: Node) -> str:
    """The middle part of a symbol id ``<file>:<local>:<Kind>``."""
    head, _, _kind = node.id.rpartition(":")
    prefix = node.file_path + ":"
    return head[len(prefix) :] if head.startswith(prefix) else node.name


_PARSERS: dict[str, Any] = {}


def _parser(language: str):
    if language in _PARSERS:
        return _PARSERS[language]
    parser = None
    module = {
        "python": ("tree_sitter_python", "language"),
        "typescript": ("tree_sitter_typescript", "language_tsx"),
        "typescript-plain": ("tree_sitter_typescript", "language_typescript"),
        "go": ("tree_sitter_go", "language"),
    }.get(language)
    if module is not None:
        try:
            import importlib

            from tree_sitter import Language, Parser

            mod = importlib.import_module(module[0])
            parser = Parser(Language(getattr(mod, module[1])()))
        except Exception as exc:  # grammar missing: plug-ins for this language skip their files
            logger.info("framework stage: no %s grammar (%s); its files are skipped", language, exc)
    _PARSERS[language] = parser
    return parser
