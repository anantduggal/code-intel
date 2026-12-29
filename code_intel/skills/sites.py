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
import operator
import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.cli_graph.queries import node_info
from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore, among
from code_intel.freshness.revisions import graph_dir
from code_intel.freshness.seen import Seen
from code_intel.graph import CONFIDENT, KnowledgeGraph, Place, places_at
from code_intel.mcp.formatting import doubtful_lines
from code_intel.mcp.tools.impact import DEPENDENT_EDGE_WEIGHTS
from code_intel.models import Node, can_be_run, is_aside, is_property, is_variable
from code_intel.skills.beside import says_nothing_of
from code_intel.skills.grammar import THROUGH_ITS_OWNER, Stands
from code_intel.skills.reach import Reach
from code_intel.skills.source import (
    STANDS_FIRST,
    Match,
    Shape,
    SourceView,
    Span,
    first_on_line,
    innermost,
    is_a_name,
    is_bare,
    names_itself,
    receiver,
    runs_as_text,
    search,
    use_shape,
    view_of,
)
from code_intel.skills.words import files_that_can_hold
from pipeline.fingerprint import BuildManifest
from pipeline.languages import all_extensions, code_that_can_use
from pipeline.languages.go_of_a_library import NOTED_IN, NOTES
from pipeline.languages.of_file import LANGUAGE, as_file_says, suffix, with_ending
from pipeline.test_paths import is_test_path
from pipeline.ts_file_walker import _TS_EXTENSIONS
from pipeline.ts_import_liveness import import_liveness
from pipeline.ts_parser import DECLARED

if TYPE_CHECKING:
    from code_intel.skills.titles import Titles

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
    "calls-itself": Kind("CALLS ITSELF (graph-confirmed)", evidence=True),
    "decorator": Kind("DECORATES WITH IT (graph-confirmed)", evidence=True),
    "unresolved-call": Kind("UNRESOLVED CALLS: read each line; the receiver's type decides", open=True, evidence=True),
    "reference": Kind("OTHER CODE REFERENCES (passed, assigned, attribute): read for indirect calls", open=True, evidence=True),
    "name-string": Kind(
        "STRINGS THAT ARE THE NAME (getattr, registries, config keys) OR RUN IT (python -c, eval): possible dynamic use",
        open=True,
        evidence=True,
    ),
    "calls-other": Kind("CALLS ANOTHER SYMBOL WITH THIS NAME"),
    "linked": Kind("NAMED WITHOUT A CALL (passed, assigned, attribute), and the graph knows whose name it is"),
    "itself": Kind("INSIDE ITSELF: where a method or a field of it begins; no user, and a rename edits it"),
    "import": Kind("IMPORTS / RE-EXPORTS", evidence=True),
    "definition": Kind("DEFINITIONS of this name"),
    "alone": Kind("THE NAME ALONE: a method is only reached through what it belongs to; not the target", sample=True),
    "local": Kind("LOCAL NAMES: parameters, `name=` labels, locals that shadow it; not the target"),
    "closes": Kind("THE END OF AN ELEMENT: its beginning is the use", sample=True),
    "module": Kind("A MODULE OF THIS NAME, in the path of an import; not the target", sample=True),
    "elsewhere": Kind("ANOTHER ONE BY THE RULES OF THE LANGUAGE: the target cannot be named there", sample=True),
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

    def has_source_name(self) -> bool:
        """Go blank identifiers and Rust unnamed items have no spelling that names them in code."""
        return self.name != "_" or not self.file_path.endswith((".go", ".rs"))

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
    resolved_to: str = ""  # node id the graph resolves this use to (calls-target / calls-other / linked / decorator)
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
    unknown: list[str] = field(default_factory=list)  # files that name it, in a language the graph parses, that are not in the graph
    beside: list[Match] = field(default_factory=list)  # the places in files of no language that the graph parses
    unjudged: dict[str, int] = field(
        default_factory=dict
    )  # by file of code, how many lines have the name, where ``enough`` were open before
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
    return find_sites_of_each(adapter, [node_id], root, aliases, follow_import_aliases, mounts)[0]


