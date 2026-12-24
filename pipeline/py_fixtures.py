"""Which fixture pytest hands to a test or to another fixture as a parameter.

Pytest looks for the function of the parameter's name: in the test's class and those above and around it, in the test's file, then in each
``conftest.py`` from the folder of the file up. A fixture that asks for its own name gets the next one further out.
https://docs.pytest.org/en/stable/reference/fixtures.html#fixture-availability
"""

from __future__ import annotations

import ast
import functools
import re
import warnings
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.py_imports import bound_by, bound_names, records

_DECORATOR = re.compile(r"@?\s*([\w.]+)\s*(\(.*\))?\s*$", re.DOTALL)
#: What gives a test a mock as its next parameter -> the place of the argument ``new``, with which it gives none.
#: https://docs.python.org/3/library/unittest.mock.html#patch
_PATCHES = {f"{module}.{name}": place for module in ("unittest.mock", "mock") for name, place in (("patch", 1), ("patch.object", 2))}


def may_ask(node: Node) -> bool:
    """Whether a function can be a test or a fixture, by itself alone."""
    return bool(node.decorators) or (bool(node.is_test) and node.name.startswith("test"))


class Fixtures:
    """The fixtures of a repository, by where they stand and the name that tests ask for them by."""

    def __init__(self, graph: KnowledgeGraph, source: Callable[[str], bytes]) -> None:
        self._graph = graph
        self._source = source
        self._held: dict[tuple[str, str], str] = {}
        self._names: dict[str, str] = {}
        self._asked: dict[str, frozenset[str]] = {}
        self._variables = functools.cache(self._read_variables)
        self._marks = functools.cache(self._read_marks)
        for node in graph.iter_nodes():
            if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and node.decorators and (name := self._name(node)) is not None:
                self._held[_holder(node), name] = node.id
                self._names[node.id] = name

    def is_one(self, node: Node) -> bool:
        return node.id in self._names

    def given(
        self, node: Node, name: str, above: Callable[[str], list[str]], named: Callable[[str, str], str | None], read: Callable[[str], None]
    ) -> Node | None:
        """The fixture that ``node`` gets as ``name``. ``above``: a class and those above it. ``named``: what a name is in a file by its
        imports. ``read``: told of each file whose fixtures can change the answer, there or not yet."""
        if node.id not in self._asked:
            self._asked[node.id] = self._asked_by(node, above)
        if name not in self._asked[node.id]:
            return None
        places = [each for cls in self._classes(node) for each in above(cls.id)]
        files = [node.file_path, *(str(folder / "conftest.py") for folder in PurePosixPath(node.file_path).parents)]
        for path in files:
            read(path)
        for found in (*(self._held.get((place, name)) for place in places), *self._in_files(files, name, named)):
            if found is not None and found != node.id:
                return self._graph.get_node(found)
        return None

    def _in_files(self, files: list[str], name: str, named: Callable[[str, str], str | None]) -> Iterator[str | None]:
        for path in files:
            yield self._held.get((path, name))
            found = named(path, name) if self._is_imported_at_the_top(path, name) else None
            yield found if found in self._names else None

    def _asked_by(self, node: Node, above: Callable[[str], list[str]]) -> frozenset[str]:
        """The parameters for which pytest looks for a fixture, by its own rule (``getfuncargnames``): those that must be given, but for
        the object itself and those that a mock takes from the left; and none that ``parametrize`` gives a value. A method of a
        ``unittest.TestCase`` gets none."""
        is_test = bool(node.is_test) and node.name.startswith("test")
        classes = list(self._classes(node))
        if not (is_test or self.is_one(node)) or (classes and self._is_unittest(above(classes[0].id))):
            return frozenset()
        arguments = _arguments(node.parameters or "()")
        by_place = [*arguments.posonlyargs, *arguments.args]
        names = [part.arg for part in by_place[: len(by_place) - len(arguments.defaults)]]
        names += [part.arg for part, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True) if default is None]
        if node.kind == NodeKind.METHOD and "@staticmethod" not in (node.decorators or ()):
            del names[:1]
        patches = [call for each in (node, *classes[:1]) for call in _written_on(each)]  # one on the class is for each of its tests
        del names[: sum(self._gives_a_mock(node.file_path, call) for call in patches)]
        marks = [call for each in (node, *classes) for call in _written_on(each)]
        marks += [call for scope in ("", *(each.id.rsplit(":", 2)[1] for each in classes)) for call in self._marks(node.file_path, scope)]
        return frozenset(names).difference(*map(_parametrized, marks))

    def _gives_a_mock(self, path: str, call: ast.Call) -> bool:
        place = _PATCHES.get(self._origin(path, _dotted(call.func)))
        return place is not None and len(call.args) <= place and not any(keyword.arg == "new" for keyword in call.keywords)

    def _is_unittest(self, lineage: list[str]) -> bool:
        """Whether a class is a ``TestCase`` from outside the repository: unittest's, or one that a framework made of it."""
        nodes = [node for each in lineage if (node := self._graph.get_node(each)) is not None]
        bases = {base.rsplit(".", 1)[-1] for node in nodes for base in (node.metadata or {}).get("base_classes") or ()}
        return any(base.endswith("TestCase") for base in bases - {node.name for node in nodes})

    def _classes(self, node: Node) -> Iterator[Node]:
        """The classes around a method, the nearest first."""
        path, qualified, _ = node.id.rsplit(":", 2)
        while "." in qualified:
            qualified = qualified.rpartition(".")[0]
            if (cls := self._graph.get_node(f"{path}:{qualified}:{NodeKind.CLASS}")) is not None:
                yield cls

    def _name(self, node: Node) -> str | None:
        """The name of a fixture, which its decorator can say: ``@pytest.fixture(name="cart")``; None for any other function."""
        for decorator in node.decorators or ():
            match = _DECORATOR.match(decorator)
            if match is not None and self._makes_fixtures(node.file_path, match[1]):
                call = _call(decorator) if match[2] else None
                given = next((k.value for k in call.keywords if k.arg == "name"), None) if call is not None else None
                return given.value if isinstance(given, ast.Constant) and isinstance(given.value, str) else node.name
        return None

    def _makes_fixtures(self, path: str, dotted: str) -> bool:
        """Whether a decorator is ``fixture`` of pytest or of a package beside it, by the imports of the file, or a variable that the file
        sets to it: ``module_fixture = pytest.fixture(scope="module")``."""
        origin = self._origin(path, dotted)
        if "." in origin:
            return origin.rsplit(".", 1)[1] in ("fixture", "yield_fixture")
        made = self._variables(path).get(origin) if self._may_set(path, origin) else None
        return made is not None and made != dotted and "." in self._origin(path, made) and self._makes_fixtures(path, made)

    def _may_set(self, path: str, name: str) -> bool:
        """Whether a file can set the name: in its text it stands in front of a ``=``. A decorator that nobody imports is mostly the language's
        own, ``@property`` above all, and no reason to parse the file."""
        return re.search(re.escape(name.encode()) + rb"[\s\\)]*=", self._source(path)) is not None

    def _origin(self, path: str, dotted: str) -> str:
        """``pytest.fixture`` for ``fx`` after ``from pytest import fixture as fx``."""
        first, dot, rest = dotted.partition(".")
        return f"{bound_names(self._file(path)).get(first, first)}{dot}{rest}"

    def _is_imported_at_the_top(self, path: str, name: str) -> bool:
        """An import in a function brings pytest no fixture."""
        top = [each for each in records(self._file(path)) if not each.get("deferred")]
        return any(each.get("is_star") or name in bound_by(each) for each in top)

    def _file(self, path: str) -> Node | None:
        return self._graph.get_node(f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}")

    def _read_variables(self, path: str) -> dict[str, str]:
        """The variables of a file that are set to a name or to what a name gives when it is called -> that name."""
        found = {}
        for statement in _module(self._source(path)).body:
            if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name):
                value = statement.value.func if isinstance(statement.value, ast.Call) else statement.value
                found[statement.targets[0].id] = _dotted(value)
        return found

    def _read_marks(self, path: str, scope: str) -> list[ast.Call]:
        """The marks that ``pytestmark = ...`` gives all tests of a file (no scope) or of a class."""
        source = self._source(path)
        if b"pytestmark" not in source:
            return []
        body = _module(source).body
        for name in scope.split(".") if scope else ():
            body = next((part.body for part in body if isinstance(part, ast.ClassDef) and part.name == name), [])
        values = [s.value for s in body if isinstance(s, ast.Assign) and any(_dotted(target) == "pytestmark" for target in s.targets)]
        parts = [part for value in values for part in (value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value])]
        return [part for part in parts if isinstance(part, ast.Call)]


