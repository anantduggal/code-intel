"""Precise mode: lay a SCIP index's call edges over the tree-sitter graph, site by site.

A SCIP index (scip-python, scip-java, scip-typescript, rust-analyzer ...) records, for every identifier, the symbol a
compiler or type checker resolved it to. Where the index resolves a call site, its answer wins; everywhere else the
plug-in's edges stay. Never a replacement:
- an index made in an incomplete environment silently loses edges. click indexed without ``src/`` on the path gave
  484 call edges, against 1,720 with it;
- even a complete index misses some sites the plug-in links. Of the receiver edges humans labelled correct, scip-python
  found 9 of rich's 13, where the plug-in found 12.

Per call site (caller, line) of the index:
- **confirmed**: the plug-in already has that edge. It becomes tier ``scip``, confidence 1.0, and keeps the tier the
  plug-in gave it in ``tree_sitter_tier``.
- **added**: the plug-in has no such edge, so one is written with tier ``scip``.
- **replaced**: the plug-in linked a call of the same name at that site to another target by inference (a receiver's
  type, ``receiver_method``), and the index says otherwise. That plug-in edge is removed.
- **kept** (Python files): the plug-in bound that name through the file's own imports and definitions
  (``same_file``, ``import_resolved``), and the index disagrees. The plug-in's edge stays: these are the names bound twice (a
  conditional import, an import shadowed by a later ``def``), where scip-python follows the first binding and Python
  the last. On the PyCG micro-benchmark that rule decided 2 sites, and the plug-in was right on both.

Java (decision 0056): the Java plug-in writes one edge per (caller, callee) with a ``sites`` count. Such an edge
stands for every call of its pair: any call confirms it, an added pair gets one edge too, and a rival goes only if the
index never makes its call. A constructor (``<init>``) maps to the constructor node the graph names after its class; a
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
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple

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
# JVM indexers name a constructor `<init>`, a method of its class; the graph names it after the class
_CONSTRUCTOR = "<init>"
# a new edge's `caller_scope`, as the plug-ins write it for calls outside any function
_CALLER_SCOPE = {NodeKind.FILE: "module", NodeKind.CLASS: "class_body"}


@dataclass(frozen=True)
class _Language:
    """How one language's plug-in and indexer write calls: the overlay's only per-language knowledge."""

    # graph files an index document of this language is expected to cover (the coverage report)
    covers: tuple[str, ...] = ()
    # `@name` applies a callable; Java and Kotlin annotations are not calls
    decorators_call: bool = False
    # a name can be bound twice in a file (a conditional import, an import shadowed by a later `def`): the plug-in
    # follows the last binding, as Python runs, and scip-python the first, so a plug-in edge bound in the file's own
    # scope (`_BOUND_TIERS`) stands against the index. Not in Java: names are not rebound, and scip-java is javac,
    # whose overload choice is the answer (test_in_java_the_index_settles_overloads)
    names_rebind: bool = False
    # a type's own occurrence is never a call: in `new List<Pair<A, B>>()` the call is the constructor's occurrence,
    # and `Pair` followed by `>(` is a type argument. Python's `Cart()` is a call through the class's occurrence
    types_call: bool = True
    # constructors no source declares (`<init>` at the class's own name) are counted apart, not as unmapped callees
    implicit_constructors: bool = False
    # what a call can belong to besides functions, methods and classes (the plug-ins' conventions): in Java, a call in
    # a constant's initializer belongs to the constant, and one in an interface or enum body to that type. Python has
    # Constant nodes too, but its calls at module level belong to the file
    extra_callers: tuple[NodeKind, ...] = ()


_PYTHON = _Language(covers=(".py",), decorators_call=True, names_rebind=True)
_TYPESCRIPT = _Language(covers=(".ts", ".tsx"), decorators_call=True)
_LANGUAGES: dict[str, _Language] = {
    ".py": _PYTHON,
    ".pyi": _PYTHON,
    ".java": _Language(
        covers=(".java",),
        types_call=False,
        implicit_constructors=True,
        extra_callers=(NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.CONSTANT),
    ),
    ".ts": _TYPESCRIPT,
    ".tsx": _TYPESCRIPT,
    ".js": _Language(covers=(".js", ".jsx")),
    ".rs": _Language(covers=(".rs",)),
    ".go": _Language(covers=(".go",)),
}
_OTHER = _Language()


def _language(path: str) -> _Language:
    return _LANGUAGES.get(PurePosixPath(path).suffix, _OTHER)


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
        line = (
            f"Precise mode ({self.tool or 'SCIP'}, {Path(self.index).name}): {self.call_sites} call sites, "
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


def apply_scip_overlay(graph: KnowledgeGraph, index: ScipIndex | str | Path, repo_root: str | Path) -> OverlayStats:
    """Lay ``index``'s call edges (a decoded index, or the path of a .scip file) over ``graph`` in place, and report
    what changed."""
    t0 = time.perf_counter()
    name = "index" if isinstance(index, ScipIndex) else str(index)
    if not isinstance(index, ScipIndex):
        index = load_index(index)
    stats = OverlayStats(name, tool=" ".join(x for x in (index.tool, index.version) if x))
    symbols = _GraphSymbols.of(graph)
    sources = _fresh_sources(index, symbols.files, Path(repo_root), stats)
    definitions = _IndexDefinitions.of(index, sources, symbols)
    _Merge(graph, _call_sites(sources, symbols, definitions, stats), stats).run()
    stats.seconds = time.perf_counter() - t0
    return stats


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

    @classmethod
    def of(cls, graph: KnowledgeGraph) -> _GraphSymbols:
        """Read once from the graph's nodes."""
        symbols = cls()
        for n in graph.iter_nodes():
            if n.kind == NodeKind.FILE:
                symbols.files[n.file_path] = n.id
            elif n.kind in _SYMBOL_KINDS or n.kind in _language(n.file_path).extra_callers:
                symbols._add(n, is_symbol=n.kind in _SYMBOL_KINDS)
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
        if is_symbol:
            self.by_name[(n.file_path, n.name)].append(span)

    def node_for(self, path: str, occ: Occurrence, qualified_name: str) -> str | None:
        """The graph node of an index definition: by qualified name, built from how the definitions nest
        (``Account.balance``), so the getter, setter and deleter of a property all reach the graph's one node. Failing
        that (no enclosing ranges, or a name the graph spells otherwise, like a Java overload), the smallest graph
        symbol of its name whose span holds the definition's line.

        A JVM constructor (``Cart#`<init>`().``) is named after its class and maps by position, like an overload, to a
        constructor node, never to the class. So a class's implicit default constructor, which no source declares and
        the indexer defines at the class's own name, maps to nothing."""
        constructor = descriptor_name(occ.symbol) == _CONSTRUCTOR
        if occ.enclosing and not constructor:
            node = self.by_qualified_name.get((path, qualified_name))
            if node is not None:
                return node
        candidates = self.by_name.get((path, _defined_name(occ.symbol)), [])
        if constructor:
            candidates = [s for s in candidates if s.node in self.constructors]
        return _innermost(candidates, occ.line + 1)


