"""Call tracing: imports."""

from __future__ import annotations

import abc
import builtins
import collections.abc
import enum
import re
import sys
import sysconfig
import typing
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.constants import MAY_RUN, NodeKind
from code_intel.graph import KnowledgeGraph, outranks
from code_intel.models import Edge, Node
from pipeline.module_scope import read_module_scope
from pipeline.py_declared_types import of_python, read_at
from pipeline.py_fixtures import FIXTURE
from pipeline.py_imports import OWN_IMPORTS, ImportChoice

if TYPE_CHECKING:
    from pipeline._call_tracing.model import _T


# ---------------------------------------------------------------------------
# Stats tracking
# ---------------------------------------------------------------------------


@dataclass
class _ResolutionStats:
    total: int = 0
    resolved: int = 0
    same_file: int = 0
    import_resolved: int = 0
    receiver_method: int = 0
    global_fuzzy: int = 0
    self_calls: int = 0
    scope_bound: int = 0
    skipped: int = 0


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


class _Ways:
    """Works out everything an answer may be when it depends on names with several choices, by running the work again for
    each option of each question it asks on its way. A sub-answer that is kept (``_ClassResolver._memo``) is worked out on
    its own and then is one question, whose options are its different values: so work grows with the number of values, not
    with the combinations of choices behind them. Some values may belong to choices that never meet."""

    def __init__(self) -> None:
        self.unsure = False  # whether the run in progress met a name with several choices
        self._path: list[int] = []  # the option taken at each question of this run
        self._sizes: list[int] = []
        self._names: dict[tuple[str, ...], int] = {}  # a name keeps its choice for a whole run
        self._first: tuple[object, Any] | None = None  # what ``once`` was asked for in this run, and the answer
        self._found: dict[tuple[int, ...], Any] = {}  # what ``again`` gave in the runs so far
        self._asked = 0  # how often in this one
        self._chosen: dict[object, Any] = {}  # what ``same`` gave in this run
        self._running = False

    def answers(self, work: Callable[[], _T]) -> tuple[list[_T], bool]:
        """The different values of ``work()``, and whether there are several or it may be something else, too (``each``)."""
        found, unsure = self.each(work)
        return found, unsure or len(found) > 1

    def each(self, work: Callable[[], _T]) -> tuple[list[_T], bool]:
        """The different values of ``work()``, and whether it may be something else, too: a name with several choices had a part in them, or
        nobody knows one of them. Without that it surely is one of these: ``x: Cart | Box``."""
        outer = self.unsure, self._path, self._sizes, self._names, self._first, self._found, self._asked, self._chosen, self._running
        self._found = {}
        found: list[_T] = []
        unsure, path = False, []
        try:
            while True:
                self.unsure, self._path, self._sizes, self._names, self._first, self._asked, self._chosen, self._running = (
                    False,
                    path,
                    [],
                    {},
                    None,
                    0,
                    {},
                    True,
                )
                value = work()
                if value not in found:
                    found.append(value)
                unsure = unsure or self.unsure
                while path and path[-1] == self._sizes[len(path) - 1] - 1:
                    path.pop()
                if not path:
                    return found, unsure
                path[-1] += 1
        finally:
            self.unsure, self._path, self._sizes, self._names, self._first, self._found, self._asked, self._chosen, self._running = outer

    def take(self, options: Sequence[_T], unsure: bool) -> _T:
        """One of the options, in the end each of them; the first outside ``answers``."""
        self.unsure = self.unsure or unsure
        if len(options) == 1 or not self._running:
            return options[0]
        at = len(self._sizes)
        self._sizes.append(len(options))
        if at == len(self._path):
            self._path.append(0)
        return options[self._path[at]]

    def same(self, asked: object, options: Sequence[_T], unsure: bool) -> _T:
        """``take`` for a question that a run may come to twice, for the class of a value and for how sure that is: the option of the first time."""
        if not self._running or len(options) == 1:
            return self.take(options, unsure)
        if asked not in self._chosen or self._chosen[asked] not in options:
            self._chosen[asked] = self.take(options, unsure)
        self.unsure = self.unsure or unsure
        return self._chosen[asked]

    def again(self, work: Callable[[], _T]) -> _T:
        """What ``work()`` gives, which asks no question itself. A run for each of the options comes by here again, and up to the next question all
        runs with the same choices are the same: it is worked out in the first of them."""
        if not self._running:
            return work()
        self._asked += 1
        at = (self._asked, *self._path[: len(self._sizes)])
        if at not in self._found:
            self._found[at] = work()
        return self._found[at]

    def once(self, asked: object, work: Callable[[], _T]) -> _T:
        """What ``work()`` gives for *asked*, handed on to who asks the same right after it in this run: worked out again it would be a
        question of its own, and all that the first answer may be would meet all that the second may."""
        if not self._running:
            return work()
        if self._first is None or self._first[0] is not asked:
            self._first = asked, work()
        return self._first[1]

    def choice(self, key: tuple[str, ...], options: Sequence[ImportChoice]) -> ImportChoice:
        """The choice for a name, the same one all through a run."""
        if key not in self._names:
            self._names[key] = self.take(range(len(options)), unsure=True)
        self.unsure = True
        return options[self._names[key]]


