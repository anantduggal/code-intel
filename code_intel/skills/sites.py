"""Every place a symbol is used: the graph's dependent edges joined with a word search of the source, each hit classified.

Why: an agent asked "who calls X" or "what must change if X goes" either greps, and then cannot tell ``ctx.fail(`` from
``self.fail(`` without reading each line, or asks the graph, and then trusts a list that misses what the graph cannot
see (a nested function, a dynamic call, a file the graph does not index). In our agent A/B runs, every impact answer
that used the graph and lost did so by copying the graph's list as complete. ``sites`` gives the union in one call,
with every text hit put in one class (`KINDS`) and nothing dropped, plus the graph edges no hit accounts for.

The rule behind every class: a use is closed only when the graph or the text settles it. Anything else stays open for
the reader, because an open line costs a read and a wrongly closed one can hide a caller.

The enclosing def of a Python hit comes from the source, so a call inside a nested function is credited to the nested
function, even when the graph credits the outer one.
"""

from __future__ import annotations

import functools
import os
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.advanced.resolve import edge_line
from code_intel.cli_graph.queries import node_info
from code_intel.skills.source import Match, Shape, SourceView, Span, innermost, names_itself, receiver, search, use_shape, view_of
from pipeline.dead_code import is_test_path
from pipeline.languages import all_extensions

if TYPE_CHECKING:
    from code_intel.db import KuzuAdapter

#: Edge types that make the source depend on the target, as ``callers`` reads them.
DEPENDENT_EDGES = ("CALLS", "EXTENDS", "IMPLEMENTS", "IMPORTS", "USES_TYPE")
NAME_MODE_PREFIX = "name:"
MODULE = "<module>"  # the caller name of a use at module level


class Kind(NamedTuple):
    """What a class of hits means for the answer, and how it is reported."""

    heading: str
    open: bool = False  # its lines must be read and decided before the caller list is complete
    evidence: bool = False  # a code use that can be the line a graph edge into the target stands for
    sample: bool = False  # prose: a few lines and the count


#: Every class a hit can get, in print order (``calls-other`` is printed grouped by callee).
KINDS: dict[str, Kind] = {
    "calls-target": Kind("CALLS THE TARGET (graph-confirmed)", evidence=True),
    "decorator": Kind("DECORATES WITH IT (graph-confirmed)", evidence=True),
    "unresolved-call": Kind("UNRESOLVED CALLS: read each line; the receiver's type decides", open=True, evidence=True),
    "reference": Kind("OTHER CODE REFERENCES (passed, assigned, attribute): read for indirect calls", open=True, evidence=True),
    "name-string": Kind(
        "STRING LITERALS THAT ARE EXACTLY THE NAME (getattr, registries, config keys): possible dynamic use", open=True, evidence=True
    ),
    "calls-other": Kind("CALLS ANOTHER SYMBOL WITH THIS NAME"),
    "import": Kind("IMPORTS / RE-EXPORTS", evidence=True),
    "definition": Kind("DEFINITIONS of this name"),
    "text": Kind("IN STRINGS OR COMMENTS", sample=True),
    "unindexed": Kind("FILES THE GRAPH DOES NOT INDEX (docs, config, other languages)", sample=True),
}
CLASSES = tuple(KINDS)
OPEN_CLASSES = tuple(c for c, k in KINDS.items() if k.open)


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
    how: str = ""  # how the use was matched to a graph edge: at its line, or by the receiver of the def's edge line
    note: str = ""


@dataclass
class GraphOnly:
    """A graph edge into the target from a def where no code use of a searched name appears."""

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
        """``path:def`` of each graph-confirmed call or decoration of the target (``path:<module>`` at module
        level): who uses it directly."""
        confirmed = (
            h
            for h in self.hits
            if h.cls in ("calls-target", "decorator") and h.resolved_to == self.target.id and (include_tests or not h.is_test)
        )
        return list(dict.fromkeys(f"{h.path}:{h.enclosing or MODULE}" for h in confirmed))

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

    @functools.cache
    def file_at(path: str) -> _File:
        return _File.open(adapter, root, path, path in indexed)

    matches = _search(sites, root, file_at, follow_import_aliases=follow_import_aliases and not aliases)
    covered: set[str] = set()
    for path, in_file in _by_file(matches):
        hits, cover = file_at(path).classify(in_file, edges)
        sites.hits += hits
        covered |= cover
    sites.graph_only = edges.uncovered(covered)
    sites.notes += _coverage_notes(indexed, {m.path for m in matches})
    return sites


def _search(sites: Sites, root: Path, file_at: Callable[[str], _File], *, follow_import_aliases: bool) -> list[Match]:
    """The matches of ``sites.names``; with ``follow_import_aliases``, also of the names they are imported under
    (added to ``sites.names``, with a note)."""
    if not sites.names:
        return []
    matches = search(root, sites.names)
    found = (file_at(m.path).view.import_alias(m) for m in matches) if follow_import_aliases else ()
    extra = [a for a in dict.fromkeys(found) if a and a not in sites.names]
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


