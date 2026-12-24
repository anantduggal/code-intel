"""What a Python module does when it is imported, beside defining things: ``import shop.tasks`` that nobody reads is in use when the module
registers its tasks as it runs.

The question is asked the other way round, for what is known to do nothing: a def, a class on bases that do nothing, a name for a value that
is only built. Whatever else runs with the module may be what the import is for: any other call, a decorator that may do more than wrap, a
class whose base may take note of it (``__init_subclass__``, a metaclass), a write into something of another module.

An import runs the module that it names and each package on the way to it, and with these what they import themselves. Of a package from
outside of the repository nothing is said here. An import does nothing when one above it in the same file, that stays and runs in any case,
has run the same module, itself or by what it imports in turn; not by way of the file that is asked about, whose own import would then speak
for itself. One further down is no help: what stands between them may need what the module does.
"""

from __future__ import annotations

import ast
import functools
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.py_imports import module_keys
from pipeline.unseen_uses import _bound_by, _dotted, _Files, _may_keep

# Calls that only build a value or look something up, by the Library Reference
_BUILTINS = re.compile(
    r"abs|all|any|ascii|bin|bool|bytearray|bytes|chr|classmethod|complex|dict|divmod|enumerate|float|format|frozenset|getattr|hasattr|hash|hex"
    r"|id|int|isinstance|issubclass|iter|len|list|max|memoryview|min|object|oct|ord|pow|property|range|repr|reversed|round|set|slice|sorted"
    r"|staticmethod|str|sum|super|tuple|type|zip"
)
_LIBRARY = re.compile(
    r"collections\.\w+|(?:typing|typing_extensions)\.\w+|types\.\w+|enum\.\w+|datetime\.\w+(?:\.\w+)?|decimal\.Decimal|fractions\.Fraction"
    r"|re\.(?:compile|escape)|logging\.getLogger|dataclasses\.(?:field|fields)|functools\.partial|operator\.\w+|string\.Template|struct\.Struct"
    r"|pathlib\.\w+|os\.path\.\w+|os\.(?:getenv|getcwd|cpu_count|environ\.get)|threading\.(?:Lock|RLock|Event|Condition|Semaphore|local)"
    r"|contextvars\.ContextVar|textwrap\.dedent|platform\.\w+|importlib\.util\.find_spec|importlib\.metadata\.version|uuid\.UUID|weakref\.\w+"
)
_VALUE_METHODS = re.compile(r"(?:dict|str|bytes|int|float|list|set|tuple|frozenset)\.\w+")
# What gives a text, a number, a date or a path: something that no other module has. A method of it changes nothing but the disk (`_WRITES`)
_COLLECTIONS = frozenset({"list", "dict", "set", "tuple", "frozenset", "sorted", "range", "dict.fromkeys"})
_PLAIN = re.compile(
    r"str|bytes|int|float|list|dict|set|tuple|frozenset|sorted|range|repr|format|pathlib\.\w+|os\.path\.\w+|os\.(?:getenv|getcwd|environ\.get)"
    r"|datetime\.\w+(?:\.\w+)?|decimal\.Decimal|textwrap\.dedent|platform\.\w+|importlib\.metadata\.version|(?:dict|str|bytes)\.\w+"
)
_WRITES = re.compile(r"mkdir|touch|unlink|rmdir|rename|chmod|open|write_(?:text|bytes)|(?:symlink|hardlink)_to")
_QUIET = (ast.Import, ast.ImportFrom, ast.Pass, ast.Global, ast.Nonlocal, ast.Break, ast.Continue)


class Runs(NamedTuple):
    """What an import runs that does something: where the first of it stands, and whether the import names a module or a name in one."""

    path: str
    line: int
    is_module: bool


