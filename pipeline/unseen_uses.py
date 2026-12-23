"""Uses that nothing in the repository shows: a symbol with one is at most suspected, never dead.

For Python, where a def can get into other hands than those of the code that is seen:

- A decorated def is handed to its decorator. When the decorator is not a function of the repository, what it does with the def cannot be
  read here: a nox session, a command of an object that a library made. Python's own decorators can be read: most only wrap.
- A method of an object that gets into Python's own hands (``socket.SocketIO(tunnel)``, a base class of ``logging``) is called there by its
  name, when the modules that its file imports read an attribute of that name.
- A file apart from the code, and that is no program, is loaded by its path or not at all: Sphinx's ``docs/conf.py``, an example that
  a reader copies. Apart: neither its folder nor one above it is a package or is imported from, while others are.

The public names of a library are not here: they are alive (``dead_code._public_api_roots``), as is what another language's own stage says
that others can use (``metadata["dead_code_root"]``).
"""

from __future__ import annotations

import ast
import builtins
import functools
import re
import sys
import sysconfig
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.call_tracer import _ClassResolver, class_resolver
from pipeline.launchers import launched_modules
from pipeline.py_imports import records
from pipeline.source import read_source_text

Keeps = Callable[[ast.AST], bool]

_ROOT = PurePosixPath(".")
_NAME = re.compile(r"@?\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)")


class _Files:
    """The Python files of the repository, each read and parsed once, and what their names mean; one that Python cannot read has nothing
    in it."""

    def __init__(self, graph: KnowledgeGraph, repo_path: Path) -> None:
        self.repo_path = repo_path
        self._graph = graph
        self.unread: set[str] = set()  # those that Python cannot read: a sum of 10,000 texts
        self._texts: dict[str, str] = {}
        self._definitions: dict[str, dict[tuple[str, int | None], ast.ClassDef]] = {}
        self._trees: dict[str, ast.Module] = {}

    @functools.cached_property
    def classes(self) -> _ClassResolver:
        return class_resolver(self._graph, self.repo_path)

    @functools.cached_property
    def calls_of_ours(self) -> set[tuple[str, str]]:
        """(a function, as ``shop/cart.py:Cart.pay``; the name by which it calls a function or class of the repository)."""
        found: set[tuple[str, str]] = set()
        for call in self._graph.get_edges(edge_type=EdgeType.CALLS):
            if not call.target_id.endswith(f":{NodeKind.EXTERNAL_MODULE}"):
                name = call.target_id.rsplit(":", 2)[1].removesuffix(".__init__").rpartition(".")[2]
                found.add((call.source_id.rsplit(":", 1)[0], name))
        return found

    @functools.cached_property
    def users_of(self) -> dict[str, set[str]]:
        """A file -> those that import something of it, or call it."""
        found: dict[str, set[str]] = {}
        for kind in (EdgeType.IMPORTS, EdgeType.CALLS):
            for edge in self._graph.get_edges(edge_type=kind):
                user, used = edge.source_id.split(":", 1)[0], edge.target_id.split(":", 1)[0]
                if user != used:
                    found.setdefault(used, set()).add(user)
        return found

    @functools.cached_property
    def _below(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS):
            for edge in self._graph.get_edges(edge_type=kind):
                found.setdefault(edge.target_id, []).append(edge.source_id)
        return found

    def family(self, cls_id: str) -> set[str]:
        """A class with all above it and all below it: whose methods an object may have that is known as one of it."""
        found, todo = set(self.classes._lineage(cls_id)), [cls_id]
        while todo:
            for below in self._below.get(todo.pop(), ()):
                if below not in found:
                    found.add(below)
                    todo.append(below)
        return found

    def packages(self, file_path: str, written: str | None = None) -> set[str]:
        """The packages that a file imports; those that ``written`` can come from: the one that it is imported from, or any when nothing
        says so."""
        if written is not None and (known := {m.partition(".")[0] for m, _ in self.classes.imported_as(file_path, written)}):
            return known
        node = self._graph.get_node(f"{file_path}:{PurePosixPath(file_path).name}:{NodeKind.FILE}")
        return {record.get("module_path", "").partition(".")[0] for record in records(node) if not record.get("dot_count")}

    def definitions(self, file_path: str) -> dict[tuple[str, int | None], ast.ClassDef]:
        """The classes of a file by name and line."""
        if file_path not in self._definitions:
            there = (n for n in ast.walk(self.tree(file_path)) if isinstance(n, ast.ClassDef))
            self._definitions[file_path] = {(n.name, n.lineno): n for n in there}
        return self._definitions[file_path]

    def text(self, file_path: str) -> str:
        if file_path not in self._texts:
            try:
                self._texts[file_path] = read_source_text(self.repo_path / file_path, encoding="utf-8", errors="replace")
            except OSError:
                self._texts[file_path] = ""
        return self._texts[file_path]

    def tree(self, file_path: str) -> ast.Module:
        if file_path not in self._trees:
            try:
                self._trees[file_path] = ast.parse(self.text(file_path))
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                self.unread.add(file_path)
                self._trees[file_path] = ast.Module([], [])
        return self._trees[file_path]


