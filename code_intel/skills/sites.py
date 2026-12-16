"""Every place a symbol is used: the graph's dependent edges joined with a word search of the source, each hit classified.

Why: an agent asked "who calls X" or "what must change if X goes" either greps, and then cannot tell ``ctx.fail(`` from
``self.fail(`` without reading each line, or asks the graph, and then trusts a list that misses what the graph cannot
see (a nested function, a dynamic call, a file the graph does not index). In our agent A/B runs, every impact answer
that used the graph and lost did so by copying the graph's list as complete. ``sites`` gives the union in one call,
with every text hit put in one class and nothing dropped:

- ``calls-target``: the graph resolves the call on this line (or the only same-name call of this def) to the target;
- ``calls-other``: the graph resolves it to a different symbol with the same name (it is named);
- ``unresolved-call``: it looks like a call, and the graph has no edge for it: read the line;
- ``decorator``, ``import``, ``definition``, ``reference`` (a use that is not a call), ``name-string`` (a string literal
  that is exactly the name: ``getattr``, a registry, a config key), ``text`` (prose in a string or comment),
  ``unindexed`` (a file the graph does not cover: docs, config, other languages);
- ``graph-only``: the graph has an edge into the target from a def with no text hit of any name (an alias or a
  dynamic call).

The enclosing def of a Python hit comes from the source, so a call inside a nested function is credited to the nested
function, even when the graph credits the outer one.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.advanced.resolve import edge_line
from code_intel.cli_graph.queries import node_info
from code_intel.skills.source import (
    Match,
    SourceView,
    Span,
    import_aliases,
    innermost,
    is_import_line,
    names_itself,
    search,
    use_shape,
    view_of,
)
from pipeline.dead_code import is_test_path
from pipeline.languages import all_extensions

if TYPE_CHECKING:
    from code_intel.db import KuzuAdapter

#: Edge types that make the source depend on the target, as ``callers`` reads them.
DEPENDENT_EDGES = ("CALLS", "EXTENDS", "IMPLEMENTS", "IMPORTS", "USES_TYPE")
CLASSES = (
    "calls-target",
    "calls-other",
    "unresolved-call",
    "decorator",
    "import",
    "definition",
    "reference",
    "name-string",
    "text",
    "unindexed",
)
#: Classes the agent still has to decide by reading (with the graph-only edges): until they are, the callers are a
#: lower bound.
OPEN_CLASSES = ("unresolved-call", "reference", "name-string")
#: A code use the graph has no edge for, by its shape (`use_shape`).
_UNRESOLVED_CLASS = {"decorator": "decorator", "call": "unresolved-call", "": "reference"}
NAME_MODE_PREFIX = "name:"


@dataclass(frozen=True)
class Target:
    """The symbol whose sites are wanted; in name mode (no graph symbol) only ``name`` is set."""

    id: str
    name: str
    kind: str = ""
    file_path: str = ""
    start_line: int | None = None
    end_line: int | None = None
    is_test: bool = False
    qualified_name: str = ""

    @classmethod
    def lookup(cls, adapter: KuzuAdapter, node_id: str) -> Target:
        """The graph node ``node_id``, or for ``name:<word>`` a bare word to search for."""
        if node_id.startswith(NAME_MODE_PREFIX):
            return cls(id="", name=node_id.removeprefix(NAME_MODE_PREFIX), kind="name")
        info = node_info(adapter, node_id)
        if "name" not in info:
            return cls(id=node_id, name=_short(node_id))
        return cls(**{f: info[f] for f in cls.__dataclass_fields__})

    def describe(self) -> str:
        """``qualified name (kind, file:line)``, for a report header."""
        where = f"{self.file_path}:{self.start_line}" if self.file_path else "?"
        return f"{self.qualified_name or self.id or repr(self.name)} ({self.kind or '?'}, {where})"


@dataclass
class Hit:
    """One text match of a searched name, classified."""

    path: str
    line: int
    code: str  # the line, stripped and cut
    cls: str  # one of CLASSES
    name: str  # which searched name matched
    enclosing: str = ""  # innermost def or class around the hit ("Class.method", "outer.inner"); "" at module level
    is_test: bool = False
    resolved_to: str = ""  # node id the graph resolves this use to (calls-target / calls-other / decorator)
    how: str = ""  # "edge at this line" | "the def's only call of this name" | ""
    note: str = ""


@dataclass
class GraphOnly:
    """A graph edge into the target from a def where no searched name appears."""

    caller: str  # node id
    path: str
    line: int | None
    via: str  # the edge type
    is_test: bool


@dataclass
class Sites:
    """Every classified hit of the target's names, plus the graph edges no hit accounts for."""

    target: Target
    names: list[str]
    hits: list[Hit] = field(default_factory=list)
    graph_only: list[GraphOnly] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def by_class(self, include_tests: bool = True) -> dict[str, list[Hit]]:
        """The hits grouped by class, every class present."""
        out: dict[str, list[Hit]] = {c: [] for c in CLASSES}
        for h in self.hits:
            if include_tests or not h.is_test:
                out[h.cls].append(h)
        return out

    def callers(self, include_tests: bool = False) -> list[str]:
        """``path:def`` of each graph-confirmed call or decoration of the target: who uses it directly."""
        confirmed = (
            h
            for h in self.hits
            if h.cls in ("calls-target", "decorator")
            and h.resolved_to == self.target.id
            and h.enclosing
            and (include_tests or not h.is_test)
        )
        return list(dict.fromkeys(f"{h.path}:{h.enclosing}" for h in confirmed))

    def open_items(self, include_tests: bool = False) -> int:
        """How many lines the agent still has to decide by reading; 0 means the caller list is complete."""
        hits = sum(1 for h in self.hits if h.cls in OPEN_CLASSES and (include_tests or not h.is_test))
        return hits + sum(1 for g in self.graph_only if include_tests or not g.is_test)

    def as_dict(self) -> dict[str, Any]:
        """The JSON form (``--json``)."""
        return {
            "target": asdict(self.target),
            "names": self.names,
            "counts": {c: len(v) for c, v in self.by_class().items()} | {"graph-only": len(self.graph_only)},
            "callers": self.callers(include_tests=True),
            "hits": [asdict(h) for h in self.hits],
            "graph_only": [asdict(g) for g in self.graph_only],
            "notes": self.notes,
        }