class ModuleEffects:
    """Of the repository's Python modules: what an import of one does."""

    def __init__(self, graph: KnowledgeGraph, repo_path: Path) -> None:
        self._files = _Files(graph, repo_path)
        self._named: defaultdict[str, set[str]] = defaultdict(set)
        self._paths: set[str] = set()
        self._looks_for_classes = False  # ``Base.__subclasses__()``: a class is found when its module has run
        for node in graph.iter_nodes():
            if node.kind == NodeKind.FILE and node.file_path.endswith(".py"):
                self._paths.add(node.file_path)
                self._looks_for_classes |= "__subclasses__" in ((node.metadata or {}).get("name_reads") or {})
                for key in module_keys(node.file_path):
                    self._named[key].add(node.file_path)
        self.first_done = functools.cache(self._first_done)
        self._runs_too = functools.cache(self._read_runs_too)
        self._made_here = functools.cache(self._read_made_here)
        self._values: dict[tuple[str, str], int] = {}  # (file, name) -> `_value` of it
        self._given = functools.cache(self._read_given)

    def run_by(self, importer: str, unread: Iterable[tuple[str, int]]) -> dict[tuple[str, int], Runs]:
        """Of the imports of the file *importer* that nobody reads, each with its name and line, those that run something. They may all go,
        so none of them speaks for another."""
        gone = set(unread)
        if not gone:
            return {}
        tree = self._files.tree(importer)
        if importer in self._files.unread:
            return {each: Runs(importer, each[1], True) for each in gone}  # nothing says when they run
        imports = [(place, *each) for place, top in enumerate(tree.body) for each in _imports([top], as_program=True)]
        stays = [each for each in imports if (each[2].name, each[2].lineno) not in gone]
        beside = {id(stmt) for _, stmt, _, _ in stays}
        speaking: defaultdict[int, set[str]] = defaultdict(set)  # place in the file -> the modules that an import there runs in any case
        for place, stmt, one, certain in stays:
            if certain:
                speaking[place] |= self._named_by(importer, stmt, one)
        asked = [(place, stmt, one) for place, stmt, one, _ in imports if (one.name, one.lineno) in gone]
        packages = {str(above / "__init__.py") for above in PurePosixPath(importer).parents} & self._paths
        run_anyway, there = self._with_theirs(packages, importer, certain=True), set[str]()
        todo = sorted(speaking, reverse=True)
        found: dict[tuple[str, int], Runs] = {}
        for place, stmt, one in asked:
            while todo and todo[-1] < place:
                names = speaking[todo.pop()]
                there |= names
                run_anyway = self._with_theirs(
                    {path for name in names for path in self._surely(name)}, importer, certain=True, found=run_anyway
                )
            # what stands in one statement with it runs the same module, all but a submodule of that name
            theirs = _modules(importer, stmt, None) if id(stmt) in beside and isinstance(stmt, ast.ImportFrom) else set[str]()
            run = {path for name in _modules(importer, stmt, one) if name not in there | theirs for path in self._found_as(name, importer)}
            does = [(path, line) for path in self._with_theirs(run - run_anyway, importer) - run_anyway if (line := self.first_done(path))]
            if does:
                own = [each for each in does if each[0] in run]  # rather than what it imports in turn
                found[one.name, one.lineno] = Runs(*min(own or does), is_module=self._names_a_module(importer, stmt, one))
        return found

    def _named_by(self, importer: str, stmt: ast.Import | ast.ImportFrom, one: ast.alias) -> set[str]:
        """``_modules`` of an import that stays: ``from shop import db`` runs no shop/db.py when the package has a ``db`` of its own."""
        names = _modules(importer, stmt, one)
        whole = max(names, key=len, default="")
        inits = {path for path in self._named.get(whole.rpartition(".")[0], ()) if path.endswith("/__init__.py")}
        is_other = isinstance(stmt, ast.ImportFrom) and any(one.name in self._files.bindings(path) for path in inits)
        return names - {whole} if is_other else names

    def _names_a_module(self, importer: str, stmt: ast.Import | ast.ImportFrom, one: ast.alias) -> bool:
        """``import shop.tasks`` and ``from shop import tasks``, not ``from shop.tasks import send``."""
        names = _modules(importer, stmt, one)
        whole = max(names, key=len, default="")
        return isinstance(stmt, ast.Import) or (bool(self._found_as(whole, importer)) and whole in self._named_by(importer, stmt, one))

    def _found_as(self, name: str, importer: str) -> set[str]:
        """The files that a dotted name can mean in a file. In a package a module has its whole name: ``mptt`` is no utilities/mptt.py where
        utilities/ is one, but for a program beside it, whose own folder Python looks in first."""
        beside = PurePosixPath(importer).parent.as_posix()
        folders = {path: _folder_before(path, name) for path in self._named.get(name, ())}
        return {path for path, folder in folders.items() if folder == beside or f"{folder}/__init__.py" not in self._paths}

    def _surely(self, name: str) -> set[str]:
        """The file of a dotted name, where only one can be meant: ``celery`` is not app/celery.py, unless modules are looked for in app/."""
        named = self._named.get(name, set[str]())
        if len(named) != 1:
            return set()
        (path,) = named
        folder = _folder_before(path, name)
        is_place = folder in ("", "src") or ("." in name and f"{folder}/__init__.py" not in self._paths)
        return {path} if is_place else set()

    def _with_theirs(self, paths: Iterable[str], but: str, certain: bool = False, found: set[str] | None = None) -> set[str]:
        """The modules with all that they import as they run, but not through the file *but*. *certain*: only what runs in any case."""
        found, todo = found if found is not None else set[str](), list(paths)
        while todo:
            if (path := todo.pop()) not in found and path != but:
                found.add(path)
                todo += self._runs_too(path, certain)
        return found

    def _read_runs_too(self, path: str, certain: bool) -> list[str]:
        names = {
            name
            for stmt, one, always in _imports(self._files.tree(path).body)
            if always or not certain
            for name in _modules(path, stmt, one)
        }
        return sorted({found for name in names for found in (self._surely(name) if certain else self._found_as(name, path))})

    def _first_done(self, path: str) -> int:
        """The line of the first statement of a module that does something as it runs; 0 where none does."""
        line = 1
        try:
            for stmt in self._files.tree(path).body:
                line = min(each.lineno for each in (stmt, *getattr(stmt, "decorator_list", ())))
                if self._statement(path, stmt):
                    return line
        except RecursionError:  # an ``elif`` below hundreds of others: not known to do nothing
            return line
        return int(path in self._files.unread)

    def _statement(self, path: str, stmt: ast.stmt) -> bool:
        if isinstance(stmt, _QUIET):
            return False
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = [d for d in (*stmt.args.defaults, *stmt.args.kw_defaults) if d is not None]
            return self._decorated(path, stmt) or any(self._expression(path, d) for d in defaults)
        if isinstance(stmt, ast.ClassDef):
            quiet = all(self._is_quiet_base(path, base, frozenset()) for base in stmt.bases) and self._is_quiet_meta(path, stmt)
            return not quiet or self._decorated(path, stmt) or any(self._statement(path, each) for each in stmt.body)
        if isinstance(stmt, ast.Expr):  # ``first >> second`` calls what the first makes of it
            return not isinstance(stmt.value, (ast.Constant, ast.Name, ast.Attribute, ast.Tuple)) and self._expression(
                path, stmt.value, bare=True
            )
        if isinstance(stmt, ast.Try):  # ``except ImportError: raise ImportError("pip install shop[pdf]")``: only what is missing raises
            handlers = [each for handler in stmt.handlers for each in handler.body if not isinstance(each, ast.Raise)]
            return any(self._statement(path, each) for each in (*stmt.body, *handlers, *stmt.orelse, *stmt.finalbody))
        if isinstance(stmt, ast.Raise):
            return True
        if isinstance(stmt, ast.If) and (_never_imported(stmt.test) or _is_type_checking(stmt.test)):
            return any(self._statement(path, each) for each in stmt.orelse)
        if any(self._writes_elsewhere(path, stmt, target) for target in _targets(stmt)):
            return True
        inner = [each for each in _parts(stmt) if isinstance(each, ast.stmt)]
        values = [each for each in _parts(stmt) if isinstance(each, ast.expr)]
        return any(self._expression(path, each) for each in values) or any(self._statement(path, each) for each in inner)

    def _decorated(self, path: str, stmt: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> bool:
        for each in stmt.decorator_list:
            said = self._files.said(_dotted(each) or "", path)
            is_property = (
                isinstance(each, ast.Attribute) and each.attr in ("getter", "setter", "deleter") and _dotted(each.value) == stmt.name
            )
            if is_property or said in ("typing.overload", "typing_extensions.overload"):
                continue
            if _may_keep(ast.unparse(each), path, self._files) is not None:
                return True
        return False

    def _expression(self, path: str, value: ast.expr, bare: bool = False) -> bool:
        if bare and not isinstance(value, ast.Call):
            return True
        todo: list[ast.AST] = [value]
        while todo:
            node = todo.pop()
            if isinstance(node, ast.Call) and not self._only_builds(path, node):
                return True
            if not isinstance(node, ast.Lambda):
                todo += ast.iter_child_nodes(node)
        return False

    def _only_builds(self, path: str, call: ast.Call) -> bool:
        if (written := _dotted(call.func)) is not None:
            said = self._files.said(written, path)
            if said is not None and any(way.fullmatch(said) for way in (_BUILTINS, _LIBRARY, _VALUE_METHODS)):
                return True
            if (cls := self._class_named(path, written)) is not None:
                return self._is_plain(*cls, frozenset())
        return (
            isinstance(call.func, ast.Attribute) and _WRITES.fullmatch(call.func.attr) is None and bool(self._value(path, call.func.value))
        )

    def _value(self, path: str, value: ast.expr) -> int:
        """Whether an expression is something that the module wrote out itself, so that what a method does to it stays here: 1 for a text, a
        number or a path, 2 for a collection, of which an element may be anybody's; else 0."""
        if isinstance(value, (ast.Constant, ast.JoinedStr)):
            return 1
        if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.Tuple, ast.ListComp, ast.DictComp, ast.SetComp)):
            return 2
        if isinstance(value, ast.BinOp):
            return self._value(path, value.left)
        if isinstance(value, ast.Attribute):  # ``Path(..).parent``
            return int(self._value(path, value.value) == 1)
        if isinstance(value, ast.Call):
            said = self._files.said(_dotted(value.func) or "", path)
            if said is not None and _PLAIN.fullmatch(said) is not None:
                return 2 if said in _COLLECTIONS else 1
            is_method = isinstance(value.func, ast.Attribute) and _WRITES.fullmatch(value.func.attr) is None
            return int(is_method and isinstance(value.func, ast.Attribute) and self._value(path, value.func.value) == 1)
        if not isinstance(value, ast.Name):
            return 0
        key = (path, value.id)
        if key not in self._values:
            self._values[key] = 0  # one that needs itself is not known
            given = self._given(path).get(value.id, [])
            kinds = {self._value(path, each) if each is not None else 0 for each in given}
            self._values[key] = max(kinds) if kinds and 0 not in kinds else 0
        return self._values[key]

    def _class_named(self, path: str, written: str) -> tuple[str, ast.ClassDef] | None:
        """A class of the repository by its name in a file: where it stands, and it."""
        root, _, rest = written.partition(".")
        classes = self._files.classes
        bound = classes.imports.get((path, root)) or classes.same_file.get((path, root))
        if bound is not None and rest:
            bound = classes.module_member(bound, rest) if bound.endswith(f":{NodeKind.FILE}") else None
        node = self._files.node(bound) if bound is not None else None
        if node is None or node.kind != NodeKind.CLASS:
            return None
        there = self._files.definitions(node.file_path).get((node.name, node.start_line))
        return (node.file_path, there) if there is not None else None

    def _is_plain(self, path: str, cls: ast.ClassDef, seen: frozenset[int]) -> bool:
        """Whether to make an object of a class runs no code of the repository or of a package: a dataclass, a tuple with names."""
        own = {each.name for each in cls.body if isinstance(each, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if own & {"__init__", "__new__", "__post_init__"} or id(cls) in seen or not self._is_quiet_meta(path, cls):
            return False
        for base in cls.bases:
            written = _dotted(base.value if isinstance(base, ast.Subscript) else base) or ""
            above = self._class_named(path, written)
            if not (self._is_plain(*above, seen | {id(cls)}) if above is not None else self._is_pythons(path, written)):
                return False
        return True

    def _is_pythons(self, path: str, written: str) -> bool:
        """Whether a class is one of Python's own that only its users ask for; ``unittest`` runs the test cases that a program imports."""
        said = self._files.said(written, path)
        top = said.partition(".")[0] if said is not None else ""
        return said is not None and top != "unittest" and ("." not in said or top in sys.stdlib_module_names or top == "typing_extensions")

    def _is_quiet_meta(self, path: str, cls: ast.ClassDef) -> bool:
        """``class Shape(Base, metaclass=Meta)``, ``class Shape(Base, kind="x")``: what stands there is given to code of the base."""
        ways = [self._files.said(_dotted(each.value) or "", path) or "" if each.arg == "metaclass" else "" for each in cls.keywords]
        is_typed = any(
            (self._files.said(_dotted(base) or "", path) or "").startswith(("typing.", "typing_extensions.")) for base in cls.bases
        )
        return is_typed or all(way.partition(".")[0] in sys.stdlib_module_names for way in ways)

    def _is_quiet_base(self, path: str, base: ast.expr, seen: frozenset[int]) -> bool:
        """Whether a class is known to take no note of those that are built on it: one of Python's own, or one of the repository without
        ``__init_subclass__`` and a metaclass, up to the last above it, where nothing asks a class for those below it."""
        written = _dotted(base.value if isinstance(base, ast.Subscript) else base)
        if written is None:
            return False
        if (above := self._class_named(path, written)) is None:
            return self._is_pythons(path, written)
        where, cls = above
        return (
            not self._looks_for_classes
            and id(cls) not in seen
            and self._is_quiet_meta(where, cls)
            and not any(isinstance(each, ast.FunctionDef) and each.name == "__init_subclass__" for each in cls.body)
            and all(self._is_quiet_base(where, each, seen | {id(cls)}) for each in cls.bases)
        )

    def _writes_elsewhere(self, path: str, stmt: ast.stmt, target: ast.expr) -> bool:
        """``base.NAMES["x"] = ..``, ``NAMES += [..]`` of a list from another module: not into something that this module made itself."""
        if isinstance(target, (ast.Tuple, ast.List)):
            return any(self._writes_elsewhere(path, stmt, each) for each in target.elts)
        if isinstance(target, ast.Starred):
            return self._writes_elsewhere(path, stmt, target.value)
        if isinstance(target, ast.Name) and not isinstance(stmt, ast.AugAssign):
            return False
        root = target
        while isinstance(root, (ast.Attribute, ast.Subscript)):
            root = root.value
        return not (isinstance(root, ast.Name) and root.id in self._made_here(path))

    def _read_made_here(self, path: str) -> set[str]:
        """The names of a module that stand for something of its own: a class, or a value that it wrote out."""
        own = {n.name for n in self._files.tree(path).body if isinstance(n, (ast.ClassDef, ast.FunctionDef))}
        own |= {name for name, given in self._given(path).items() if all(each is not None and self._value(path, each) for each in given)}
        return own - {name for name, ways in self._files.bindings(path).items() if any(isinstance(way, str) for way in ways)}

    def _read_given(self, path: str) -> dict[str, list[ast.expr | None]]:
        """Name of the module -> each value that it gets; None for one that is not written out: of a loop, an import, a ``with``."""
        found: defaultdict[str, list[ast.expr | None]] = defaultdict(list)
        written: set[int] = set()  # the targets that get a value which stands there
        todo: list[ast.AST] = [*self._files.tree(path).body]
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)) and node.value is not None:
                for target in (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                ):  # ``NAMES += [..]`` leaves the name what it is
                    if isinstance(target, ast.Name):
                        written.add(id(target))
                        found[target.id].append(node.value)
            for name, _ in _bound_by(node) if id(node) not in written else ():
                found[name].append(None)
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                todo += ast.iter_child_nodes(node)
        return dict(found)


