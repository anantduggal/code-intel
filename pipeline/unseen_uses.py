"""Uses that nothing in the repository shows: a symbol with one is at most suspected, never dead.

For Python, where a def can get into other hands than those of the code that is seen:

- A decorated def is handed to its decorator: a nox session, a command of an object that a library made, ``@task`` of the project. Only one
  that is known to do no more than wrap hides no use: those of Python that say so, and one of the repository of the plain form. A class that
  is handed over takes its methods along.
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
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.call_tracer import _ClassResolver, class_resolver
from pipeline.languages.of_file import is_python
from pipeline.launchers import launched_modules
from pipeline.py_imports import records
from pipeline.source import parse_python, python_tree, read_source_text

_Def = ast.FunctionDef | ast.AsyncFunctionDef
# Python's own decorators that give back the def, or something around it that is called in its place, by the Library Reference. What any other
# does with it is not guessed from its source: ``operator.call`` calls it, ``functools.partial`` gives it to another, ``enum.member`` makes it
# one of the members that a loop finds.
_WRAPS_BARE = re.compile(
    r"property|staticmethod|classmethod|functools\.(?:cache|lru_cache|cached_property|total_ordering|singledispatch|singledispatchmethod)"
    r"|contextlib\.(?:contextmanager|asynccontextmanager)|dataclasses\.dataclass|types\.(?:coroutine|DynamicClassAttribute)|enum\.unique"
    r"|abc\.abstract(?:method|property|classmethod|staticmethod)|unittest\.expectedFailure"
    r"|(?:typing|typing_extensions)\.(?:final|override|no_type_check|no_type_check_decorator|runtime_checkable|type_check_only)"
)
_WRAPS_CALLED = re.compile(
    r"functools\.wraps|dataclasses\.dataclass|enum\.verify|reprlib\.recursive_repr|unittest\.(?:skip|skipIf|skipUnless)"
    r"|unittest\.mock\.patch(?:\.(?:object|dict|multiple))?|(?:warnings|typing_extensions)\.deprecated"
    r"|(?:typing|typing_extensions)\.dataclass_transform"
)
_CAST = frozenset({"typing.cast", "typing_extensions.cast"})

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
        self._bindings: dict[str, dict[str, list[str | ast.AST]]] = {}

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

    def below(self, cls_id: str) -> set[str]:
        """A class with all that are built on it, however far."""
        found, todo = {cls_id}, [cls_id]
        while todo:
            for below in self._below.get(todo.pop(), ()):
                if below not in found:
                    found.add(below)
                    todo.append(below)
        return found

    def family(self, cls_id: str) -> set[str]:
        """A class with all above it and all below it: whose methods an object may have that is known as one of it."""
        return self.below(cls_id) | set(self.classes._lineage(cls_id))

    @functools.cached_property
    def _by_name(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for node in self._graph.iter_nodes():
            if node.kind == NodeKind.FILE:
                found.setdefault(node.name, []).append(node.file_path)
        return found

    def ending_with(self, *paths: str) -> list[str]:
        """The files of the repository that a path may mean of which the start is not known."""
        return [f for path in paths for f in self._by_name.get(PurePosixPath(path).name, ()) if f"/{f}".endswith(f"/{path}")]

    def packages(self, file_path: str, written: str | None = None) -> set[str]:
        """The packages that a file imports; those that ``written`` can come from: the one that it is imported from, or any when nothing
        says so."""
        if written is not None and (known := {m.partition(".")[0] for m, _ in self.classes.imported_as(file_path, written)}):
            return known
        node = self._graph.get_node(f"{file_path}:{PurePosixPath(file_path).name}:{NodeKind.FILE}")
        return {record.get("module_path", "").partition(".")[0] for record in records(node) if not record.get("dot_count")}

    def node(self, nid: str) -> Node | None:
        return self._graph.get_node(nid)

    def definitions(self, file_path: str) -> dict[tuple[str, int | None], ast.ClassDef]:
        """The classes of a file by name and line."""
        if file_path not in self._definitions:
            there = (n for n in ast.walk(self.tree(file_path)) if isinstance(n, ast.ClassDef))
            self._definitions[file_path] = {(n.name, n.lineno): n for n in there}
        return self._definitions[file_path]

    def bindings(self, file_path: str) -> dict[str, list[str | ast.AST]]:
        """Name -> all that binds it anywhere in a file, in a function or class too: for an import what it says, ``functools.wraps`` or, from
        a place beside the file, ``.deco.timed``. ``*`` for a star import."""
        if file_path not in self._bindings:
            found: dict[str, list[str | ast.AST]] = {}
            for node in ast.walk(self.tree(file_path)):
                for name, by in _bound_by(node):
                    found.setdefault(name, []).append(by)
            self._bindings[file_path] = found
        return self._bindings[file_path]

    def only_function(self, nid: str) -> _Def | None:
        """The function of a symbol, when nothing else in its file has the name."""
        file_path, name, _ = nid.rsplit(":", 2)
        there = self.bindings(file_path).get(name, [])
        only = there[0] if len(there) == 1 and "*" not in self.bindings(file_path) else None
        return only if isinstance(only, (ast.FunctionDef, ast.AsyncFunctionDef)) else None

    def said(self, written: str, file_path: str) -> str | None:
        """What a name of a file is by the file alone: ``functools.wraps`` for ``ft.wraps``, a builtin as it is written; None when it is
        bound here, in several ways, or perhaps by a star import."""
        root, dot, rest = written.partition(".")
        bindings = self.bindings(file_path)
        ways = {by if isinstance(by, str) else None for by in bindings.get(root, [root if root in vars(builtins) else None])}
        way = ways.pop() if len(ways) == 1 and "*" not in bindings else None
        return f"{way}{dot}{rest}" if way is not None else None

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
                self._trees[file_path] = python_tree(self.text(file_path))
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                self.unread.add(file_path)
                self._trees[file_path] = ast.Module([], [])
        return self._trees[file_path]


def unseen_uses(graph: KnowledgeGraph, symbols: Mapping[str, Node], repo_path: Path) -> dict[str, str]:
    """Symbol id -> how it may be used although nothing shows it, for those of ``symbols`` that may."""
    files = _Files(graph, repo_path)
    python = {nid: node for nid, node in symbols.items() if is_python(node)}
    found = _handed_to_a_decorator(graph, python, files)
    found.update(
        _called_by_python(graph, {nid: node for nid, node in python.items() if nid not in found and node.kind == NodeKind.METHOD}, files)
    )
    found.update(_loaded_by_path(graph, {nid: node for nid, node in python.items() if nid not in found and _is_public(nid)}, files))
    return found


def _is_public(nid: str) -> bool:
    return not any(part.startswith("_") for part in nid.rsplit(":", 2)[1].split("."))


def _handed_to_a_decorator(graph: KnowledgeGraph, symbols: Mapping[str, Node], files: _Files) -> dict[str, str]:
    """Who has a class has its members, those that it inherits, too; and who has a member may have come by its class."""

    @functools.cache
    def kept(nid: str) -> str | None:
        node = graph.get_node(nid)
        ways = (_may_keep(text, node.file_path, files) for text in node.decorators or ()) if node is not None else ()
        return next((why for why in ways if why is not None), None)

    def classes_around(nid: str) -> list[str]:
        file_path, qualified, _ = nid.rsplit(":", 2)
        parts = qualified.split(".")
        every = (f"{file_path}:{'.'.join(parts[:n])}:{NodeKind.CLASS}" for n in range(len(parts) - 1, 0, -1))
        return [cls for cls in every if graph.get_node(cls) is not None]

    def name(nid: str) -> str:
        return nid.rsplit(":", 2)[1].rpartition(".")[2]

    found = {nid: why for nid in symbols if (why := kept(nid)) is not None}
    for nid in symbols.keys() - found.keys():
        holder = next((one for cls in classes_around(nid) for one in sorted(files.below(cls)) if kept(one) is not None), None)
        if holder is not None:
            found[nid] = f"a member of {name(holder)}, which is {kept(holder)}"
    if {nid for nid, node in symbols.items() if node.kind == NodeKind.CLASS} - found.keys():
        for node in graph.iter_nodes():
            if node.decorators and node.kind in (NodeKind.METHOD, NodeKind.CLASS) and is_python(node):
                for cls in classes_around(node.id):
                    if cls in symbols and cls not in found and kept(node.id) is not None:
                        found[cls] = f"the class of {name(node.id)}, which is {kept(node.id)}"
    return found


def _may_keep(decorator: str, file_path: str, files: _Files) -> str | None:
    """How a decorator gets the def into other hands, unless it is known only to wrap it: one of Python's own that says so, or a function of
    the repository of the plain form (`_is_plain_wrapper`) that the file names where it stands. A name that another file passes on is not
    followed there: it may be another one by then."""
    try:
        expr = parse_python(decorator.strip().removeprefix("@").strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        expr = None
    called = isinstance(expr, ast.Call)
    written = _dotted(expr.func if isinstance(expr, ast.Call) else expr) if expr is not None else None
    if written is None:
        name = _NAME.match(decorator)
        return f"handed to what @{name[1] if name is not None else '(..)'} makes, which cannot be read"
    root, _, rest = written.partition(".")
    classes, here = files.classes, files.bindings(file_path).get(root, [])
    said = files.said(written, file_path)
    bound = classes.imports.get((file_path, root)) or classes.same_file.get((file_path, root))
    if bound is None or bound.endswith(f":{NodeKind.EXTERNAL_MODULE}"):
        if said is not None and (_WRAPS_CALLED if called else _WRAPS_BARE).fullmatch(said):
            return None
        if said == "functools.lru_cache" and isinstance(expr, ast.Call) and all(isinstance(a, ast.Constant) for a in expr.args):
            return None  # given a function, it wraps that one
        return f"handed to @{written}, " + (
            "which cannot be followed" if bound is None and here else "whose code is not in this repository"
        )
    own = bound if not rest else classes.module_member(bound, rest) if bound.endswith(f":{NodeKind.FILE}") else None
    node = files.node(own) if own is not None else None
    if own is None or node is None:
        return f"handed to @{written}, which may do more than wrap it"
    where, function = node.file_path, files.only_function(own)
    is_direct = _stands_in(said, where, file_path, files) if said is not None else where == file_path and len(here) == 1 and not rest
    if is_direct and function is not None:
        if (_makes_plain_wrappers if called else _is_plain_wrapper)(function, lambda e: files.said(_dotted(e) or "", where)):
            return None
    return f"handed to @{written} ({where}:{node.start_line}), which may do more than wrap it"


def _stands_in(said: str, where: str, near: str, files: _Files) -> bool:
    """Whether ``shop.deco.timed``, or ``..deco.timed`` from the file *near*, is a name of the file *where* itself. A relative path means one
    place. Of an absolute one the start is not known, so there may be one such file only; and its package binds no other thing to its name."""
    path = said.lstrip(".")
    module, level = path.rpartition(".")[0].replace(".", "/"), len(said) - len(path)
    folder = PurePosixPath(near).parents[level - 1] if 0 < level < len(PurePosixPath(near).parents) + 1 else None
    ways = [f"{module}.py", f"{module}/__init__.py"] if module else ["__init__.py"]
    if level:
        is_there = folder is not None and where in {str(folder / way) for way in ways}
    else:
        is_there = files.ending_with(*ways) == [where]
    own = PurePosixPath(where)
    package, name = (own.parent.parent, own.parent.name) if own.name == "__init__.py" else (own.parent, own.stem)
    return is_there and name not in files.bindings(str(package / "__init__.py"))


def _is_plain_wrapper(function: _Def, name_of: Callable[[ast.expr], str | None]) -> bool:
    """``def x(f): def w(*args): ..; return w``: nothing runs but an inner def, with ``@functools.wraps(f)`` or bare, and a ``return`` of it
    or of ``f``. Whatever else it did would have to be followed; what stands in the inner def runs only when somebody calls it."""
    names = [a.arg for a in (*function.args.posonlyargs, *function.args.args)]
    inner = _inner_defs(function)
    if not names or inner is None or names[0] in inner:
        return False

    def names_it(decorator: ast.expr) -> bool:
        return (
            isinstance(decorator, ast.Call)
            and name_of(decorator.func) == "functools.wraps"
            and not decorator.keywords
            and [_dotted(a) for a in decorator.args] == names[:1]
        )

    return _returned(function, name_of) in (names[0], *inner) and all(names_it(d) for one in inner.values() for d in one.decorator_list)


def _makes_plain_wrappers(function: _Def, name_of: Callable[[ast.expr], str | None]) -> bool:
    """``def x(size): def around(f): ..; return around``, for ``@x(3)``."""
    inner = _inner_defs(function)
    made = inner.get(_returned(function, name_of) or "") if inner is not None else None
    return made is not None and all(not one.decorator_list for one in (inner or {}).values()) and _is_plain_wrapper(made, name_of)


def _inner_defs(function: _Def) -> dict[str, _Def] | None:
    """The inner defs by name, when the body is nothing but a text, defs whose line computes nothing, and one ``return`` at its end."""
    body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
    defs = [s for s in body[:-1] if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
    if isinstance(function, ast.AsyncFunctionDef) or function.decorator_list or len(defs) != len(body) - 1:
        return None
    given = {a.arg for a in ast.walk(function.args) if isinstance(a, ast.arg)}
    for one in defs:
        defaults = [d for d in (*one.args.defaults, *one.args.kw_defaults) if d is not None]
        types = [a.annotation for a in ast.walk(one.args) if isinstance(a, ast.arg) and a.annotation is not None]
        if not all(isinstance(d, ast.Constant) for d in defaults) or not all(_only_names(e, given) for e in (*types, one.returns) if e):
            return None
    found = {one.name: one for one in defs}
    return found if len(found) == len(defs) else None


def _only_names(annotation: ast.expr, but: set[str]) -> bool:
    """Whether an annotation is made of names, without these, as a type is: ``dict[str, T] | None``."""
    plain = (ast.Name, ast.Attribute, ast.Subscript, ast.Constant, ast.Tuple, ast.List, ast.BinOp, ast.BitOr, ast.Starred, ast.expr_context)
    return all(isinstance(n, plain) and not (isinstance(n, ast.Name) and n.id in but) for n in ast.walk(annotation))


def _returned(function: _Def, name_of: Callable[[ast.expr], str | None]) -> str | None:
    """The name that the last line gives back, ``return cast(F, w)`` too."""
    last = function.body[-1]
    value = last.value if isinstance(last, ast.Return) else None
    if isinstance(value, ast.Call) and name_of(value.func) in _CAST and len(value.args) == 2:
        given = {a.arg for a in ast.walk(function.args) if isinstance(a, ast.arg)}
        value = value.args[1] if _only_names(value.args[0], given) else None
    return _dotted(value) if value is not None else None


@functools.cache
def _python_files(module: str) -> list[Path]:
    """The files of a module of Python's standard library, its own first and then those of the package that it is; none for one in C."""
    if module.partition(".")[0] not in sys.stdlib_module_names:
        return []
    place = Path(sysconfig.get_path("stdlib"), *module.split("."))
    own = [path for path in (place.with_suffix(".py"), place / "__init__.py") if path.is_file()]
    return [*own, *sorted(path for path in place.rglob("*.py") if path not in own)] if own else []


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