# ------------------------------------------------------------------------------------------------ the join


def find_sites(adapter: KuzuAdapter, node_id: str, root: Path, aliases: Sequence[str] = (), follow_import_aliases: bool = True) -> Sites:
    """Join the graph's edges into ``node_id`` (and into every symbol sharing its name) with a whole-word search of the
    source under ``root``, and classify every hit. Import aliases (``import x as y``) are searched too unless
    ``aliases`` are given."""
    target = Target.lookup(adapter, node_id)
    names = [n for n in dict.fromkeys([target.name, *aliases]) if n and re.fullmatch(r"\w+", n)]
    sites = Sites(target=target, names=names, notes=[] if names else ["the target has no plain name to search for; graph edges only"])
    edges = _Edges.load(adapter, target, names)
    indexed = _graph_files(adapter)
    matches = _search(sites, root, follow_import_aliases=follow_import_aliases and not aliases)
    covered: set[str] = set()
    for path, in_file in _by_file(matches):
        hits, cover = _File.open(adapter, root, path, path in indexed).classify(in_file, edges, target.id)
        sites.hits += hits
        covered |= cover
    sites.graph_only = edges.uncovered(covered)
    if not indexed:
        sites.notes.append("the graph indexes no files: every hit is text only")
    return sites


def _search(sites: Sites, root: Path, *, follow_import_aliases: bool) -> list[Match]:
    """The matches of ``sites.names``; with ``follow_import_aliases``, also of the names they are imported under
    (added to ``sites.names``, with a note)."""
    if not sites.names:
        return []
    matches = search(root, sites.names)
    extra = import_aliases(matches, sites.names) if follow_import_aliases else []
    if extra:
        sites.names = sites.names + extra
        sites.notes.append("also searched import aliases: " + ", ".join(extra))
        matches += search(root, extra)
    return matches