def _defined_name(symbol: str) -> str:
    """A definition's name as the graph spells it: a JVM constructor takes its class's."""
    name = descriptor_name(symbol)
    if name == _CONSTRUCTOR:
        return descriptor_name(symbol[: symbol.rindex(f"`{_CONSTRUCTOR}`")])
    return name


class _Source(NamedTuple):
    doc: Document
    lines: list[str]


def _fresh_sources(index: ScipIndex, files: dict[str, str], repo_root: Path, stats: OverlayStats) -> list[_Source]:
    """The index's documents for graph files that have not changed since indexing, with their source lines. Reports
    coverage and stale documents in ``stats``."""
    in_graph = [d for d in index.documents if d.path in files]
    stats.documents, stats.documents_in_graph = len(index.documents), len(in_graph)
    _report_coverage(index, files, stats)
    fresh: list[_Source] = []
    for doc in in_graph:
        lines = _read_lines(repo_root / doc.path)
        if lines is None or _is_stale(doc, lines):
            stats.stale.append(doc.path)
        else:
            fresh.append(_Source(doc, lines))
    stats.stale.sort()
    return fresh


def _report_coverage(index: ScipIndex, files: dict[str, str], stats: OverlayStats) -> None:
    """Which graph files of the index's languages it has a document for: an index made in an incomplete environment
    does not fail, it resolves less."""
    covers = {ext for d in index.documents for ext in _language(d.path).covers}
    indexed = {d.path for d in index.documents}
    expected = sorted(p for p in files if PurePosixPath(p).suffix in covers)
    stats.files_expected = len(expected)
    stats.uncovered = [p for p in expected if p not in indexed]