@functools.cache
def _calls_one_of(packages: frozenset[str], names: frozenset[str]) -> bool:
    return any(_read_in(package, name) is not None for name in names for package in packages)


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
            every = frozenset(name for asked in of_class.values() for nid, name in asked if nid not in found)
            for cls_id, callee, line in _handed_out(files, file_path, every):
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
    """A function, a class or the file, while its calls are read."""

    files: _Files
    file_path: str
    qualified: str  # as in the symbol's id
    of_class: str | None
    known: Callable[[], dict[str, set[str]]]  # what its names may be where it begins
    own: list[ast.AST] = field(default_factory=list)  # its nodes, see `_own_nodes`

    @functools.cached_property
    def names(self) -> dict[str, set[str]]:
        """A name -> the classes of the repository that it may be an object of. Worked out only where a call asks: most hand nothing on."""
        return _settled(self.known(), [bound for node in self.own for bound in _bindings(node)], self)


def _handed_out(files: _Files, file_path: str, asked: frozenset[str]) -> Iterator[tuple[str, str, int]]:
    """(the class of an object, the call that gets it, the line) for each call of a file that does not lead into the repository, but into a
    package of Python that calls a method of one of the names ``asked``: what any other gets makes no difference."""
    calls_one = functools.cache(lambda callee: _calls_one_of(frozenset(files.packages(file_path, callee)), asked))
    todo: list[tuple[ast.AST, _Scope]] = [(files.tree(file_path), _Scope(files, file_path, PurePosixPath(file_path).name, None, dict))]
    while todo:
        body, scope = todo.pop()
        scope.own = list(_own_nodes(body))
        for node in scope.own:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                todo.append((node, _inside(node, body, scope)))
            elif isinstance(node, ast.Call) and (callee := _dotted(node.func)) is not None:
                if callee in vars(builtins) or (f"{file_path}:{scope.qualified}", callee.rpartition(".")[2]) in files.calls_of_ours:
                    continue
                values = [value for value in (*node.args, *(k.value for k in node.keywords)) if any(True for _ in _parts(value))]
                for value in values if values and calls_one(callee) else ():
                    for cls_id in sorted(_classes_of(value, scope.names, scope)):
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