def _by_file(matches: list[Match]) -> Iterator[tuple[str, list[Match]]]:
    """The matches per file, files in path order, each file's matches in line order."""
    per_file: dict[str, list[Match]] = defaultdict(list)
    for m in matches:
        per_file[m.path].append(m)
    for path in sorted(per_file):
        yield path, sorted(per_file[path])


@dataclass
class _Edges:
    """The graph's dependent edges into every symbol named like the target."""

    at_line: dict[tuple[str, int], set[str]]  # (file, call line) -> the symbols the graph resolves that line to
    by_caller: dict[str, set[str]]  # caller id -> the same-name symbols it calls
    into_target: dict[str, GraphOnly]  # caller id -> its first edge into the target itself

    @classmethod
    def load(cls, adapter: KuzuAdapter, target: Target, names: list[str]) -> _Edges:
        """One query: every dependent edge into the target or into a symbol named like it."""
        rows = adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE (t.name IN $names OR t.id = $id) AND r.type IN $types "
            "RETURN c.id, c.file_path, r.metadata, r.type, t.id, c.is_test",
            {"names": names or [target.name], "id": target.id, "types": list(DEPENDENT_EDGES)},
        )
        edges = cls(defaultdict(set), defaultdict(set), {})
        for caller, caller_file, meta, edge_type, callee, caller_is_test in rows:
            line = edge_line(meta)
            if line is not None and caller_file:
                edges.at_line[(caller_file, line)].add(callee)
            edges.by_caller[caller].add(callee)
            if callee and callee == target.id and caller != callee:
                edges.into_target.setdefault(caller, GraphOnly(caller, caller_file or "", line, edge_type, bool(caller_is_test)))
        return edges

    def resolve(self, m: Match, graph_def: str, shape: str) -> tuple[set[str], str, str]:
        """What the graph says the use at ``m`` reaches: (symbols, how it was matched, a note for the reader). An edge
        records only its first call line, so a later call in the same def matches when the def calls exactly one
        symbol of this name."""
        at_line = self.at_line.get((m.path, m.line), set())
        if at_line:
            return at_line, "edge at this line", ""
        same = self.by_caller.get(graph_def, set()) if graph_def and shape else set()
        if len(same) == 1:
            return same, "the def's only call of this name", ""
        if len(same) > 1:
            return set(), "", "this def calls " + ", ".join(sorted(_short(t) for t in same)) + "; read the line"
        return set(), "", ""

    def uncovered(self, covered: set[str]) -> list[GraphOnly]:
        """Edges into the target from a def (or, for a module-level edge, a file) that holds no text hit."""
        return [
            g
            for caller, g in sorted(self.into_target.items())
            if caller not in covered and not (caller.endswith(":File") and f"file:{g.path}" in covered)
        ]


@dataclass
class _File:
    """One file with hits: what the source and the graph know about it."""

    path: str
    indexed: bool  # the graph parsed it
    is_test: bool
    view: SourceView
    graph_spans: list[Span]  # the graph's defs in this file

    @classmethod
    def open(cls, adapter: KuzuAdapter, root: Path, path: str, indexed: bool) -> _File:
        """Read the file and, when the graph parsed it, the graph's defs in it."""
        return cls(path, indexed, is_test_path(path), view_of(root, path), _graph_spans(adapter, path) if indexed else [])

    def classify(self, matches: list[Match], edges: _Edges, target_id: str) -> tuple[list[Hit], set[str]]:
        """One hit per (line, class), and the graph defs (or ``file:<path>`` at module level) that hold a hit."""
        hits: list[Hit] = []
        seen: set[tuple[int, str]] = set()
        covered: set[str] = set()
        for m in matches:
            graph_def = innermost(self.graph_spans, m.line)
            covered.add(graph_def or f"file:{self.path}")
            hit = self._classify(m, graph_def, edges, target_id)
            if (hit.line, hit.cls) not in seen:
                seen.add((hit.line, hit.cls))
                hits.append(hit)
        return hits, covered

    def _classify(self, m: Match, graph_def: str, edges: _Edges, target_id: str) -> Hit:
        scope = self.view.enclosing(m.line)  # None: the source cannot tell, the graph's def stands in
        enclosing = scope if scope is not None else _short(graph_def) if graph_def else ""
        hit = Hit(m.path, m.line, m.text.strip()[:160], "reference", m.name, enclosing=enclosing, is_test=self.is_test)
        hit.cls = self._lexical_class(m)
        if hit.cls == "definition" and scope is not None:
            hit.enclosing = _scope_around_definition(enclosing, m.name)
        if not hit.cls:
            _classify_code_use(hit, m, graph_def, edges, target_id, scoped=scope is not None)
        return hit

    def _lexical_class(self, m: Match) -> str:
        """The class the text alone decides, or ``""`` for a code use the graph must resolve."""
        literal = self.view.text_at(m)
        if self.indexed and literal and names_itself(literal, m.name):
            return "name-string"
        if not self.indexed:
            return "unindexed"
        if literal is not None:
            return "text"
        if self.view.defines(m):
            return "definition"
        return "import" if is_import_line(m.text) else ""