def unseen_uses(graph: KnowledgeGraph, symbols: Mapping[str, Node], repo_path: Path, keeps: Keeps) -> dict[str, str]:
    """Symbol id -> how it may be used although nothing shows it, for those of ``symbols`` that may. ``keeps``: whether a def stores what
    it is given."""
    files = _Files(graph, repo_path)
    python = {nid: node for nid, node in symbols.items() if node.file_path.endswith(".py")}
    found = _handed_to_a_decorator({nid: node for nid, node in python.items() if node.decorators}, files, keeps)
    found.update(
        _called_by_python(graph, {nid: node for nid, node in python.items() if nid not in found and node.kind == NodeKind.METHOD}, files)
    )
    found.update(_loaded_by_path(graph, {nid: node for nid, node in python.items() if nid not in found and _is_public(nid)}, files))
    return found


def _is_public(nid: str) -> bool:
    return not any(part.startswith("_") for part in nid.rsplit(":", 2)[1].split("."))


def _handed_to_a_decorator(decorated: Mapping[str, Node], files: _Files, keeps: Keeps) -> dict[str, str]:
    def is_seen(written: str, file_path: str) -> bool:
        """Whether the decorator can be read, so that it is known not to keep the def (one of the repository that does is a root)."""
        root, _, rest = written.partition(".")
        bound = files.classes.imports.get((file_path, root)) or files.classes.same_file.get((file_path, root))
        if bound is None or bound.endswith(f":{NodeKind.EXTERNAL_MODULE}"):
            outside = list(files.classes.imported_as(file_path, written))
            if outside:
                return any(_only_wraps(module, name, keeps) for module, name in outside)
            return not rest and root in vars(builtins)
        return not rest or (bound.endswith(f":{NodeKind.FILE}") and files.classes.module_member(bound, rest) is not None)

    found: dict[str, str] = {}
    for nid, node in decorated.items():
        for text in node.decorators or ():
            name = _NAME.match(text)
            if name is not None and not is_seen(name[1], node.file_path):
                found[nid] = f"handed to @{name[1]}, whose code is not in this repository"
                break
    return found


@functools.cache
def _only_wraps(module: str, name: str, keeps: Keeps) -> bool:
    """Whether ``module.name`` is a decorator of Python itself that does not keep what it is given. ``typing`` only describes. One that
    is written in C cannot be read, and may."""
    if module in ("typing", "typing_extensions"):
        return True
    module, _, name = f"{module}.{name}".rpartition(".")  # ``unittest`` and ``mock.patch``
    for _ in range(3):  # ``unittest.skip`` is ``unittest.case.skip``
        path = next(iter(_python_files(module)), None)
        if path is None:
            return False
        tree = _parsed(path)
        there = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name]
        if there:
            return not any(map(keeps, there))
        taken = next(((s, a) for s in tree.body if isinstance(s, ast.ImportFrom) for a in s.names if (a.asname or a.name) == name), None)
        if taken is None:
            return False
        statement, alias = taken
        module, name = f"{module}.{statement.module}" if statement.level else statement.module or "", alias.name
    return False


