"""Python files that are loaded by their path, and the calls into them.

``runpy.run_path(path)``, ``SourceFileLoader(name, path)`` and ``spec_from_file_location(name, path)`` load a file that no import names: a
command without an ending, a script beside the package, a plug-in. The path is worked out from the text: ``__file__``, ``pathlib`` and
``os.path``, constants, also of another file of the repository, and the value that an environment variable has when nobody sets it. Then
what holds the loaded module in the file is followed: a variable, an attribute of ``self``, what a function of the file gives back, with
what it was called with, and a pytest fixture (:mod:`pipeline.py_definitions` says what a name can hold where it is read).
``tool.deliver()``, and ``tool["deliver"]()`` for the names that ``run_path`` returns, are calls of its function.

A path that only the running program knows gives nothing. A relative one is looked up from the top of the repository, where tests and
tools are started, and such a link is one that may be meant. So is each link where a name can hold one of several files.
"""

from __future__ import annotations

import ast
import posixpath
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.of_file import is_python
from pipeline.py_definitions import Definition, Definitions, Function
from pipeline.source import python_tree, read_source

# What loads a file by its path -> the place of the path among its arguments (docs.python.org: runpy, importlib). Each function is known by
# where it is imported from.
_LOADERS = {"runpy.run_path": 0, "importlib.machinery.SourceFileLoader": 1, "importlib.util.spec_from_file_location": 1}
_PATH_ARGUMENTS = {"path_name", "path", "location"}
_AS_IT_IS = {"str", "os.fspath", *(f"pathlib.{n}" for n in ("Path", "PurePath", "PosixPath"))}
_TIDIES = {f"os.path.{n}" for n in ("abspath", "realpath", "normpath")}
_STAYS = {"resolve", "absolute", "as_posix"}  # methods of a path that name the same file
_TOP = "\0"  # stands for the folder of the repository: what is worked out from ``__file__`` begins with it, and no path that is written out
_STEPS = 12  # names followed for one path
#: What leaves a function what it is, or only keeps what it gave (docs.python.org).
_KEEPS = {"staticmethod", "classmethod", "functools.cache", "functools.lru_cache"}
_DEEP = 4  # calls inside calls that are followed with what they were given


class _Held(NamedTuple):
    """What an expression holds of a loaded file: its ``module``, its ``names`` as run_path returns them, what will load it (``spec``), or
    one ``member`` of it."""

    kind: str
    file: str
    sure: bool
    name: str = ""


class _Call(NamedTuple):
    """One call that is followed into the function: what its parameters get, each with the call that this stands in."""

    given: dict[ast.arg, tuple[ast.expr, _Call | None]]
    into: tuple[Function, ...]  # the functions that are followed, the last one innermost


Asks = Callable[[str, str], Node | None]


def link_loads(graph: KnowledgeGraph, repo_path: Path, changed_files: set[str] | None, fixture: Asks) -> int:
    """Add an IMPORTS link for each load, and a CALLS link for each call into what was loaded. Returns the number of loads. ``fixture``: the
    one that a function, by its id, gets as a parameter of a name."""
    files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and is_python(n)}
    asked = files if changed_files is None else {path: node for path, node in files.items() if path in changed_files}
    texts = {}
    for path in asked:
        try:
            text = read_source(repo_path / path)
        except OSError:
            continue
        if any(name.rpartition(".")[2].encode() in text for name in _LOADERS):
            texts[path] = text
    if not texts:
        return 0
    inside: dict[str, list[Node]] = defaultdict(list)
    for n in graph.iter_nodes():
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT):
            inside[n.file_path].append(n)
    paths = _Paths(graph, repo_path, files)
    count = 0
    for path in texts:
        definitions = paths.definitions(path)
        try:
            count += _File(graph, path, definitions, paths, inside, fixture).link() if definitions is not None else 0
        except RecursionError:  # an expression nested deeper than Python follows: the file keeps its other links
            continue
    return count