def _coverage_notes(indexed: set[str], paths: set[str]) -> list[str]:
    """What the reader must know about files the graph lacks: their code uses are open, never settled."""
    if not indexed:
        return ["the graph indexes no files: every code use is open"]
    missing = sorted(p for p in paths if _is_code(p) and p not in indexed)
    if not missing:
        return []
    shown = ", ".join(missing[:5]) + (", …" if len(missing) > 5 else "")
    return [f"{len(missing)} file(s) in a language the graph parses are not in the graph (new since the build, or excluded): {shown}"]


class _Resolution(NamedTuple):
    """What the graph says a code use reaches."""

    reached: frozenset[str] = frozenset()
    how: str = ""
    note: str = ""  # for the reader, when the graph has an edge nearby but none for this line


@dataclass
class _Edges:
    """The graph's dependent edges into every symbol named like the target."""

    target: str
    at_line: dict[tuple[str, int], set[str]]  # (file, call line) -> the symbols the graph resolves that line to
    by_caller: dict[str, dict[str, set[int]]]  # caller id -> same-name symbol it calls -> the edge's recorded lines
    into_target: dict[str, GraphOnly]  # caller id -> its first edge into the target itself

    @classmethod
    def load(cls, adapter: KuzuAdapter, target: Target, names: list[str]) -> _Edges:
        """One query: every dependent edge into the target or into a symbol named like it."""
        rows = adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE (t.name IN $names OR t.id = $id) AND r.type IN $types "
            "RETURN c.id, c.file_path, r.metadata, r.type, t.id, c.is_test",
            {"names": names or [target.name], "id": target.id, "types": list(DEPENDENT_EDGES)},
        )
        edges = cls(target.id, defaultdict(set), defaultdict(lambda: defaultdict(set)), {})
        for caller, caller_file, meta, edge_type, callee, caller_is_test in rows:
            line = edge_line(meta)
            if line is not None and caller_file:
                edges.at_line[(caller_file, line)].add(callee)
                edges.by_caller[caller][callee].add(line)
            if callee and callee == target.id and caller != callee:
                edges.into_target.setdefault(caller, GraphOnly(caller, caller_file or "", line, edge_type, bool(caller_is_test)))
        return edges

    def resolve(self, m: Match, graph_def: str, shape: Shape, receivers: Mapping[int, Collection[str]]) -> _Resolution:
        """What the graph says the use at ``m`` reaches. An edge records only its first call line, so a later call in
        the same def is matched to it when the def calls one symbol of this name and on the same receiver
        (``self.fail(`` twice); a call on another receiver stays open."""
        at_line = self.at_line.get((m.path, m.line))
        if at_line:
            return _Resolution(frozenset(at_line), "edge at this line")
        callees = self.by_caller.get(graph_def, {}) if shape is not Shape.OTHER else {}
        if len(callees) == 1:
            ((callee, lines),) = callees.items()
            if any(receiver(m) in receivers.get(line, ()) for line in lines):
                return _Resolution(frozenset({callee}), f"same receiver as the def's edge at line {min(lines)}")
        if callees:
            return _Resolution(
                note="this def's calls of this name resolve to " + ", ".join(sorted(map(_short, callees))) + "; read the line"
            )
        return _Resolution()

    def uncovered(self, covered: set[str]) -> list[GraphOnly]:
        """Edges into the target from a def (or, for a module-level edge, a file) that holds no code use of the names."""
        return [
            g
            for caller, g in sorted(self.into_target.items())
            if caller not in covered and not (caller.endswith(":File") and f"file:{g.path}" in covered)
        ]


class _Use(NamedTuple):
    """How a code use is classified against the graph."""

    cls: str
    resolved_to: str = ""
    how: str = ""
    note: str = ""