def _inside(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, around: ast.AST, scope: _Scope) -> _Scope:
    qualified = node.name if isinstance(around, ast.Module) else f"{scope.qualified}.{node.name}"

    def of_around() -> dict[str, set[str]]:
        return {name: set(classes) for name, classes in scope.names.items()}

    if isinstance(node, ast.ClassDef):
        return _Scope(scope.files, scope.file_path, qualified, f"{scope.file_path}:{qualified}:{NodeKind.CLASS}", of_around)

    def with_arguments() -> dict[str, set[str]]:
        names = of_around()
        arguments = [*node.args.posonlyargs, *node.args.args]
        for argument in [*arguments, *node.args.kwonlyargs]:
            written = _written(argument.annotation) if argument.annotation is not None else None
            cls = scope.files.classes.class_ref(written, scope.file_path) if written is not None else None
            names[argument.arg] = {cls} if cls is not None else set()
        if (
            isinstance(around, ast.ClassDef)
            and arguments
            and scope.of_class is not None
            and "staticmethod" not in map(_dotted, node.decorator_list)
        ):
            names[arguments[0].arg] = {scope.of_class}
        return names

    return _Scope(scope.files, scope.file_path, qualified, scope.of_class, with_arguments)


def _settled(names: dict[str, set[str]], bindings: list[tuple[str, ast.expr]], scope: _Scope) -> dict[str, set[str]]:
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
        new = _classes_of(value, names, scope) - names.setdefault(name, set())
        if new:
            names[name] |= new
            todo += waits_for.get(name, ())
    return names