def find_sites_of_each(
    adapter: GraphStore,
    node_ids: Sequence[str],
    root: Path,
    aliases: Sequence[str] = (),
    follow_import_aliases: bool = True,
    mounts: Mounts = NO_MOUNTS,
    alike: Sequence[Sequence[str]] | None = None,
    means: Callable[[str, str], bool | None] | None = None,
    seen: Seen | None = None,
    enough: Mapping[str, Callable[[Collection[Hit]], bool]] | None = None,
) -> list[Sites]:
    """`find_sites` of several symbols at the cost of little more than one: the graph is asked once for all of them, and each file is
    read and parsed once, one after the other, so that never more than one is held. ``alike``: for each symbol all of its name that are asked
    for with it: a use of one of them is none of another thing. ``means``: for who wants only the places of which no link says what is meant,
    whether a link to the one symbol means the other, None where it may; a file with no such place is not opened, and docs are not searched, for
    nothing in them is such a place. ``enough``: by symbol, whether these hits leave more lines open than an answer can hold. From there on a file
    of code is not opened for it, and its lines are counted."""
    each = []
    for node_id, others in zip(node_ids, alike or [()] * len(node_ids), strict=True):
        target, *more = (Target.lookup(adapter, i) for i in (node_id, *(other for other in others if other != node_id)))
        target, *more = (dataclasses.replace(one, file_path=mounts.to_text(one.file_path)) for one in (target, *more))
        names = [n for n in dict.fromkeys([target.name, *aliases]) if is_a_name(n)] if target.has_source_name() else []
        notes = [] if names else ["the target has no plain name to search for; graph edges only"]
        each.append(
            _Question(
                Sites(target, names, notes=notes, mounts=mounts),
                _Edges(target.id, target.kind == "Method", frozenset(one.id for one in (target, *more) if one.id)),
                [*map(Reach, (target, *more))],
                enough[node_id] if enough is not None else None,
            )
        )
    _Edges.load(adapter, [(q.edges, {*q.sites.names, q.sites.target.name}) for q in each if q.sites.target.has_source_name()], root, mounts)
    files = _Files(adapter, root, mounts)
    names = {name for q in each for name in q.sites.names}
    holding, unknown, stamps = files_that_can_hold(adapter, root, mounts, names, seen)
    names_in: dict[str, set[str]] = defaultdict(set)
    for name in names:
        for path in holding[name]:
            names_in[path].add(name)
    names_in |= dict.fromkeys(unknown, names)
    if means is not None:
        names_in = {path: its for path, its in names_in.items() if path in files.indexed or not says_nothing_of(path)}
    asking: dict[str, list[_Question]] = defaultdict(list)
    for q in each:
        for name in q.sites.names:
            asking[name].append(q)

    def asked_in(by_name: Iterable[str]) -> list[_Question]:
        return list({id(q): q for name in by_name for q in asking.get(name, ())}.values())

    found = files.search(names_in, names, stamps)
    if means is not None:
        found = {path: by_name for path, by_name in found.items() if not _is_settled(by_name, asked_in(by_name), means)}

    def is_wanted(path: str, by_name: dict[str, list[Match]]) -> bool:
        if path not in files.indexed:
            return True  # new since the build, or no code: there no link says anything
        wanting = [q for q in asked_in(by_name) if not q.has_enough(path, by_name)]  # each is asked, for it counts the lines
        return bool(wanting)

    for file, matches in files.each(found, names, is_wanted):
        for q in asked_in(matches):
            if file.path not in q.sites.unjudged and q.take(file, matches, q.sites.names) and follow_import_aliases and not aliases:
                q.note_other_names(file)
    if renamed := [(q, set().union(*q.other_names.values())) for q in each if q.other_names]:
        where = {path for q, _ in renamed for path in (*q.other_names, *q.linked)}
        others = {name for _, names in renamed for name in names}
        for file, matches in files.each(files.search(dict.fromkeys(where, others), others, {}), others, known=names):
            for q, names in renamed:
                if file.path in q.linked:
                    q.note_imported_names(file, matches, names)
                q.take(file, matches, q.other_names.get(file.path, ()))
    return [q.answer(files.indexed) for q in each]


def _is_settled(by_name: Mapping[str, Collection[Match]], each: Iterable[_Question], means: Callable[[str, str], bool | None]) -> bool:
    """Whether links say what is meant at each of the places of the names in a file, or the symbol is defined there: then there is nothing to
    read in it. An import of the symbol says nothing, for it can give it another name there."""

    def is_(m: Match, q: _Question) -> bool:
        if any(one.asks_its_file and one.target.file_path == m.path for one in q.reach):
            return False
        if q.edges.can_open(m.path, m.line):
            return False
        here = m.path, m.line, m.col
        said = {means(to, q.edges.target) for to in q.edges.at_word.get(here, ())}
        if (True in said and here not in q.edges.imports) or said == {False}:
            return True
        return (m.path, m.line) == (q.sites.target.file_path, q.sites.target.start_line)

    return all(is_(m, q) for q in each for name in q.sites.names for m in by_name.get(name, ()))


_WORD = re.compile(r"[\w$]+")
_Found = dict[str, dict[str, list[Match]]]  # by file and name


class _Files:
    """The files under ``root``, and what the graph has of them."""

    def __init__(self, adapter: GraphStore, root: Path, mounts: Mounts) -> None:
        self._adapter, self._root = adapter, root
        self.indexed = adapter.once(("files of the graph", mounts), lambda: _graph_files(adapter, mounts))
        self._mounts = mounts

    @functools.cached_property
    def titles(self) -> Titles:
        from code_intel.skills.titles import Titles  # here: the grammars take 0.1 s to load, and most questions meet no such text

        return Titles(self._root, functools.partial(_leads_to, self._adapter, self._mounts, self.indexed))

    def search(self, names_in: Mapping[str, Collection[str]], all_names: Collection[str], stamps: Mapping[str, list[int] | None]) -> _Found:
        """The places in the text of each file of the names that are looked for in it."""
        found: _Found = {}
        every = sorted(all_names)
        for path, names in sorted(names_in.items()):
            stamp = stamps.get(path)
            changed = (stamp, every) if stamp is not None and len(names) < len(every) else None
            for m in search(self._root, sorted(names), [path], if_changed=changed) if names else ():
                found.setdefault(m.path, {}).setdefault(m.name, []).append(m)
        return found

    def each(
        self,
        found: _Found,
        names: Collection[str],
        is_wanted: Callable[[str, dict[str, list[Match]]], bool] = lambda path, by_name: True,
        known: Collection[str] = (),
    ) -> Iterator[tuple[_File, dict[str, list[Match]]]]:
        """Each file that has one of these names, in path order, read when it is its turn, if it ``is_wanted`` then. ``known``: the names whose
        places there were found before, and are judged once more."""
        paths = sorted(path for path, by_name in found.items() if not by_name.keys().isdisjoint(names))
        spans = _graph_spans(self._adapter, {self.indexed[path] for path in paths if path in self.indexed})
        fields, owners = (of(self._adapter, {*names, *known}) for of in (_fields_of_a_name, _owners_of_members))
        theirs = _words_of_a_library(self._adapter, (self.indexed[path] for path in paths if path in self.indexed), {*names, *known})
        for path in paths:
            if not is_wanted(path, found[path]):
                continue
            stored = self.indexed.get(path, "")
            there = theirs.get(stored, {}), fields.get(stored, {}), owners.get(stored, {})
            yield _File.open(self._root, path, spans.get(stored, []), path in self.indexed, *there, lambda: self.titles), found[path]


