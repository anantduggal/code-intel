"""Which fixture pytest hands to a test or to another fixture as a parameter.

Pytest looks for the function of the parameter's name: in the test's class and those above and around it, in the test's file, then in each
``conftest.py`` from the folder of the file up. A fixture that asks for its own name gets the next one further out.
https://docs.pytest.org/en/stable/reference/fixtures.html#fixture-availability
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import PurePosixPath

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.py_imports import bound_by, bound_names, records
from pipeline.source import python_tree

#: ``resolution_tier`` of the CALLS edge from a test or a fixture to each fixture that pytest runs for it.
FIXTURE = "fixture"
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
        self.always: dict[str, list[tuple[str, Node]]] = {}  # file -> its fixtures with ``autouse=True``, each with what holds it
        self._asked: dict[str, frozenset[str]] = {}
        self._variables = functools.cache(self._read_variables)
        self._marks = functools.cache(self._read_marks)
        # of a file, asked for by each test in it
        self._bound = functools.cache(lambda path: bound_names(self._file(path)))
        self._at_the_top = functools.cache(self._read_the_top)
        self._looked_in = functools.cache(lambda path: [path, *(str(folder / "conftest.py") for folder in PurePosixPath(path).parents)])
        for node in graph.iter_nodes():
            if node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or not node.file_path.endswith(".py"):
                continue  # functions of other languages have decorators, too: ``#[inline]`` in Rust
            if node.decorators and (name := self._name(node)) is not None:
                self._held[_holder(node), name] = node.id
                self._names[node.id] = name
                if any(k.arg == "autouse" and _is_true(k.value) for call in _written_on(node) for k in call.keywords):
                    around = _holder(node)
                    holder = (
                        around if around != node.file_path else f"{node.file_path}:{PurePosixPath(node.file_path).name}:{NodeKind.FILE}"
                    )
                    self.always.setdefault(node.file_path, []).append((holder, node))

    def is_one(self, node: Node) -> bool:
        return node.id in self._names

    def given(
        self, node: Node, name: str, above: Callable[[str], list[str]], named: Callable[[str, str], str | None], read: Callable[[str], None]
    ) -> Node | None:
        """The fixture that ``node`` gets as ``name``. ``above``: a class and those above it. ``named``: what a name is in a file by its
        imports. ``read``: told of each file whose fixtures can change the answer, there or not yet."""
        return self.found(node, name, above, named, read) if name in self._parameters(node, above) else None

    def used_by(self, node: Node, above: Callable[[str], list[str]], read: Callable[[str], None]) -> list[tuple[str, bool]]:
        """The names of the fixtures that pytest runs for a test or a fixture, each with whether it always does: by its parameters and by
        ``request.getfixturevalue("db")``; for a test also by ``pytest.mark.usefixtures("db")`` on it, on a class around it or for the whole
        file; but none that ``parametrize`` gives a value, and none that runs for each test there is (``always``): that says nothing of
        this one. ``read``: see ``given``."""
        names = set(self._parameters(node, above))
        chosen = self._asked_in_the_body(node) if "request" in names else set[tuple[str, bool]]()
        if self._is_test(node):
            for path in self._places(node, above)[1]:
                read(path)
            used = [call for call in self._marks_of(node) if _dotted(call.func).endswith(".usefixtures")]
            names.update(name for call in used for part in call.args for name in _names_in(part))
        by_name = dict((*sorted(chosen), *((name, True) for name in names)))  # the last word on a name holds
        given = set().union(
            *map(_parametrized, self._marks_of(node))
        )  # a value of its own stands in place of the fixture, however it is asked for
        return sorted((name, sure) for name, sure in by_name.items() if name not in given)

    def _asked_in_the_body(self, node: Node) -> set[tuple[str, bool]]:
        """The names that ``request.getfixturevalue(...)`` can be called with, where the text says them: written there, in a variable of the
        function or of the file, or by ``parametrize``, for which the test runs with each."""
        source = self._source(node.file_path)
        if b"getfixturevalue" not in source:
            return set()
        defs = (each for each in ast.walk(_module(source)) if isinstance(each, (ast.FunctionDef, ast.AsyncFunctionDef)))
        body = next((each for each in defs if each.lineno == node.start_line), None)
        if body is None:
            return set()
        found = set[tuple[str, bool]]()
        for call in ast.walk(body):
            if not (isinstance(call, ast.Call) and _dotted(call.func) == "request.getfixturevalue"):
                continue
            name = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "argname"), None)
            given = {text for mark in self._marks_of(node) for text in _values_for(mark, name.id)} if isinstance(name, ast.Name) else set()
            said = given or _texts(name, [body, _module(source)])
            found.update((each, bool(given) or len(said) == 1) for each in said)
        return found

    def _places(self, node: Node, above: Callable[[str], list[str]]) -> tuple[list[str], list[str]]:
        """The classes, and the files, in which pytest looks for the fixtures of a function, in this order; a file may not be there yet."""
        classes = [each for cls in self._classes(node) for each in above(cls.id)]
        return classes, self._looked_in(node.file_path)

    def found(
        self, node: Node, name: str, above: Callable[[str], list[str]], named: Callable[[str, str], str | None], read: Callable[[str], None]
    ) -> Node | None:
        """The fixture that pytest finds from where ``node`` stands, see ``given``."""
        places, files = self._places(node, above)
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

    def _parameters(self, node: Node, above: Callable[[str], list[str]]) -> frozenset[str]:
        if node.id not in self._asked:
            self._asked[node.id] = self._asked_by(node, above)
        return self._asked[node.id]

    def _is_test(self, node: Node) -> bool:
        return bool(node.is_test) and node.name.startswith("test")

    def _marks_of(self, node: Node) -> list[ast.Call]:
        classes = list(self._classes(node))
        scopes = ("", *(each.id.rsplit(":", 2)[1] for each in classes))
        return [
            *(call for each in (node, *classes) for call in _written_on(each)),
            *(call for scope in scopes for call in self._marks(node.file_path, scope)),
        ]

    def _asked_by(self, node: Node, above: Callable[[str], list[str]]) -> frozenset[str]:
        """The parameters for which pytest looks for a fixture, by its own rule (``getfuncargnames``): those that must be given, but for
        the object itself and those that a mock takes from the left; and none that ``parametrize`` gives a value. A method of a
        ``unittest.TestCase`` gets none."""
        classes = list(self._classes(node))
        if not (self._is_test(node) or self.is_one(node)) or (classes and self._is_unittest(above(classes[0].id))):
            return frozenset()
        arguments = _arguments(node.parameters or "()")
        by_place = [*arguments.posonlyargs, *arguments.args]
        names = [part.arg for part in by_place[: len(by_place) - len(arguments.defaults)]]
        names += [part.arg for part, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True) if default is None]
        if node.kind == NodeKind.METHOD and "@staticmethod" not in (node.decorators or ()):
            del names[:1]
        patches = [call for each in (node, *classes[:1]) for call in _written_on(each)]  # one on the class is for each of its tests
        del names[: sum(self._gives_a_mock(node.file_path, call) for call in patches)]
        return frozenset(names).difference(*map(_parametrized, self._marks_of(node)))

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
        return f"{self._bound(path).get(first, first)}{dot}{rest}"

    def _is_imported_at_the_top(self, path: str, name: str) -> bool:
        names, starred = self._at_the_top(path)
        return starred or name in names

    def _read_the_top(self, path: str) -> tuple[frozenset[str], bool]:
        """What the imports at the top of a file bind, and whether a star is among them. An import in a function brings pytest no fixture."""
        top = [each for each in records(self._file(path)) if not each.get("deferred")]
        return frozenset(name for each in top for name in bound_by(each)), any(each.get("is_star") for each in top)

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
    return set() if indirect is not None and _is_true(indirect) else names - _names_in(indirect)


def _values_for(call: ast.Call, name: str) -> set[str]:
    """The texts that ``parametrize("a, name", [(1, "text"), pytest.param(2, "more")])`` hands to a parameter."""
    if name not in _parametrized(call):
        return set()
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    names = call.args[0] if call.args else keywords.get("argnames")
    texts = [part.value for part in ast.walk(names) if isinstance(part, ast.Constant)] if names is not None else []
    place = [each.strip() for text in texts for each in str(text).split(",") if each.strip()].index(name)
    rows = call.args[1] if len(call.args) > 1 else keywords.get("argvalues")
    found = set()
    for row in rows.elts if isinstance(rows, (ast.List, ast.Tuple)) else ():
        parts = row.args if isinstance(row, ast.Call) else row.elts if isinstance(row, (ast.List, ast.Tuple)) else [row]
        if place < len(parts) and isinstance(part := parts[place], ast.Constant) and isinstance(part.value, str):
            found.add(part.value)
    return found


def _texts(value: ast.expr | None, scopes: Sequence[ast.AST]) -> set[str]:
    """The texts that an expression can be: written there, one of two, or what a variable is set to in the first of the ``scopes`` that sets
    it, also by a loop over some of them."""
    if isinstance(value, ast.Constant):
        return {value.value} if isinstance(value.value, str) else set()
    if isinstance(value, (ast.IfExp, ast.List, ast.Tuple, ast.Set)):
        parts = [value.body, value.orelse] if isinstance(value, ast.IfExp) else value.elts
        return {text for part in parts for text in _texts(part, scopes)}
    if not isinstance(value, ast.Name):
        return set()
    for at, scope in enumerate(scopes):
        sets = [
            each.iter if isinstance(each, ast.For) else each.value
            for each in (ast.walk(scope) if at == 0 else scope.body if isinstance(scope, ast.Module) else ())
            if isinstance(each, (ast.Assign, ast.AnnAssign, ast.For))
            for target in (each.targets if isinstance(each, ast.Assign) else [each.target])
            if isinstance(target, ast.Name) and target.id == value.id
        ]
        if sets:
            return {text for each in sets for text in _texts(each, scopes[at + 1 :])}
    return set()


def _is_true(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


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
        return python_tree(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ast.Module([], [])