def _read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return None  # gone since indexing: stale


def _named_definitions(doc: Document) -> Iterator[Occurrence]:
    """The document's definitions of functions, methods and types (not locals)."""
    for occ in doc.occurrences:
        if occ.is_definition and occ.symbol and not is_local(occ.symbol) and descriptor_class(occ.symbol) in ("method", "type"):
            yield occ


def _is_stale(doc: Document, lines: list[str]) -> bool:
    """Has the file changed since it was indexed? Each definition must still name its symbol on its line (matched as a
    word: indexers count columns in UTF-8 or UTF-16 units, Python in code points)."""
    for occ in _named_definitions(doc):
        name = descriptor_name(occ.symbol)
        if not _WORD.fullmatch(name):
            continue  # `<init>` (scip-java constructors) and the like are not spelled in the source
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
    out: list[_Span] = []
    around: list[tuple[int, str]] = []  # (end line, qualified name) of the definitions around this one
    for occ in sorted(_named_definitions(doc), key=lambda o: (o.line, o.col)):
        line = occ.line + 1
        end = occ.enclosing[2] + 1 if occ.enclosing else line
        while around and around[-1][0] < line:
            around.pop()
        name = _defined_name(occ.symbol)
        qualified_name = f"{around[-1][1]}.{name}" if around else name
        node = symbols.node_for(doc.path, occ, qualified_name)
        if node is not None:
            node_of.setdefault(occ.symbol, node)
        out.append(_Span(line, end, end - line, node))
        if occ.enclosing:
            around.append((end, qualified_name))
    return out if any(s.end > s.start for s in out) else []


def _implicit_constructors(doc: Document) -> set[str]:
    """JVM constructors no source declares: the indexer defines a class's implicit default constructor at the class's
    own name (the same position as the class's definition)."""
    if not _language(doc.path).implicit_constructors:
        return set()
    types = {(o.line, o.col) for o in doc.occurrences if o.is_definition and descriptor_class(o.symbol) == "type"}
    return {o.symbol for o in doc.occurrences if o.is_definition and (o.line, o.col) in types and descriptor_name(o.symbol) == _CONSTRUCTOR}


def _call_sites(
    sources: list[_Source], symbols: _GraphSymbols, definitions: _IndexDefinitions, stats: OverlayStats
) -> dict[tuple[str, int], set[str]]:
    """The index's calls between graph symbols: (caller, line) -> callees."""
    sites: dict[tuple[str, int], set[str]] = defaultdict(set)
    for doc, lines in sources:
        language = _language(doc.path)
        for occ in doc.occurrences:
            if occ.is_definition or not occ.symbol or is_local(occ.symbol) or not _is_call(occ, lines, language):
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
                sites[(caller, line)].add(callee)
    return sites


def _is_call(occ: Occurrence, lines: list[str], language: _Language) -> bool:
    """Is this reference a call: its name followed by arguments, or (where decorators call) applied as ``@name``?"""
    if not language.types_call and descriptor_class(occ.symbol) == "type":
        return False
    text = lines[occ.line] if occ.line < len(lines) else ""
    before = text[: occ.col]
    if _DEF_BEFORE.search(before):
        return False  # `def file(` of a property setter, `def process(` shadowing an import: a definition
    after = text[occ.end_col :] + "\n" + "\n".join(lines[occ.line + 1 : occ.line + 2])
    if _CALL_AFTER.match(after):
        return True
    # `@audit` applies audit, but in `@total.setter` the callable is `total.setter`, not `total`
    return language.decorators_call and bool(_DECORATOR_BEFORE.search(before)) and not after.startswith(".")