@dataclass(frozen=True)
class _Own:
    """The names that a function or class body, or a function around it, imports itself, each with all that its statements bind."""

    file_path: str = ""
    scope: str = ""
    names: Mapping[str, list[ImportChoice]] = field(default_factory=dict)
    unsure: frozenset[str] = frozenset()  # those among them that are only possibly what their one statement says


_NONE_OF_ITS_OWN = _Own()


class _OwnImports:
    """The imports that stand in functions and class bodies: each counts there, and in the functions inside, before the file's."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self._graph = graph
        self._kept: dict[str, _Own] = {}
        #: file -> [(the line of a statement, a name, all that it may bind, whether it is that for certain)]
        self._late: dict[str, list[tuple[int, str, list[ImportChoice], bool]]] = {
            n.file_path: [(line, name, found, sure) for line, name, found, sure in own]
            for n in graph.iter_nodes()
            if n.kind == NodeKind.FILE and (own := (n.metadata or {}).get(OWN_IMPORTS))
        }
        #: file -> the names among them that are not of Python's library
        self._names: dict[str, set[str]] = {}
        for path, found in self._late.items():
            for _, name, choices, _ in found:
                if any(choice["target"] is not None or not of_python(choice["module"]) for choice in choices):
                    self._names.setdefault(path, set()).add(name)
        self._scopes: dict[str, list[Node]] = {}
        for node in graph.iter_nodes() if self._late else ():
            if node.file_path in self._late and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
                self._scopes.setdefault(node.file_path, []).append(node)

    def seen_from(self, scope_id: str, *, inside: bool = True) -> _Own:
        """What a scope sees of them. ``inside`` False: around it, as a class's bases and a function's annotations do."""
        path = scope_id.rsplit(":", 2)[0]
        if path not in self._late:
            return _NONE_OF_ITS_OWN
        key = scope_id if inside else f"{scope_id}\0around"
        if key not in self._kept:
            self._kept[key] = self._read(scope_id, path, inside)
        return self._kept[key]

    def every_name(self) -> set[str]:
        return {name for found in self._late.values() for _, name, *_ in found}

    def has(self, path: str, name: str) -> bool:
        """Whether a function or a class body of the file imports the name, one of Python's library too."""
        return any(name == bound for _, bound, *_ in self._late.get(path, ()))

    def names(self, path: str) -> Collection[str]:
        """What the functions and class bodies of a file import themselves, but for names of Python's library."""
        return self._names.get(path, ())

    def at(self, path: str, line: int) -> _Own:
        """What the scope sees whose ``def`` or ``class`` stands at a line; 0 is the module."""
        around = [node for node in self._scopes.get(path, ()) if _holds(node, line)] if line else []
        return self.seen_from(min(around, key=_lines).id) if around else _NONE_OF_ITS_OWN

    def placed(self, text: str, node: Node, *, inside: bool) -> str:
        """Type text of ``node`` with its place, where the file imports one of its names in a function: read in the body of ``node``, or
        around it."""
        names = self._names.get(node.file_path)
        if names is None:
            return text
        start = node.start_line or 0
        around = [n for n in self._scopes[node.file_path] if n.id != node.id and _holds(n, start)] if not inside else [node]
        return read_at(text, names, (min(around, key=_lines).start_line or 0) if around else 0)

    def _read(self, scope_id: str, path: str, inside: bool) -> _Own:
        here = self._graph.get_node(scope_id)
        if here is None or here.kind == NodeKind.FILE:
            return _NONE_OF_ITS_OWN
        around = [n for n in self._scopes.get(path, ()) if n.kind != NodeKind.CLASS and n.id != here.id and _holds(n, here.start_line or 0)]
        if inside:
            around.append(here)
        seen = sorted(around, key=_lines)
        names: dict[str, list[ImportChoice]] = {}
        unsure: set[str] = set()
        for scope in seen:  # the nearest first
            own: dict[str, list[ImportChoice]] = {}
            for line, name, choices, sure in self._late[path]:
                is_here = _holds(scope, line) and min((n for n in self._scopes[path] if _holds(n, line)), key=_lines).id == scope.id
                if name in names or not is_here:
                    continue
                if not sure:
                    unsure.add(name)
                own[name] = [
                    *own.get(name, ()),
                    *(c for c in choices if all(c["target"] != other["target"] for other in own.get(name, ()))),
                ]
            names |= own
        return _Own(path, scope_id, names, frozenset(unsure)) if names else _NONE_OF_ITS_OWN


def _holds(node: Node, line: int) -> bool:
    return (node.start_line or 0) <= line <= (node.end_line or 0)


def _lines(node: Node) -> int:
    return (node.end_line or 0) - (node.start_line or 0)


