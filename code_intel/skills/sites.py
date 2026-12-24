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

import dataclasses
import functools
import json
import os
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from code_intel.cli_graph.queries import node_info
from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, USED_ON_VALUE, NodeKind
from code_intel.db import LINKS, GraphStore, among
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import places_at
from code_intel.mcp.formatting import doubtful_lines
from code_intel.mcp.tools.impact import DEPENDENT_EDGE_WEIGHTS
from code_intel.skills.grammar import Stands
from code_intel.skills.source import Match, Shape, SourceView, Span, innermost, names_itself, receiver, search, use_shape, view_of
from pipeline.dead_code import is_test_path
from pipeline.fingerprint import BuildManifest
from pipeline.languages import all_extensions
from pipeline.languages.of_file import LANGUAGE, with_ending

#: Edge types that make the source depend on the target, as ``callers`` reads them.
DEPENDENT_EDGES = tuple(DEPENDENT_EDGE_WEIGHTS)
NAME_MODE_PREFIX = "name:"
MODULE = "<module>"  # the caller name of a use at module level
AT_LINE = "edge at this line"  # `Hit.how`: a link of the graph stands at the use itself
FRONTEND_MOUNT = "frontend/"  # where pipeline.build stores the `--frontend` repository's paths in the graph


@dataclass(frozen=True)
class Mounts:
    """Where a graph path lives under the searched root. The build stores the ``--frontend`` repository (TS/JS) as
    ``frontend/<path>``; when that repository is the searched root or a folder in it, its paths map back, so the
    graph and the text meet on the file the agent can open."""

    to_folder: tuple[tuple[str, str], ...] = ()  # (graph path prefix, folder under the root it stands for)
    alone: bool = False  # the graph's other files are not under this root

    @classmethod
    def of(cls, db: Path, root: Path) -> Mounts:
        """The mounts the build manifest of ``db``'s graph records; none when there is no manifest or no frontend under
        ``root`` (a sibling frontend is not searched). The manifest sits in the published revision's folder, not next
        to ``db``, so it is read through `graph_dir`."""
        manifest = BuildManifest.load(graph_dir(db))
        if manifest is None or not manifest.frontend_root:
            return cls()
        try:
            rel = Path(manifest.frontend_root).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return cls()
        return cls(((FRONTEND_MOUNT, "" if rel == "." else rel + "/"),))

    @classmethod
    def by_root(cls, roots: Mapping[str, Path]) -> Iterator[tuple[Path, Mounts]]:
        """Each folder that a graph was built from, by the prefix of its paths there, with the mounts under it; one that lies in
        another is searched with that."""
        for prefix, root in roots.items():
            inside = [(p, r) for p, r in roots.items() if p != prefix and r.is_relative_to(root) and (r != root or p > prefix)]
            if not any(p != prefix and root.is_relative_to(r) and (r != root or p < prefix) for p, r in roots.items()):
                folders = [(p, f"{r.relative_to(root).as_posix()}/" if r != root else "") for p, r in inside]
                yield root, cls((*folders, *([(prefix, "")] if prefix else [])), alone=bool(prefix))

    def to_graph(self, path: str) -> str:
        """The path in the graph of a file under the searched root."""
        for prefix, folder in self.to_folder:
            if path.startswith(folder):
                return prefix + path[len(folder) :]
        return path

    def to_text(self, graph_path: str) -> str:
        """The path under the searched root of a file the graph stores as ``graph_path``."""
        for prefix, folder in self.to_folder:
            if graph_path.startswith(prefix):
                return folder + graph_path[len(prefix) :]
        return f"/{graph_path}" if self.alone else graph_path