@functools.cache
def _python_files(module: str) -> list[Path]:
    """The files of a module of Python's standard library, its own first and then those of the package that it is; none for one in C."""
    if module.partition(".")[0] not in sys.stdlib_module_names:
        return []
    place = Path(sysconfig.get_path("stdlib"), *module.split("."))
    own = [path for path in (place.with_suffix(".py"), place / "__init__.py") if path.is_file()]
    return [*own, *sorted(path for path in place.rglob("*.py") if path not in own)] if own else []


@functools.cache
def _parsed(path: Path) -> ast.Module:
    return ast.parse(_text(path))


@functools.cache
def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _reads(packages: Iterable[str], names: set[str]) -> dict[str, str]:
    """Those of ``names`` that a package of Python's standard library reads as an attribute -> the file of it that does."""
    return {name: where for name in names for package in sorted(packages) if (where := _read_in(package, name)) is not None}


@functools.cache
def _read_in(package: str, name: str) -> str | None:
    for path in _python_files(package):
        if f".{name}" in (text := _text(path)) and re.search(rf"\.{name}\b", text):
            return path.relative_to(sysconfig.get_path("stdlib")).as_posix()
    return None


def _called_by_python(graph: KnowledgeGraph, methods: Mapping[str, Node], files: _Files) -> dict[str, str]:
    of_class: dict[str, list[tuple[str, str]]] = {}
    for nid in methods:
        file_path, qualified, _ = nid.rsplit(":", 2)
        cls, _, name = qualified.rpartition(".")
        of_class.setdefault(f"{file_path}:{cls}:{NodeKind.CLASS}", []).append((nid, name))
    found: dict[str, str] = {}

    def take(classes: Iterable[str], packages: set[str], how: str) -> None:
        asked = [(nid, name) for cls in classes for nid, name in of_class.get(cls, ()) if nid not in found]
        read = _reads(packages, {name for _, name in asked})
        for nid, name in asked:
            if name in read:
                found[nid] = f"Python's own {read[name]} calls a method of this name on what it is given, and {how}"

    wanted: dict[str, set[str]] = {}
    for cls_id, asked in of_class.items():
        for how, packages in _outside_by_birth(graph, files, cls_id):
            take([cls_id], packages, how)
        for above in files.classes._lineage(cls_id):  # where an object of it is made, or a class above hands out self
            defined_in = above.rsplit(":", 2)[0]
            for file_path in {defined_in, *files.users_of.get(defined_in, ())}:
                wanted.setdefault(file_path, set()).update(name for _, name in asked)
    for nid, node in methods.items():
        if node.file_path in files.unread and nid not in found:
            found[nid] = f"{node.file_path} cannot be read whole, so nothing says who gets its objects"
    for file_path, names in sorted(wanted.items()):
        if _reads(files.packages(file_path), names):
            for cls_id, callee, line in _handed_out(files, file_path):
                name = cls_id.rsplit(":", 2)[1]
                take(files.family(cls_id), files.packages(file_path, callee), f"{name} is handed to {callee} at {file_path}:{line}")
    return found


def _outside_by_birth(graph: KnowledgeGraph, files: _Files, cls_id: str) -> Iterator[tuple[str, set[str]]]:
    """What a class has from outside the repository, each with the packages of Python that it can be from: a base class, at any height, or
    a method taken from another class (``Socket.makefile = socket.makefile``)."""
    for cls in filter(None, map(graph.get_node, files.classes._lineage(cls_id))):
        path = cls.file_path
        definition = files.definitions(path).get((cls.name, cls.start_line))
        for base in definition.bases if definition is not None else ():
            written = _dotted(base.value if isinstance(base, ast.Subscript) else base)
            if written is None:
                yield f"{cls.name} has a base class that an expression makes", files.packages(path)
            elif (
                written != "object" and files.classes.class_ref(written, path) is None and files.classes.typing_name(path, written) is None
            ):
                yield f"{cls.name} is a {written}", files.packages(path, written)
        for taken in (n for n in files.tree(path).body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Attribute)):
            owners = [t.value.id for t in taken.targets if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)]
            source = _dotted(taken.value)
            if source is not None and cls.name in owners and files.classes.class_ref(source.rpartition(".")[0], path) is None:
                yield f"{cls.name} has a method of another at {path}:{taken.lineno}", files.packages(path, source)