@dataclass
class _Question:
    """One symbol whose uses are looked for, while the files go by."""

    sites: Sites
    edges: _Edges
    reach: list[Reach]  # of it, and of those of its name that are asked for with it
    enough: Callable[[Collection[Hit]], bool] | None = None
    is_full: bool = False  # it had ``enough``
    matches: dict[str, list[Match]] = field(default_factory=dict)  # by file
    found: dict[str, tuple[list[Hit], dict[int, str]]] = field(default_factory=dict)  # by file, what `_File.classify` says of them
    other_names: dict[str, set[str]] = field(default_factory=dict)  # by file, what an import calls it there
    handed_on: bool = False  # an open line may do that

    @functools.cached_property
    def linked(self) -> set[str]:
        """The files under the searched root that have a link into it."""
        return {link.path for link in self.edges.into_target.values() if not link.path.startswith("/")}

    def take(self, file: _File, matches: Mapping[str, list[Match]], names: Collection[str]) -> bool:
        """Classifies the matches of ``names`` in the file, with those that it has there already. Whether there are any."""
        here = [m for name in names for m in matches.get(name, ())]
        if here:
            self.matches[file.path] = sorted([*self.matches.get(file.path, ()), *here], key=operator.attrgetter("line", "col"))
            self.reach = [one.read_in(file.view) if one.target.file_path == file.path else one for one in self.reach]
            hits, _ = self.found[file.path] = file.classify(self.matches[file.path], self.edges, self.reach)
            self.handed_on = self.handed_on or (bool(self.edges.reads_a_field) and self._is_handed_on(file, hits))
            if (
                self.enough is not None
                and not self.is_full
                and all(not one.asks_its_file or one.target.file_path in self.found for one in self.reach)
            ):
                self.is_full = self.enough(self._where_it_can_be_named(hits))
        return bool(here)

    def has_enough(self, path: str, by_name: Mapping[str, list[Match]]) -> bool:
        """Whether nothing in this file is judged for it. Then its lines are counted."""
        if self.is_full and _is_code(path):
            self.sites.unjudged[path] = len({m.line for name in self.sites.names for m in by_name.get(name, ())})
            return True
        return False

    def _is_handed_on(self, file: _File, hits: list[Hit]) -> bool:
        """Whether an open word of the file may take a method that is asked for: ``Box(x.price)``, ``getattr(x, "price")``, for nobody knows the type
        of ``x``. Of a function a link says who hands it on, and in TypeScript of a method, too: there a type is a shape, and each ``x.execute``
        could be of each class that has one."""
        if not any(_can_use(f"code{file.ending}:", method) for method in self.edges.methods):
            return False
        lines = {hit.line for hit in hits if hit.cls in ("reference", "name-string")}
        return any(
            m.line in lines
            and (m.path, m.line, m.col) not in self.edges.at_word
            and ((theirs := file.theirs.get((m.line, m.col))) is None or theirs.can_be(self.edges.asked))
            and file.view.takes_the_member(m)
            for m in self.matches[file.path]
        )

    def note_other_names(self, file: _File) -> None:
        """What the imports of the file rename it to."""
        if others := {alias for m in self.matches[file.path] if (alias := file.view.import_alias(m)) and alias not in self.sites.names}:
            self.other_names[file.path] = others

    def note_imported_names(self, file: _File, matches: Mapping[str, list[Match]], names: Collection[str]) -> None:
        """Under which of these other names the file imports it from where it has that name."""
        if others := {name for name in names if any(file.view.imports(m) for m in matches.get(name, ()))}:
            self.other_names.setdefault(file.path, set()).update(others)

    def answer(self, indexed: Collection[str]) -> Sites:
        """``indexed``: the files that the graph has."""
        sites, covered = self.sites, set[str]()
        if self.handed_on:
            self._open_what_a_field_settled()
        for _, (found, around) in sorted(self.found.items()):
            hits = self._where_it_can_be_named(found)
            sites.hits += hits
            covered.update(around[hit.line] for hit in hits if KINDS[hit.cls].evidence)
        if self.other_names:
            others = sorted(set().union(*self.other_names.values()))
            sites.aliases = {path: sorted(names) for path, names in self.other_names.items()}
            sites.names = sites.names + others
            sites.notes.append("also searched import aliases, in the files that have them: " + ", ".join(others))
        sites.graph_only, sites.leads = self.edges.uncovered(covered), self.edges.leads
        sites.unknown = sorted(path for path in self.matches if _is_code(path) and path not in indexed)
        sites.beside = [m for path, here in sorted(self.matches.items()) if not (_is_code(path) or path in indexed) for m in here]
        sites.notes += _coverage_notes(indexed, sites.unknown)
        return sites

    def _where_it_can_be_named(self, hits: list[Hit]) -> list[Hit]:
        """The hits of a file, those as ``elsewhere`` that stand where the language lets nobody name it: known once each file was read, for the
        one that defines it can be the last."""
        if not self.edges.target or all(one.home is None for one in self.reach):
            return hits
        said: dict[tuple[int, str], Hit] = {}
        for hit in hits:
            if hit.cls in _NAMES_IT and not any(one.holds(hit.path, hit.line) for one in self.reach):
                hit = dataclasses.replace(hit, cls="elsewhere", note="")
            said.setdefault((hit.line, hit.cls), hit)
        return [*said.values()]

    def _open_what_a_field_settled(self) -> None:
        """Once an open word may hand a method on (``x.price`` without a call), a field of the name can hold it: then who reads one settles
        no line. Who sets one uses nothing of the name, and what else the line has stands beside that: one hit speaks for all its words that are
        another symbol, ``keep(req.Header, till.Header)``."""
        for path, (hits, _) in self.found.items():
            there = {(hit.line, hit.cls) for hit in hits}
            for i, hit in reversed([*enumerate(hits)]):
                if hit.cls != "calls-other" or not self.edges.can_open(path, hit.line):
                    continue
                of_the_field = is_aside(hit.resolved_to)
                if any(_can_use(hit.resolved_to if of_the_field else f"{path}:", method) for method in self.edges.methods):
                    cls = "unresolved-call" if f"{hit.name}(" in hit.code else "reference"
                    opened = [dataclasses.replace(hit, cls=cls, resolved_to="", how="")] if (hit.line, cls) not in there else []
                    is_alone = of_the_field and (path, hit.line) not in self.edges.sets_a_field
                    hits[i : i + 1] = opened if is_alone else [hit, *opened]