NO_MOUNTS = Mounts()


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
    "alone": Kind("THE NAME ALONE: a method is only reached through what it belongs to; not the target", sample=True),
    "local": Kind("LOCAL NAMES: parameters, `name=` labels, locals that shadow it; not the target"),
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
    def lookup(cls, adapter: GraphStore, node_id: str) -> Target:
        """The graph node ``node_id``, or for ``name:<word>`` a bare word to search for."""
        if node_id.startswith(NAME_MODE_PREFIX):
            return cls(id="", name=node_id.removeprefix(NAME_MODE_PREFIX), kind="name")
        info = node_info(adapter, node_id)
        if "name" not in info:
            return cls(id=node_id, name=short_name(node_id))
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
    uncertain: bool = False  # the call may reach the target, or another definition of the name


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
    leads: dict[str, set[str]] = field(default_factory=dict)  # by file, the symbols of the name that its links lead to
    notes: list[str] = field(default_factory=list)
    aliases: dict[str, list[str]] = field(default_factory=dict)  # by file, the other names that an import gives the symbol there
    mounts: Mounts = field(default_factory=Mounts)  # how the report names a graph symbol's file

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
        return list(self.doubtful_callers(include_tests))

    def doubtful_callers(self, include_tests: bool) -> dict[str, bool]:
        """Each of the ``callers``, and whether all its uses are uncertain."""
        found: dict[str, bool] = {}
        for h in self.hits:
            if h.cls in ("calls-target", "decorator") and h.resolved_to == self.target.id and (include_tests or not h.is_test):
                caller = f"{h.path}:{h.enclosing or MODULE}"
                found[caller] = found.get(caller, True) and h.uncertain
        return found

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


def find_sites(
    adapter: GraphStore,
    node_id: str,
    root: Path,
    aliases: Sequence[str] = (),
    follow_import_aliases: bool = True,
    mounts: Mounts = NO_MOUNTS,
) -> Sites:
    """Join the graph's edges into ``node_id`` (and into every symbol sharing its name) with a whole-word search of the
    source under ``root``, and classify every hit. Import aliases (``import x as y``) are searched too, in the files that have them,
    unless ``aliases`` are given: these are searched everywhere. ``mounts`` maps the graph's paths to the files under ``root`` (`Mounts.of`)."""
    target = Target.lookup(adapter, node_id)
    target = dataclasses.replace(target, file_path=mounts.to_text(target.file_path))
    names = [n for n in dict.fromkeys([target.name, *aliases]) if n and re.fullmatch(r"\w+", n)]
    sites = Sites(target, names, notes=[] if names else ["the target has no plain name to search for; graph edges only"], mounts=mounts)
    edges = _Edges.load(adapter, target, names, mounts)
    indexed = _graph_files(adapter, mounts)

    spans: dict[str, list[Span]] = {}  # by the file's path in the graph

    @functools.cache
    def file_at(path: str) -> _File:
        return _File.open(root, path, spans.get(indexed.get(path, ""), []), path in indexed)

    def read_spans(matches: list[Match]) -> list[Match]:  # of all files that have one with a single question
        spans.update(_graph_spans(adapter, {indexed[m.path] for m in matches if m.path in indexed}))
        return matches

    if follow_import_aliases and not aliases and names:
        matches = _search(
            sites, root, file_at, read_spans, {link.path for link in edges.into_target.values() if not link.path.startswith("/")}
        )
    else:
        matches = read_spans(search(root, names)) if names else []
    covered: set[str] = set()
    for path, in_file in _by_file(matches):
        hits, cover = file_at(path).classify(in_file, edges)
        sites.hits += hits
        covered |= cover
    sites.graph_only, sites.leads = edges.uncovered(covered), edges.leads
    sites.notes += _coverage_notes(set(indexed), {m.path for m in matches})
    return sites