def _classify_code_use(hit: Hit, m: Match, graph_def: str, edges: _Edges, target_id: str, *, scoped: bool) -> None:
    """A call, decoration or other reference: matched to the graph's edges, or left for the reader."""
    shape = use_shape(m)
    reached, how, hit.note = edges.resolve(m, graph_def, shape)
    if not (reached and (shape or target_id in reached)):  # a bare mention on a line with an edge is not that edge
        hit.cls = _UNRESOLVED_CLASS[shape]
        return
    hit.cls = "decorator" if shape == "decorator" else "calls-target" if target_id in reached else "calls-other"
    hit.resolved_to = target_id if target_id in reached else sorted(reached)[0]
    hit.how = how
    outer = _short(graph_def)
    if scoped and graph_def and hit.enclosing.startswith(outer + "."):
        hit.note = f"the graph credits the outer def {outer}"


def _scope_around_definition(enclosing: str, name: str) -> str:
    """A definition's own span encloses it; the hit belongs to the scope around that."""
    if enclosing == name:
        return ""
    return enclosing.removesuffix("." + name)


def _graph_files(adapter: KuzuAdapter) -> set[str]:
    """Source files the graph parsed: a File node with a parsed language's extension (a YAML or Markdown file can have
    a File node too, but no symbols or edges, so its hits are text)."""
    exts = frozenset(all_extensions()) | {".py", ".pyi"}
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.kind = 'File' RETURN n.file_path")
    return {r[0] for r in rows if r[0] and os.path.splitext(r[0])[1] in exts}


def _graph_spans(adapter: KuzuAdapter, path: str) -> list[Span]:
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path = $f AND n.start_line IS NOT NULL AND n.end_line IS NOT NULL "
        "AND n.kind <> 'File' RETURN n.start_line, n.end_line, n.id",
        {"f": path},
    )
    return [Span(int(r[0]), int(r[1]), r[2]) for r in rows]


def _short(node_id: str) -> str:
    """``path:Class.method:Kind`` -> ``Class.method``."""
    parts = node_id.split(":")
    return parts[-2] if len(parts) >= 3 else node_id


# ------------------------------------------------------------------------------------------------ rendering

#: Section headings in print order; calls-other and graph-only have their own grouped sections after the first five.
_HEADINGS = {
    "calls-target": "CALLS THE TARGET (graph-confirmed)",
    "decorator": "DECORATES WITH IT",
    "unresolved-call": "UNRESOLVED CALLS: read each line; the receiver's type decides",
    "reference": "OTHER CODE REFERENCES (passed, assigned, attribute): read for indirect calls",
    "name-string": "STRING LITERALS THAT ARE EXACTLY THE NAME (getattr, registries, config keys): possible dynamic use",
    "import": "IMPORTS / RE-EXPORTS",
    "definition": "DEFINITIONS of this name",
    "text": "IN STRINGS OR COMMENTS",
    "unindexed": "FILES THE GRAPH DOES NOT INDEX (docs, config, other languages)",
}
_FIRST_SECTIONS = ("calls-target", "decorator", "unresolved-call", "reference", "name-string")
_LAST_SECTIONS = ("import", "definition", "text", "unindexed")
_PROSE_LIMIT = 8  # prose and unindexed hits rarely decide anything: a sample, and the count
_DEFS_SHOWN = 8


