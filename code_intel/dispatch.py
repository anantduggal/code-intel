"""Who a call through an interface may run: the one rule, for every reader of call links.

Such a call is stored as one certain link to the method M that the interface declares. M's node carries the mark
``dispatches``: the id of a method G. G is M itself, or the first of several places that ask for the same methods; M then
has an IMPLEMENTS link into G. Each method that a type has for M has an IMPLEMENTS link into G too, and no mark, or one of its
own: a class that has the method for an interface may be replaced by a class below it.

So "the caller of M may run X" is read from two links and is ONE step. It is sure only where the build says that nobody else can
fit: a single link into G, of confidence 1.0, and no mark ``dispatches_open`` on G (others can fit that the build does not know,
though each link into G is sure). Any other step is only possible. A store of links says what its links are
(``Fits``); nothing else about the rule depends on the store.

Every search asks ``groups_through`` and goes through G: a call counts once, and so does a method. Never list each caller
beside each method that fits: in generated code thousands of callers meet thousands of methods.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from typing import Any, NamedTuple, NotRequired, Protocol, TypedDict

from code_intel.constants import ASIDE_EDGES, FIELD_OVERRIDE_READ, FIELD_RUNTIME_FALLBACK, MAY_RUN, PYTHON_EXTENSIONS, EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore, among
from code_intel.graph import KnowledgeGraph
from pipeline.languages.of_file import LANGUAGE, suffix, with_ending

DISPATCHES = "dispatches"
OTHERS_FIT = "dispatches_open"
#: The links into M that lead to what it may run: a call, and M given as a value (``s.Load`` without a call).
_PASSED_ON = (EdgeType.CALLS, EdgeType.REFERENCES)
_METHOD, _PROTOCOL = f":{NodeKind.METHOD}", "Protocol"
_PYTHON = frozenset(PYTHON_EXTENSIONS)
#: The languages where a type fits another by its shape (:class:`ByShape`). Go's does, too, and its build knows every type that fits.
_FITS_BY_SHAPE = (_PYTHON, frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"}))


def possible_field_route(kind: str, source_id: str, confidence: float | None, metadata: Mapping[str, Any] | str | None) -> bool:
    """Whether test selection should mark a field read, binding or implicit invocation as possible."""
    if kind == EdgeType.WRITES and source_id.endswith(f":{NodeKind.FIELD}"):
        return True  # a subclass's binding does not run the base field's callable
    if confidence is None or confidence > MAY_RUN:
        return False
    if kind in ASIDE_EDGES:
        return True
    return kind == EdgeType.REFERENCES and _field_marker(metadata, FIELD_RUNTIME_FALLBACK)


def inherited_field_read(kind: str, metadata: Mapping[str, Any] | str | None) -> bool:
    """Whether this read assumes that the base reader runs on an instance of a subclass."""
    return kind == EdgeType.READS and _field_marker(metadata, FIELD_OVERRIDE_READ)


def _field_marker(metadata: Mapping[str, Any] | str | None, marker: str) -> bool:
    if not metadata:
        return False
    try:
        fields = json.loads(metadata) if isinstance(metadata, str) else metadata
    except ValueError:
        return False
    return isinstance(fields, Mapping) and bool(fields.get(marker))


class Fit(NamedTuple):
    """An IMPLEMENTS link whose target carries a mark."""

    source: str
    target: str
    marked: bool  # the source carries the same one: another place that asks for the same
    confidence: float  # that no other can fit; MAY_RUN at most where the target says that others can


class Fits(Protocol):
    """What one store of links knows about the methods of interfaces."""

    def marks(self, ids: Collection[str]) -> dict[str, str]:
        """id -> the id its mark holds, for those of ``ids`` that carry one."""
        ...

    def implements(self, ids: Collection[str], *, into: bool) -> Iterable[Fit]:
        """The links out of ``ids``, or ``into`` them."""
        ...


def called_through(ids: Collection[str], fits: Fits) -> dict[str, list[str]]:
    """Interface method -> those of ``ids`` that a call to it may run."""
    found = groups_through(ids, fits)
    return {method: found.run[g] for method, g in found.group.items()}


class Groups(NamedTuple):
    """What is asked of some symbols by calls through interfaces."""

    group: dict[str, str]  # interface method -> its G
    run: dict[str, list[str]]  # G -> those of the symbols that a call to any method of that G may run
    asks: dict[str, list[str]]  # G -> those that are such a method themselves, another place that asks for the same
    sure: dict[str, float]  # G -> how sure a call to it runs each of ``run``, itself being sure


def groups_through(ids: Collection[str], fits: Fits) -> Groups:
    """See :class:`Groups`."""
    run: dict[str, list[str]] = {}
    asks: dict[str, list[str]] = {}
    for fit in sorted(set(fits.implements(ids, into=False))):
        (asks if fit.marked else run).setdefault(fit.target, []).append(fit.source)
    into = sorted(set(fits.implements(list(run), into=True))) if run else []
    group = {g: g for g in run} | {fit.source: fit.target for fit in into if fit.marked}
    return Groups(group, run, asks, _how_sure(into))


def _how_sure(into: Iterable[Fit]) -> dict[str, float]:
    """G -> 1.0 where one method fits and the build says that no other can, else what a possible step is worth."""
    fitting: dict[str, dict[str, float]] = {}
    for fit in into:
        if not fit.marked:
            fitting.setdefault(fit.target, {})[fit.source] = fit.confidence
    return {g: 1.0 if len(found) == 1 and min(found.values()) >= 1.0 else MAY_RUN for g, found in fitting.items()}


def may_run(ids: Collection[str], fits: Fits) -> tuple[dict[str, list[str]], dict[str, float]]:
    """Interface method, of ``ids`` -> the methods that a call to it may run; and -> how sure it does."""
    marks = fits.marks(ids)
    into = sorted(set(fits.implements(sorted(set(marks.values())), into=True))) if marks else []
    run: dict[str, list[str]] = {}
    for fit in into:
        if not fit.marked:
            run.setdefault(fit.target, []).append(fit.source)
    sure = _how_sure(into)
    return {m: run[g] for m, g in marks.items() if g in run}, {m: sure[g] for m, g in marks.items() if g in run}


def only_possible(row: Mapping[str, Any]) -> bool:
    """Whether a caller, a callee or a symbol on the way to one is linked by a step through an interface that need not be so."""
    return "through" in row and row["confidence"] <= MAY_RUN


class Dependent(TypedDict):
    """One link into a symbol: who depends on it. ``through``: the interface's method that the link goes to, when the symbol is
    only what that one may run."""

    id: str
    name: str
    kind: str
    file_path: str
    start_line: int | None
    confidence: float
    target_id: str
    via: str
    is_test: bool
    constructs: bool
    possible_field_route: NotRequired[bool]
    through: NotRequired[str]


class Dependents:
    """Who depends on each symbol read so far: the stored links into it, and into the interface method that it may run for.

    The links into the methods of one G are held once for all methods that fit. A row has the link's source as ``id``, its ``target_id``, its type as
    ``via``, and its ``confidence``; who calls through an interface has its method as ``through`` and is never sure."""

    def __init__(self) -> None:
        self._own: dict[str, list[Dependent]] = {}
        self._shared: dict[tuple[str, str], list[Dependent]] = {}  # ("run" or "fit", G) -> links, see `read`
        self._shares: dict[str, list[tuple[str, str]]] = {}  # symbol -> its keys in `_shared`

    def __contains__(self, symbol_id: str) -> bool:
        return symbol_id in self._own

    def read(self, ids: Iterable[str], fits: Fits, links_into: Callable[[list[str]], Iterable[Dependent]]) -> None:
        """Read who depends on ``ids``: ``links_into`` gives the stored links. ``run`` holds the calls of all methods of a G,
        ``fit`` the methods that fit it, which a place that asks for the same depends on."""
        ids = [i for i in dict.fromkeys(ids) if i not in self]
        self._own.update((i, []) for i in ids)
        group, run, asks, sure = groups_through(ids, fits)
        new: set[tuple[str, str]] = set()
        for kind, found in (("run", run), ("fit", asks)):
            for g, methods in found.items():
                if (kind, g) not in self._shared:
                    self._shared[kind, g] = []
                    new.add((kind, g))
                for method in methods:
                    self._shares.setdefault(method, []).append((kind, g))
        group = {method: g for method, g in group.items() if ("run", g) in new}
        links = list(links_into(list(dict.fromkeys([*ids, *group, *(g for g in asks if ("fit", g) in new)]))))
        fitting = {row["id"] for row in links if row["via"] == EdgeType.IMPLEMENTS}
        places = fits.marks(fitting) if fitting else {}
        wanted = set(ids)
        for row in links:
            target = row["target_id"]
            if row["via"] == EdgeType.IMPLEMENTS:
                if places.get(row["id"]) == target:  # one place that asks for the same as another does not depend on it
                    continue
                if ("fit", target) in new:
                    self._shared["fit", target].append(row)
            elif row["via"] in _PASSED_ON and target in group:
                may: Dependent = {**row, "confidence": min(row["confidence"], sure[group[target]]), "through": target}
                self._shared["run", group[target]].append(may)
            if target in wanted:
                self._own[target].append(row)

    def into(self, ids: Iterable[str], *, once: bool = False) -> Iterator[Dependent]:
        """The rows of ``ids``, each with one of them as ``target_id``. ``once``: what several of them share comes for the
        first of these only, which is enough for a walk that asks for the surest first."""
        given: set[tuple[str, str]] = set()
        for symbol_id in ids:
            yield from self._own[symbol_id]
            for key in self._shares.get(symbol_id, ()):
                if key not in given:
                    for row in self._shared[key]:
                        yield {**row, "target_id": symbol_id}
                    if once:
                        given.add(key)


class StoredFits:
    """:class:`Fits` of the database."""

    def __init__(self, adapter: GraphStore) -> None:
        self._query = adapter.query

    def marks(self, ids: Collection[str]) -> dict[str, str]:
        """See :meth:`Fits.marks`."""
        return self.marked(ids)[0]

    def marked(self, ids: Collection[str]) -> tuple[dict[str, str], frozenset[str]]:
        """The marks of ``ids``, and those of them for which others can fit that the build does not know."""
        rows = self._query(f"SELECT id, metadata FROM CodeNode WHERE id {among('ids')}", {"ids": list(ids)})
        return _marked((i, _mark(metadata)) for i, metadata in rows)

    def implements(self, ids: Collection[str], *, into: bool) -> list[Fit]:
        """See :meth:`Fits.implements`."""
        rows = self._query(
            f"SELECT a.id, b.id, a.metadata, b.metadata, r.confidence FROM {LINKS} WHERE {'b' if into else 'a'}.id {among('ids')} "
            "AND r.type = 'IMPLEMENTS'",
            {"ids": list(ids)},
        )
        found = ((a, b, _mark(of_a), _mark(of_b), sure) for a, b, of_a, of_b, sure in rows)
        return [Fit(a, b, own is not None and own.group == b, _only(sure, mark.others)) for a, b, own, mark, sure in found if mark]


class _Mark(NamedTuple):
    group: str
    others: bool  # others can fit that the build does not know

    @classmethod
    def read(cls, metadata: Mapping[str, Any] | None) -> _Mark | None:
        """The mark in a node's metadata: the one place that knows its keys."""
        group = (metadata or {}).get(DISPATCHES)
        return cls(group, bool((metadata or {}).get(OTHERS_FIT))) if group else None