class _Merge:
    """Settles each index call against the plug-in's edges: confirmed, added, replaced or kept (module docstring).

    Most plug-ins write one edge per call site. The Java plug-in writes one per (caller, callee), at its first site,
    with a `sites` count. Such an edge stands for every call of its pair: any site of the pair confirms it, an added
    pair follows the same convention, and a rival goes only if the index never makes its call."""

    def __init__(self, graph: KnowledgeGraph, sites: dict[tuple[str, int], set[str]], stats: OverlayStats) -> None:
        self.graph, self.sites, self.stats = graph, sites, stats
        self.at_site: dict[tuple[str, int], list[Edge]] = defaultdict(list)  # the plug-in's edges by (caller, line)
        self.of_pair: dict[tuple[str, str], Edge] = {}  # its edges that stand for every call of their pair
        for e in graph.get_edges(edge_type=EdgeType.CALLS):
            meta = e.metadata or {}
            if meta.get("call_line") is not None:
                self.at_site[(e.source_id, meta["call_line"])].append(e)
            if "sites" in meta:
                self.of_pair.setdefault((e.source_id, e.target_id), e)
        self.pair_exts = {PurePosixPath(n.file_path).suffix for src, _t in self.of_pair if (n := graph.get_node(src)) is not None}
        self.index_pairs = {(caller, callee) for (caller, _line), callees in sites.items() for callee in callees}
        self.added_pairs: dict[tuple[str, str], Edge] = {}
        self.drop: dict[int, Edge] = {}  # by identity: two calls to one callee are two edges

    def run(self) -> None:
        """Settle every call site, in a fixed order, then remove the replaced edges at once."""
        for (caller, line), callees in sorted(self.sites.items()):
            self.stats.call_sites += len(callees)
            for callee in sorted(callees):
                self._settle(caller, line, callee, callees)
        self.stats.replaced = self.graph.remove_edges(list(self.drop.values()))

    def _settle(self, caller: str, line: int, callee: str, callees: set[str]) -> None:
        here = self.at_site.get((caller, line), [])
        match = next((e for e in here if e.target_id == callee), None) or self.of_pair.get((caller, callee))
        if match is not None:
            _confirm(match)
            self.stats.confirmed += 1
        elif (caller, callee) in self.added_pairs:  # another site of a pair added above
            self.added_pairs[(caller, callee)].metadata["sites"] += 1
            self.stats.added += 1
        else:
            self._add_or_keep(caller, line, callee, self._rivals(here, callee, callees))

    def _rivals(self, here: list[Edge], callee: str, callees: set[str]) -> list[Edge]:
        """The plug-in's edges at this site to another symbol of the callee's name: its answer where the index's
        differs."""
        callee_node = self.graph.get_node(callee)
        if callee_node is None:
            return []
        return [
            e
            for e in here
            if e.target_id not in callees and (t := self.graph.get_node(e.target_id)) is not None and t.name == callee_node.name
        ]

    def _add_or_keep(self, caller: str, line: int, callee: str, rivals: list[Edge]) -> None:
        caller_node = self.graph.get_node(caller)
        language = _language(caller_node.file_path) if caller_node is not None else _OTHER
        if language.names_rebind and any((e.metadata or {}).get("resolution_tier") in _BOUND_TIERS for e in rivals):
            self.stats.kept += 1
            return
        self._add(caller_node, caller, line, callee)
        for e in rivals:
            if "sites" not in (e.metadata or {}) or (caller, e.target_id) not in self.index_pairs:
                self.drop.setdefault(id(e), e)

    def _add(self, caller_node: Node | None, caller: str, line: int, callee: str) -> None:
        meta = {"call_line": line, "source_line": line, "resolution_tier": TIER, "via": "scip"}
        scope = _CALLER_SCOPE.get(caller_node.kind) if caller_node is not None else None
        if scope is not None:
            meta["caller_scope"] = scope
        pairwise = caller_node is not None and PurePosixPath(caller_node.file_path).suffix in self.pair_exts
        if pairwise:
            meta["sites"] = 1
        edge = Edge(caller, callee, EdgeType.CALLS, 1.0, meta)
        self.graph.add_edge(edge)
        if pairwise:
            self.added_pairs[(caller, callee)] = edge
        self.stats.added += 1


def _confirm(edge: Edge) -> None:
    meta = edge.metadata if edge.metadata is not None else {}
    meta.setdefault("tree_sitter_tier", meta.get("resolution_tier"))
    meta["resolution_tier"] = TIER
    edge.metadata, edge.confidence = meta, 1.0