def _folder_before(path: str, name: str) -> str:
    """The folder from which a file has this dotted name: ``src`` for src/shop/cart.py and ``shop.cart``."""
    return module_keys(path)[0].removesuffix(name).strip(".").replace(".", "/")


def _targets(stmt: ast.AST) -> list[ast.expr]:
    if isinstance(stmt, (ast.Assign, ast.Delete)):
        return stmt.targets
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.NamedExpr)):
        return [stmt.target]
    return (
        [item.optional_vars for item in stmt.items if item.optional_vars is not None] if isinstance(stmt, (ast.With, ast.AsyncWith)) else []
    )


def _parts(stmt: ast.AST) -> Iterator[ast.AST]:
    """The statements and values right in a statement, through what is neither: a branch of a ``try`` or a ``match``."""
    for each in ast.iter_child_nodes(stmt):
        if isinstance(each, (ast.stmt, ast.expr)):
            yield each
        else:
            yield from _parts(each)


def _modules(importer: str, stmt: ast.Import | ast.ImportFrom, one: ast.alias | None) -> set[str]:
    """The dotted names of the modules that one name of an import runs, with the packages on the way: ``shop``, ``shop.jobs`` and, should it
    be one, ``shop.jobs.mail`` for ``from shop.jobs import mail``. None for a module of Python's own."""
    if isinstance(stmt, ast.Import):
        whole = one.name if one is not None else ""
    else:
        above = PurePosixPath(importer).parents
        folder = above[min(stmt.level, len(above)) - 1].parts if stmt.level else ()
        whole = ".".join([*folder, *([stmt.module] if stmt.module else []), *([one.name] if one is not None else [])])
    parts = whole.split(".")
    if not (isinstance(stmt, ast.ImportFrom) and stmt.level) and parts[0] in sys.stdlib_module_names:
        return set()
    return {".".join(parts[: n + 1]) for n in range(len(parts))}