class _Paths:
    """The value of an expression that names a path."""

    def __init__(self, graph: KnowledgeGraph, repo_path: Path, files: dict[str, Node]) -> None:
        self.graph, self.repo_path, self.files = graph, repo_path, files
        self.read: set[str] = set()  # the files that the last answers came from
        self._definitions: dict[str, Definitions | None] = {}
        self._imported: dict[str, dict[ast.alias, str]] = {}

    def definitions(self, path: str) -> Definitions | None:
        if path not in self._definitions:
            try:
                self._definitions[path] = Definitions(python_tree(read_source(self.repo_path / path)))
            except (OSError, SyntaxError, ValueError, RecursionError):
                self._definitions[path] = None
        return self._definitions[path]

    def of(self, node: ast.AST | None, file: str, call: _Call | None = None, steps: int = _STEPS) -> str | None:
        """The path, from ``_TOP`` where it is known from the file's own place. ``call``: the one that runs the code around the node."""
        if node is None or not steps:
            return None

        def ask(part: ast.AST | None) -> str | None:
            return self.of(part, file, call, steps)

        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            return self._named(node, file, call, steps)
        if isinstance(node, ast.JoinedStr):
            parts = [ask(p.value if isinstance(p, ast.FormattedValue) else p) for p in node.values]
            return "".join(p for p in parts if p is not None) if None not in parts else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div | ast.Add):
            left, right = ask(node.left), ask(node.right)
            return None if left is None or right is None else posixpath.join(left, right) if isinstance(node.op, ast.Div) else left + right
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return _above(ask(node.value))
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            up = node.slice.value if isinstance(node.slice, ast.Constant) else None
            return _above(ask(node.value.value), up + 1) if isinstance(up, int) and up >= 0 else None
        return self._called(node, file, ask) if isinstance(node, ast.Call) else None

    def _called(self, node: ast.Call, file: str, ask: Callable[[ast.AST | None], str | None]) -> str | None:
        name, method = self.origin(node.func, file), _last(node.func)
        on = node.func.value if isinstance(node.func, ast.Attribute) else None
        if name in _AS_IT_IS or name in _TIDIES:
            path = (
                posixpath.join(*(p for p in parts if p is not None))
                if (parts := [ask(a) for a in node.args]) and None not in parts
                else None
            )
            return _tidy(path) if name in _TIDIES else path
        if name == "os.path.dirname" and node.args:
            return _above(ask(node.args[0]))
        if name in ("os.getenv", "os.environ.get"):  # what holds where nobody sets the variable
            return ask(node.args[1]) if len(node.args) == 2 else None
        if name == "os.path.join" or (method == "joinpath" and on is not None):
            parts = [ask(a) for a in ([on] if method == "joinpath" and on is not None else []) + node.args]
            return posixpath.join(*(p for p in parts if p is not None)) if parts and None not in parts else None
        if method == "with_name" and node.args:
            folder, new = _above(ask(on)), ask(node.args[0])
            return posixpath.join(folder, new) if folder is not None and new is not None else None
        if method not in _STAYS or on is None or node.args:
            return None
        return _tidy(ask(on)) if method == "resolve" else ask(on)

    def origin(self, node: ast.AST, file: str) -> str:
        """The full name of a function: ``os.path.join`` for ``path.join`` after ``from os import path``; one of Python's own by itself."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.insert(0, node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return ""
        definitions = self.definitions(file)
        given = definitions.of(node) if definitions is not None else []
        names = {self._import_of(each.value, file) if isinstance(each.value, ast.alias) else "" for each in given}
        return ".".join([names.pop() or "?" if len(names) == 1 else node.id if not names else "?", *parts])

    def _import_of(self, alias: ast.alias, file: str) -> str:
        """What an import names, by its whole name."""
        if file not in self._imported:
            found = self._imported[file] = {}
            definitions = self.definitions(file)
            for n in definitions.at if definitions is not None else ():
                if isinstance(n, ast.Import):
                    found.update({a: a.name if a.asname else a.name.partition(".")[0] for a in n.names})
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    found.update({a: f"{n.module}.{a.name}" for a in n.names})
        return self._imported[file].get(alias, "")

    def _named(self, name: ast.Name, file: str, call: _Call | None, steps: int) -> str | None:
        """What a name holds, where that is one thing: also a parameter in a call that is followed, or a constant of another file."""
        definitions = self.definitions(file)
        given = definitions.of(name) if definitions is not None else []
        if not given and name.id == "__file__":
            return f"{_TOP}/{file}"
        if not given or isinstance(given[0].value, ast.alias):  # with a star, no import tells the name
            return self._of_another_file(name.id, file, steps) if len(given) < 2 else None
        if len(given) > 1:
            return None
        value = given[0].value
        if isinstance(value, ast.arg):
            passed = call.given.get(value) if call is not None else None
            return self.of(passed[0], file, passed[1], steps - 1) if passed is not None else None
        return self.of(value, file, call, steps - 1)

    def _of_another_file(self, name: str, file: str, steps: int) -> str | None:
        for edge in self.graph.get_edges(EdgeType.IMPORTS, source_id=_file_id(file)):
            target, alias = self.graph.get_node(edge.target_id), (edge.metadata or {}).get("alias")
            taken = (edge.metadata or {}).get("name_without_node") or (target.name if target is not None else "")
            if target is not None and name == (alias or taken) and target.file_path in self.files:
                self.read.add(target.file_path)
                there = self.definitions(target.file_path)
                left = there.left_in_the_file(taken) if there is not None else []
                if len(left) != 1 or steps < 2:
                    return None
                if isinstance(left[0].value, ast.alias):
                    return self._of_another_file(taken, target.file_path, steps - 1)
                return self.of(left[0].value, target.file_path, None, steps - 1)
        return None


class _File:
    """One file that loads others: what it holds of them, and what it calls on them."""

    def __init__(
        self, graph: KnowledgeGraph, path: str, definitions: Definitions, paths: _Paths, inside: dict[str, list[Node]], fixture: Asks
    ) -> None:
        self.graph, self.path, self.definitions, self.paths, self.inside, self.fixture = graph, path, definitions, paths, inside, fixture
        self.loads: dict[str, tuple[int, bool]] = {}
        self._known: dict[tuple[ast.AST, int], tuple[_Held, ...]] = {}
        self._calls: dict[tuple[ast.Call, int, Function], _Call] = {}
        self._fixtures: dict[ast.arg, tuple[_Held, ...]] = {}
        kinds = (NodeKind.FUNCTION, NodeKind.METHOD)
        ends = {(n.name, n.end_line): n for n in inside.get(path, ()) if n.kind in kinds}
        functions = [f for f in definitions.functions if not isinstance(f, ast.Lambda)]
        self._nodes: dict[ast.AST, Node] = {f: node for f in functions if (node := ends.get((f.name, f.end_lineno))) is not None}
        self._written: dict[str, Function] = {node.id: f for f in functions if (node := self._nodes.get(f)) is not None}

    def link(self) -> int:
        called = [(call, held) for call in self.definitions.calls for held in self.of(call.func) if held.kind == "member"]
        for call in self.definitions.calls:  # also a load that nothing is called on
            self.of(call)
        self.graph.add_type_sources(self.path, self.paths.read | set(self.loads))
        self.paths.read = set()
        for file, (line, sure) in sorted(self.loads.items(), key=lambda load: (load[1][0], load[0])):
            if file in self.paths.files:
                metadata = {"import_style": "path", "import_path": file, "is_reexport": False, "alias": None, "import_line": line}
                confidence = 1.0 if sure else MAY_RUN
                self.graph.add_edge(Edge(_file_id(self.path), self.paths.files[file].id, EdgeType.IMPORTS, confidence, metadata))
        for call, held in called:
            self._add_call(call, held)
        return len(self.loads)

    def of(self, node: ast.AST | None, call: _Call | None = None) -> tuple[_Held, ...]:
        """What an expression can hold, one for each file. ``call``: the one that runs the code around it."""
        if node is None:
            return ()
        key = (node, id(call))
        if key not in self._known:
            self._known[key] = ()  # what is asked for again on the way holds nothing more
            self._known[key] = tuple(dict.fromkeys(self._worked_out(node, call)))
        return self._known[key]

    def _worked_out(self, node: ast.AST, call: _Call | None) -> list[_Held]:
        if isinstance(node, ast.Name):
            return self._any_of(self.definitions.of(node), call)
        if isinstance(node, ast.Attribute):
            if self.definitions.class_of(node.value) is not None:
                return self._any_of(self.definitions.of_attribute(node), None)
            found = []
            for held in self.of(node.value, call):
                if node.attr == "loader" and held.kind == "spec":
                    found.append(held)
                elif node.attr == "__globals__" and held.kind == "member":  # of a function that run_path gave
                    found.append(held._replace(kind="names", name=""))
                elif held.kind == "module":
                    found.append(held._replace(kind="member", name=node.attr))
            return found
        if isinstance(node, ast.Subscript):
            name = node.slice.value if isinstance(node.slice, ast.Constant) else None
            named = self.of(node.value, call) if isinstance(name, str) else ()
            return [held._replace(kind="member", name=name) for held in named if held.kind == "names" and isinstance(name, str)]
        if isinstance(node, ast.IfExp | ast.BoolOp):
            parts = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
            return _one_of([self.of(part, call) for part in parts if not isinstance(part, ast.Constant)])
        if isinstance(node, ast.NamedExpr | ast.Await):
            return list(self.of(node.value, call))
        return self._made(node, call) if isinstance(node, ast.Call) else []

    def _any_of(self, definitions: list[Definition], call: _Call | None) -> list[_Held]:
        """What a name can hold. That it is ``None`` until then says nothing: a use of it is one of the other."""
        return _one_of([self._given(each.value, call) for each in definitions if not isinstance(each.value, ast.Constant)])

    def _given(self, value: ast.AST | None, call: _Call | None) -> tuple[_Held, ...]:
        """What a definition gives its name."""
        if not isinstance(value, ast.arg):
            return self.of(value, call) if isinstance(value, ast.expr) else ()
        if call is not None:
            return self.of(*passed) if (passed := call.given.get(value)) is not None else ()
        if value not in self._fixtures:
            self._fixtures[value] = ()
            asking = self._nodes.get(self.definitions.at[value].scope or value)
            found = self.fixture(asking.id, value.arg) if asking is not None else None
            made = self._written.get(found.id) if found is not None else None  # of this file
            self._fixtures[value] = tuple(self._returned(made, None)) if made is not None else ()
        return self._fixtures[value]

    def _returned(self, function: Function, call: _Call | None) -> list[_Held]:
        values = self.definitions.returned.get(function, ())
        return _one_of([self.of(value, call) for value in values if not isinstance(value, ast.Constant)])

    def _made(self, node: ast.Call, call: _Call | None) -> list[_Held]:
        origin = self.paths.origin(node.func, self.path)
        if origin in _LOADERS:
            given = next((k.value for k in node.keywords if k.arg in _PATH_ARGUMENTS), None)
            at = _LOADERS[origin]
            path = self.paths.of(given or (node.args[at] if len(node.args) > at else None), self.path, call)
            file = _in_repository(path) if path is not None else None
            if path is None or file is None or file == self.path:
                return []
            sure = path.startswith(_TOP)
            line, before = self.loads.get(file, (node.lineno, sure))
            self.loads[file] = (min(line, node.lineno), before or sure)
            return [_Held("names" if origin == "runpy.run_path" else "spec", file, sure)]
        if origin in ("importlib.util.spec_from_loader", "importlib.util.module_from_spec"):
            kind = "module" if origin.endswith("module_from_spec") else "spec"
            return [held._replace(kind=kind) for part in node.args for held in self.of(part, call) if held.kind == "spec"]
        if isinstance(node.func, ast.Attribute) and node.func.attr == "load_module":
            return [held._replace(kind="module") for held in self.of(node.func.value, call) if held.kind == "spec"]
        into = call.into if call is not None else ()
        found = []
        for each in self._functions(node.func) if len(into) < _DEEP else ():
            held = self._returned(each, self._followed(node, each, call)) if each not in into else []
            marks = [] if isinstance(each, ast.Lambda) else each.decorator_list
            origins = [self.paths.origin(mark.func if isinstance(mark, ast.Call) else mark, self.path) for mark in marks]
            found.append(tuple(held if _KEEPS.issuperset(origins) else _unsure(held)))  # another one may put something else in its place
        return _one_of(found)

    def _functions(self, node: ast.AST) -> list[Function]:
        """The functions of this file that a call may run: by name, or as a method of ``self``."""
        if isinstance(node, ast.Name):
            given = self.definitions.of(node)
        elif isinstance(node, ast.Attribute):
            given = self.definitions.of_attribute(node)
        else:
            return []
        return [each.value for each in given if isinstance(each.value, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)]

    def _followed(self, node: ast.Call, function: Function, call: _Call | None) -> _Call:
        key = (node, id(call), function)
        if key not in self._calls:
            wanted, by_name = [*function.args.posonlyargs, *function.args.args], function.args.kwonlyargs
            given: dict[ast.arg, tuple[ast.expr, _Call | None]] = {}
            for arg, default in zip(reversed(wanted), reversed(function.args.defaults), strict=False):
                given[arg] = (default, None)
            given |= {arg: (default, None) for arg, default in zip(by_name, function.args.kw_defaults, strict=True) if default is not None}
            is_bound = isinstance(node.func, ast.Attribute) and not _is_static(function)
            if any(isinstance(part, ast.Starred) for part in node.args) or any(k.arg is None for k in node.keywords):
                given = {}  # which of them gets what, only the running program knows
            else:
                given |= {arg: (part, call) for arg, part in zip(wanted[is_bound:], node.args, strict=False)}
                given |= {arg: (k.value, call) for k in node.keywords for arg in (*wanted, *by_name) if arg.arg == k.arg}
            self._calls[key] = _Call(given, (*(call.into if call is not None else ()), function))
        return self._calls[key]

    def _add_call(self, node: ast.Call, held: _Held) -> None:
        there = (self.graph.get_node(f"{held.file}:{held.name}:{kind}") for kind in (NodeKind.FUNCTION, NodeKind.CLASS))
        target = next((each for each in there if each is not None), None)  # of the file itself, not of a function or a class in it
        if target is None:
            return
        line = node.func.end_lineno or node.lineno
        within = [n for n in self.inside.get(self.path, ()) if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS)]
        within = [n for n in within if n.start_line and n.end_line and n.start_line <= node.lineno <= n.end_line]
        caller = max(within, key=lambda n: (n.start_line or 0, -(n.end_line or 0))).id if within else _file_id(self.path)
        is_method = not isinstance(node.func, ast.Name)
        metadata = {
            "call_line": line,
            "resolution_tier": "import_resolved",
            "call_type": "attribute" if is_method else "simple",
            "arg_count": len(node.args) + len(node.keywords),
        }
        metadata |= {"is_method": is_method, "source_line": line, "loaded_by_path": True}
        self.graph.add_edge(Edge(caller, target.id, EdgeType.CALLS, 0.9 if held.sure else MAY_RUN, metadata))


def _one_of(ways: list[tuple[_Held, ...]]) -> list[_Held]:
    """What an expression can hold that is one of several. Certain is only what each of them gives."""
    found = [held for way in ways for held in way]
    return found if all(ways) and len({held._replace(sure=True) for held in found}) < 2 else _unsure(found)


def _unsure(found: list[_Held]) -> list[_Held]:
    return [held._replace(sure=False) for held in found]


def _is_static(function: Function) -> bool:
    marks = [] if isinstance(function, ast.Lambda) else function.decorator_list
    return any(isinstance(mark, ast.Name) and mark.id == "staticmethod" for mark in marks)


def _file_id(path: str) -> str:
    return f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}"


def _last(node: ast.AST | None) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _above(path: str | None, times: int = 1) -> str | None:
    for _ in range(times):
        if path in (None, _TOP, ""):
            return None  # above the repository
        path = posixpath.dirname(path or "")
    return path


def _tidy(path: str | None) -> str | None:
    """A path without ``.`` and ``..``; None for one that leads out of the repository."""
    if path is None or not path.startswith(_TOP):
        return posixpath.normpath(path) if path is not None else None
    parts: list[str] = [_TOP]
    for part in path.split("/")[1:]:
        if part == "..":
            parts.pop()
            if not parts:
                return None
        elif part not in ("", "."):
            parts.append(part)
    return "/".join(parts)


def _in_repository(path: str) -> str | None:
    found = (_tidy(path) or "/").removeprefix(f"{_TOP}/")
    return None if found.startswith(("..", "/", _TOP)) or found in ("", ".") else found