class _Imports(Mapping[tuple[str, str], str]):
    """(file, local name) -> the node its import binds it to; for a name that may be several, one of them (``_Ways``)."""

    def __init__(
        self,
        bound: Mapping[tuple[str, str], str],
        several: Mapping[tuple[str, str], list[ImportChoice]],
        ways: _Ways,
        met: Callable[[], None],
        again: Mapping[tuple[str, str], str],
    ) -> None:
        self._bound = bound
        self._several = several
        self._ways = ways
        self._again = again  # the names that their module binds to something else, too, and their constants (``pipeline.parser``)
        self._met = met  # called for each question that such a name has a part in
        self.own = _NONE_OF_ITS_OWN  # what the function whose names are being resolved imports itself: it comes first

    def _mine(self, key: tuple[str, str]) -> list[ImportChoice] | None:
        return self.own.names.get(key[1]) if key[0] == self.own.file_path else None

    def _options(self, key: tuple[str, str]) -> list[ImportChoice] | None:
        mine = self._mine(key)
        return mine if mine is not None else self._several.get(key)

    def is_choice(self, key: tuple[str, str]) -> bool:
        return self._options(key) is not None

    def choice(self, key: tuple[str, str]) -> ImportChoice | None:
        """What a name bound by several imports, or by one of the function itself, is, else None."""
        found = self._options(key)
        if found is None:
            return None
        is_own = self.own.names.get(key[1]) is found
        if is_own and len(found) == 1 and key[1] not in self.own.unsure:
            return found[0]
        self._met()
        return self._ways.choice((*key, self.own.scope) if is_own else key, found)

    def get(self, key: tuple[str, str], default: Any = None) -> Any:
        target, constant = self.imported(key), self._again.get(key) if self._mine(key) is None else None
        if constant is not None:  # a module is asked for its members, which no constant has
            is_module = (target or "").endswith((f":{NodeKind.FILE}", f":{NodeKind.EXTERNAL_MODULE}"))
            target = self._ways.take([target, constant], unsure=True) if is_module else constant
        return default if target is None else target

    def imported(self, key: tuple[str, str]) -> str | None:
        """What the import alone binds the name to."""
        choice = self.choice(key)
        return self._bound.get(key) if choice is None else choice["target"]

    def is_bound_again(self, key: tuple[str, str]) -> bool:
        return key in self._again

    def __getitem__(self, key: tuple[str, str]) -> str:
        target = self.get(key)
        if target is None:
            raise KeyError(key)
        return target

    def __contains__(self, key: object) -> bool:
        return isinstance(key, tuple) and self.get(key) is not None

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(self._bound)

    def __len__(self) -> int:
        return len(self._bound)


_TRUTH = re.compile(rb"__(?:bool|len)__")  # what Python asks an object for when it wants to know whether it is truthy


_TRUTH_GIVEN = re.compile(rb"(?<!def )__(?:bool|len)__")


def _library_type(type_name: str) -> type | None:
    """The class itself of a builtin and of a type of ``abc``, ``collections.abc``, ``enum`` or ``typing``."""
    module, _, name = type_name.rpartition(".")
    known = {"": builtins, "abc": abc, "collections.abc": collections.abc, "enum": enum, "typing": typing}.get(module)
    found = getattr(known, name, None)
    kind = typing.get_origin(found) or found
    return kind if isinstance(kind, type) else None


def _has_method(type_name: str, method: str) -> bool:
    """Whether an object of a type that is no project class can have the method: asked of the class itself (``_library_type``); of any
    other type nobody here knows it."""
    kind = _library_type(type_name)
    if kind is None or kind in (object, typing.Any):
        return True
    return any(method in vars(cls) for cls in kind.__mro__)  # of its objects: an ``Enum`` class has a length, a member has none


def _links(answers: Sequence[Edge | None], unsure: bool) -> list[Edge]:
    """The links a call's answers make (``_Ways.each``): the one that all of them are, or each as a link that only may be."""
    found: dict[str, Edge] = {}
    for edge in answers:
        if edge is not None and (edge.target_id not in found or outranks(edge, found[edge.target_id])):
            found[edge.target_id] = edge
    unsure = unsure or len(found) > 1 or None in answers
    return [replace(edge, confidence=min(edge.confidence, MAY_RUN)) if unsure else edge for edge in found.values()]


def _library_may_give(module: str, name: str) -> bool:
    """Whether ``from module import *`` can bring the name, of a module that the project does not have. One of Python's own library is asked by
    its text: what a process has loaded differs from a build to a server. Of any other nobody knows it."""
    if module.partition(".")[0] not in sys.stdlib_module_names:
        return True
    at = Path(sysconfig.get_path("stdlib"), *module.split("."))
    text = next((path for path in (at.with_suffix(".py"), at / "__init__.py") if path.is_file()), None)
    scope = read_module_scope(text) if text is not None else None  # none: it is written in C
    return scope is None or scope.dynamic or bool(scope.stars) or (scope.gives(name) and (name in scope.names or name in scope.imports))


def _fixture_call(at: Node) -> dict[str, Any]:
    return {"call_line": at.start_line, "resolution_tier": FIXTURE, "call_type": "fixture"}
