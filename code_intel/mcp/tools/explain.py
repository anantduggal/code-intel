"""How does X work? One answer to a topic in the user's own words: the code that it runs through, whole, and what the project says of it.

An agent that is asked "explain how messages and bells work" had no tool for it: ``context`` tells of one symbol, ``search`` lists places. So
it asked for one function after the other, or read the files. An answer that only names the way sends it to read the code just the same: it
has to know the exact rules. So this one has

- the functions where the program comes into the topic, those nearest to it, and what they call, with all their lines, from where the way
  begins down the calls, and on from a method of an interface or a base class to those that implement or override it;
- the constants that they read;
- the sections of the project's README and docs that speak of the topic;
- by one line each what else this code uses and the topic runs through, and at the end what is not in the answer.

The words are looked for in the code of the functions, not in their names alone: ``cmd_send`` says ``"bell": not args.no_bell``. From these a
short walk along the calls, both ways, finds what the topic runs through though it does not say the word. It stops halfway at each step, so
that what stands next to several of them comes before what stands next to one. A word that no function has is never passed over: the
answer says so, and shows where it does stand.

What it prints goes into the context of a model. So all text comes through :class:`_Files`, which gives none of a file that can hold a key.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import DEFINITION_KINDS, RUNS, EdgeType, NodeKind
from code_intel.dispatch import may_run
from code_intel.mcp.code import Syntax, cut
from code_intel.mcp.surface import in_json
from code_intel.mcp.tools.context import _query_outgoing_edges
from code_intel.mcp.tools.impact import fits_of, places_between
from code_intel.review.snapshot import git, hidden_files
from code_intel.review.word_search import grep_rows
from pipeline.file_walker import suffix
from pipeline.languages import all_extensions
from pipeline.scan import repository_of
from search.text_repr import resolve_source_path
from search.tokenizer import tokenize

if TYPE_CHECKING:
    from code_intel.db import GraphStore
    from code_intel.mcp.code import Code, Row, Source
    from code_intel.mcp.serving import ServingGraph
    from search.bm25 import BM25Index
    from search.engine import SearchEngine
    from search.symbols import SymbolEntry, SymbolIndex


@dataclass(frozen=True)
class Sizes:
    """Characters that the parts of an answer may take. Together they stay within what the tool says to the client of its longest answer
    (``code_intel.mcp.surface.LONG_ANSWERS``)."""

    code: int = 75_000
    begins: int = 10_000  # of the code: where the program comes into the topic
    one: int = 16_000  # function
    heads: int = 12_000  # of classes, before their methods
    head: int = 2_500
    constants: int = 6_000
    docs: int = 16_000
    section: int = 8_000
    names: int = 12_000
    says: int = 160  # of what one that is named says of itself
    places: int = 4_000  # of words that no function has
    weigh: Callable[[str], int] = len  # what a text takes of them
    why_short: str = ""  # than what the code and the docs hold: what the client passes on, and how it passes on more


WHOLE = Sizes()


def shorter(why: str) -> Sizes:
    """For a client that passes on 40,000 bytes of JSON."""
    return Sizes(20_000, 5_000, 5_000, 2_500, 1_200, 1_500, 5_000, 3_000, 4_000, 60, 1_500, in_json, why)


_NEAREST = 30  # functions whose code is shown together with that of what they call
_FARTHER = 60  # more, among which are looked for what they call and where the program comes in
_SEEDS = 200  # functions that the walk starts from
_STEPS = 2  # along what the shown code uses
_ROUNDS = 12  # of the walk: after them less than a thousandth is still on its way
_BEGINS = 8  # functions named as those where the way begins
_PLACES = 8  # shown of a word that no function has
_RUNS = frozenset(edge.value for edge in RUNS)
_STARTS = frozenset({EdgeType.REFERENCES.value, EdgeType.ROUTES_TO.value})
_BY_ITSELF = ("alive_dunder", "alive_framework", "alive_signal", "alive_fastapi_depends")  # the reasons of ``pipeline.dead_code``
_ELSEWHERE = ("alive_declared",)  # the same: a method without code of its own
_METADATA = 16  # its column in a row of ``GraphStore.find_node``
_CALLED = frozenset({NodeKind.FUNCTION.value, NodeKind.METHOD.value, NodeKind.COMPONENT.value, NodeKind.HOOK.value})
_DOC_GLOBS = ("*.md", "*.mdx", "*.rst", "*.adoc")
_WHAT_CHANGED = frozenset({"changelog", "changes", "history", "news", "releases"})  # such a file does not say how it works now

#: What a question is made of and no topic: the words that English has for joining others, and those of the question itself.
_NO_TOPIC = frozenset(
    "a an the and or but nor so if of in on at by to from with without about into over under between for as than then that this these those it its"
    " i me my we us our you your he she they them their one ones what which who whom whose when where why how is are was were be been being am do"
    " does did done can could will would shall should may might must have has had not no yes there here all any some each every both either please"
    " explain describe tell show works work working feature".split()
)
_ENDINGS = ("s", "es", "ing", "ings", "er", "ers", "ed")


@dataclass
class _Topic:
    """The words of a question, and where they stand."""

    words: list[str]
    known: list[str] = field(default_factory=list)  # the forms that a function has
    elsewhere: list[str] = field(default_factory=list)  # the words that no function has
    scores: dict[str, float] = field(default_factory=dict)  # function -> how much it speaks of the known ones
    more: list[str] = field(default_factory=list)  # functions that speak of them, too, after the first ones


def _is_of_code(entry: SymbolEntry, parsed: frozenset[str]) -> bool:
    """A file without an ending that defines something is a program: no other one is read for what it defines."""
    ending = suffix(entry.file_path)
    return ending in parsed or (not ending and entry.kind in DEFINITION_KINDS)


@dataclass(frozen=True)
class _Files:
    """The files as an answer may show them. The text of a line stands in it when the build reads the file as code or the project tells of
    itself there, in its README and docs. Any other file can hold a key: a ``.env``, settings, data. So can one whose changes the user hides
    from git (``git update-index --skip-worktree``), code or not, and every file where git does not say what is hidden. Of these the answer
    has the place alone, and of a link what it has of the file that the link leads to."""

    source: Source
    code: frozenset[str]
    docs: Mapping[str, Path]
    hidden: frozenset[str]
    untold: frozenset[str]  # the folders, by the prefix of their paths, of which git does not say it
    read: dict[str, Code | None] = field(default_factory=dict)  # symbol -> its code: one that had no room is asked for again
    syntax: Syntax = field(default_factory=Syntax)

    @classmethod
    def of(cls, source: Source, symbols: SymbolIndex) -> _Files:
        hidden: set[str] = set()
        untold: set[str] = set()
        for prefix, root in source.roots.items():
            try:
                hidden |= {prefix + name for name in hidden_files(root)}
            except (RuntimeError, OSError):
                if repository_of(os.path.realpath(root)) is not None:  # in a folder without one nothing is hidden from git
                    untold.add(prefix)
        docs = {prefix + name: root / name for prefix, root in source.roots.items() for name in _doc_names(root)}
        parsed = all_extensions()
        return cls(
            source,
            frozenset(entry.file_path for entry in symbols.entries.values() if _is_of_code(entry, parsed)),
            docs,
            frozenset(hidden),
            frozenset(untold),
        )

    def may_show(self, path: str) -> bool:
        prefix = max((each for each in self.source.roots if path.startswith(each)), key=len, default=None)
        if prefix is None or prefix in self.untold or path in self.hidden:
            return False
        root = os.path.realpath(self.source.roots[prefix])
        named = os.path.join(root, path[len(prefix) :])
        if (real := os.path.realpath(named)) != named:
            return real.startswith(root + os.sep) and self.may_show(prefix + os.path.relpath(real, root))
        return path in self.code or path in self.docs

    def why_not(self, path: str) -> str:
        """Why the lines of a file are not shown; "" when they may be."""
        if self.may_show(path):
            return ""
        is_told = not any(path.startswith(prefix) for prefix in self.untold)
        return "the file is hidden from git, it can hold a key" if is_told else "git does not say whether the user hides the file"

    def code_of(self, row: Row | None) -> Code | None:
        """The code of a symbol as its file is now; None of one that may not be shown."""
        if row is None:
            return None
        if row[0] not in self.read:
            now = self.source.now(row, syntax=self.syntax) if self.may_show(row[3]) else None
            self.read[row[0]] = self.source.code_of(now, syntax=self.syntax) if now is not None else None
        return self.read[row[0]]

    def prepare(self, ids: Iterable[str], graph: ServingGraph | GraphStore) -> None:
        """Read just this batch in file order. Which functions fit is decided later, in rank order."""
        rows = (graph.find_node(i) for i in dict.fromkeys(ids) if i not in self.read)
        for row in sorted((row for row in rows if row is not None), key=lambda row: row[3]):
            self.code_of(row)


class _Links:
    """What the functions run and hand on, as far as it was asked for. What may run in the place of a method is held once for the method, and
    never beside each of its callers: there can be thousands of both."""

    def __init__(
        self, graph: ServingGraph | GraphStore, symbols: SymbolIndex, neighbours: Callable[[str], Iterable[str]] | None = None
    ) -> None:
        self._graph, self._symbols, self._neighbours = graph, symbols, neighbours
        self._known: set[str] = set()
        self.runs: dict[str, dict[str, tuple[float, ...]]] = defaultdict(dict)  # function -> what it runs, by the place of the call
        self.uses: dict[str, set[str]] = defaultdict(set)  # and what it hands on to be called, as a command to a parser
        self.instead: dict[str, list[str]] = {}  # method -> those that implement or override it, and what a field among them holds
        self.run_by_others: set[str] = set()
        self.started: set[str] = set()  # by the program: a command, a route, what a file calls when it is loaded

    def is_started(self, node_id: str) -> bool:
        """Whether the program or its language runs it, and no function of the program."""
        return node_id in self.started or self._is_alive(node_id, _BY_ITSELF)

    def _is_alive(self, node_id: str, why: tuple[str, ...]) -> bool:
        row = self._graph.find_node(node_id)
        return row is not None and str(json.loads(row[_METADATA] or "{}").get("alive_reason", "")).startswith(why)

    def around(self, node_id: str) -> list[str]:
        """The functions that it calls or that call it."""
        return [each for each in self._neighbours(node_id) if _counts(each, self._symbols)] if self._neighbours is not None else []

    def learn(self, ids: Iterable[str]) -> None:
        """Who runs and uses these functions."""
        new = {node_id for node_id in ids if node_id not in self._known and _counts(node_id, self._symbols)}
        self._known |= new
        for method, those in may_run(new, fits_of(self._graph))[0].items():
            self.instead[method] = list(
                dict.fromkeys(each for one in those if _counts(one, self._symbols) for each in (one, *self._holds(one)))
            )
        for (user, target, via), places in places_between(self._graph, new).items():
            entry = self._symbols.get(user)
            if user == target or (entry is not None and entry.is_test):
                continue
            if via in _STARTS or (via in _RUNS and entry is not None and entry.kind == NodeKind.FILE.value):
                self.started.add(target)
            if not _counts(user, self._symbols):
                continue
            if via in _RUNS:
                if target not in self.run_by_others:
                    self.run_by_others.update((target, *self.instead.get(target, ())))
                if places:  # at one place the surest first: the method that is named before one that may run there
                    self.runs[user][target] = min((line, column or 0, 0 if column is None else -sure) for line, column, sure in places)
            if via in _RUNS or via == EdgeType.REFERENCES.value:
                self.uses[user].add(target)

    def _holds(self, method: str) -> list[str]:
        """The function that a field holds: ``match: Match = matchAll`` is a method whose code is written elsewhere."""
        if not self._is_alive(method, _ELSEWHERE):
            return []
        held = _query_outgoing_edges(self._graph, method).get(EdgeType.REFERENCES.value, [])
        return [each["id"] for each in held if _counts(each["id"], self._symbols)]

    def beside(self, user: str) -> Callable[[str], list[str]]:
        """Method -> what a call of it by this function may run in its place: those that implement or override it, and what the graph links at
        the very place of the call, as it does for Python."""
        at: dict[tuple[int, int], set[str]] = defaultdict(set)
        for (_, target, via), places in places_between(self._graph, set(self.around(user)), user).items():
            for line, column, _ in places if via in _RUNS else ():
                if column is not None:
                    at[line, column].add(target)
        return lambda method: [
            *self.instead.get(method, ()),
            *(each for _, those in sorted(at.items()) if method in those for each in sorted(those) if each != method),
        ]

    def among(self, chosen: Collection[str]) -> dict[str, dict[str, tuple[float, ...]]]:
        """What of these each of them runs, by the place of the call. Behind a method, and below it, stand those that may run in its place."""
        inside = set(chosen)
        instead = {method: [each for each in those if each in inside] for method, those in self.instead.items()}
        found: dict[str, dict[str, tuple[float, ...]]] = {}
        for user in chosen:
            below = found[user] = {each: (math.inf, number) for number, each in enumerate(instead.get(user, ()))}
            for method, at in self.runs.get(user, {}).items():
                for number, each in enumerate((method, *instead.get(method, ()))):
                    if each in inside and each != user:
                        below[each] = min((*at, number), below.get(each, (*at, number)))
        return found


def explain_topic(
    topic: str, engine: SearchEngine, graph: ServingGraph | GraphStore, source: Source | None, sizes: Sizes = WHOLE
) -> str | None:
    """The answer, or None when no function has a word of the topic: :func:`not_here` says where they stand."""
    if engine.body is None or engine.symbols is None or source is None:
        return None
    asked = _read(topic, engine.body, engine.symbols, source)
    if not asked.scores:
        return None
    symbols, files, links = engine.symbols, _Files.of(source, engine.symbols), _Links(graph, engine.symbols, engine.neighbours)
    near = _ranked(asked.scores, symbols, engine.neighbours)
    core, missed = _core(list(near), links, graph, files, sizes)
    used = _fill(core, near, links, graph, files, sizes)
    runs = links.among(core)
    order, begins = _in_order(_entries_first(list(core), near, links, runs), runs)
    out, shown = [f"# {cut(' '.join(topic.split()))}", ""], list(core.values())
    if asked.elsewhere:
        out += [*_places(asked.elsewhere, files, symbols, sizes), ""]
    if core:
        many = f"{len(core)} functions with their code" if len(core) > 1 else "One function with its code"
        first = ", ".join(list(dict.fromkeys(symbols.entries[i].key for i in begins))[:_BEGINS])
        out += [f"{many}, from where the way begins down the calls. It begins at {first}.", ""]
    heads = _heads(sorted(core, key=lambda i: -near.get(i, 0.0)), symbols, graph, files, sizes)
    for node_id in order:
        if (owner := _owner(node_id)) in heads:
            out += [f"## class {symbols.entries[owner].key}, before its methods", _numbered(heads[owner], sizes.head, sizes.weigh), ""]
            shown.append(heads.pop(owner))
        out += [f"## {symbols.entries[node_id].key}", _numbered(core[node_id], sizes.one, sizes.weigh), ""]
    out += _constants(shown, symbols, graph, files, sizes)
    out += _told(asked.words, files, sizes)
    others = [
        node_id
        for node_id in dict.fromkeys([*missed, *used, *near, *asked.more])
        if node_id not in core and not _is_inside(node_id, core, symbols)
    ]
    named = _by_name(others, symbols, graph, files, sizes)
    out += named
    out += _not_in_it(len(others) - max(len(named) - 2, 0), asked, engine.body, symbols, sizes)
    return "\n".join(out)


def not_here(topic: str, engine: SearchEngine, graph: ServingGraph | GraphStore, source: Source | None, sizes: Sizes = WHOLE) -> str:
    """That no function speaks of the topic, where its words do stand, and the names that come nearest."""
    words = _words(topic, engine.symbols)
    if engine.symbols is None:
        return f"No function here speaks of {_listed(words)}."
    files = _Files.of(source, engine.symbols) if source is not None else None
    found: list[str] = []
    if files is not None:
        found = [*_defined(words, engine.symbols, graph, files, sizes), *_places(words, files, engine.symbols, sizes)]
    return "\n".join([f"No function here speaks of {_listed(words)}.{_nearest(words, engine.symbols)}", *found])


# -- the words ---------------------------------------------------------------------------------------------------------


def _words(topic: str, symbols: SymbolIndex | None) -> list[str]:
    """The words of the topic; when it is made of nothing but the words of a question, those that are a name here: ``show``."""
    words = list(dict.fromkeys(tokenize(topic)))
    names = [word for word in words if symbols is not None and symbols.exact(word)]
    return [word for word in words if word not in _NO_TOPIC] or names or words or [topic.strip()]


def _read(topic: str, body: BM25Index, symbols: SymbolIndex, source: Source) -> _Topic:
    """A word counts where a function that may be shown has it in its own lines, in one of its forms. The index has the names of its
    callers, too, so a word of a test would else speak for what the test calls."""
    asked = _Topic(_words(topic, symbols))
    forms = {word: _forms(word) for word in asked.words}
    every = list(dict.fromkeys(form for those in forms.values() for form in those))
    hits = [(node_id, score) for node_id, score in body.search_tokens(every, top_k=len(body.doc_ids)) if _counts(node_id, symbols)]
    files: dict[str, list[str]] = {}
    has: set[str] = set()
    for node_id, score in hits[: 5 * _SEEDS]:
        entry = symbols.entries[node_id]
        if entry.file_path not in files:
            path = resolve_source_path(entry.file_path, source.roots)
            files[entry.file_path] = path.read_text(errors="replace").splitlines() if path is not None and path.is_file() else []
        said = set(tokenize("\n".join([entry.key, *files[entry.file_path][(entry.start_line or 1) - 1 : entry.end_line]]))).intersection(
            every
        )
        has |= said
        if said and len(asked.scores) < _SEEDS:
            asked.scores[node_id] = score
        elif said:
            asked.more.append(node_id)
    asked.known = [form for form in every if form in has]
    asked.elsewhere = [word for word, those in forms.items() if has.isdisjoint(those) and not any(part in word for part in asked.known)]
    return asked


def _counts(node_id: str, symbols: SymbolIndex) -> bool:
    entry = symbols.get(node_id)
    return entry is not None and entry.kind in _CALLED and not entry.is_test and entry.start_line is not None


def _forms(word: str) -> list[str]:
    """``reminders``, ``reminder``, ``remind``; and what an ending has taken: ``route`` for ``routing``."""
    bare = [word[: -len(end)] for end in _ENDINGS if word.endswith(end) and len(word) - len(end) >= 3]
    return list(dict.fromkeys([word, *bare, *(f"{stem}e" for stem in bare)]))


def _nearest(words: Iterable[str], symbols: SymbolIndex) -> str:
    """The functions that have a part of a word in their name: those of ``board`` for ``leaderboards``."""
    found: dict[str, list[SymbolEntry]] = defaultdict(list)
    for node_id, entry in symbols.entries.items():
        if _counts(node_id, symbols):
            for part in set(tokenize(entry.name)):
                if len(part) >= 4 and any(part in word and part != word for word in words):
                    found[part].append(entry)
    said = [
        f"`{part}`: "
        + ", ".join(f"{e.key} [{e.file_path}:{e.start_line}]" for e in sorted(found[part], key=lambda e: (len(e.key), e.id))[:5])
        for part in sorted(found, key=lambda part: (-len(part), part))[:3]
    ]
    return f" The nearest names have {'; '.join(said)}." if said else ""


def _defined(words: list[str], symbols: SymbolIndex, graph: ServingGraph | GraphStore, files: _Files, sizes: Sizes) -> list[str]:
    """What is no function and has the topic for its name: a constant, a class of fields, an interface; with its code and who uses it."""
    ids = dict.fromkeys(node_id for word in words for form in _forms(word) for node_id in symbols.exact(form))
    needed = [i for i in ids if (e := symbols.entries[i]).start_line is not None and not e.is_test and e.kind != NodeKind.FILE.value]
    files.prepare(needed, graph)
    out: list[str] = []
    left, named = sizes.code, sizes.names
    for node_id in needed:
        entry = symbols.entries[node_id]
        code = files.read.get(node_id)
        if code is not None:
            users = sorted({user for user, _, via in places_between(graph, {node_id}) if via != EdgeType.DEFINES.value and user != node_id})
            used = [f"used by {', '.join(symbols.entries[user].key for user in users[:12] if user in symbols.entries)}"] if users else []
            whole = "\n".join(["", f"## {entry.key} ({entry.kind})", _numbered(code, sizes.one, sizes.weigh), *used])
            place = f"{entry.key} ({entry.kind}) [{entry.file_path}:{entry.start_line}]"
            if (size := sizes.weigh(whole)) <= left:
                left -= size
                out.append(whole)
            elif (size := sizes.weigh(place)) <= named:
                named -= size
                out.append(place)
    return out


def _places(words: list[str], files: _Files, symbols: SymbolIndex, sizes: Sizes) -> list[str]:
    """Where in the files words stand that no function has: in tests, settings, data, docs, at the top of a file."""
    tests = {entry.file_path for entry in symbols.entries.values() if entry.is_test}
    out: list[str] = []
    alone, left = False, sizes.places
    not_searched: dict[str, str] = {}  # folder -> what git said
    for at, word in enumerate(words):
        if left <= 0:
            out.append(f"No function has these either: {_listed(words[at:])}.")
            break
        begin = len(out)
        found: list[tuple[str, int, str]] = []
        for prefix, root in files.source.roots.items():
            how = ("-z", "-n", "-I", "-i", "-F", "--no-full-name", "--untracked")
            forms = [part for form in _forms(word)[:2] for part in ("-e", form)]
            try:
                rows = grep_rows(root, "grep", *how, *forms, env=None, timeout=10)
            except RuntimeError as why:  # no repository, one that git refuses, or a search that takes too long
                not_searched[prefix.rstrip("/") or root.name] = cut(" ".join(str(why).split()))
                continue
            found += [(prefix + path.decode(errors="replace"), line, text) for path, line, text in rows]
        if not found and not not_searched:
            out.append(f"`{cut(word)}` stands nowhere in this project, as far as git does not ignore its files.")
        if not found:
            continue
        found.sort(key=lambda hit: (hit[0] in tests, hit[0], hit[1]))
        many = len({path for path, *_ in found})
        only = " all of them tests," if many == len({path for path, *_ in found if path in tests}) else ""
        out.append(f"No function has `{cut(word)}`. It stands in {many} {'file' if many == 1 else 'files'},{only} for example:")
        first = {path: (path, line, text) for path, line, text in reversed(found)}
        for path, line, text in sorted(first.values(), key=lambda hit: (hit[0] in tests, hit[0]))[:_PLACES]:
            out.append(f"{path}:{line} {cut(text.strip())[:200]}" if files.may_show(path) else f"{path}:{line}")
            alone |= not files.may_show(path)
        left -= sum(map(sizes.weigh, out[begin:]))
    if alone:
        out.append("A place without its text is in a file that is neither code nor docs, or that is hidden from git: it can hold a key.")
    out += [f"Whether {_listed(words)} stands in other files of {folder} is not known: {why}" for folder, why in not_searched.items()]
    return out


# -- which functions ---------------------------------------------------------------------------------------------------


def _ranked(scores: Mapping[str, float], symbols: SymbolIndex, neighbours: Callable[[str], Iterable[str]] | None) -> dict[str, float]:
    """The functions that the topic runs through, with how near each is, the nearest first."""
    whole = sum(scores.values())
    start = {node_id: score / whole for node_id, score in scores.items()}
    if neighbours is None:
        return start
    around: dict[str, list[str]] = {}
    here = dict(start)
    for _ in range(_ROUNDS):
        there: dict[str, float] = defaultdict(float)
        for node_id, share in start.items():
            there[node_id] += share / 2
        for node_id, share in here.items():
            if node_id not in around:
                around[node_id] = [each for each in neighbours(node_id) if _counts(each, symbols)]
            for each in around[node_id]:
                there[each] += share / 2 / len(around[node_id])
        here = there
    return dict(sorted(here.items(), key=lambda pair: (-pair[1], pair[0])))


def _core(
    ranked: list[str], links: _Links, graph: ServingGraph | GraphStore, files: _Files, sizes: Sizes
) -> tuple[dict[str, Code], list[str]]:
    """The nearest functions, as far as half of the room goes. Then those where the program comes in, a command or a route that runs one of
    them: who explains the middle has to say how it is reached. Then what the nearest call: who explains one explains what it calls. And what
    of all these had no room."""
    around = ranked[: _NEAREST + _FARTHER]
    links.learn(around)
    place = {node_id: number for number, node_id in enumerate(around)}

    def called(user: str) -> Iterator[str]:
        """Of what the function runs that which is near, too. What may run in the place of a method that others implement or override
        stands beside it, near or not, and first beside the function itself: it seldom says the words of the topic, and it is what decides."""
        yield from sorted(links.instead.get(user, ()), key=lambda each: place.get(each, len(place)))
        beside = links.beside(user)
        for method in sorted((each for each in links.runs.get(user, ()) if each in place), key=place.__getitem__):
            yield method
            yield from sorted(beside(method), key=lambda each: place.get(each, len(place)))

    middle = dict.fromkeys(each for node_id in around[:_NEAREST] for each in (node_id, *called(node_id)))
    begins = [i for i in around if i not in middle and i not in links.run_by_others and not middle.keys().isdisjoint(links.runs.get(i, ()))]
    files.prepare([*middle, *begins], graph)
    core: dict[str, Code] = {}
    left = sizes.code
    for ids, most in ((around[:_NEAREST], sizes.code // 2), (begins, sizes.begins), (middle, left)):
        for node_id in ids:
            size = _add(core, node_id, min(left, most), files, sizes)
            left, most = left - size, most - size
    return core, [node_id for node_id in (*middle, *begins) if node_id not in core]


def _add(core: dict[str, Code], node_id: str, left: int, files: _Files, sizes: Sizes) -> int:
    """Take a function into the core when there is room for it. How much it takes."""
    code = files.read.get(node_id) if node_id not in core else None
    if code is None or (size := _size(code, sizes)) > left:
        return 0
    core[node_id] = code
    return size


def _size(code: Code, sizes: Sizes) -> int:
    """With the numbers of its lines, its place and a name above it."""
    return sizes.weigh(_numbered(code, sizes.one, sizes.weigh)) + 60


def _fill(
    core: dict[str, Code],
    near: Mapping[str, float],
    links: _Links,
    graph: ServingGraph | GraphStore,
    files: _Files,
    sizes: Sizes,
) -> list[str]:
    """Use the room that is left for what the shown code uses, step by step. Of what it uses, and that uses in turn, all that was found: a
    reader who does not see it has to guess what it does."""
    left = sizes.code - sum(_size(code, sizes) for code in core.values())
    found: dict[str, None] = {}
    at = list(core)
    for _ in range(_STEPS):
        links.learn(each for user in at for each in links.around(user))
        users = {target: user for user in reversed(at) for target in links.uses.get(user, ())}
        for method in sorted((users.keys() | set(at)) & links.instead.keys()):
            for each in links.instead[method]:
                users.setdefault(each, users.get(method, method))
        at = sorted((i for i in users if i not in core and i not in found), key=lambda i: (-near.get(i, 0.0), i))
        found |= dict.fromkeys(at)
        needed = [i for i in at if users[i] in core]
        files.prepare(needed, graph)
        for node_id in needed:
            left -= _add(core, node_id, left, files, sizes)
    lines = {(code.path, code.first + n) for code in core.values() for n in range(len(code.lines)) if n}
    for node_id in [i for i, code in core.items() if (code.path, code.first) in lines]:  # a function in another is there with it
        del core[node_id]
    return list(found)


def _is_inside(node_id: str, core: Mapping[str, Code], symbols: SymbolIndex) -> bool:
    """Whether it is a function in one that is shown: ``shop/mail.py:post.again:Function`` in ``shop/mail.py:post:Function``."""
    entry = symbols.entries[node_id]
    return any(
        code.path == entry.file_path and code.first < (entry.start_line or 0) < code.first + len(code.lines) for code in core.values()
    )


def _owner(node_id: str) -> str:
    """The class of a method: ``shop/cart.py:Cart:Class`` of ``shop/cart.py:Cart.pay:Method``; "" for a function."""
    path, _, rest = node_id.partition(":")
    name = rest.rsplit(":", 1)[0]
    return f"{path}:{name.rpartition('.')[0]}:{NodeKind.CLASS.value}" if "." in name else ""


def _heads(nearest: list[str], symbols: SymbolIndex, graph: ServingGraph | GraphStore, files: _Files, sizes: Sizes) -> dict[str, Code]:
    """Of the classes whose methods are shown what stands before the first method: what the class says of itself, and its fields."""
    methods: dict[str, tuple[int, str]] = {}
    for entry in symbols.entries.values():
        if entry.kind == NodeKind.METHOD.value and entry.start_line is not None:
            owner, at = _owner(entry.id), (entry.start_line, entry.id)
            methods[owner] = min(at, methods.get(owner, at))
    owners = dict.fromkeys(owner for owner in map(_owner, nearest) if owner and owner in symbols.entries)
    candidates: dict[str, Code] = {}
    for owner in sorted(owners, key=lambda i: symbols.entries[i].file_path):
        code = files.code_of(graph.find_node(owner))
        first = files.code_of(graph.find_node(methods[owner][1])) if code is not None else None
        if code is not None and first is not None and first.first - code.first > 1:
            candidates[owner] = code._replace(lines=code.lines[: first.first - code.first])
    heads: dict[str, Code] = {}
    left = sizes.heads
    for owner in owners:
        if (head := candidates.get(owner)) is not None and left >= (size := sizes.weigh(_numbered(head, sizes.head, sizes.weigh)) + 60):
            heads[owner] = head
            left -= size
    return heads


def _entries_first(
    chosen: list[str], near: Mapping[str, float], links: _Links, runs: Mapping[str, Mapping[str, tuple[float, ...]]]
) -> list[str]:
    """First those that the program starts from: a command, a route. Then those that nobody runs as far as the graph knows, then those whose
    callers are not shown. Of each the one first that leads to the most of the topic."""

    def below(start: str) -> float:
        seen, todo = {start}, [start]
        while todo:
            new = [each for each in runs[todo.pop()] if each not in seen]
            seen |= set(new)
            todo += new
        return sum(near.get(each, 0.0) for each in seen)

    called = {target for user in chosen for target in runs[user]}
    weight = {node_id: below(node_id) for node_id in chosen if node_id not in called}
    rank = {i: 2 if i in links.run_by_others else 0 if links.is_started(i) else 1 for i in weight}
    return sorted(chosen, key=lambda node_id: (rank.get(node_id, 3), -weight.get(node_id, 0.0)))


def _in_order(chosen: list[str], runs: Mapping[str, Mapping[str, tuple[float, ...]]]) -> tuple[list[str], list[str]]:
    """From where the way begins down the calls, in the order of their lines; each function once. And where it begins."""
    users: dict[str, list[str]] = defaultdict(list)
    for user in chosen:
        for target in runs[user]:
            users[target].append(user)
    order: dict[str, None] = {}
    begins: list[str] = []
    for one in [*(i for i in chosen if i not in users), *chosen]:
        if one in order:
            continue
        start = _first_of_circle(one, chosen, runs, users) if one in users else one  # nobody begins those of a circle: they come last
        begins.append(start)
        todo = [start]
        while todo:
            if (node_id := todo.pop()) not in order:
                order[node_id] = None
                below = runs[node_id]
                todo += [t for t in sorted(below, key=lambda t: (below[t], t), reverse=True) if t not in order]
    return list(order), begins


def _first_of_circle(node_id: str, chosen: list[str], runs: Mapping[str, Iterable[str]], users: Mapping[str, Iterable[str]]) -> str:
    """The first of *chosen* in the circle that leads to a function which is called, but by nobody from whom the way begins."""

    def reached(links: Mapping[str, Iterable[str]]) -> dict[str, None]:
        found, todo = {node_id: None}, [node_id]
        while todo:
            new = [each for each in links.get(todo.pop(), ()) if each not in found]
            found.update(dict.fromkeys(new))
            todo += new
        return found

    while True:
        above, below = reached(users), reached(runs)
        higher = [each for each in above if each not in below]
        if not higher:
            return next(each for each in chosen if each in above)
        node_id = higher[-1]


# -- what stands around them -------------------------------------------------------------------------------------------


def _constants(codes: list[Code], symbols: SymbolIndex, graph: ServingGraph | GraphStore, files: _Files, sizes: Sizes) -> list[str]:
    """The constants that these functions read: those of their own file, and those that it imports."""
    words = {code.path: set[str]() for code in codes}
    for code in codes:
        words[code.path] |= set(re.findall(r"[^\W\d]\w*", "\n".join(code.lines)))
    read = set().union(*words.values()) if words else set()
    named = {
        e.id: e for e in symbols.entries.values() if e.kind == NodeKind.CONSTANT.value and not e.is_test and e.start_line and e.name in read
    }
    users: dict[str, set[str]] = defaultdict(set)
    for user, target, _ in places_between(graph, set(named)) if named else ():
        users[target].add(user.split(":", 1)[0])
    shown = {(code.path, code.first + n) for code in codes for n in range(len(code.lines))}
    out: list[str] = []
    left = sizes.constants
    for entry in sorted(named.values(), key=lambda e: (e.file_path, e.start_line or 0)):
        by = {path for path, said in words.items() if entry.name in said and (path == entry.file_path or path in users[entry.id])}
        code = files.code_of(graph.find_node(entry.id)) if by else None
        if code is None or (code.path, code.first) in shown:
            continue
        text = _numbered(code, 700, sizes.weigh)
        if left < (size := sizes.weigh(text)):
            continue
        left -= size
        out.append(text)
    return ["## The constants that they read", *out, ""] if out else []


@dataclass(frozen=True)
class _Section:
    path: str
    line: int
    title: str
    text: str


def _told(words: list[str], files: _Files, sizes: Sizes) -> list[str]:
    """The sections of the project's README and docs that speak of the topic, whole while there is room."""
    sections = [section for path, at in files.docs.items() if files.may_show(path) for section in _sections(path, at)]
    forms = {form for word in words for form in _forms(word)}
    counted = [Counter(tokenize(f"{section.title} {section.title} {section.title} {section.text}")) for section in sections]
    mean = sum(map(Counter.total, counted)) / max(len(counted), 1)
    weight = {form: math.log(1 + len(counted) / (1 + sum(form in each for each in counted))) for form in forms}
    scored = [
        (
            sum(weight[form] * 2.5 * each[form] / (each[form] + 1.5 * (0.25 + 0.75 * each.total() / mean)) for form in forms if each[form]),
            section,
        )
        for each, section in zip(counted, sections, strict=True)
    ]
    best = max((score for score, _ in scored), default=0.0)
    out: list[str] = []
    left = sizes.docs
    for score, section in sorted(scored, key=lambda pair: (-pair[0], pair[1].path, pair[1].line)):
        text = section.text.strip()
        if score <= best / 2 or not text or left < sizes.section / 4:
            continue
        if sizes.weigh(text) > (most := min(left, sizes.section)):
            text = f"{_beginning(text, most, sizes.weigh)}\n… more of it in {section.path}"
        heading = f"### {cut(section.title) or section.path} [{section.path}:{section.line}]"
        left -= sizes.weigh(heading) + sizes.weigh(text)
        out += [heading, text, ""]
    return ["## What README and docs say of it", *out] if out else []