def _search(
    sites: Sites,
    root: Path,
    file_at: Callable[[str], _File],
    read_spans: Callable[[list[Match]], list[Match]],
    linked: Collection[str],
) -> list[Match]:
    """The matches of ``sites.names``, and of each other name that an import gives them (``sites.aliases``), where that is one: in the
    file of the import, and in those of the ``linked`` files that import it from there under it."""
    matches = read_spans(search(root, sites.names))
    given: dict[str, set[str]] = defaultdict(set)
    for m in matches:
        alias = file_at(m.path).view.import_alias(m)
        if alias and alias not in sites.names:
            given[m.path].add(alias)
    if not given:
        return matches
    others = sorted(set().union(*given.values()))
    found = read_spans(search(root, others, sorted({*given, *linked})))
    for m in found:
        if m.path in linked and file_at(m.path).view.imports(m):
            given[m.path].add(m.name)
    sites.aliases = {path: sorted(names) for path, names in given.items()}
    sites.names = sites.names + others
    sites.notes.append("also searched import aliases, in the files that have them: " + ", ".join(others))
    return matches + [m for m in found if m.name in given.get(m.path, ())]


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
    line: int = 0  # of the edge
    exact: bool = False  # the edge stands for this very word, by its column


@dataclass
class _Edges:
    """The graph's dependent edges into every symbol named like the target."""

    target: str
    at_line: dict[tuple[str, int], dict[str, set[int | None]]]  # (file, call line) -> the symbols it reaches, each with its columns
    at_word: dict[tuple[str, int, int], set[str]]  # the same by the column of the name
    by_caller: dict[str, dict[str, set[int]]]  # caller id -> same-name symbol it calls -> the edge's recorded lines
    into_target: dict[str, GraphOnly]  # caller id -> its first edge into the target itself
    certain: set[tuple[str, int]]  # (file, call line) where a call surely reaches the target
    of_method: bool  # the target is a method
    leads: dict[str, set[str]]  # file -> the symbols of the name that its links lead to
    # Of a line, once for all its words: their columns, and what they are looked up on where an edge to a symbol stands.
    columns: dict[tuple[str, int], frozenset[int]] = field(default_factory=dict)
    receivers: dict[tuple[str, int, str], set[str]] = field(default_factory=dict)

    @classmethod
    def load(cls, adapter: GraphStore, target: Target, names: list[str], mounts: Mounts) -> _Edges:
        """One query: every dependent edge into the target or into a symbol named like it, keyed by the caller's file
        under the searched root."""
        rows = adapter.query(
            f"SELECT a.id, a.file_path, r.metadata, r.confidence, r.type, b.id, a.is_test FROM {LINKS} "
            # The symbols first: asked of the two ends of a link in one condition, SQLite walks through every link there is.
            f"WHERE r.target IN (SELECT num FROM CodeNode WHERE name {among('names')} OR id = :id) AND r.type {among('types')} "
            # What a value can be by its use alone settles no line: the reader decides what it is.
            "AND coalesce(json_extract(r.metadata, '$.resolution_tier'), '') <> :guess ORDER BY a.id, r.type",
            {
                "names": names or [target.name],
                "id": target.id,
                "types": [*DEPENDENT_EDGES, *ASIDE_EDGES],
                "guess": USED_ON_VALUE,
            },
        )
        by_symbol = partial(defaultdict, set)
        edges = cls(
            target.id, defaultdict(by_symbol), defaultdict(set), defaultdict(by_symbol), {}, set(), target.kind == "Method", by_symbol()
        )
        for caller, graph_file, meta, confidence, edge_type, callee, caller_is_test in rows:
            caller_file = mounts.to_text(graph_file or "")
            edges.leads[caller_file].add(callee)
            places = places_at(confidence, meta)
            lines = doubtful_lines(places)
            for line, *more in places if caller_file else ():
                column = more[0] if more else None
                edges.at_line[(caller_file, line)][callee].add(column)
                if column is not None:
                    edges.at_word[(caller_file, line, column)].add(callee)
            for line in lines if caller_file else ():
                edges.by_caller[caller][callee].add(line)
            if callee and callee == target.id and caller != callee:
                first = next(iter(lines), None)
                edges.into_target.setdefault(caller, GraphOnly(caller, caller_file, first, edge_type, bool(caller_is_test)))
            if callee == target.id:
                edges.certain.update((caller_file, line) for line, doubtful in lines.items() if not doubtful)
        return edges

    def resolve(self, m: Match, graph_def: str, shape: Shape, by_line: Mapping[int, Collection[Match]]) -> _Resolution:
        """What the graph says the use at ``m`` reaches. An edge that stands at another word of the line says nothing of this one. The edges of some languages have only their first call line, so a later call in
        the same def is matched to the one edge of this name whose line has the same receiver (``self.fail(`` twice);
        a call on a receiver no edge line has, or on one two edges share, stays open."""
        at_word = self.at_word.get((m.path, m.line, m.col))
        if at_word:
            return _Resolution(frozenset(at_word), AT_LINE, line=m.line, exact=True)
        here = m.path, m.line
        if here not in self.columns:
            self.columns[here] = frozenset(other.col for other in by_line[m.line])
        words = self.columns[here]
        at_line = {symbol for symbol, columns in self.at_line.get((m.path, m.line), {}).items() if not columns <= words}
        if at_line:
            return _Resolution(frozenset(at_line), AT_LINE, line=m.line)
        callees = self.by_caller.get(graph_def, {}) if shape is not Shape.OTHER else {}
        alike = {
            c: [line for line in sorted(lines) if receiver(m) in self._receivers(m.path, line, c, by_line)] for c, lines in callees.items()
        }
        same = {c: lines[0] for c, lines in alike.items() if lines}
        if len(same) == 1:
            ((callee, line),) = same.items()
            return _Resolution(frozenset({callee}), f"same receiver as the def's edge at line {line}", line=line)
        if callees:
            return _Resolution(
                note="this def's calls of this name resolve to " + ", ".join(sorted(map(short_name, callees))) + "; read the line"
            )
        return _Resolution()

    def _receivers(self, path: str, line: int, symbol: str, by_line: Mapping[int, Collection[Match]]) -> set[str]:
        """What the name is looked up on where the edge to ``symbol`` stands: at its own word, or anywhere on the line when it has none."""
        if (path, line, symbol) not in self.receivers:
            words, columns = by_line.get(line, ()), self.at_line[(path, line)][symbol]
            self.receivers[path, line, symbol] = {receiver(m) for m in [m for m in words if m.col in columns] or words}
        return self.receivers[path, line, symbol]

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
    uncertain: bool = False