def _coverage_notes(indexed: Collection[str], missing: list[str]) -> list[str]:
    """What the reader must know about files the graph lacks: their code uses are open, never settled."""
    if not indexed:
        return ["the graph indexes no files: every code use is open"]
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
    of_method: bool  # the target is a method
    asked: frozenset[str] = frozenset()  # the target, and the symbols of its name that are asked for with it
    methods: Collection[str] = ()  # those of them of which an open line can say that it hands one on (`_Question._is_handed_on`)
    members: Collection[str] = ()  # those without code of their own, which hold the target as a field does
    reads_a_field: set[tuple[str, int]] = field(default_factory=set)  # (file, line) where one is read
    sets_a_field: set[tuple[str, int]] = field(default_factory=set)  # and where one is set
    #: (file, call line) -> the symbols it reaches, each with its columns
    at_line: dict[tuple[str, int], dict[str, set[int | None]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    at_word: dict[tuple[str, int, int], set[str]] = field(default_factory=lambda: defaultdict(set))  # the same by the column of the name
    imports: set[tuple[str, int, int]] = field(default_factory=set)  # those of them where an import stands
    recursive: dict[tuple[str, int, int | None], bool] = field(default_factory=dict)  # doubtful by site
    #: caller id -> same-name symbol it calls -> the edge's recorded lines
    by_caller: dict[str, dict[str, set[int]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    into_target: dict[str, GraphOnly] = field(default_factory=dict)  # caller id -> its first edge into the target itself
    certain: set[tuple[str, int]] = field(default_factory=set)  # (file, call line) where a call surely reaches the target
    leads: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # file -> the symbols of the name that its links lead to
    # Of a line, once for all its words: their columns, and what they are looked up on where an edge to a symbol stands.
    columns: dict[tuple[str, int], frozenset[int]] = field(default_factory=dict)
    receivers: dict[tuple[str, int, str], set[str]] = field(default_factory=dict)

    @staticmethod
    def load(adapter: GraphStore, each: Sequence[tuple[_Edges, Collection[str]]], root: Path, mounts: Mounts) -> None:
        """One query for all: every dependent edge into a symbol that has one of the names, which the target has, too, keyed by the
        caller's file under the searched root."""
        by_name: dict[str, list[_Edges]] = defaultdict(list)
        for edges, names in each:
            for name in names:
                by_name[name].append(edges)
        rows = adapter.query(
            f"SELECT a.id, a.file_path, r.metadata, r.confidence, r.type, b.id, b.name, a.is_test FROM {LINKS} "
            # The symbols first: asked of the two ends of a link in one condition, SQLite walks through every link there is.
            f"WHERE r.target IN (SELECT num FROM CodeNode WHERE name {among('names')}) AND r.type {among('types')} "
            # What a value can be by its use alone settles no line: the reader decides what it is.
            "AND coalesce(json_extract(r.metadata, '$.resolution_tier'), '') <> :guess ORDER BY a.id, r.type",
            {"names": list(by_name), "types": [*DEPENDENT_EDGES, *ASIDE_EDGES], "guess": USED_ON_VALUE},
        )
        asked = {one for edges, _ in each for one in edges.asked}
        typescript, properties = _in_typescript(adapter, asked), set[str]()
        has_fields, members = any(row[4] in ASIDE_EDGES for row in rows), _without_a_body(adapter, {row[5] for row in rows})
        handed_on = set[str]()
        if has_fields or members:
            handed_on = _handed_on_by_a_link(rows, asked, root, mounts) | _kept_by_a_decorator(adapter, asked)
            properties = _properties(adapter, asked)
        given = handed_on
        if members:
            given = handed_on | _given_with_all_around(adapter, typescript - members - handed_on)
        for edges, _ in each:
            edges.methods = [i for i in edges.asked if i.endswith(f":{NodeKind.METHOD}") and i not in typescript and i not in properties]
        for caller, graph_file, meta, confidence, edge_type, callee, name, is_test in rows:
            user = GraphOnly(caller, mounts.to_text(graph_file or ""), None, edge_type, bool(is_test))
            said = json.loads(meta or "{}")
            places, unnamed = places_at(confidence, said), said.get("unnamed", ())
            named = [at for at in places if at[0] not in unnamed or (len(at) > 1 and at[1] is not None)]
            for edges in by_name[name]:
                functions = [one for one in edges.asked if can_be_run(one)] if callee not in edges.asked else []
                if is_aside(callee) and functions:
                    can_hold_one = any(one in handed_on and one not in properties and _can_use(callee, one) for one in functions)
                    edges._add_field(user, callee, named, edge_type == EdgeType.WRITES, can_hold_one)
                elif callee in members and any(one in given and one not in members and _can_use(callee, one) for one in functions):
                    edges.members = members
                    edges._add_field(user, callee, named, sets_it=False, can_hold_one=True)
                else:
                    edges._add(user, callee, places, named)

    def _add_field(self, user: GraphOnly, callee: str, places: Sequence[Place], sets_it: bool, can_hold_one: bool) -> None:
        """A link of ``user`` to a field that has the name of a function, a method or a class that is asked for. Once one of them is handed on
        anywhere (``self.price = price``), that field can hold it, and a call through the field is a call of it: then the link
        settles nothing. What is only called gets into no field: there the link says what its own word is, by the column; and so does one that
        sets the field, always. In both cases the field is one more thing that a call in this function can mean."""
        self.leads[user.path].add(callee)
        for line, *more in _of_this_one(callee, places) if user.path else ():
            self.by_caller[user.caller][callee].add(line)
            (self.sets_a_field if sets_it else self.reads_a_field).add((user.path, line))
            if not can_hold_one or sets_it:
                self._stands_at(user.path, line, callee, more[0] if more else None)

    def can_open(self, path: str, line: int) -> bool:
        """Whether a field is read there that can turn out to hold a method, once an open word hands one on."""
        return bool(self.methods) and (path, line) in self.reads_a_field

    def _stands_at(self, path: str, line: int, callee: str, column: int | None) -> None:
        self.at_line[(path, line)][callee].add(column)
        if column is not None:
            self.at_word[(path, line, column)].add(callee)

    def _add(self, user: GraphOnly, callee: str, places: Sequence[Place], named: Sequence[Place]) -> None:
        """A link of ``user``, whose line is not known yet, to ``callee``. ``named``: the places where it stands with the name, for a value
        gets into a field by its position, too. No word there is a use of it."""
        caller, path = user.caller, user.path
        self.leads[path].add(callee)
        if callee != self.target:
            places, named = _of_this_one(callee, places), _of_this_one(callee, named)
        first = next(iter(doubtful_lines(places)), None)
        lines = doubtful_lines(named)
        for line, *more in named if path else ():
            column = more[0] if more else None
            self._stands_at(path, line, callee, column)
            if caller == callee == self.target and user.via == EdgeType.CALLS:
                key = path, line, column
                doubtful = len(more) > 1 and more[1] < CONFIDENT
                self.recursive[key] = self.recursive.get(key, True) and doubtful
            if column is not None and user.via == EdgeType.IMPORTS:
                self.imports.add((path, line, column))
        for line in lines if path else ():
            self.by_caller[caller][callee].add(line)
        if callee == self.target:
            if caller != callee:
                self.into_target.setdefault(caller, dataclasses.replace(user, line=first))
            self.certain.update((path, line) for line, doubtful in lines.items() if not doubtful)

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
        if at_line and (len(words) == 1 or self.target in at_line):  # of two words an edge without a column can stand for either
            return _Resolution(frozenset(at_line), AT_LINE, line=m.line)
        callees = self.by_caller.get(graph_def, {}) if shape is not Shape.OTHER else {}
        alike = {
            c: [line for line in sorted(lines) if receiver(m) in self._receivers(m.path, line, c, by_line)] for c, lines in callees.items()
        }
        same = {c: lines[0] for c, lines in alike.items() if lines}
        if len(same) == 1 and (is_aside(self.target) or not any(is_aside(one) or one in self.members for one in same)):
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


class _OfALibrary(NamedTuple):
    """A word of the code that a library's package or type gives its meaning."""

    symbol: str  # in the form of a node's id
    may_run: frozenset[str]  # the project's methods that a call of an interface's method can run

    def can_be(self, asked: Collection[str]) -> bool:
        """Whether it can still be one of these symbols of the project."""
        return not self.may_run.isdisjoint(asked)


def _words_of_a_library(adapter: GraphStore, paths: Iterable[str], names: Collection[str]) -> dict[str, dict[tuple[int, int], _OfALibrary]]:
    """By file, line and column, the words among these names that the build has noted as a library's
    (pipeline/languages/go_of_a_library.py). Only the files of the language that has such notes are asked for, each by its own node."""
    ids = [f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}" for path in paths if path.endswith(NOTED_IN)]
    out: dict[str, dict[tuple[int, int], _OfALibrary]] = {}
    asked = f"SELECT file_path, json_extract(metadata, '$.{NOTES}') FROM CodeNode WHERE id {among('ids')}"
    for path, noted in adapter.query(asked, {"ids": ids}) if ids else ():
        words = out[path] = {}
        notes = json.loads(noted) if noted is not None else {}
        for whose, _how, places, *may_run in (each for name in names for each in notes.get(name, ())):
            it = _OfALibrary(f"<library>:{whose}:{NodeKind.EXTERNAL_MODULE}", frozenset(*may_run))
            words.update(((line, column), it) for line, column in places)
    return out


def _of_this_one(callee: str, places: Sequence[Place]) -> Sequence[Place]:
    """The places that say what is meant there: where a word may be this variable, it may be the target, too."""
    return [at for at in places if not any(doubtful_lines([at]).values())] if is_variable(callee) else places


def _handed_on_by_a_link(rows: Iterable[Sequence[Any]], asked: Collection[str], root: Path, mounts: Mounts) -> set[str]:
    """Those of the symbols that one of these links takes as a value: ``Till(price)``. Each does whose word does not surely only look at it, as
    ``given is price`` does."""
    view = functools.cache(lambda path: view_of(root, path, {}))
    lines = functools.cache(lambda path: view(path).source.decode(errors="replace").split("\n"))

    def only_looks(path: str, line: int, column: int | None) -> bool:
        text = lines(path)[line - 1] if line <= len(lines(path)) else ""
        word = _WORD.match(text, column) if column is not None else None  # an import can give it another name
        return column is not None and word is not None and view(path).only_looks_at_it(Match(path, line, column, text, word[0]))

    found = set[str]()
    for _, path, metadata, confidence, via, symbol, *_ in rows:
        if via == EdgeType.REFERENCES and symbol in asked and symbol not in found and '"via_interface"' not in (metadata or ""):
            places = places_at(confidence, metadata)
            if not places or not all(only_looks(mounts.to_text(path or ""), at[0], at[1] if len(at) > 1 else None) for at in places):
                found.add(symbol)
    return found


def _kept_by_a_decorator(adapter: GraphStore, ids: Collection[str]) -> set[str]:
    """Those of the symbols that a decorator of the project gets, which can keep them where it likes: ``@register``. The link says which one
    that is; it goes from the symbol to the decorator, and stands above the ``def``."""
    rows = adapter.query(
        f"SELECT a.id, a.start_line, r.metadata, r.confidence FROM {LINKS} WHERE a.id {among('ids')} AND r.type {among('types')} "
        "AND a.start_line IS NOT NULL",
        {"ids": sorted(ids), "types": [EdgeType.CALLS, EdgeType.REFERENCES]},
    )
    return {i for i, start, metadata, confidence in rows if any(line < start for line, *_ in places_at(confidence, metadata))}


def _without_a_body(adapter: GraphStore, ids: Collection[str]) -> set[str]:
    """Those of the symbols that are a function by their declaration alone, ``price: (n: number) => number``, in an interface, a type or a class
    of TypeScript: any function of its form can stand there, for a type is a shape (handbook, Type Compatibility)."""
    methods = sorted(i for i in ids if i.endswith(f":{NodeKind.METHOD}"))
    declared = f"SELECT id FROM CodeNode WHERE id {among('ids')} AND json_extract(metadata, '$.dead_code_root') = :declared"
    return {row[0] for row in adapter.query(declared, {"ids": methods, "declared": DECLARED})} if methods else set()


def _given_with_all_around(adapter: GraphStore, ids: Collection[str]) -> set[str]:
    """Those functions of TypeScript that nobody has to name to hand them on: one that stands in an object, ``{ price(n) {} }``, and an export of
    a module that is used as a whole, ``{ ...prices }``, also through files that only pass it on."""
    if not ids:
        return set()
    symbols = adapter.query(f"SELECT id, name, kind, file_path, metadata FROM CodeNode WHERE id {among('ids')}", {"ids": sorted(ids)})
    graph = KnowledgeGraph()
    found: set[str] = set()
    for symbol, name, kind, path, raw in symbols:
        metadata = json.loads(raw or "{}")
        graph.add_node(Node(symbol, name, NodeKind(kind), path, metadata=metadata))
        if metadata.get("member"):
            found.add(symbol)

    # Walk the stored file edges to get the actual mounted target of each import.
    seen: set[str] = set()
    todo = {f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}" for _, _, _, path, _ in symbols}
    files_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    file_imports: dict[str, list[dict[str, Any]]] = defaultdict(list)
    named: dict[str, set[str]] = {}
    while todo:
        seen |= todo
        rows = adapter.query(
            f"SELECT a.id, a.file_path, a.metadata, b.file_path, r.metadata FROM {LINKS} "
            f"WHERE b.id {among('ids')} AND r.type = :imports AND a.kind = :file",
            {"ids": sorted(todo), "imports": EdgeType.IMPORTS, "file": NodeKind.FILE},
        )
        todo = set()
        for importer, path, raw, target, edge in rows:
            metadata = json.loads(raw or "{}")
            imports = metadata.get("imports", ())
            specifier = json.loads(edge or "{}").get("source_specifier")
            mount = next(
                (
                    target.removesuffix(record["leads_to"][0])
                    for record in imports
                    if record.get("source") == specifier
                    and record.get("leads_to")
                    and (target == record["leads_to"][0] or target.endswith("/" + record["leads_to"][0]))
                ),
                None,
            )
            if mount is None:
                continue
            for record in imports:
                lead = record.get("leads_to")
                if not lead or mount + lead[0] != target:
                    continue
                if not record.get("whole") and not record.get("reexport"):
                    continue
                files_by_id[importer] = path, metadata
                file_imports[importer].append({**record, "leads_to": [target, *lead[1:]]})
                if record.get("whole") and importer not in named:
                    named[importer] = _named_by(imports, ids)
                if record.get("reexport") and importer not in seen:
                    todo.add(importer)
    files = (
        Node(i, path.rpartition("/")[2], NodeKind.FILE, path, metadata={**metadata, "imports": file_imports[i]})
        for i, (path, metadata) in files_by_id.items()
    )
    found.update(symbol for owner, symbol in import_liveness(graph, files) if owner in named and symbol not in named[owner])
    return found


def _named_by(imports: Collection[Mapping[str, Any]], ids: Collection[str]) -> set[str]:
    names = {spec["name"] for one in imports for spec in one.get("specifiers", ())}
    return {i for i in ids if i.rsplit(":", 2)[1] in names}


def _properties(adapter: GraphStore, ids: Collection[str]) -> set[str]:
    """Whoever reads a property runs it, as a field is read, so nobody gets the function itself."""
    rows = adapter.query(f"SELECT id, decorators FROM CodeNode WHERE id {among('ids')} AND decorators IS NOT NULL", {"ids": sorted(ids)})
    return {i for i, written in rows if is_property(json.loads(written or "[]"))}


def _in_typescript(adapter: GraphStore, ids: Collection[str]) -> set[str]:
    """Those of the symbols that are written in TypeScript or JavaScript. Of a program without an ending its File node says the language."""
    paths = {i: i.split(":", 1)[0] for i in ids}
    ending = {path: suffix(path) for path in paths.values()}
    programs = sorted(path for path, own in ending.items() if not own)
    beside = f"SELECT file_path, metadata FROM CodeNode WHERE kind = 'File' AND file_path {among('programs')}"
    for path, more in adapter.query(beside, {"programs": programs}) if programs else ():
        ending[path] = suffix(with_ending(path, json.loads(more or "{}").get(LANGUAGE)))
    return {i for i, path in paths.items() if ending[path] in _TS_EXTENSIONS}


def _can_use(user: str, used: str) -> bool:
    """Whether the file of the one symbol is of a language whose code can use the other. True where a file has no ending to tell it by."""
    here, there = (suffix(symbol.split(":", 1)[0]) for symbol in (user, used))
    return not here or not there or here in _endings_that_can_use(there)


@functools.cache
def _endings_that_can_use(ending: str) -> frozenset[str]:
    return code_that_can_use(f"code{ending}")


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
    theirs: Mapping[tuple[int, int], _OfALibrary]  # by line and column, what a word means that belongs to a library
    fields: Mapping[int, Collection[str]]  # the names of the fields that begin on a line, of those that are looked for
    owners: Mapping[int, Collection[str]]  # the types of these names of which a method or a field begins on a line
    titles: Callable[[], Titles]  # asked for a text at the place of a title
    ending: str = ""  # also of a program without one, by its first line

    @classmethod
    def open(
        cls,
        root: Path,
        path: str,
        spans: list[Span],
        indexed: bool,
        theirs: Mapping[tuple[int, int], _OfALibrary],
        fields: Mapping[int, Collection[str]],
        owners: Mapping[int, Collection[str]],
        titles: Callable[[], Titles],
    ) -> _File:
        """Read the file. From ``spans`` on: what the graph has of it, where it parsed it (``indexed``)."""
        def_starts: dict[int, set[str]] = defaultdict(set)
        for s in spans:
            def_starts[s.start].add(short_name(s.name).rsplit(".", 1)[-1])
        view, ending = view_of(root, path, def_starts), suffix(as_file_says(root, path))
        return cls(path, indexed, indexed or _is_code(path), is_test_path(path), view, spans, theirs, fields, owners, titles, ending)

    def classify(self, matches: list[Match], edges: _Edges, reach: Sequence[Reach]) -> tuple[list[Hit], dict[int, str]]:
        """One hit per (line, class), and by line the graph def around it (or ``file:<path>`` at module level): a code use there can stand for
        the edge of that."""
        by_line: dict[int, list[Match]] = defaultdict(list)
        for m in matches:
            by_line[m.line].append(m)
        hits: list[Hit] = []
        seen: set[tuple[int, str]] = set()
        around: dict[int, str] = {}
        line_at = functools.cache(self._line_at)
        for m in matches:
            if (
                not self.code and m.line in around
            ):  # there all of a line is of one class, and a data file can have the name thousands of times on it
                continue
            at = line_at(m.line, m.text)
            hit = self._classify(m, at, edges, by_line, reach)
            around[m.line] = at.graph_def or f"file:{self.path}"
            if (hit.line, hit.cls) not in seen:
                seen.add((hit.line, hit.cls))
                hits.append(hit)
        return hits, around

    def _line_at(self, line: int, text: str) -> _LineAt:
        return _LineAt(innermost(self.graph_spans, line), self.view.enclosing(line), text.strip()[:160])

    def _classify(self, m: Match, at: _LineAt, edges: _Edges, by_line: Mapping[int, Collection[Match]], reach: Sequence[Reach]) -> Hit:
        graph_def, scope, code = at
        outer = short_name(graph_def) if graph_def else ""
        enclosing = scope if scope is not None else outer
        lexical = self._lexical_class(m)
        if lexical == "definition":
            enclosing = _scope_around_definition(enclosing, m.name)
        nested = scope is not None and bool(outer) and enclosing.startswith(outer + ".")
        theirs = self.theirs.get((m.line, m.col))
        use = _Use(lexical) if lexical else _code_use(m, graph_def, edges, by_line, outer if nested else "", theirs)
        if use.cls == "calls-itself":
            enclosing = short_name(edges.target)
        if use.cls in OPEN_CLASSES and edges.target and m.name in self.fields.get(m.line, ()) and first_on_line(m):
            use = _Use(
                "definition"
            )  # of a field. What else the line has of the name stands for itself: ``self.price = getattr(shop, "price")``
        if use.cls in _SHADOWABLE and edges.target and self.view.local(m):  # open, but scope rules settle it: not
            use = _Use("local")  # the target symbol (with no symbol, in name mode, the word itself is wanted)
        if use.cls in _SHADOWABLE or (use.cls == "import" and edges.of_method):  # what the grammar can call text, or no method
            stands = self.view.stands(m)
            if stands is Stands.IMPORT and edges.of_method and self.ending in THROUGH_ITS_OWNER:
                stands = Stands.ALONE  # what an import brings in is no method there
            if stands not in (Stands.CODE, Stands.ALONE) or (stands is Stands.ALONE and edges.of_method):
                use = _Use(stands.value)
        owners = [i for i in self.owners.get(m.line, ()) if short_name(i).rsplit(".", 1)[-1] == m.name]
        if use.cls in _SHADOWABLE and edges.target and owners and theirs is None and is_bare(m):
            # ``func (s *Shelf) Put()``, ``next *Node`` in Node: the graph knows whose method or field it is, and the type can name itself so.
            # ``first: Twig`` in Bough is no such line, nor is the word ``Run`` in ``return far.Config{Run: nil}``, a field of a library.
            its = any(one.target.id in owners for one in reach)
            use = _Use("itself") if its else _Use("calls-other", min(owners), AT_LINE)
        if edges.target and use.cls in ("import", "name-string") and all(one.is_no_module for one in reach) and self.view.names_a_module(m):
            use = _Use("module")
        return Hit(m.path, m.line, code, use.cls, m.name, enclosing, self.is_test, *use[1:])

    def _lexical_class(self, m: Match) -> str:
        """The class the text alone decides, or ``""`` for a code use the graph must resolve."""
        if not self.code:
            return "unindexed"
        literal = self.view.text_at(m)
        if literal is not None:
            may_mean_it = names_itself(literal, m.name, in_go=self.path.endswith(".go")) or (runs_as_text(m) and not self.view.in_docs(m))
            return "name-string" if may_mean_it and not self._is_title(m) else "text"
        if self.view.defines(m):
            return "definition"
        return "import" if self.view.imports(m) else ""

    def _is_title(self, m: Match) -> bool:
        """``describe("total", ...)`` in a test of TypeScript or JavaScript. The files behind that word are read only where it can be one."""
        return self.is_test and self.ending in _TS_EXTENSIONS and _first_text(m.text) <= m.col and self.titles().is_title(self.path, m)


@functools.lru_cache(maxsize=1)  # the matches come line by line
def _first_text(line: str) -> int:
    """Where the first text begins that stands first behind a bracket, or begins its line."""
    text = STANDS_FIRST.search(line)
    return text.end() if text is not None else len(line) + 1


def _code_use(
    m: Match, graph_def: str, edges: _Edges, by_line: Mapping[int, Collection[Match]], outer: str, theirs: _OfALibrary | None
) -> _Use:
    """A call, decoration or other reference, matched to the graph's edges; open for the reader when the graph has no
    edge for it. ``outer``: the def the graph credits when the source puts the use in a def nested inside it. ``theirs``: what the word is
    where it belongs to a library."""
    shape = use_shape(m)
    res = edges.resolve(m, graph_def, shape, by_line)
    if (
        edges.target and shape is Shape.OTHER and (receiver(m) or len(by_line[m.line]) == 1)
    ):  # as a field or a variable is used: the edge of one stands for it
        aside = {reached for reached in res.reached if is_aside(reached)}
        res = res._replace(reached=frozenset(aside), exact=True) if aside and edges.target not in res.reached else res
    to_target = edges.target in res.reached
    if theirs is not None and not (res.exact and res.reached) and not theirs.can_be(edges.asked):
        return _Use("calls-other" if edges.target else "linked", theirs.symbol, AT_LINE)
    if not res.reached or (shape is Shape.OTHER and not to_target and not res.exact):  # a bare mention beside an edge is not that edge
        return _Use("reference" if shape is Shape.OTHER else "unresolved-call", note=res.note)
    cls = ("decorator" if shape is Shape.DECORATOR else "calls-target") if to_target else "calls-other"
    uncertain = to_target and (m.path, res.line) not in edges.certain
    if cls == "calls-target" and shape is Shape.CALL and res.how == AT_LINE:
        position = m.path, m.line, m.col if res.exact else None
        if (res.exact or (graph_def == edges.target and len(by_line[m.line]) == 1)) and position in edges.recursive:
            cls, uncertain = "calls-itself", edges.recursive[position]
    if shape is Shape.OTHER and not edges.target:  # asked for the word alone, the line is wanted, though the graph knows who is meant
        cls = "linked"
    note = f"the graph credits the outer def {outer}" if outer else ""
    return _Use(cls, edges.target if to_target else sorted(res.reached)[0], res.how, note, uncertain)


#: The open classes a local binding can settle: a bare name, never a string.
_SHADOWABLE = frozenset({"reference", "unresolved-call"})
_NAMES_IT = _SHADOWABLE | {"import"}
_TYPES = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.TYPE_ALIAS)  # what can have methods and fields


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
    paths = [path for (path,) in adapter.query("SELECT file_path FROM CodeNode WHERE kind = 'File'") if path]
    # What a file has beside its path can be long, all its imports: it is read only where the path does not say the language.
    programs = [path for path in paths if not suffix(path)]
    beside = f"SELECT file_path, metadata FROM CodeNode WHERE kind = 'File' AND file_path {among('programs')}"
    named = {path: json.loads(more or "{}").get(LANGUAGE) for path, more in adapter.query(beside, {"programs": programs})}
    return {mounts.to_text(path): path for path in paths if _is_code(with_ending(path, named[path]) if path in named else path)}


def _leads_to(adapter: GraphStore, mounts: Mounts, indexed: Mapping[str, str], path: str) -> dict[tuple[str, str], str]:
    """By what the file writes in an import, and the name of what it gets there, the file of the project that has it; ``""`` for all of it."""
    stored = indexed.get(path, "")
    rows = adapter.query(
        f"SELECT r.metadata, CASE b.kind WHEN 'File' THEN '' ELSE b.name END, b.file_path FROM {LINKS} WHERE a.id = :id AND r.type = 'IMPORTS'",
        {"id": f"{stored}:{stored.rpartition('/')[2]}:File"},
    )
    return {(json.loads(metadata).get("source_specifier", ""), name): mounts.to_text(target) for metadata, name, target in rows}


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


def _fields_of_a_name(adapter: GraphStore, names: Collection[str]) -> dict[str, dict[int, set[str]]]:
    """By file and line, which of these names a field has that begins there."""
    asked = f"SELECT file_path, start_line, name FROM CodeNode WHERE name {among('names')} AND kind {among('fields')} AND start_line IS NOT NULL"
    found: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    for path, line, name in adapter.query(asked, {"names": sorted(names), "fields": [kind.value for kind in ASIDE_KINDS]}):
        found[path][int(line)].add(name)
    return found


def _owners_of_members(adapter: GraphStore, names: Collection[str]) -> dict[str, dict[int, set[str]]]:
    """By file and line, the types of these names of which a method or a field begins there.

    In Go a method can be in another file than its type, and a type can be declared once for each system. The graph has the method at one of
    these alone, so of a method in the file of none of them nobody knows whose it is."""
    given = {"names": sorted(names), "types": [kind.value for kind in _TYPES]}
    of_the_names = f"a.name {among('names')} AND a.kind {among('types')}"
    declared = Counter(
        (name, os.path.dirname(path)) for name, path in adapter.query(f"SELECT name, file_path FROM CodeNode a WHERE {of_the_names}", given)
    )
    linked = adapter.query(
        f"SELECT b.file_path, b.start_line, a.id, a.file_path, a.name FROM {LINKS} WHERE {of_the_names} AND r.type = 'DEFINES'", given
    )
    methods = [(path, line, owner) for path, line, owner, its, name in linked if path == its or declared[name, os.path.dirname(its)] == 1]
    fields = adapter.query(  # no link leads to a field, it says itself whose it is
        "SELECT b.file_path, b.start_line, a.id FROM CodeNode a JOIN CodeNode b ON b.file_path = a.file_path "
        f"WHERE {of_the_names} AND b.kind = 'Field' AND json_extract(b.metadata, '$.owner') = a.id",
        given,
    )
    found: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    for path, line, owner in (*methods, *fields):
        if line is not None:
            found[path][int(line)].add(owner)
    return found


def short_name(node_id: str) -> str:
    """``path:Class.method:Kind`` -> ``Class.method``."""
    parts = node_id.split(":")
    return parts[-2] if len(parts) >= 3 else node_id