def _beginning(text: str, most: int, weigh: Callable[[str], int]) -> str:
    """The first lines of a text that have room; of one that is too long by itself the first words."""
    out: list[str] = []
    left = most
    for line in text.split("\n"):
        left -= weigh(f"{line}\n")
        if left < 0:
            break
        out.append(line)
    return "\n".join(out) or text[: most // 4].rpartition(" ")[0]


def _doc_names(root: Path) -> list[str]:
    try:
        names = str(git(root, "ls-files", "-z", "--", *_DOC_GLOBS, timeout=10)).split("\0")
    except RuntimeError:  # no repository, or git is too slow
        return []
    paths = [(name, root / name) for name in names if name]
    return [
        name
        for name, path in paths
        if path.stem.lower() not in _WHAT_CHANGED and not path.is_symlink() and path.is_file() and path.stat().st_size <= 400_000
    ]


def _sections(path: str, at: Path) -> list[_Section]:
    out: list[_Section] = []
    lines = at.read_text(errors="replace").splitlines()
    begin, title, fence = 0, "", False
    for number, line in enumerate(lines):
        fence ^= line.lstrip().startswith("```")
        under = lines[number + 1] if number + 1 < len(lines) else ""
        heading = re.match(r"#{1,6} +(.+)", line) if not fence else None
        if heading or (line.strip() and re.fullmatch(r"([=\-~^])\1{2,}\s*", under) and not line.startswith((" ", "-", "|"))):
            out.append(_Section(path, begin + 1, title, "\n".join(lines[begin:number])))
            begin, title = number + (1 if heading else 2), heading[1] if heading else line.strip()
    return [*out, _Section(path, begin + 1, title, "\n".join(lines[begin:]))]


# -- the words of the answer ---------------------------------------------------------------------------------------------


def _numbered(code: Code, room: int, weigh: Callable[[str], int]) -> str:
    """The place, and the lines with their numbers."""
    last = code.first + len(code.lines) - 1
    out = [f"[{code.path}:{code.first}-{last}]"]
    for number, line in enumerate(code.lines, code.first):
        text = f"{number} | {cut(line)}".rstrip()
        room -= weigh(f"{text}\n")
        if room < 0 and len(out) > 1:
            out.append(f"… {last - number + 1} more lines: {code.path}:{number}-{last}")
            break
        out.append(text)
    return "\n".join(out)


def _by_name(farther: list[str], symbols: SymbolIndex, graph: ServingGraph | GraphStore, files: _Files, sizes: Sizes) -> list[str]:
    if not farther:
        return []
    out = ["## By name: what this code uses, too, and what else the topic runs through"]
    left = sizes.names
    for node_id in farther:
        entry, row = symbols.entries[node_id], graph.find_node(node_id)
        says = next((line.strip() for line in ((row[6] if row is not None else "") or "").splitlines() if line.strip()), "")
        says = f"Its code is not shown: {why}." if (why := files.why_not(entry.file_path)) else says[: sizes.says]
        line = f"{entry.key} [{entry.file_path}:{entry.start_line}-{entry.end_line}]{f' {says}' if says else ''}"
        left -= sizes.weigh(f"{line}\n")
        if left < 0:
            break
        out.append(line)
    return [*out, ""]


def _not_in_it(more: int, asked: _Topic, body: BM25Index, symbols: SymbolIndex, sizes: Sizes) -> list[str]:
    """The end: what the answer leaves out, so that nobody has to look whether there is more."""
    tests = [
        symbols.entries[i].file_path
        for i, _ in body.search_tokens(asked.known, top_k=200)
        if i in symbols.entries and symbols.entries[i].is_test
    ]
    out = []
    if more > 0:
        out.append(f"{more} functions farther from the topic")
    if tests:
        out.append(f"its tests ({', '.join(list(dict.fromkeys(tests))[:5])})")
    left = f"Not in this answer: {' and '.join(out)}. " if out else ""
    now = "Places and lines are those of the code as it is now: they can be shown to the user as they stand, and no file has to be opened for them."
    if not sizes.why_short:
        return [left + now]
    return [f'{left}{now} The code of a function that stands here by name alone: context with include=["code"]. {sizes.why_short}']


def _listed(words: list[str]) -> str:
    return " or ".join([*(f"`{word[:60]}`" for word in words[:20]), *([f"{len(words) - 20} more words"] if len(words) > 20 else [])])
