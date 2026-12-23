"""Precise mode: lay a SCIP index's call edges over the tree-sitter graph, site by site.

A SCIP index (scip-python, scip-java, scip-typescript, rust-analyzer ...) records, for every identifier, the symbol a
compiler or type checker resolved it to. Where the index resolves a call site, its answer wins; everywhere else the
plug-in's edges stay. Never a replacement:
- an index made in an incomplete environment silently loses edges. click indexed without ``src/`` on the path gave
  484 call edges, against 1,720 with it;
- even a complete index misses some sites the plug-in links. Of the receiver edges humans labelled correct, scip-python
  found 9 of rich's 13, where the plug-in found 12.

Per call of the index (caller, line and column of the called name):
- **confirmed**: the plug-in already has that edge. It becomes tier ``scip``, confidence 1.0, and keeps the tier the
  plug-in gave it in ``tree_sitter_tier``.
- **added**: the plug-in has no such edge, so one is written with tier ``scip``.
- **replaced**: the plug-in linked a call of the same name at that site to another target by inference (a receiver's
  type, ``receiver_method``), and the index says otherwise. That plug-in edge is removed.
- **kept** (Python files): the plug-in bound that name through the file's own imports and definitions
  (``same_file``, ``import_resolved``), and the index disagrees. The plug-in's edge stays: these are the names bound twice (a
  conditional import, an import shadowed by a later ``def``), where scip-python follows the first binding and Python
  the last. On the PyCG micro-benchmark that rule decided 2 sites, and the plug-in was right on both.

Java (decision 0056): a constructor (``<init>``) maps to the constructor node the graph names after its class; a
call in a constant's initializer belongs to the constant; a type's occurrence is never a call.

Callers follow the plug-ins' convention: a call belongs to the innermost function or class around it that is a graph
node, else to the file. "Around it" draws on the index's definition ranges and the graph's spans both.

An index document counts only if its path is a file of the graph (paths are relative to the repository root, where
the indexer runs), and only if the file has not changed since: every definition the document records must still name
its symbol on its line. A stale document is skipped whole, so its plug-in edges stay. ``OverlayStats`` reports which
files of the index's languages it covers, and which were stale, so a partial or old index is visible.

How languages differ is data, in ``_LANGUAGES``; the phases are the same for all: the graph's symbols
(``_GraphSymbols``), the index's documents that still match the source (``_fresh_sources``), its definitions mapped to
graph nodes (``_IndexDefinitions``), its call sites (``_call_sites``), and the merge (``_Merge``).
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import unquote, urlparse

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.scip.decode import (
    Document,
    Occurrence,
    ScipIndex,
    descriptor_class,
    descriptor_name,
    is_local,
    load_index,
)

TIER = "scip"
_SYMBOL_KINDS = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS)
# the token after a callee name that makes the occurrence a call: `f(`, `f<T>(` (Java, TS), `f::<T>(` (Rust)
_CALL_AFTER = re.compile(r"\s*(?:(?:::)?\s*<[^;{}()]*>\s*)?\(")
_DECORATOR_BEFORE = re.compile(r"@\s*[\w.]*$")
# a name right after `def`/`class` is being (re)defined, even when the indexer records it as a reference
_DEF_BEFORE = re.compile(r"\b(?:def|class|function|fn)\s+$")
# tiers where the plug-in bound a bare name through the file's own scope (its imports and definitions, the last binding
# winning as at run time); see `_Language.names_rebind`
_BOUND_TIERS = frozenset({"same_file", "import_resolved"})
# a name as source spells it (`<init>` and other synthetic names are not)
_WORD = re.compile(r"[A-Za-z_$][\w$]*")
# what may precede a type's occurrence that is a call: anything (Python's `Cart()`), or `new` (TS's `new api.Cart()`)
_ANYWHERE = re.compile("")
_AFTER_NEW = re.compile(r"\bnew\s+(?:[\w$]+\s*\.\s*)*$")
# a new edge's `caller_scope`, as the plug-ins write it for calls outside any function
_CALLER_SCOPE = {NodeKind.FILE: "module", NodeKind.CLASS: "class_body"}


@dataclass(frozen=True)
class _Constructors:
    """How an indexer names a constructor (a method of its class), and what the graph makes of one."""

    name: str  # the indexer's name: `<init>` (scip-java), `<constructor>` (scip-typescript)
    # the graph's name for a constructor node: the class's own (Java, so overloads map by position) or a fixed one
    graph_name: str | None = None
    # `new T()` reaches T's class node, as Python's `T()` does (TS), rather than T's constructor node (Java)
    calls_reach_class: bool = False
    # the indexer defines constructors no source declares (`<init>` at the class's own name): counted apart, not as
    # unmapped callees
    implicit: bool = False

    def is_constructor(self, symbol: str) -> bool:
        """Does ``symbol`` name a constructor (``Cart#`<init>`().``)?"""
        return descriptor_name(symbol) == self.name

    def class_of(self, symbol: str) -> str:
        """The class symbol a constructor symbol belongs to (``Cart#`<init>`().`` -> ``Cart#``)."""
        return symbol[: symbol.rindex(f"`{self.name}`")]


@dataclass(frozen=True)
class _Language:
    """How one language's plug-in and indexer write calls: the overlay's only per-language knowledge."""

    # graph files an index document of this language is expected to cover (the coverage report)
    covers: tuple[str, ...] = ()
    # node kinds a call can come from and go to besides functions, methods and classes (TS: components and hooks)
    symbols: tuple[NodeKind, ...] = ()
    # the index definitions (by SCIP descriptor) that can be graph symbols: functions, methods and types, and in TS
    # terms, since `const total = (cart) => ...` is the plug-in's Function `total`
    defines: tuple[str, ...] = ("method", "type")
    # the edge types the plug-in writes for a call: TS's links a JSX tag with RENDERS and a hook with USES_HOOK
    call_edges: tuple[EdgeType, ...] = (EdgeType.CALLS,)
    # the plug-in writes one edge per (caller, callee), at its first call, as TS's does across its call edge types. Such
    # an edge stands for every call of its pair (`_Merge`)
    one_edge_per_pair: bool = False
    constructors: _Constructors | None = None
    # `@name` applies a callable; Java and Kotlin annotations are not calls
    decorators_call: bool = False
    # a name can be bound twice in a file (a conditional import, an import shadowed by a later `def`): the plug-in
    # follows the last binding, as Python runs, and scip-python the first, so a plug-in edge bound in the file's own
    # scope (`_BOUND_TIERS`) stands against the index. Not in Java: names are not rebound, and scip-java is javac,
    # whose overload choice is the answer (test_in_java_the_index_settles_overloads)
    names_rebind: bool = False
    # a type's occurrence is a call only after this (None: never). Python's `Cart()` calls through the class's
    # occurrence. In Java the call is the constructor's occurrence, and `Pair` in `new List<Pair<A, B>>()` is a type
    # argument. In TS a class is called only with `new`, and `Api` in `use<S extends Api<T>>(` is a type argument
    type_call_after: re.Pattern[str] | None = _ANYWHERE
    # what a call can belong to besides symbols (the plug-ins' conventions), never what it can reach: in Java, a call
    # in a constant's initializer belongs to the constant, and one in an interface or enum body to that type. Python
    # has Constant nodes too, but its calls at module level belong to the file
    extra_callers: tuple[NodeKind, ...] = ()
    # the graph's local name for an index symbol, from the symbol and its document's path, where the way definitions
    # nest cannot give it: rust-analyzer's `impl#[Listener]run().` is the plug-in's `Listener.run`, and an impl block
    # has no definition of its own. None (and a None answer): the name comes from the nesting
    local_name: Callable[[str, str], str | None] | None = None


_PYTHON = _Language(covers=(".py",), decorators_call=True, names_rebind=True)
# one plug-in parses TS and JS; scip-typescript indexes JS where the project allows it
_TYPESCRIPT = _Language(
    covers=(".ts", ".tsx"),
    symbols=(NodeKind.COMPONENT, NodeKind.HOOK),
    defines=("method", "type", "term"),
    call_edges=(EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK),
    one_edge_per_pair=True,
    type_call_after=_AFTER_NEW,
    decorators_call=True,
    constructors=_Constructors("<constructor>", graph_name="constructor", calls_reach_class=True),
)
_JAVASCRIPT = replace(_TYPESCRIPT, covers=(".js", ".jsx"))
_LANGUAGES: dict[str, _Language] = {
    ".py": _PYTHON,
    ".pyi": _PYTHON,
    ".java": _Language(
        covers=(".java",),
        type_call_after=None,
        constructors=_Constructors("<init>", implicit=True),
        extra_callers=(NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.CONSTANT),
    ),
    ".ts": _TYPESCRIPT,
    ".tsx": _TYPESCRIPT,
    **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs"), _JAVASCRIPT),
    ".rs": _Language(covers=(".rs",)),
    ".go": _Language(covers=(".go",)),
}
# every edge type some plug-in writes for a call
_CALL_EDGE_TYPES = tuple(dict.fromkeys(t for lang in _LANGUAGES.values() for t in lang.call_edges))
_OTHER = _Language()


def _language(path: str) -> _Language:
    return _LANGUAGES.get(PurePosixPath(path).suffix, _OTHER)


def writes_one_edge_per_pair(path: str) -> bool:
    """Does the plug-in of ``path``'s language write one call edge per (caller, callee)? Precise mode keeps it so."""
    return _language(path).one_edge_per_pair


@dataclass
class OverlayStats:
    index: str
    tool: str = ""
    documents: int = 0
    documents_in_graph: int = 0
    files_expected: int = 0  # graph files of the index's languages
    uncovered: list[str] = field(default_factory=list)  # those the index has no document for
    stale: list[str] = field(default_factory=list)  # documents skipped: the file changed since it was indexed
    call_sites: int = 0  # index call sites whose caller and callee are graph symbols
    unmapped_callee: int = 0  # callee defined in the index but not a graph node (a nested def, a lambda target)
    implicit_constructor: int = 0  # `new T()` of a class that declares no constructor: no node, as in the plug-ins
    confirmed: int = 0
    added: int = 0
    replaced: int = 0
    kept: int = 0  # sites where the index disagreed with a name the plug-in bound in the file: the plug-in's edge stays
    seconds: float = 0.0
    placed_at: str = ""  # the graph path prefix of the index's project ("" for an index of the repository's top)

    @property
    def coverage(self) -> float:
        """The share of the index's languages' graph files it covers, fresh."""
        return self.covered / self.files_expected if self.files_expected else 0.0

    @property
    def covered(self) -> int:
        """Graph files of the index's languages with a fresh document."""
        return self.files_expected - len(self.uncovered) - len(self.stale)

    def summary(self) -> str:
        """The one line a build prints: outcomes, coverage, and what to do about a partial or stale index."""
        at = f" at {self.placed_at}" if self.placed_at else ""
        line = (
            f"Precise mode ({self.tool or 'SCIP'}, {Path(self.index).name}{at}): {self.call_sites} call sites, "
            f"{self.confirmed} edges confirmed, {self.added} added, {self.replaced} replaced, {self.kept} kept; "
            f"covers {self.covered}/{self.files_expected} files ({self.coverage:.0%}) in {self.seconds:.2f} s"
        )
        if self.documents and not self.documents_in_graph:
            line += ". No index document matches a graph file: was the index built at the repository root?"
        if self.stale:
            line += f". Skipped {len(self.stale)} changed since indexing (re-index to use them), e.g. {', '.join(self.stale[:3])}"
        if self.uncovered:
            line += f". Not covered, e.g. {', '.join(self.uncovered[:3])}"
        return line


def apply_scip_overlay(
    graph: KnowledgeGraph,
    index: ScipIndex | str | Path,
    repo_root: str | Path,
    mounts: Mapping[Path, str] | None = None,
) -> OverlayStats:
    """Lay ``index``'s call edges (a decoded index, or the path of a .scip file) over ``graph`` in place, and report
    what changed. ``mounts`` names the repositories the graph holds (root folder -> path prefix in the graph, as
    ``--frontend`` mounts one at ``frontend/``); by default ``repo_root`` alone, unprefixed."""
    t0 = time.perf_counter()
    name = "index" if isinstance(index, ScipIndex) else str(index)
    if not isinstance(index, ScipIndex):
        index = load_index(index)
    symbols = _GraphSymbols.of(graph)
    place = _Placement.of(index, Path(repo_root), mounts or {Path(repo_root): ""}, symbols.files)
    index = place.apply(index)
    stats = OverlayStats(name, tool=" ".join(x for x in (index.tool, index.version) if x), placed_at=place.prefix)
    sources = _fresh_sources(index, symbols.files, place, stats)
    definitions = _IndexDefinitions.of(index, sources, symbols)
    _Merge(graph, _call_sites(sources, symbols, definitions, stats), stats).run()
    stats.seconds = time.perf_counter() - t0
    return stats


class _Placement(NamedTuple):
    """Where an index's documents sit: their graph paths start with ``prefix``, their sources are in ``folder``."""

    prefix: str
    folder: Path

    @classmethod
    def of(cls, index: ScipIndex, repo_root: Path, mounts: Mapping[Path, str], files: Mapping[str, str]) -> _Placement:
        """Where the index's documents are graph files: under the folder the indexer records, in the repository the
        graph mounts that holds it (an index of ``--frontend``'s repository, or of one package of it, lands under
        ``frontend/``); else at that repository's top, or the root repository's, where indexers are documented to
        run. The recorded folder is a hint, not a fact: scip-java's aggregate step records the folder it ran in. So
        the place where the most documents are graph files wins, in that order on a tie."""
        places = [*cls._recorded(index.project_root, mounts), cls("", repo_root)]
        return max(places, key=lambda place: sum(place.prefix + d.path in files for d in index.documents))

    @classmethod
    def _recorded(cls, project_root: str, mounts: Mapping[Path, str]) -> list[_Placement]:
        """The folder the indexer recorded and the top of the deepest mounted repository that holds it (none for a
        folder not here, as for an index made on another machine)."""
        project = _local_folder(project_root)
        for root, mount in sorted(((r.resolve(), m) for r, m in mounts.items()), key=lambda rm: -len(rm[0].parts)):
            if project is not None and project.is_relative_to(root):
                inside = project.relative_to(root).as_posix()
                return [cls(mount + ("" if inside == "." else inside + "/"), project), cls(mount, root)]
        return []

    def apply(self, index: ScipIndex) -> ScipIndex:
        """The index with its documents' paths as the graph's."""
        if not self.prefix:
            return index
        return replace(index, documents=[replace(d, path=self.prefix + d.path) for d in index.documents])

    def source(self, path: str) -> Path:
        """The file a placed document was indexed from."""
        return self.folder / path.removeprefix(self.prefix)


def _local_folder(uri: str) -> Path | None:
    """The folder a ``file://`` URI names, resolved (``/tmp`` and ``/private/tmp`` are one folder on macOS)."""
    parsed = urlparse(uri)
    return Path(unquote(parsed.path)).resolve() if parsed.scheme == "file" and parsed.path else None


class _Span(NamedTuple):
    """Lines a definition covers, 1-based, and the graph node it is (None: a definition the graph has no node for)."""

    start: int
    end: int
    size: int
    node: str | None


def _innermost(spans: Iterable[_Span], line: int) -> str | None:
    """The node of the smallest span around ``line`` (the first of equal ones)."""
    best: tuple[int, str] | None = None
    for start, end, size, node in spans:
        if node is not None and start <= line <= end and (best is None or size < best[0]):
            best = (size, node)
    return best[1] if best else None


@dataclass
class _GraphSymbols:
    """What the graph offers the index, per file: what a call can belong to (``spans``), and among those, what an index
    definition can map to, by name and by qualified name. Only symbols map: a Java constant and a method may share a
    name (commons-lang's ``EntityArrays.JAVA_CTRL_CHARS_ESCAPE``)."""

    files: dict[str, str] = field(default_factory=dict)  # path -> File node id
    spans: dict[str, list[_Span]] = field(default_factory=lambda: defaultdict(list))
    by_name: dict[tuple[str, str], list[_Span]] = field(default_factory=lambda: defaultdict(list))
    by_qualified_name: dict[tuple[str, str], str] = field(default_factory=dict)  # node ids are path:qualname:Kind
    constructors: set[str] = field(default_factory=set)
    span_of: dict[str, _Span] = field(default_factory=dict)

    @classmethod
    def of(cls, graph: KnowledgeGraph) -> _GraphSymbols:
        """Read once from the graph's nodes."""
        symbols = cls()
        for n in graph.iter_nodes():
            language = _language(n.file_path)
            if n.kind == NodeKind.FILE:
                symbols.files[n.file_path] = n.id
            elif n.kind in _SYMBOL_KINDS or n.kind in language.symbols:
                symbols._add(n, is_symbol=True)
            elif n.kind in language.extra_callers:
                symbols._add(n, is_symbol=False)
        return symbols

    def _add(self, n: Node, *, is_symbol: bool) -> None:
        if is_symbol and n.id.startswith(n.file_path + ":"):
            self.by_qualified_name.setdefault((n.file_path, n.id[len(n.file_path) + 1 :].rsplit(":", 1)[0]), n.id)
        if n.kind == NodeKind.METHOD and (n.metadata or {}).get("constructor"):
            self.constructors.add(n.id)
        if n.start_line is None or n.end_line is None:
            return
        span = _Span(n.start_line, n.end_line, n.end_line - n.start_line, n.id)
        self.spans[n.file_path].append(span)
        self.span_of[n.id] = span
        if is_symbol:
            self.by_name[(n.file_path, n.name)].append(span)

    def node_for(self, path: str, occ: Occurrence, qualified_name: str) -> str | None:
        """The graph node of an index definition: by qualified name, built from how the definitions nest
        (``Account.balance``), so the getter, setter and deleter of a property all reach the graph's one node. Failing
        that (no enclosing ranges, or a name the graph spells otherwise, like a Java overload), the smallest graph
        symbol of its name whose span holds the definition's line.

        A JVM constructor (``Cart#`<init>`().``) is named after its class and maps by position, like an overload, to a
        constructor node, never to the class. So a class's implicit default constructor, which no source declares and
        the indexer defines at the class's own name, maps to nothing. A TS constructor is the graph's
        ``Cart.constructor``, by qualified name."""
        constructors = _language(path).constructors
        by_position = constructors is not None and constructors.graph_name is None and constructors.is_constructor(occ.symbol)
        if not by_position:
            node = self._named(path, occ, qualified_name)
            if node is not None:
                return node
        candidates = self.by_name.get((path, _defined_name(occ.symbol, constructors)), [])
        if by_position:
            candidates = [s for s in candidates if s.node in self.constructors]
        return _innermost(candidates, occ.line + 1)

    def _named(self, path: str, occ: Occurrence, qualified_name: str) -> str | None:
        """The node of the name the language's ``local_name`` gives, if its span holds the definition's line: a name
        alone cannot tell an inherent method from a same-named trait method that an index made without the trait's
        crate writes alike. Else, when the hook has no answer, the node of the qualified name the nesting gives.
        Never both: after a hook's name misses, the nesting's bare ``fmt`` would reach a free ``fn fmt``."""
        hook = _language(path).local_name
        named = hook(occ.symbol, path) if hook is not None else None
        if named is None:
            return self.by_qualified_name.get((path, qualified_name)) if occ.enclosing else None
        node = self.by_qualified_name.get((path, named))
        span = self.span_of.get(node) if node is not None else None
        return node if span is not None and span.start <= occ.line + 1 <= span.end else None


def _defined_name(symbol: str, constructors: _Constructors | None) -> str:
    """A definition's name as the graph spells it: a constructor's is the graph's name for constructors, or its
    class's (Java)."""
    if constructors is None or not constructors.is_constructor(symbol):
        return descriptor_name(symbol)
    return constructors.graph_name or descriptor_name(constructors.class_of(symbol))


class _Source(NamedTuple):
    doc: Document
    lines: list[str]


def _fresh_sources(index: ScipIndex, files: dict[str, str], place: _Placement, stats: OverlayStats) -> list[_Source]:
    """The index's documents for graph files that have not changed since indexing, with their source lines. Reports
    coverage and stale documents in ``stats``."""
    in_graph = [d for d in index.documents if d.path in files]
    stats.documents, stats.documents_in_graph = len(index.documents), len(in_graph)
    _report_coverage(index, files, place.prefix, stats)
    fresh: list[_Source] = []
    for doc in in_graph:
        lines = _read_lines(place.source(doc.path))
        if lines is None or _is_stale(doc, lines):
            stats.stale.append(doc.path)
        else:
            fresh.append(_Source(doc, lines))
    stats.stale.sort()
    return fresh


def _report_coverage(index: ScipIndex, files: dict[str, str], prefix: str, stats: OverlayStats) -> None:
    """Which graph files of the index's languages in its project (under ``prefix``) it has a document for: an index
    made in an incomplete environment does not fail, it resolves less."""
    covers = {ext for d in index.documents for ext in _language(d.path).covers}
    indexed = {d.path for d in index.documents}
    expected = sorted(p for p in files if p.startswith(prefix) and PurePosixPath(p).suffix in covers)
    stats.files_expected = len(expected)
    stats.uncovered = [p for p in expected if p not in indexed]


def _read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return None  # gone since indexing: stale


def _named_definitions(doc: Document) -> Iterator[Occurrence]:
    """The document's definitions that can be graph symbols (``_Language.defines``; not locals)."""
    defines = _language(doc.path).defines
    for occ in doc.occurrences:
        if occ.is_definition and occ.symbol and not is_local(occ.symbol) and descriptor_class(occ.symbol) in defines:
            yield occ


def _is_stale(doc: Document, lines: list[str]) -> bool:
    """Has the file changed since it was indexed? Each definition must still name its symbol on its line (matched as a
    word: indexers count columns in UTF-8 or UTF-16 units, Python in code points)."""
    for occ in _named_definitions(doc):
        name = descriptor_name(occ.symbol)
        if not _WORD.fullmatch(name):
            continue  # `<init>`, `<constructor>` and the like are not spelled in the source
        if occ.line >= len(lines) or not re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", lines[occ.line]):
            return True
    return False


@dataclass
class _IndexDefinitions:
    """The index's definitions as the graph knows them."""

    node_of: dict[str, str]  # index symbol -> graph node id
    bodies: dict[str, list[_Span]]  # path -> every definition with the lines its body covers
    implicit_constructors: set[str]  # JVM constructors no source declares: they have no node
    defined: set[str]  # every symbol the index defines, so a callee it defines but the graph lacks is counted

    @classmethod
    def of(cls, index: ScipIndex, sources: list[_Source], symbols: _GraphSymbols) -> _IndexDefinitions:
        """Map every fresh document's definitions to graph nodes."""
        node_of: dict[str, str] = {}
        bodies = {src.doc.path: _definitions(src.doc, symbols, node_of) for src in sources}
        implicit = {sym for doc in index.documents for sym in _implicit_constructors(doc)}
        defined = {occ.symbol for doc in index.documents for occ in doc.occurrences if occ.is_definition}
        return cls(node_of, bodies, implicit, defined)

    def count_unmapped(self, symbol: str, stats: OverlayStats) -> None:
        """Count a callee with no graph node: an implicit constructor apart, so the unmapped count means a gap."""
        if symbol in self.implicit_constructors:
            stats.implicit_constructor += 1
        elif symbol in self.defined:
            stats.unmapped_callee += 1


def _definitions(doc: Document, symbols: _GraphSymbols, node_of: dict[str, str]) -> list[_Span]:
    """The document's definitions with the lines their bodies cover, in source order, recording each symbol's graph
    node in ``node_of``. Empty if the indexer records no body ranges: callers then come from the graph's spans."""
    constructors = _language(doc.path).constructors
    out: list[_Span] = []
    around: list[tuple[int, str]] = []  # (end line, qualified name) of the definitions around this one
    for occ in sorted(_named_definitions(doc), key=lambda o: (o.line, o.col)):
        line = occ.line + 1
        end = occ.enclosing[2] + 1 if occ.enclosing else line
        while around and around[-1][0] < line:
            around.pop()
        name = _defined_name(occ.symbol, constructors)
        qualified_name = f"{around[-1][1]}.{name}" if around else name
        node = symbols.node_for(doc.path, occ, qualified_name)
        callee = _callee_node(occ.symbol, node, node_of, constructors)
        if callee is not None:
            node_of.setdefault(occ.symbol, callee)
        out.append(_Span(line, end, end - line, node))
        if occ.enclosing:
            around.append((end, qualified_name))
    return out if any(s.end > s.start for s in out) else []


def _callee_node(symbol: str, node: str | None, node_of: dict[str, str], constructors: _Constructors | None) -> str | None:
    """The node a call of a definition reaches: the definition's own, but a TS constructor's calls reach its class,
    where the plug-in sends ``new T()`` (the class is defined before its constructor, so it is mapped already). Calls
    in the constructor's body still belong to the constructor's node."""
    if constructors is not None and constructors.calls_reach_class and constructors.is_constructor(symbol):
        return node_of.get(constructors.class_of(symbol))
    return node


def _implicit_constructors(doc: Document) -> set[str]:
    """JVM constructors no source declares: the indexer defines a class's implicit default constructor at the class's
    own name (the same position as the class's definition)."""
    constructors = _language(doc.path).constructors
    if constructors is None or not constructors.implicit:
        return set()
    types = {(o.line, o.col) for o in doc.occurrences if o.is_definition and descriptor_class(o.symbol) == "type"}
    return {o.symbol for o in doc.occurrences if o.is_definition and (o.line, o.col) in types and constructors.is_constructor(o.symbol)}


#: One call of the index: what is called, and the column of its name in characters, None where that is not known
_Call = tuple[str, int | None]
_Place = tuple[int | None, int | None]


def _call_sites(
    sources: list[_Source], symbols: _GraphSymbols, definitions: _IndexDefinitions, stats: OverlayStats
) -> dict[tuple[str, int], set[_Call]]:
    """The index's calls between graph symbols, by (caller, line)."""
    sites: dict[tuple[str, int], set[_Call]] = defaultdict(set)
    for doc, lines in sources:
        language = _language(doc.path)
        for occ in doc.occurrences:
            if occ.is_definition or not occ.symbol or is_local(occ.symbol):
                continue
            written = doc.columns(occ, lines[occ.line]) if occ.line < len(lines) else None
            if written is not None and written != (occ.col, occ.end_col):
                occ = replace(occ, col=written[0], end_col=written[1])
            if not _is_call(occ, lines, language):
                continue
            callee = definitions.node_of.get(occ.symbol)
            if callee is None:
                definitions.count_unmapped(occ.symbol, stats)
                continue
            line = occ.line + 1
            # Both sources of ranges count, since each misses what the other has: the index's definitions include a
            # property's getter, which the graph's one node of that name does not span; the graph's spans include the
            # last definition of a name, which scip-python may record only as a reference (the real `def main` after
            # its `@overload` stubs). Both start at the `def` line, so a decorator belongs to the scope around the
            # decorated definition, where it runs. A call in a nested function belongs to the function around it.
            caller = _innermost((*definitions.bodies[doc.path], *symbols.spans.get(doc.path, ())), line) or symbols.files[doc.path]
            if caller != callee:  # recursion: the plug-ins do not link a symbol to itself either
                sites[(caller, line)].add((callee, written[0] if written is not None else None))
    return sites


def _is_call(occ: Occurrence, lines: list[str], language: _Language) -> bool:
    """Is this reference a call: its name followed by arguments, or (where decorators call) applied as ``@name``?"""
    text = lines[occ.line] if occ.line < len(lines) else ""
    before = text[: occ.col]
    if descriptor_class(occ.symbol) == "type" and not (language.type_call_after and language.type_call_after.search(before)):
        return False
    if _DEF_BEFORE.search(before):
        return False  # `def file(` of a property setter, `def process(` shadowing an import: a definition
    after = text[occ.end_col :] + "\n" + "\n".join(lines[occ.line + 1 : occ.line + 2])
    if _CALL_AFTER.match(after):
        return True
    # `@audit` applies audit, but in `@total.setter` the callable is `total.setter`, not `total`
    return language.decorators_call and bool(_DECORATOR_BEFORE.search(before)) and not after.startswith(".")


class _Merge:
    """Settles each index call against the plug-in's edges: confirmed, added, replaced or kept (module docstring).

    Most plug-ins write one edge per call, and a call is found where the name of what it calls is written: by line and
    column (`call_at`), so two calls on one line are two. By its line alone where the plug-in or the index has no column, or
    where the index has no call at the plug-in's.

    The TS plug-in writes one edge per (caller, callee), at its first call. Such an edge stands for every call of its pair:
    any call of the pair confirms it, wherever the plug-in placed it (TS puts a chained call on the line its expression
    starts), an added pair follows the same convention, and a rival goes only if the index never makes its call."""

    def __init__(self, graph: KnowledgeGraph, sites: dict[tuple[str, int], set[_Call]], stats: OverlayStats) -> None:
        self.graph, self.sites, self.stats = graph, sites, stats
        self.at_site: dict[tuple[str, int], list[Edge]] = defaultdict(list)  # the plug-in's edges by (caller, line)
        self.of_pair: dict[tuple[str, str], Edge] = {}  # its edges that stand for every call of their pair
        for e in _call_edges(graph):
            line, _ = _written(e)
            if line is not None:
                self.at_site[(e.source_id, line)].append(e)
            if _language_of(graph, e.source_id).one_edge_per_pair:
                self.of_pair.setdefault((e.source_id, e.target_id), e)
        self.index_pairs = {(caller, callee) for (caller, _line), calls in sites.items() for callee, _ in calls}
        self.added_pairs: set[tuple[str, str]] = set()
        self.drop: dict[int, Edge] = {}  # by identity: two calls to one callee are two edges

    def run(self) -> None:
        """Settle every call site, in a fixed order, then remove the replaced edges at once."""
        for (caller, line), calls in sorted(self.sites.items()):
            self.stats.call_sites += len(calls)
            for callee, column in sorted(calls, key=lambda call: (call[0], -1 if call[1] is None else call[1])):
                self._settle(caller, line, (callee, column), calls)
        self.stats.replaced = self.graph.remove_edges(list(self.drop.values()))

    def _settle(self, caller: str, line: int, call: _Call, calls: set[_Call]) -> None:
        callee = call[0]
        here = [e for e in self.at_site.get((caller, line), []) if call in _calls_at(e, calls)]
        same = [e for e in here if e.target_id == callee]
        match = next((e for e in same if _written(e)[1] == call[1]), same[0] if same else self.of_pair.get((caller, callee)))
        if match is not None:
            _confirm(match)
            self.stats.confirmed += 1
        elif (caller, callee) in self.added_pairs:  # another site of a pair added above
            self.stats.added += 1
        else:
            self._add_or_keep(caller, line, call, self._rivals(here, callee, calls))

    def _rivals(self, here: list[Edge], callee: str, calls: set[_Call]) -> list[Edge]:
        """The plug-in's edges for this call to another symbol of the callee's name: its answer where the index's
        differs."""
        callee_node = self.graph.get_node(callee)
        if callee_node is None:
            return []
        return [
            e
            for e in here
            if all(e.target_id != named for named, _ in _calls_at(e, calls))
            and (t := self.graph.get_node(e.target_id)) is not None
            and t.name == callee_node.name
        ]

    def _add_or_keep(self, caller: str, line: int, call: _Call, rivals: list[Edge]) -> None:
        caller_node = self.graph.get_node(caller)
        language = _language(caller_node.file_path) if caller_node is not None else _OTHER
        if language.names_rebind and any((e.metadata or {}).get("resolution_tier") in _BOUND_TIERS for e in rivals):
            self.stats.kept += 1
            return
        self._add(caller_node, caller, language, line, call)
        for e in rivals:
            if not language.one_edge_per_pair or (caller, e.target_id) not in self.index_pairs:
                self.drop.setdefault(id(e), e)

    def _add(self, caller_node: Node | None, caller: str, language: _Language, line: int, call: _Call) -> None:
        """A CALLS edge in the caller's plug-in's convention (the TS plug-in's own edge for a call it cannot tell is
        a hook's or a component's is CALLS too)."""
        callee, column = call
        meta = {"call_line": line, "source_line": line, "resolution_tier": TIER, "via": "scip"}
        if column is not None:
            meta["call_at"] = [line, column]
        scope = _CALLER_SCOPE.get(caller_node.kind) if caller_node is not None else None
        if scope is not None:
            meta["caller_scope"] = scope
        self.graph.add_edge(Edge(caller, callee, EdgeType.CALLS, 1.0, meta))
        if language.one_edge_per_pair:
            self.added_pairs.add((caller, callee))
        self.stats.added += 1


def _written(edge: Edge) -> _Place:
    """Line and column of the name that an edge's call has, as far as the plug-in says it. A call may begin on another line
    (`call_line`), as a chained one does."""
    meta = edge.metadata or {}
    line, column = (*meta.get("call_at", ()), None, None)[:2]
    return (line, column) if line is not None else (meta.get("call_line"), None)


def _calls_at(edge: Edge, calls: set[_Call]) -> set[_Call]:
    """Which of the index's *calls* on its line an edge can stand for: those at its column, else all."""
    column = _written(edge)[1]
    return (column is not None and {call for call in calls if call[1] == column}) or calls


def _call_edges(graph: KnowledgeGraph) -> Iterator[Edge]:
    """The plug-ins' edges for calls: of the types the caller's plug-in writes for one."""
    for edge_type in _CALL_EDGE_TYPES:
        for e in graph.get_edges(edge_type=edge_type):
            if edge_type in _language_of(graph, e.source_id).call_edges:
                yield e


def _language_of(graph: KnowledgeGraph, node_id: str) -> _Language:
    node = graph.get_node(node_id)
    return _language(node.file_path) if node is not None else _OTHER


def _confirm(edge: Edge) -> None:
    meta = edge.metadata if edge.metadata is not None else {}
    meta.setdefault("tree_sitter_tier", meta.get("resolution_tier"))
    meta["resolution_tier"] = TIER
    edge.metadata, edge.confidence = meta, 1.0