@dataclass
class _Scope:
    """A function, or the file, while its calls are read."""

    file_path: str
    qualified: str  # as in the symbol's id
    of_class: str | None
    names: dict[str, set[str]]  # a name -> the classes of the repository that it may be an object of


def _handed_out(files: _Files, file_path: str) -> Iterator[tuple[str, str, int]]:
    """(the class of an object, the call that gets it, the line) for each call of a file that does not lead into the repository."""
    todo: list[tuple[ast.AST, _Scope]] = [(files.tree(file_path), _Scope(file_path, PurePosixPath(file_path).name, None, {}))]
    while todo:
        body, scope = todo.pop()
        own = list(_own_nodes(body))
        _settle([bound for node in own for bound in _bindings(node)], scope, files)
        for node in own:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                todo.append((node, _inside(node, body, scope, files)))
            elif isinstance(node, ast.Call) and (callee := _dotted(node.func)) is not None:
                if callee in vars(builtins) or (f"{file_path}:{scope.qualified}", callee.rpartition(".")[2]) in files.calls_of_ours:
                    continue
                for value in [*node.args, *(k.value for k in node.keywords)]:
                    for cls_id in sorted(_classes_of(value, scope, files)):
                        yield cls_id, callee, node.lineno


def _own_nodes(body: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a scope; of a def or class in it only that itself."""
    todo = list(ast.iter_child_nodes(body))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            todo.extend(ast.iter_child_nodes(node))


def _bindings(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, (ast.Tuple, ast.List)):  # ``handle, mode = Tunnel(), "r"``; of ``a, b = pair`` each may be either
                values = (
                    node.value.elts if isinstance(node.value, (ast.Tuple, ast.List)) and len(node.value.elts) == len(target.elts) else None
                )
                each = zip(target.elts, values or [node.value] * len(target.elts), strict=True)
                yield from ((name.id, value) for name, value in each if isinstance(name, ast.Name))
            elif isinstance(target, ast.Name):
                yield target.id, node.value
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.value is not None:
        yield node.target.id, node.value
    elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
        yield node.optional_vars.id, node.context_expr


def _inside(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, around: ast.AST, scope: _Scope, files: _Files) -> _Scope:
    qualified = node.name if isinstance(around, ast.Module) else f"{scope.qualified}.{node.name}"
    names = {name: set(classes) for name, classes in scope.names.items()}
    if isinstance(node, ast.ClassDef):
        return _Scope(scope.file_path, qualified, f"{scope.file_path}:{qualified}:{NodeKind.CLASS}", names)
    arguments = [*node.args.posonlyargs, *node.args.args]
    for argument in [*arguments, *node.args.kwonlyargs]:
        cls = files.classes.class_ref(_written(argument.annotation), scope.file_path) if argument.annotation is not None else None
        names[argument.arg] = {cls} if cls is not None else set()
    if (
        isinstance(around, ast.ClassDef)
        and arguments
        and scope.of_class is not None
        and "staticmethod" not in map(_dotted, node.decorator_list)
    ):
        names[arguments[0].arg] = {scope.of_class}
    return _Scope(scope.file_path, qualified, scope.of_class, names)


def _settle(bindings: list[tuple[str, ast.expr]], scope: _Scope, files: _Files) -> None:
    """What each name of a scope may be an object of. A binding is looked at again only when a name in it has got a class more, so
    ``node = node.parent`` ends: there are only so many classes."""
    waits_for: dict[str, list[tuple[str, ast.expr]]] = {}
    for bound in bindings:
        for part, _ in _parts(bound[1]):
            if isinstance(part, ast.Name):
                waits_for.setdefault(part.id, []).append(bound)
    todo = bindings[::-1]
    while todo:
        name, value = todo.pop()
        new = _classes_of(value, scope, files) - scope.names.setdefault(name, set())
        if new:
            scope.names[name] |= new
            todo += waits_for.get(name, ())


def _classes_of(value: ast.expr, scope: _Scope, files: _Files) -> set[str]:
    """The classes of the repository that a value may be an object of: those of a name, of what a call makes, of a field of either."""
    found: set[str] = set()
    for part, fields in _parts(value):
        if isinstance(part, ast.Name):
            classes = scope.names.get(part.id, set())
        else:
            name = _dotted(part.func)
            made = files.classes.from_hint(("constructor", name), scope.file_path, scope.of_class) if name is not None else None
            classes = {made} if made is not None else set()
        for field in fields:
            classes = {held for cls in classes if (held := files.classes.attr_type(cls, field)) is not None}
        found |= classes
    return found


def _parts(value: ast.expr) -> Iterator[tuple[ast.Name | ast.Call, tuple[str, ...]]]:
    """The names and calls that a value can come from, each with the fields that are read from it. A list that is handed over hands over
    what is in it."""
    todo: list[tuple[ast.expr | None, tuple[str, ...]]] = [(value, ())]
    while todo:
        part, fields = todo.pop()
        if isinstance(part, (ast.Name, ast.Call)):
            yield part, fields
        elif isinstance(part, ast.Attribute):
            todo.append((part.value, (part.attr, *fields)))
        elif isinstance(part, (ast.Tuple, ast.List, ast.Set)):
            todo += [(each, fields) for each in part.elts]
        elif isinstance(part, (ast.Dict, ast.BoolOp)):
            todo += [(each, fields) for each in part.values]
        elif isinstance(part, ast.IfExp):
            todo += [(part.body, fields), (part.orelse, fields)]
        elif isinstance(part, (ast.Starred, ast.Await, ast.NamedExpr)):
            todo.append((part.value, fields))


def _dotted(node: ast.expr) -> str | None:
    """``socket.SocketIO``; None for any other expression."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def _written(annotation: ast.expr) -> str:
    try:
        return _dotted(annotation) or ast.unparse(annotation)
    except RecursionError:  # no type that anybody reads
        return ""


def _loaded_by_path(graph: KnowledgeGraph, public: Mapping[str, Node], files: _Files) -> dict[str, str]:
    asked = {node.file_path for node in public.values()}
    if not asked:
        return {}
    imported = (graph.get_node(edge.target_id) for edge in graph.get_edges(edge_type=EdgeType.IMPORTS))
    inside = {node.file_path for node in imported if node is not None and node.kind != NodeKind.EXTERNAL_MODULE}
    inside |= {node.file_path for node in graph.iter_nodes() if node.kind == NodeKind.FILE and node.name == "__init__.py"}
    of_code = {PurePosixPath(file_path).parent for file_path in inside} - {_ROOT}
    launched = launched_modules(files.repo_path, asked)

    def is_apart(file_path: str) -> bool:
        folders = set(PurePosixPath(file_path).parents) - {_ROOT}
        return bool(folders) and not folders & of_code

    loaded = {f for f in asked if inside and is_apart(f) and f not in launched and not _is_program(files.tree(f))}
    return {
        nid: f"{node.file_path} stands apart from the code and nothing imports it: only something outside can load it, by its path"
        for nid, node in public.items()
        if node.file_path in loaded
    }


def _is_program(tree: ast.Module) -> bool:
    """Whether running the file does something: a call as a statement of its own, or a part that runs only then."""
    return any(
        (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call))
        or (isinstance(s, ast.If) and any(isinstance(n, ast.Name) and n.id == "__name__" for n in ast.walk(s.test)))
        for s in tree.body
    )