@dataclass
class _File:
    """One file with hits: what the source and the graph know about it."""

    path: str
    indexed: bool  # the graph parsed it
    code: bool  # in a language the graph parses (when not indexed: new since the build, or excluded from it)
    is_test: bool
    view: SourceView
    graph_spans: list[Span]  # the graph's defs in this file

    @classmethod
    def open(cls, adapter: KuzuAdapter, root: Path, path: str, indexed: bool) -> _File:
        """Read the file and, when the graph parsed it, the graph's defs in it."""
        spans = _graph_spans(adapter, path) if indexed else []
        def_starts: dict[int, set[str]] = defaultdict(set)
        for s in spans:
            def_starts[s.start].add(_short(s.name).rsplit(".", 1)[-1])
        return cls(path, indexed, _is_code(path), is_test_path(path), view_of(root, path, def_starts), spans)

    def classify(self, matches: list[Match], edges: _Edges) -> tuple[list[Hit], set[str]]:
        """One hit per (line, class), and the graph defs (or ``file:<path>`` at module level) whose code uses can
        stand for their graph edges."""
        receivers: dict[int, set[str]] = defaultdict(set)
        for m in matches:
            receivers[m.line].add(receiver(m))
        hits: list[Hit] = []
        seen: set[tuple[int, str]] = set()
        covered: set[str] = set()
        for m in matches:
            graph_def = innermost(self.graph_spans, m.line)
            hit = self._classify(m, graph_def, edges, receivers)
            if KINDS[hit.cls].evidence:
                covered.add(graph_def or f"file:{self.path}")
            if (hit.line, hit.cls) not in seen:
                seen.add((hit.line, hit.cls))
                hits.append(hit)
        return hits, covered

    def _classify(self, m: Match, graph_def: str, edges: _Edges, receivers: Mapping[int, Collection[str]]) -> Hit:
        scope = self.view.enclosing(m.line)  # None: the source cannot tell, the graph's def stands in
        outer = _short(graph_def) if graph_def else ""
        enclosing = scope if scope is not None else outer
        lexical = self._lexical_class(m)
        if lexical == "definition" and scope is not None:
            enclosing = _scope_around_definition(enclosing, m.name)
        nested = scope is not None and bool(outer) and enclosing.startswith(outer + ".")
        use = _Use(lexical) if lexical else _code_use(m, graph_def, edges, receivers, outer if nested else "")
        return Hit(m.path, m.line, m.text.strip()[:160], use.cls, m.name, enclosing, self.is_test, use.resolved_to, use.how, use.note)

    def _lexical_class(self, m: Match) -> str:
        """The class the text alone decides, or ``""`` for a code use the graph must resolve."""
        if not self.code:
            return "unindexed"
        literal = self.view.text_at(m)
        if literal is not None:
            return "name-string" if names_itself(literal, m.name) else "text"
        if self.view.defines(m):
            return "definition"
        return "import" if self.view.imports(m) else ""


def _code_use(m: Match, graph_def: str, edges: _Edges, receivers: Mapping[int, Collection[str]], outer: str) -> _Use:
    """A call, decoration or other reference, matched to the graph's edges; open for the reader when the graph has no
    edge for it. ``outer``: the def the graph credits when the source puts the use in a def nested inside it."""
    shape = use_shape(m)
    res = edges.resolve(m, graph_def, shape, receivers)
    to_target = edges.target in res.reached
    if not res.reached or (shape is Shape.OTHER and not to_target):  # a bare mention on a line with an edge is not that edge
        return _Use("reference" if shape is Shape.OTHER else "unresolved-call", note=res.note)
    cls = ("decorator" if shape is Shape.DECORATOR else "calls-target") if to_target else "calls-other"
    note = f"the graph credits the outer def {outer}" if outer else ""
    return _Use(cls, edges.target if to_target else sorted(res.reached)[0], res.how, note)


def _scope_around_definition(enclosing: str, name: str) -> str:
    """A definition's own span encloses it; the hit belongs to the scope around that."""
    if enclosing == name:
        return ""
    return enclosing.removesuffix("." + name)


@functools.cache
def _parsed_extensions() -> frozenset[str]:
    return frozenset(all_extensions()) | {".py", ".pyi"}


def _is_code(path: str) -> bool:
    """A file in a language the graph parses."""
    return os.path.splitext(path)[1] in _parsed_extensions()


def _graph_files(adapter: KuzuAdapter) -> set[str]:
    """Source files the graph parsed: a File node in a parsed language (a YAML or Markdown file can have a File node
    too, but no symbols or edges, so its hits are text)."""
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.kind = 'File' RETURN n.file_path")
    return {r[0] for r in rows if r[0] and _is_code(r[0])}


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

_PROSE_LIMIT = 8  # prose and unindexed hits rarely decide anything: a sample, and the count
_DEFS_SHOWN = 8


def render(s: Sites, include_tests: bool = False, limit: int = 40) -> str:
    """The text report: a header, one section per class with hits, and the verdict line the skills gate on."""
    groups = s.by_class(include_tests)
    out = _header(s, groups, include_tests)
    for cls, kind in KINDS.items():
        if cls == "calls-other":
            out += _calls_other(groups[cls], is_symbol=bool(s.target.id))
        else:
            out += _section(kind.heading, groups[cls], min(limit, _PROSE_LIMIT) if kind.sample else limit)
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
    heading = (
        f"{KINDS['calls-other'].heading} ({len(hits)}): not the target, per the graph"
        if is_symbol
        else f"CALLS THE GRAPH RESOLVES, by callee ({len(hits)})"
    )
    out = ["\n" + heading]
    for callee, hs in sorted(per_callee.items(), key=lambda kv: -len(kv[1])):
        defs = sorted({h.enclosing or MODULE for h in hs})
        more = f", +{len(defs) - _DEFS_SHOWN} more" if len(defs) > _DEFS_SHOWN else ""
        out.append(f"  -> {_short(callee)} ({callee.split(':')[0]}): {len(hs)} lines in {', '.join(defs[:_DEFS_SHOWN])}{more}")
    return out


def _graph_only(edges: list[GraphOnly], limit: int) -> list[str]:
    if not edges:
        return []
    out = [
        f"\nGRAPH-ONLY ({len(edges)}): edges into the target from a def with no code use of these names (an alias, a dynamic call): read each"
    ]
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