def render(s: Sites, include_tests: bool = False, limit: int = 40) -> str:
    """The text report: a header, one section per class with hits, and the verdict line the skills gate on."""
    groups = s.by_class(include_tests)
    out = _header(s, groups, include_tests)
    for cls in _FIRST_SECTIONS:
        out += _section(_HEADINGS[cls], groups[cls], limit)
    out += _calls_other(groups["calls-other"], is_symbol=bool(s.target.id))
    for cls in _LAST_SECTIONS:
        out += _section(_HEADINGS[cls], groups[cls], limit if cls in ("import", "definition") else min(limit, _PROSE_LIMIT))
    out += _graph_only([g for g in s.graph_only if include_tests or not g.is_test], limit)
    out += ["", *_verdict(s, include_tests)]
    return "\n".join(out) + "\n"


def _header(s: Sites, groups: dict[str, list[Hit]], include_tests: bool) -> list[str]:
    tests_hidden = 0 if include_tests else sum(1 for h in s.hits if h.is_test)
    shown = sum(len(v) for v in groups.values())
    return [
        f"sites of {s.target.describe()}; names searched: " + ", ".join(s.names),
        f"{shown} text hits classified"
        + (f" (+{tests_hidden} in tests: --tests lists them)" if tests_hidden else "")
        + "; nothing is dropped.",
        *(f"note: {note}" for note in s.notes),
    ]


def _section(heading: str, hits: list[Hit], limit: int) -> list[str]:
    if not hits:
        return []
    out = [f"\n{heading} ({len(hits)})"]
    for h in hits[:limit]:
        where = f"in {h.enclosing}" if h.enclosing else "at module level"
        out.append(f"  {h.path}:{h.line}  {where}{' [test]' if h.is_test else ''}  {h.code[:100]}" + (f"  [{h.note}]" if h.note else ""))
    if len(hits) > limit:
        out.append(f"  … {len(hits) - limit} more (--limit)")
    return out


def _calls_other(hits: list[Hit], *, is_symbol: bool) -> list[str]:
    """Calls the graph resolves to other symbols, one line per callee, most-called first."""
    if not hits:
        return []
    per_callee: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        per_callee[h.resolved_to].append(h)
    out = [
        f"\nCALLS ANOTHER SYMBOL WITH THIS NAME ({len(hits)}): not the target, per the graph"
        if is_symbol
        else f"\nCALLS THE GRAPH RESOLVES, by callee ({len(hits)})"
    ]
    for callee, hs in sorted(per_callee.items(), key=lambda kv: -len(kv[1])):
        defs = sorted({h.enclosing or "<module>" for h in hs})
        more = f", +{len(defs) - _DEFS_SHOWN} more" if len(defs) > _DEFS_SHOWN else ""
        out.append(f"  -> {_short(callee)} ({callee.split(':')[0]}): {len(hs)} lines in {', '.join(defs[:_DEFS_SHOWN])}{more}")
    return out


def _graph_only(edges: list[GraphOnly], limit: int) -> list[str]:
    if not edges:
        return []
    out = [f"\nGRAPH-ONLY ({len(edges)}): a {edges[0].via} edge into the target from a def with no text hit (alias, dynamic call): read it"]
    out += [f"  {g.path}:{g.line or '?'}  in {_short(g.caller)}  ({g.via})" for g in edges[:limit]]
    return out


def _verdict(s: Sites, include_tests: bool) -> list[str]:
    """The last lines: the confirmed callers and the number of lines still open (the skills' gate reads ``Open: 0``)."""
    n_open = s.open_items(include_tests)
    if not s.target.id:
        return [f"Name mode (no graph symbol): {n_open} code line(s) to decide by reading; every hit is listed above."]
    callers = s.callers(include_tests)
    complete = (
        "The caller list is complete for these names." if n_open == 0 else "Until they are decided, the caller list is a lower bound."
    )
    return [
        f"Direct callers, graph-confirmed ({len(callers)}): " + (", ".join(callers) if callers else "none"),
        f"Open: {n_open} line(s) to decide by reading (unresolved calls, other references, name strings, graph-only). {complete}",
    ]