class _LineAt(NamedTuple):
    """What all matches of a line share: a file can have thousands of them, and of defs, on one line."""

    graph_def: str  # the graph's innermost def around it, or ``""``
    scope: str | None  # the source's; None: it cannot tell, the graph's def stands in
    code: str  # the line, stripped and cut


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
    def open(cls, root: Path, path: str, spans: list[Span], indexed: bool) -> _File:
        """Read the file. ``spans``: the graph's defs in it, where the graph parsed it (``indexed``)."""
        def_starts: dict[int, set[str]] = defaultdict(set)
        for s in spans:
            def_starts[s.start].add(short_name(s.name).rsplit(".", 1)[-1])
        return cls(path, indexed, indexed or _is_code(path), is_test_path(path), view_of(root, path, def_starts), spans)

    def classify(self, matches: list[Match], edges: _Edges) -> tuple[list[Hit], set[str]]:
        """One hit per (line, class), and the graph defs (or ``file:<path>`` at module level) whose code uses can
        stand for their graph edges."""
        by_line: dict[int, list[Match]] = defaultdict(list)
        for m in matches:
            by_line[m.line].append(m)
        hits: list[Hit] = []
        seen: set[tuple[int, str]] = set()
        covered: set[str] = set()
        line_at = functools.cache(self._line_at)
        for m in matches:
            at = line_at(m.line, m.text)
            graph_def = at.graph_def
            hit = self._classify(m, at, edges, by_line)
            if KINDS[hit.cls].evidence:
                covered.add(graph_def or f"file:{self.path}")
            if (hit.line, hit.cls) not in seen:
                seen.add((hit.line, hit.cls))
                hits.append(hit)
        return hits, covered

    def _line_at(self, line: int, text: str) -> _LineAt:
        return _LineAt(innermost(self.graph_spans, line), self.view.enclosing(line), text.strip()[:160])

    def _classify(self, m: Match, at: _LineAt, edges: _Edges, by_line: Mapping[int, Collection[Match]]) -> Hit:
        graph_def, scope, code = at
        outer = short_name(graph_def) if graph_def else ""
        enclosing = scope if scope is not None else outer
        lexical = self._lexical_class(m)
        if lexical == "definition":
            enclosing = _scope_around_definition(enclosing, m.name)
        nested = scope is not None and bool(outer) and enclosing.startswith(outer + ".")
        use = _Use(lexical) if lexical else _code_use(m, graph_def, edges, by_line, outer if nested else "")
        if use.cls in _SHADOWABLE and edges.target and self.view.local(m):  # open, but scope rules settle it: not
            use = _Use("local")  # the target symbol (with no symbol, in name mode, the word itself is wanted)
        if use.cls in _SHADOWABLE or (use.cls == "import" and edges.of_method):  # what the grammar can call text, or no method
            stands = self.view.stands(m)
            if stands is Stands.TEXT or (stands is Stands.ALONE and edges.of_method):
                use = _Use(stands.value)
        return Hit(m.path, m.line, code, use.cls, m.name, enclosing, self.is_test, *use[1:])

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