def _classes_of(value: ast.expr, names: Mapping[str, set[str]], scope: _Scope) -> set[str]:
    """The classes of the repository that a value may be an object of: those of a name, of what a call makes, of a field of either."""
    found: set[str] = set()
    classes_of = scope.files.classes
    for part, fields in _parts(value):
        if isinstance(part, ast.Name):
            classes = names.get(part.id, set())
        else:
            name = _dotted(part.func)
            made = classes_of.from_hint(("constructor", name), scope.file_path, scope.of_class) if name is not None else None
            classes = {made} if made is not None else set()
        for each in fields:
            classes = {held for cls in classes if (held := classes_of.attr_type(cls, each)) is not None}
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


def _bound_by(node: ast.AST) -> Iterator[tuple[str, str | ast.AST]]:
    """The names that a node binds, each with what `_Files.bindings` says of it."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name, node
    elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        yield node.id, node
    elif isinstance(node, ast.arg):
        yield node.arg, node
    elif isinstance(node, ast.Import):  # ``import a.b`` binds a, ``import a.b as c`` binds c to a.b
        for one in node.names:
            top = one.name.partition(".")[0]
            yield (one.asname, one.name) if one.asname else (top, top)
    elif isinstance(node, ast.ImportFrom):
        module = f"{node.module}." if node.module else ""
        yield from ((one.asname or one.name, f"{'.' * node.level}{module}{one.name}") for one in node.names)
    elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name is not None:
        yield node.name, node
    elif isinstance(node, ast.MatchMapping) and node.rest is not None:
        yield node.rest, node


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