def _imports(body: list[ast.stmt], as_program: bool = False) -> Iterator[tuple[ast.Import | ast.ImportFrom, ast.alias, bool]]:
    """Each name that a file imports as it runs, with whether that is in any case: in no ``if`` and no ``try``. *as_program*: also when it is
    started itself, and what its functions import. What stands there for a type checker never runs."""
    todo: list[tuple[ast.AST, bool]] = [(stmt, True) for stmt in body]
    while todo:
        node, certain = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from ((node, one, certain) for one in node.names)
        elif isinstance(node, ast.If) and (_is_type_checking(node.test) or (not as_program and _never_imported(node.test))):
            todo += [(each, False) for each in node.orelse]
        elif as_program or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo += [(each, False) for each in ast.iter_child_nodes(node) if not isinstance(each, ast.expr)]


def _is_type_checking(test: ast.expr) -> bool:
    return (_dotted(test) or "").rpartition(".")[2] == "TYPE_CHECKING"


def _never_imported(test: ast.expr) -> bool:
    """``__name__ == "__main__"``: true of a program, not of a module that is imported."""
    return (
        isinstance(test, ast.Compare)
        and "__name__" in {_dotted(e) for e in (test.left, *test.comparators)}
        and isinstance(test.ops[0], ast.Eq)
    )