def _code_use(m: Match, graph_def: str, edges: _Edges, by_line: Mapping[int, Collection[Match]], outer: str) -> _Use:
    """A call, decoration or other reference, matched to the graph's edges; open for the reader when the graph has no
    edge for it. ``outer``: the def the graph credits when the source puts the use in a def nested inside it."""
    shape = use_shape(m)
    res = edges.resolve(m, graph_def, shape, by_line)
    if (
        edges.target and shape is Shape.OTHER and (receiver(m) or len(by_line[m.line]) == 1)
    ):  # as a field is used: the edge of one stands for it
        fields = {reached for reached in res.reached if reached.endswith(f":{NodeKind.FIELD}")}
        res = res._replace(reached=frozenset(fields), exact=True) if fields and edges.target not in res.reached else res
    to_target = edges.target in res.reached
    if not res.reached or (shape is Shape.OTHER and not to_target and not res.exact):  # a bare mention beside an edge is not that edge
        return _Use("reference" if shape is Shape.OTHER else "unresolved-call", note=res.note)
    cls = ("decorator" if shape is Shape.DECORATOR else "calls-target") if to_target else "calls-other"
    note = f"the graph credits the outer def {outer}" if outer else ""
    uncertain = to_target and (m.path, res.line) not in edges.certain
    return _Use(cls, edges.target if to_target else sorted(res.reached)[0], res.how, note, uncertain)


#: The open classes a local binding can settle: a bare name, never a string.
_SHADOWABLE = frozenset({"reference", "unresolved-call"})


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


def _graph_files(adapter: GraphStore, mounts: Mounts) -> dict[str, str]:
    """Source files the graph parsed, path under the searched root -> path in the graph: a File node in a parsed
    language (a YAML or Markdown file can have a File node too, but no symbols or edges, so its hits are text)."""
    rows = adapter.query("SELECT file_path, metadata FROM CodeNode WHERE kind = 'File'")
    return {mounts.to_text(r[0]): r[0] for r in rows if r[0] and _is_code(with_ending(r[0], json.loads(r[1] or "{}").get(LANGUAGE)))}


def _graph_spans(adapter: GraphStore, paths: Collection[str]) -> dict[str, list[Span]]:
    rows = adapter.query(
        f"SELECT file_path, start_line, end_line, id FROM CodeNode WHERE file_path {among('paths')} AND start_line IS NOT NULL "
        f"AND end_line IS NOT NULL AND kind NOT {among('left_out')} ORDER BY id",
        {"paths": sorted(paths), "left_out": ["File", *(kind.value for kind in ASIDE_KINDS)]},
    )
    found: dict[str, list[Span]] = defaultdict(list)
    for path, start, end, node_id in rows:
        found[path].append(Span(int(start), int(end), node_id))
    return found


def short_name(node_id: str) -> str:
    """``path:Class.method:Kind`` -> ``Class.method``."""
    parts = node_id.split(":")
    return parts[-2] if len(parts) >= 3 else node_id