def _mark(metadata: str | None) -> _Mark | None:
    """The same, from the JSON text that the database holds."""
    return _Mark.read(json.loads(metadata)) if metadata and DISPATCHES in metadata else None


def _marked(found: Iterable[tuple[str, _Mark | None]]) -> tuple[dict[str, str], frozenset[str]]:
    marks = {i: mark for i, mark in found if mark is not None}
    return {i: mark.group for i, mark in marks.items()}, frozenset(i for i, mark in marks.items() if mark.others)


def _only(sure: float | None, others: bool) -> float:
    """How sure it is that no other method fits: what the link says, unless others can fit that the build does not know."""
    return min(sure, MAY_RUN) if sure is not None and others else sure if sure is not None else MAY_RUN


class _Type(NamedTuple):
    """Of a type: whether a class, its methods, and what it inherits from, by their last names."""

    is_class: bool
    methods: frozenset[str]
    bases: frozenset[str]


class ByShape:
    """Which methods a call through another type may run though no link says so: in TypeScript, and for a ``Protocol`` of Python, a type
    fits where it has the methods that are asked for, and nobody writes that down."""

    def __init__(self, store: GraphStore) -> None:
        self._query = store.query
        self._type = functools.lru_cache(maxsize=None)(self._read)

    def may_run(self, called: str, method: str) -> bool:
        """Whether a call of the method ``called`` may run ``method``, another one of the same name."""
        if not (called.endswith(_METHOD) and method.endswith(_METHOD)):
            return False
        types = _owner(called), _owner(method)
        if types[0] == types[1]:
            return False
        written_in = {suffix(one.partition(":")[0]) or self._ending(one) for one in types}
        if not any(written_in <= language for language in _FITS_BY_SHAPE):
            return False
        asked, has = map(self._type, types)
        if not has.is_class or _PROTOCOL in has.bases or (written_in <= _PYTHON and _PROTOCOL not in asked.bases):
            return False  # an interface has nothing to run
        # Which of an interface's methods may be missing is not known, nor what a base brings.
        return not asked.is_class or bool(has.bases) or asked.methods <= has.methods

    def _ending(self, owner: str) -> str:
        """Of a type in a program without an ending: one of the endings of its language."""
        ids = [f"{owner}:{kind}" for kind in (NodeKind.CLASS, NodeKind.INTERFACE)]
        rows = self._query(f"SELECT id, metadata FROM CodeNode WHERE id {among('ids')}", {"ids": ids})
        said = next((language for _, metadata in rows if (language := json.loads(metadata or "{}").get(LANGUAGE))), None)
        return suffix(with_ending(owner.partition(":")[0], said))

    def _read(self, owner: str) -> _Type:
        ids = [f"{owner}:{kind}" for kind in (NodeKind.CLASS, NodeKind.INTERFACE)]
        is_class = any(
            i.endswith(f":{NodeKind.CLASS}") for (i,) in self._query(f"SELECT id FROM CodeNode WHERE id {among('ids')}", {"ids": ids})
        )
        methods = self._query(
            f"SELECT b.name FROM {LINKS} WHERE a.id {among('ids')} AND r.type = 'DEFINES' AND b.kind = 'Method'", {"ids": ids}
        )
        bases = self._query(f"SELECT b.name FROM {LINKS} WHERE a.id {among('ids')} AND r.type IN ('EXTENDS', 'IMPLEMENTS')", {"ids": ids})
        return _Type(is_class, frozenset(name for (name,) in methods), frozenset(name for (name,) in bases))


