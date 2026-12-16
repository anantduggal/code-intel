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

Callers follow the plug-ins' convention: a call belongs to the innermost function or class around it that is a graph
node, else to the file. "Around it" draws on the index's definition ranges and the graph's spans both (``_caller``).

An index document counts only if its path is a file of the graph (paths are relative to the repository root, where
the indexer runs), and only if the file has not changed since: every definition the document records must still name
its symbol on its line. A stale document is skipped whole, so its plug-in edges stay. ``OverlayStats`` reports which
files of the index's languages it covers, and which were stale, so a partial or old index is visible.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from code_intel.scip.decode import (
    Document,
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
# languages where `@name` applies a callable (decorators); Java/Kotlin annotations are not calls
_DECORATOR_EXTS = frozenset({".py", ".pyi", ".ts", ".tsx"})
_DECORATOR_BEFORE = re.compile(r"@\s*[\w.]*$")
# a name right after `def`/`class` is being (re)defined, even when the indexer records it as a reference
_DEF_BEFORE = re.compile(r"\b(?:def|class|function|fn)\s+$")
# tiers where the plug-in bound a bare name through the file's own scope (its imports and definitions, the last binding
# winning as at run time). In Python files the plug-in's answer stands there against the index: scip-python follows a
# name's first binding, so an import shadowed by a later `def`, or one of two conditional imports, resolves to the wrong
# one. Not in other languages: Java names are not rebound, and scip-java is javac, whose overload choice is the
# answer (test_in_java_the_index_settles_overloads).
_BOUND_TIERS = frozenset({"same_file", "import_resolved"})
_REBINDING_EXTS = frozenset({".py", ".pyi"})
# a name as source spells it (`<init>` and other synthetic names are not)
_WORD = re.compile(r"[A-Za-z_$][\w$]*")
# graph files an index of these documents is expected to cover (for the coverage report)
_SAME_LANGUAGE = {
    ".py": (".py",),
    ".pyi": (".py",),
    ".java": (".java",),
    ".ts": (".ts", ".tsx"),
    ".tsx": (".ts", ".tsx"),
    ".js": (".js", ".jsx"),
    ".rs": (".rs",),
    ".go": (".go",),
}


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
    confirmed: int = 0
    added: int = 0
    replaced: int = 0
    kept: int = 0  # sites where the index disagreed with a name the plug-in bound in the file: the plug-in's edge stays
    seconds: float = 0.0

    @property
    def coverage(self) -> float:
        return self.covered / self.files_expected if self.files_expected else 0.0

    @property
    def covered(self) -> int:
        return self.files_expected - len(self.uncovered) - len(self.stale)

    def summary(self) -> str:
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


def _is_stale(doc: Document, lines: list[str]) -> bool:
    """Has the file changed since it was indexed? Each definition must still name its symbol on its line (matched as a
    word: indexers count columns in UTF-8 or UTF-16 units, Python in code points)."""
    for occ in doc.occurrences:
        if not occ.is_definition or not occ.symbol or is_local(occ.symbol):
            continue
        if descriptor_class(occ.symbol) not in ("method", "type"):
            continue
        name = descriptor_name(occ.symbol)
        if not _WORD.fullmatch(name):
            continue  # `<init>` (scip-java constructors) and the like are not spelled in the source
        if occ.line >= len(lines) or not re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", lines[occ.line]):
            return True
    return False


def _definitions(
    doc: Document,
    spans: list[tuple[int, int, int, str]],
    by_name: dict[tuple[str, str], list[tuple[int, int, int, str]]],
    qual_ids: dict[tuple[str, str], str],
    node_of: dict[str, str],
) -> list[tuple[int, int, int, str | None]]:
    """The document's function and class definitions as (def line, end line, size, graph node or None), 1-based,
    recording each symbol's graph node in ``node_of``.

    A definition maps by qualified name, built from how the definitions nest (``Account.balance``), so the getter,
    setter and deleter of a property all reach the graph's one ``Account.balance`` node. Failing that (no enclosing
    ranges, or a name the graph spells otherwise, like a Java overload), it maps by name to the smallest graph symbol
    whose span holds the definition's line."""
    out: list[tuple[int, int, int, str | None]] = []
    open_defs: list[tuple[int, str]] = []  # (end line, qualified name) of the definitions around this one
    for occ in sorted(
        (
            o
            for o in doc.occurrences
            if o.is_definition and o.symbol and not is_local(o.symbol) and descriptor_class(o.symbol) in ("method", "type")
        ),
        key=lambda o: (o.line, o.col),
    ):
        name = descriptor_name(occ.symbol)
        line = occ.line + 1
        end = occ.enclosing[2] + 1 if occ.enclosing else line
        while open_defs and open_defs[-1][0] < line:
            open_defs.pop()
        qual = f"{open_defs[-1][1]}.{name}" if open_defs else name
        nid = qual_ids.get((doc.path, qual)) if occ.enclosing else None
        if nid is None:
            nid = _innermost(by_name.get((doc.path, name), []), line)
        if nid is not None:
            node_of.setdefault(occ.symbol, nid)
        out.append((line, end, end - line, nid))
        if occ.enclosing:
            open_defs.append((end, qual))
    if not any(end > line for line, end, _size, _nid in out):
        return []  # no enclosing ranges: callers come from the graph's spans
    return out