def _written_on(node: Node) -> list[ast.Call]:
    return [call for decorator in node.decorators or () if (call := _call(decorator)) is not None]


def _holder(node: Node) -> str:
    """The class that a method stands in, else the file; a function in a function has a name of its own there, which nobody asks for."""
    path, qualified, _ = node.id.rsplit(":", 2)
    around = qualified.rpartition(".")[0]
    return f"{path}:{around}:{NodeKind.CLASS}" if around else path


def _parametrized(call: ast.Call) -> set[str]:
    """The parameters that ``pytest.mark.parametrize("a, b", ...)`` gives values of its own, no fixture's. ``indirect`` hands them to the
    fixture of the name: True all of them, a list those that it names."""
    if _dotted(call.func).rsplit(".", 1)[-1] != "parametrize":
        return set()
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    names = _names_in(call.args[0] if call.args else keywords.get("argnames"))
    indirect = call.args[2] if len(call.args) > 2 else keywords.get("indirect")
    return set() if isinstance(indirect, ast.Constant) and indirect.value is True else names - _names_in(indirect)


def _names_in(node: ast.expr | None) -> set[str]:
    """``a`` and ``b`` of ``"a, b"`` and of ``["a", "b"]``."""
    parts = ast.walk(node) if node is not None else ()
    texts = [part.value for part in parts if isinstance(part, ast.Constant) and isinstance(part.value, str)]
    return {name.strip() for text in texts for name in text.split(",")}


def _dotted(node: ast.expr) -> str:
    """``mock.patch.object`` of the expression; "" for any other than names and dots."""
    if isinstance(node, ast.Attribute):
        return f"{inner}.{node.attr}" if (inner := _dotted(node.value)) else ""
    return node.id if isinstance(node, ast.Name) else ""


def _call(decorator: str) -> ast.Call | None:
    body = _module(decorator.strip().removeprefix("@").strip().encode()).body
    found = body[0].value if body and isinstance(body[0], ast.Expr) else None
    return found if isinstance(found, ast.Call) else None


def _arguments(written: str) -> ast.arguments:
    body = _module(f"def f{written}: ...".encode()).body
    return body[0].args if body and isinstance(body[0], ast.FunctionDef) else ast.arguments([], [], None, [], [], None, [])


@functools.lru_cache(maxsize=256)
def _module(source: bytes) -> ast.Module:
    """Empty where Python cannot read it."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # an invalid escape is for the project to hear, not for who builds
            return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ast.Module([], [])