def _owner(method: str) -> str:
    """The id of what a method belongs to, without its kind."""
    return method.removesuffix(_METHOD).rpartition(".")[0]


class HeldFits:
    """:class:`Fits` of links in memory: every mark, the IMPLEMENTS links as (source, target, confidence), and the marked methods
    for which others can fit."""

    def __init__(self, marks: dict[str, str], links: Iterable[tuple[str, str, float | None]], others: Collection[str] = ()) -> None:
        self._marks = marks
        self._out: dict[str, list[Fit]] = {}
        self._into: dict[str, list[Fit]] = {}
        for a, b, sure in links if marks else ():
            if b in marks:
                fit = Fit(a, b, marks.get(a) == b, _only(sure, b in others))
                self._out.setdefault(a, []).append(fit)
                self._into.setdefault(b, []).append(fit)

    @classmethod
    def of(cls, graph: KnowledgeGraph) -> HeldFits:
        """Those of a graph."""
        marks, others = _marked((n.id, _Mark.read(n.metadata)) for n in graph.iter_nodes())
        return cls(marks, ((e.source_id, e.target_id, e.confidence) for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)), others)

    def marks(self, ids: Collection[str]) -> dict[str, str]:
        """See :meth:`Fits.marks`."""
        return {i: self._marks[i] for i in ids if i in self._marks}

    def implements(self, ids: Collection[str], *, into: bool) -> list[Fit]:
        """See :meth:`Fits.implements`."""
        held = self._into if into else self._out
        return [fit for i in ids for fit in held.get(i, ())]