def _caller(bodies: list[tuple[int, int, int, str | None]], spans: list[tuple[int, int, int, str]], line: int) -> str | None:
    """The graph symbol a call on ``line`` belongs to: the smallest function or class around it that is a graph node
    (a call in a nested function belongs to the function around it). Both sources of ranges count, since each misses
    what the other has:
    - the index's definitions: every definition it records, such as a property's getter, which the graph's one node of
      that name does not span;
    - the graph's spans: the last definition of a name, which scip-python may record only as a reference (the real
      ``def main`` after its ``@overload`` stubs).
    Both start at the ``def`` line, so a decorator belongs to the scope around the decorated definition, where it
    runs."""
    best = None
    for start, end, size, nid in (*bodies, *spans):
        if nid is not None and start <= line <= end and (best is None or size < best[0]):
            best = (size, nid)
    return best[1] if best else None


def _innermost(spans: list[tuple[int, int, int, str]], line: int) -> str | None:
    best = None
    for start, end, size, nid in spans:
        if start <= line <= end and (best is None or size < best[0]):
            best = (size, nid)
    return best[1] if best else None


def apply_scip_overlay(graph: KnowledgeGraph, index: ScipIndex | str | Path, repo_root: str | Path) -> OverlayStats:
    """Lay ``index``'s call edges (a decoded index, or the path of a .scip file) over ``graph`` in place, and report
    what changed."""
    t0 = time.perf_counter()
    repo_root = Path(repo_root)
    name = "index" if isinstance(index, ScipIndex) else str(index)
    if not isinstance(index, ScipIndex):
        index = load_index(index)
    stats = OverlayStats(name, tool=" ".join(x for x in (index.tool, index.version) if x))

    files: dict[str, str] = {}  # path -> File node id
    spans: dict[str, list[tuple[int, int, int, str]]] = defaultdict(list)  # path -> (start, end, size, node id)
    by_name: dict[tuple[str, str], list[tuple[int, int, int, str]]] = defaultdict(list)
    for n in graph.iter_nodes():
        if n.kind == NodeKind.FILE:
            files[n.file_path] = n.id
        elif n.kind in _SYMBOL_KINDS and n.start_line is not None and n.end_line is not None:
            span = (n.start_line, n.end_line, n.end_line - n.start_line, n.id)
            spans[n.file_path].append(span)
            by_name[(n.file_path, n.name)].append(span)

    in_graph = [d for d in index.documents if d.path in files]
    stats.documents, stats.documents_in_graph = len(index.documents), len(in_graph)
    exts = {e for d in index.documents for e in _SAME_LANGUAGE.get(PurePosixPath(d.path).suffix, ())}
    indexed = {d.path for d in index.documents}
    expected = sorted(p for p in files if PurePosixPath(p).suffix in exts)
    stats.files_expected = len(expected)
    stats.uncovered = [p for p in expected if p not in indexed]
    source: dict[str, list[str]] = {}
    for doc in in_graph:
        try:
            lines = (repo_root / doc.path).read_text(errors="replace").splitlines()
        except OSError:
            stats.stale.append(doc.path)
            continue
        if _is_stale(doc, lines):
            stats.stale.append(doc.path)
        else:
            source[doc.path] = lines
    stats.stale.sort()
    docs = [d for d in in_graph if d.path in source]

    qual_ids: dict[tuple[str, str], str] = {}  # (path, qualified name) -> node id; ids are path:qualname:Kind
    for n in graph.iter_nodes():
        if n.kind in _SYMBOL_KINDS and n.id.startswith(n.file_path + ":"):
            qual_ids.setdefault((n.file_path, n.id[len(n.file_path) + 1 :].rsplit(":", 1)[0]), n.id)

    # index definitions -> graph nodes, each definition with the lines its body covers
    node_of: dict[str, str] = {}  # index symbol -> node id
    bodies: dict[str, list[tuple[int, int, int, str | None]]] = {}  # path -> (def line, end line, size, node id), 1-based
    for doc in docs:
        bodies[doc.path] = _definitions(doc, spans[doc.path], by_name, qual_ids, node_of)
    defined = {occ.symbol for doc in index.documents for occ in doc.occurrences if occ.is_definition}

    # index call sites: (caller, line) -> {callee}
    sites: dict[tuple[str, int], set[str]] = defaultdict(set)
    rebinding: set[tuple[str, int]] = set()  # sites in files whose names can be bound twice (Python)
    for doc in docs:
        lines = source[doc.path]
        decorators = PurePosixPath(doc.path).suffix in _DECORATOR_EXTS
        rebinds = PurePosixPath(doc.path).suffix in _REBINDING_EXTS
        for occ in doc.occurrences:
            if occ.is_definition or not occ.symbol or is_local(occ.symbol):
                continue
            text = lines[occ.line] if occ.line < len(lines) else ""
            if _DEF_BEFORE.search(text[: occ.col]):
                continue  # `def file(` of a property setter, `def process(` shadowing an import: a definition
            after = text[occ.end_col :] + "\n" + "\n".join(lines[occ.line + 1 : occ.line + 2])
            # `@audit` applies audit, but in `@total.setter` the callable is `total.setter`, not `total`
            decorated = decorators and _DECORATOR_BEFORE.search(text[: occ.col]) and not after.startswith(".")
            if not (_CALL_AFTER.match(after) or decorated):
                continue
            callee = node_of.get(occ.symbol)
            if callee is None:
                if occ.symbol in defined:
                    stats.unmapped_callee += 1
                continue
            line = occ.line + 1
            caller = _caller(bodies[doc.path], spans[doc.path], line) or files[doc.path]
            if caller == callee:
                continue  # recursion: the plug-ins do not link a symbol to itself either
            sites[(caller, line)].add(callee)
            if rebinds:
                rebinding.add((caller, line))

    # merge, site by site
    existing: dict[tuple[str, int], list[Edge]] = defaultdict(list)
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        line = (e.metadata or {}).get("call_line")
        if line is not None:
            existing[(e.source_id, line)].append(e)
    drop: list[Edge] = []
    for (caller, line), callees in sites.items():
        here = existing.get((caller, line), [])
        stats.call_sites += len(callees)
        for callee in sorted(callees):
            match = next((e for e in here if e.target_id == callee), None)
            if match is not None:
                meta = match.metadata if match.metadata is not None else {}
                meta.setdefault("tree_sitter_tier", meta.get("resolution_tier"))
                meta["resolution_tier"] = TIER
                match.metadata, match.confidence = meta, 1.0
                stats.confirmed += 1
                continue
            # the plug-in linked a call of this name at this site to another symbol
            callee_node = graph.get_node(callee)
            rivals = [
                e
                for e in here
                if e.target_id not in callees
                and callee_node is not None
                and (t := graph.get_node(e.target_id)) is not None
                and t.name == callee_node.name
            ]
            if (caller, line) in rebinding and any((e.metadata or {}).get("resolution_tier") in _BOUND_TIERS for e in rivals):
                stats.kept += 1
                continue
            caller_node = graph.get_node(caller)
            meta = {"call_line": line, "source_line": line, "resolution_tier": TIER, "via": "scip"}
            if caller_node is not None and caller_node.kind == NodeKind.FILE:
                meta["caller_scope"] = "module"
            elif caller_node is not None and caller_node.kind == NodeKind.CLASS:
                meta["caller_scope"] = "class_body"
            graph.add_edge(Edge(caller, callee, EdgeType.CALLS, 1.0, meta))
            stats.added += 1
            drop.extend(e for e in rivals if all(e is not d for d in drop))
    stats.replaced = graph.remove_edges(drop)
    stats.seconds = time.perf_counter() - t0
    return stats
