"""What the names in one Python file mean: which scope binds each, by which import, and what stands around a use.

Names follow Python's own scoping: a class body is seen only by code directly in it, a comprehension has its own scope,
a decorator and a default are read outside the function they belong to. A library's name (``typing.Optional``) is found
through the imports, so an alias of it is it, and a class of the project with that name is not.
"""

from __future__ import annotations

import ast
import builtins
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import TypeGuard

from code_intel.review.listed import DEFS
from pipeline.py_definitions import Definitions

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_DOTTED = re.compile(r"\w+(\.\w+)+")
#: The nodes that bind a name or are looked up by it, those that name something, and those that alter the place of what is in them: most of a file is none of these.
_NOTED = frozenset(
    {
        *DEFS,
        *FUNCTIONS,
        ast.Global,
        ast.Nonlocal,
        ast.Import,
        ast.ImportFrom,
        ast.AnnAssign,
        ast.AugAssign,
        ast.Name,
        ast.ExceptHandler,
        ast.MatchAs,
        ast.MatchStar,
        ast.MatchMapping,
        ast.Call,
    }
)
_REFERS = frozenset({ast.ImportFrom, ast.Name, ast.Attribute, ast.Call, ast.Constant})
_PLACES = frozenset(
    {
        *DEFS,
        ast.Lambda,
        *_COMPREHENSIONS,
        ast.comprehension,
        ast.NamedExpr,
        ast.If,
        ast.Try,
        ast.TryStar,
        ast.With,
        ast.AsyncWith,
        ast.ExceptHandler,
    }
)


@dataclass(frozen=True)
class Else:
    """The other branch of an ``if``: where its condition does not hold."""

    of: ast.If


@dataclass(frozen=True)
class Place:
    """Where a node stands. ``scopes``: the file and what is open around the node, outermost first. ``owners``: the first
    lines of the definitions around it. ``guards``: the ``try``, ``except``, ``with`` and ``if`` it is under, up to the
    function that runs it. ``unread``: it is in an annotation that a type checker reads and a running program does not."""

    scopes: tuple[ast.AST, ...]
    owners: tuple[int, ...] = ()
    guards: tuple[ast.AST | Else, ...] = ()
    unread: bool = False

    @property
    def function(self) -> ast.AST:
        """The innermost function, or the file."""
        return next((s for s in reversed(self.scopes) if isinstance(s, FUNCTIONS)), self.scopes[0])


@dataclass(frozen=True)
class Import:
    """``from module import name``, or ``import module`` (``name`` is None); ``module`` as written, with its dots."""

    module: str
    name: str | None
    at: Place = field(compare=False, default=Place(()))
    line: int = field(compare=False, default=0)


#: What binds a name: an import, or None for anything else.
Bindings = list[Import | None]


@dataclass(frozen=True)
class Ref:
    """One place that names a definition. One of ``on`` (what the name is read from), ``imported``, ``bare`` (the name as
    written there) and ``path`` (the dotted text before it in a string) is set. ``optional``: it need not fail when the
    definition is gone. ``first``: the file has none of its own yet, as in ``X = [*X, 1]`` below a ``from base import *``."""

    line: int
    at: Place
    on: ast.expr | None = None
    imported: Import | None = None
    bare: str = ""
    path: str = ""
    optional: bool = False
    first: bool = False


@dataclass(frozen=True)
class Own:
    """Where a file gives a name at its top level a value of its own: not by an import."""

    line: int
    at: Place
    variable: bool  # and no ``def`` or ``class``


@dataclass
class OwnAttributes:
    """What a class's methods do with their first parameter: the attributes they set, and whether they set or read some
    by a name the text does not show."""

    set: set[str] = field(default_factory=set)
    sets_any: bool = False
    reads_any: bool = False


class Module:
    def __init__(self, path: str, tree: ast.Module, *, lazy: bool = False) -> None:
        """*lazy*: the project runs on a Python that reads no annotation by itself (3.14)."""
        self.path = path
        self.tree = tree
        self._lazy = lazy or defers_annotations(tree)
        self.classes: dict[str, ast.ClassDef] = {}  # by qualified name
        self.stars: list[Import] = []  # ``from module import *`` at the top level
        self.place: dict[int, Place] = {}  # of each class statement
        self._nodes: list[tuple[ast.AST, Place]] = []
        self._bound: defaultdict[int, defaultdict[str, Bindings]] = defaultdict(lambda: defaultdict(list))
        self._elsewhere: defaultdict[int, dict[str, tuple[ast.AST, ...]]] = defaultdict(dict)  # ``global``, ``nonlocal``: whose
        self._later: list[tuple[tuple[ast.AST, ...], str, Import | None]] = []  # what a ``nonlocal`` name is bound to
        self.given: defaultdict[str, list[Own]] = defaultdict(list)  # the names of the top level that get a value there
        self._no_value: set[int] = set()  # the ``price`` of ``price: float``: in a running program there is none
        self._added_to: set[int] = set()  # that of ``price += 1``, which is read first: a use, and nothing that makes the name
        self._calls: dict[int, ast.Call] = {}  # a string -> the call it is an argument of
        self._read()

    # -- reading the file once

    def _read(self) -> None:
        todo: list[tuple[ast.AST, Place]] = [(self.tree, Place((self.tree,)))]
        while todo:
            node, at = todo.pop()
            self._note(node, at)
            self._nodes.append((node, at))
            todo.extend(reversed(list(_children(node, at, self._lazy))))
        for scopes, name, by in self._later:  # the nearest function around that binds it, which can come further down
            to = next((s for s in reversed(scopes) if name in self.bound_in(s)), scopes[-1])
            self._bound[id(to)][name].append(by)

    def _note(self, node: ast.AST, at: Place) -> None:
        if type(node) not in _NOTED:
            return
        scope = at.scopes[-1]
        if isinstance(node, DEFS):
            self._bind(scope, node.name)
            self._give(scope, node.name, Own(node.lineno, at, variable=False))
            if isinstance(node, ast.ClassDef):
                self.classes.setdefault(qualified(at, node.name), node)
                self.place[id(node)] = at
        if isinstance(node, FUNCTIONS):
            for p in params(node):
                self._bind(node, p.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            outer = tuple(s for s in at.scopes[:-1] if isinstance(s, FUNCTIONS)) if isinstance(node, ast.Nonlocal) else ()
            self._elsewhere[id(scope)].update(dict.fromkeys(node.names, outer or (self.tree,)))
        elif isinstance(node, ast.Import):
            for a in node.names:
                first = a.name.partition(".")[0]
                self._bind(scope, a.asname or first, Import(a.name if a.asname else first, None, at, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            for a in node.names:
                if a.name == "*":
                    self.stars.append(Import(module, "*", at, node.lineno))
                else:
                    self._bind(scope, a.asname or a.name, Import(module, a.name, at, node.lineno))
        elif isinstance(node, ast.AnnAssign) and node.value is None and not self.path.endswith(".pyi"):
            self._no_value.add(id(node.target))
        elif isinstance(node, ast.AugAssign):
            self._added_to.add(id(node.target))
        elif isinstance(node, ast.Name) and id(node) in self._added_to:
            if self._elsewhere[id(scope)].get(node.id, (scope,))[-1] is not self.tree:  # in a function it is that one's own
                self._bind(scope, node.id)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            self._bind(scope, node.id)
            if isinstance(node.ctx, ast.Store) and id(node) not in self._no_value:
                self._give(scope, node.id, Own(node.lineno, at, variable=True))
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            self._bind(scope, node.name)
            if not isinstance(node, ast.ExceptHandler):  # its name is gone behind it
                self._give(scope, node.name, Own(node.lineno, at, variable=True))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind(scope, node.rest)
            self._give(scope, node.rest, Own(node.lineno, at, variable=True))
        elif isinstance(node, ast.Call):
            self._calls.update({id(a): node for a in node.args if isinstance(a, ast.Constant)})

    def _bind(self, scope: ast.AST, name: str, by: Import | None = None) -> None:
        to = self._elsewhere[id(scope)].get(name, (scope,))
        if isinstance(to[-1], FUNCTIONS) and to != (scope,):
            self._later.append((to, name, by))
        else:
            self._bound[id(to[-1])][name].append(by)

    def _give(self, scope: ast.AST, name: str, own: Own) -> None:
        if self._elsewhere[id(scope)].get(name, (scope,))[-1] is self.tree:
            self.given[name].append(own)

    # -- names

    @property
    def nodes(self) -> list[tuple[ast.AST, Place]]:
        """Every node of the file, and where it stands."""
        return self._nodes

    def bound_in(self, scope: ast.AST) -> dict[str, Bindings]:
        """The names a scope binds itself."""
        return self._bound.get(id(scope), {})

    def binding(self, name: str, at: Place) -> tuple[Bindings, Place] | None:
        """What binds *name* where it is read, and the scope that does; None when nothing in the file's text does."""
        for i in range(len(at.scopes) - 1, -1, -1):
            if isinstance(at.scopes[i], ast.ClassDef) and i < len(at.scopes) - 1:
                continue
            found = self.bound_in(at.scopes[i]).get(name)
            if found:
                return found, Place(at.scopes[: i + 1])
        return None

    def variables_in(self, node: ast.AST | None, at: Place) -> set[str]:
        """The names in an expression that the file's top level sets, other than by an import."""
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} if node is not None else set()
        found = {name: self.binding(name, at) for name in names}
        return {n for n, by in found.items() if by is not None and by[1].scopes == (self.tree,) and None in by[0]}

    def origin(self, node: ast.AST | None, at: Place) -> str | None:
        """The full name of a library's or a builtin thing (``typing.Optional``, ``builtins.getattr``); None when the file
        does not say, or when it is reached by a relative import."""
        if isinstance(node, ast.Attribute):
            on = self.origin(node.value, at)
            return f"{on}.{node.attr}" if on else None
        if not isinstance(node, ast.Name):
            return None
        found = self.binding(node.id, at)
        if found is None:
            return f"builtins.{node.id}" if hasattr(builtins, node.id) and not self.stars else None
        by = found[0][0]
        if by is None or any(b != by for b in found[0]) or by.module.startswith("."):
            return None
        return by.module if by.name is None else f"{by.module}.{by.name}"

    @cached_property
    def defined(self) -> frozenset[str]:
        """The names that the file's top level gives a function, a class or a value that is no constant. ``price: object`` and
        ``except ValueError as price`` have the name, too, and nothing that can be called stands there."""
        out: set[str] = set()
        for node, at in self._nodes:
            if at.scopes != (self.tree,):
                continue
            if isinstance(node, DEFS):
                out.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and not isinstance(node.value, (ast.Constant, type(None))):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                out |= {n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name)}
        return frozenset(out)

    @cached_property
    def exports(self) -> list[ast.expr] | None:
        """The lists that ``__all__`` is put together from, in the file's top level; none when it has no ``__all__``, None when
        the name stands anywhere else, which can change it."""
        parts: list[ast.expr] = []
        read = 0
        for n in self.tree.body:
            match n:
                case (
                    ast.Assign(targets=[ast.Name("__all__")], value=said)
                    | ast.AnnAssign(target=ast.Name("__all__"), value=ast.expr() as said)
                ):
                    parts = [said]
                case ast.AugAssign(target=ast.Name("__all__"), op=ast.Add(), value=said):
                    parts.append(said)
                case ast.Expr(ast.Call(ast.Attribute(ast.Name("__all__"), "extend"), [said], [])):
                    parts.append(said)
                case ast.Expr(ast.Call(ast.Attribute(ast.Name("__all__"), "append"), [said], [])):
                    parts.append(ast.List([said]))
                case _:
                    continue
            read += 1
        named = sum(isinstance(n, ast.Name) and n.id == "__all__" for n in ast.walk(self.tree))
        return parts if named == read else None

    @cached_property
    def dynamic(self) -> bool:
        """It can have names its text does not show: a ``__getattr__`` of its own, or code that writes its namespace."""
        if "__getattr__" in self.bound_in(self.tree):
            return True
        for node, at in self._nodes:
            if isinstance(node, ast.Call):
                called = self.origin(node.func, at)
                if called in ("builtins.globals", "builtins.exec"):
                    return True
                if called in ("builtins.locals", "builtins.vars") and not node.args and len(at.scopes) == 1:
                    return True
        return False

    @cached_property
    def reaches_itself(self) -> bool:
        """It uses ``sys.modules`` in a way that can be about itself, so it can become another module as it runs: any use but by a key that
        is proven to be another module's, or in a question that has only yes or no for an answer."""
        others = {id(n.value) for n, at in self._nodes if isinstance(n, ast.Subscript) and self._is_of_another(n.slice, at)}
        others |= {id(n) for node, at in self._nodes for n in self._asked_only(node, at)}
        uses = ((n, at) for n, at in self._nodes if isinstance(n, (ast.Name, ast.Attribute)) and id(n) not in others)
        return any(self.origin(n, at) == "sys.modules" for n, at in uses)

    def _asked_only(self, node: ast.AST, at: Place) -> Iterator[ast.expr]:
        """What *node* only asks about, and hands to nobody: ``x`` of ``name in x``, ``x is None``, ``hasattr(x.get(name), "rate")``."""
        asked: list[ast.expr] = []
        match node:
            case ast.Compare(left=left, ops=ops, comparators=others) if all(
                isinstance(op, (ast.In, ast.NotIn, ast.Is, ast.IsNot)) for op in ops
            ):
                asked = [left, *others]
            case ast.Call(func=func, args=[first, _]) if self.origin(func, at) in ("builtins.hasattr", "builtins.isinstance"):
                asked = [first]
        for one in asked:
            match one:
                case ast.Subscript(value=held) | ast.Call(func=ast.Attribute(value=held, attr="get")):
                    yield held
                case _:
                    yield one

    def _is_of_another(self, key: ast.expr, at: Place) -> bool:
        """Whether *key* is proven to be another module's name: a text that ends otherwise, or its own name with more behind it."""
        match key:
            case ast.Constant(value=str(said)):
                return said.rpartition(".")[2] != self.path.removesuffix(".py").removesuffix("/__init__").rpartition("/")[2]
            case (
                ast.JoinedStr(values=[ast.FormattedValue(value=own, conversion=-1, format_spec=None), ast.Constant(), *_])
                | ast.BinOp(left=own, op=ast.Add(), right=ast.Constant(value=str()))
            ):
                return self.origin(own, at) == "builtins.__name__"
        return False

    def place_of(self, call: ast.Call) -> Place | None:
        """Where *call* stands, which can come from another parse of the same text."""
        found = self.call_at(call)
        return found[1] if found is not None else None

    def call_at(self, call: ast.Call) -> tuple[ast.Call, Place] | None:
        """The call and its place in this tree, given a call from any parse of the same text."""
        return self._calls_at.get(_span(call))

    @cached_property
    def _calls_at(self) -> dict[tuple[int, int, int | None, int | None], tuple[ast.Call, Place]]:
        return {_span(node): (node, at) for node, at in self._nodes if isinstance(node, ast.Call)}

    @cached_property
    def _definitions(self) -> Definitions:
        return Definitions(self.tree)

    @cached_property
    def _places(self) -> dict[ast.AST, Place]:
        return dict(self._nodes)

    def values_at(self, name: ast.Name) -> list[tuple[ast.AST | None, Place]]:
        """Which values can reach this read of a name, with the scope where each is evaluated."""
        at = self._places[name]
        return [(value, self._places.get(value, at) if value is not None else at) for value, *_ in self._definitions.of(name)]

    # -- the attributes of its classes

    def owner_of(self, name: str, at: Place) -> ast.ClassDef | None:
        """The class whose method has *name* as its first parameter there (``self``, whatever it is called)."""
        found = self.binding(name, at)
        if found is None or len(found[0]) != 1:
            return None
        *_, around, fn = (None, None, *found[1].scopes)
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not isinstance(around, ast.ClassDef):
            return None
        first = params(fn)[0]
        if first.arg != name or first in (fn.args.vararg, fn.args.kwarg) or self.decorated(fn, "builtins.staticmethod", found[1]):
            return None
        return around

    def decorated(self, fn: ast.FunctionDef | ast.AsyncFunctionDef, by: str, inside: Place) -> bool:
        outside = Place(inside.scopes[:-1])
        return any(self.origin(d, outside) == by for d in fn.decorator_list)

    @cached_property
    def own(self) -> dict[int, OwnAttributes]:
        out: defaultdict[int, OwnAttributes] = defaultdict(OwnAttributes)
        for node, at in self._nodes:
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                cls = self.owner_of(node.value.id, at) if isinstance(node.ctx, ast.Store) or node.attr == "__dict__" else None
                if cls is not None:
                    out[id(cls)].set.add(node.attr)
                    out[id(cls)].sets_any |= node.attr == "__dict__"
            elif isinstance(node, ast.Call) and len(node.args) > 1 and isinstance(node.args[0], ast.Name):
                called = self.origin(node.func, at)
                cls = self.owner_of(node.args[0].id, at) if called in ("builtins.setattr", "builtins.getattr") else None
                if cls is None:
                    continue
                if isinstance(node.args[1], ast.Constant):
                    if called == "builtins.setattr":
                        out[id(cls)].set.add(str(node.args[1].value))
                elif called == "builtins.setattr":
                    out[id(cls)].sets_any = True
                else:
                    out[id(cls)].reads_any = True
        return dict(out)

    def given_to_itself(self, cls: ast.ClassDef, name: str) -> list[tuple[ast.expr | None, Place]] | None:
        """What the methods of a class give the field *name* of their own object, ``self.name = value``, and where; None where one sets it in another
        way: in a loop, as a part of something, ``self.name += 1``, ``setattr(self, "name", value)``."""
        values, places = [], 0
        for node, at in self._nodes:
            if self._is_own(node, name, cls, at) and not isinstance(node.ctx, ast.Load):
                places += 1
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                values += [(node.value, at) for target in targets if self._is_own(target, name, cls, at)]
            elif isinstance(node, ast.Call) and _names(node, 1, name) and self.origin(node.func, at) == "builtins.setattr":
                return None
        return values if len(values) == places else None

    def _is_own(self, node: ast.AST, name: str, cls: ast.ClassDef, at: Place) -> TypeGuard[ast.Attribute]:
        on = node.value if isinstance(node, ast.Attribute) and node.attr == name else None
        return isinstance(on, ast.Name) and self.owner_of(on.id, at) is cls

    def set_from_outside(self, name: str) -> Iterator[tuple[ast.expr, Place]]:
        """What the file sets *name* on (``rule.name = f``), other than a method's own object."""
        for node, at in self._nodes:
            on = None
            if isinstance(node, ast.Attribute) and node.attr == name and isinstance(node.ctx, ast.Store) and id(node) not in self._added_to:
                on = node.value
            elif isinstance(node, ast.Call) and _names(node, 1, name) and self.origin(node.func, at) == "builtins.setattr":
                on = node.args[0]
            if on is not None and not (isinstance(on, ast.Name) and self.owner_of(on.id, at) is not None):
                yield on, at

    @cached_property
    def _tested(self) -> dict[tuple[int, str], list[tuple[ast.expr, Place]]]:
        """(scope, variable) -> the classes that the scope asks whether the variable is of: ``isinstance``, ``case C()``."""
        out: defaultdict[tuple[int, str], list[tuple[ast.expr, Place]]] = defaultdict(list)
        for node, at in self._nodes:
            on, classes = None, []
            if isinstance(node, ast.Call) and len(node.args) == 2 and self.origin(node.func, at) == "builtins.isinstance":
                on, classes = node.args[0], node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]]
            elif isinstance(node, ast.Match):
                on = node.subject
                classes = [p.cls for case in node.cases for p in ast.walk(case.pattern) if isinstance(p, ast.MatchClass)]
            if isinstance(on, ast.Name):
                out[id(at.scopes[-1]), on.id] += [(c, at) for c in classes]
        return dict(out)

    def tested(self, name: str, at: Place) -> list[tuple[ast.expr, Place]]:
        return [found for scope in at.scopes for found in self._tested.get((id(scope), name), ())]

    def calls(self) -> Iterator[tuple[ast.Call, Place]]:
        for node, at in self._nodes:
            if isinstance(node, ast.Call):
                yield node, at

    # -- uses

    @cached_property
    def _asked(self) -> set[tuple[int, str]]:
        """(function, name) for each ``hasattr(x, "name")``."""
        return {
            (id(at.function), str(node.args[1].value))
            for node, at in self._nodes
            if isinstance(node, ast.Call)
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and self.origin(node.func, at) == "builtins.hasattr"
        }

    @cached_property
    def _can_refer(self) -> list[tuple[ast.AST, Place]]:
        return [(node, at) for node, at in self._nodes if type(node) in _REFERS]

    @cached_property
    def _brought(self) -> set[str]:
        """The names that an import of the file takes from a module, whatever they are called here."""
        return {a.name for node, _ in self._can_refer if isinstance(node, ast.ImportFrom) for a in node.names}

    def references(self, name: str) -> Iterator[Ref]:
        for node, at in self._can_refer:
            ref = self._reference(node, at, name)
            if ref is not None:
                yield replace(ref, optional=True) if (id(at.function), name) in self._asked else ref

    def in_quotes(self, name: str) -> set[int]:
        """The lines on which a type in quotes or ``__all__`` has this *name*."""
        word, out = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)"), set[int]()
        for node, at in self._nodes:
            todo: list[ast.AST | None] = [
                getattr(node, "annotation", None),
                getattr(node, "returns", None),
                *(a.annotation for a in params(node)),
            ]
            if isinstance(node, ast.Call) and node.args and self.origin(node.func, at) == "typing.cast":
                todo.append(node.args[0])
            elif isinstance(node, (ast.Assign, ast.AugAssign)) and "__all__" in map(
                ast.unparse, getattr(node, "targets", [getattr(node, "target", node)])
            ):
                todo.append(node.value)
            while todo:
                part = todo.pop()
                if part is None or (isinstance(part, ast.Subscript) and ast.unparse(part.value).endswith("Literal")):
                    continue
                if isinstance(part, ast.Constant) and isinstance(part.value, str) and word.search(part.value):
                    out.add(part.lineno)
                todo += ast.iter_child_nodes(part)
        return out

    def given_by_an_import(self, name: str) -> list[int]:
        """The lines on which an import gives something else this *name* (``import price as name``): no use of it."""
        imports = [node for node, _ in self._nodes if isinstance(node, (ast.Import, ast.ImportFrom))]
        return [a.lineno for node in imports for a in node.names if a.asname == name != a.name]

    def said_otherwise(self, name: str) -> set[int]:
        """The lines that have the *name* where the look-up does not look: in a text (``methodcaller("total")``), and in a pattern that takes
        a member of an object (``case Cart(total=t)``)."""
        word = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
        out: set[int] = set()
        for node, _ in self._nodes:
            match node:
                case ast.Constant(value=str(text)) if word.search(text):
                    out |= set(range(node.lineno, (node.end_lineno or node.lineno) + 1))
                case ast.MatchClass(kwd_attrs=names, kwd_patterns=patterns):
                    out |= {pattern.lineno for said, pattern in zip(names, patterns, strict=True) if said == name}
        return out

    def _reference(self, node: ast.AST, at: Place, name: str) -> Ref | None:
        if isinstance(node, ast.ImportFrom):
            hit = next((a for a in node.names if a.name == name), None)
            return Ref(hit.lineno, at, imported=Import("." * node.level + (node.module or ""), name, at)) if hit else None
        if isinstance(node, ast.Name) and (isinstance(node.ctx, ast.Load) or id(node) in self._added_to):
            found = self.binding(node.id, at) if node.id != name and name in self._brought else None
            if node.id == name or (found is not None and any(b is not None and b.name == name for b in found[0])):
                return Ref(node.lineno, at, bare=node.id, first=at.scopes == (self.tree,) and not bound_before(self.tree, node))
        elif isinstance(node, ast.Attribute) and node.attr == name and (not isinstance(node.ctx, ast.Store) or id(node) in self._added_to):
            return Ref(node.end_lineno or node.lineno, at, on=node.value)
        elif isinstance(node, ast.Call) and _names(node, 1, name):
            called = self.origin(node.func, at)
            if called not in ("builtins.setattr", "builtins.hasattr"):
                sure = (called == "builtins.getattr" and len(node.args) == 2) or (
                    called == "unittest.mock.patch.object" and not _creates(node)
                )
                return Ref(node.lineno, at, on=node.args[0], optional=not sure)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _DOTTED.fullmatch(node.value):
            parts = node.value.split(".")
            if name in parts[1:]:
                call = self._calls.get(id(node))
                sure = (
                    call is not None and node is call.args[0] and self.origin(call.func, at) == "unittest.mock.patch" and not _creates(call)
                )
                return Ref(node.lineno, at, path=".".join(parts[: parts.index(name, 1)]), optional=not sure)
        return None


def _span(node: ast.expr) -> tuple[int, int, int | None, int | None]:
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


def qualified(at: Place, name: str) -> str:
    return ".".join([*(s.name for s in at.scopes if isinstance(s, DEFS)), name])


def params(fn: ast.AST) -> list[ast.arg]:
    if not isinstance(fn, FUNCTIONS):
        return []
    a = fn.args
    return [*a.posonlyargs, *a.args, *a.kwonlyargs, *(x for x in (a.vararg, a.kwarg) if x)]


def default_class_call(binds: Callable[[str], bool], *, known_bases: bool, default_metaclass: bool) -> bool:
    """Whether this class contributes only ordinary construction to its lookup order.

    The caller must prove the metaclass and check the same predicate for each resolved project base.
    An unread binding or base cannot establish what calling the class returns.
    """
    return known_bases and default_metaclass and not (binds("__new__") or binds("__call__"))


def own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Every node in the body of *scope* outside the defs, classes and lambdas in it."""
    body = getattr(scope, "body", None)
    todo: list[ast.AST] = list(body) if isinstance(body, list) else []
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (*DEFS, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))


def bound_before(body: ast.ClassDef | ast.Module, read: ast.Name) -> bool:
    """A statement of the *body* that ends before the name is *read* gives it something: ``Slot = Slot`` reads the one outside."""
    start = (read.lineno, read.col_offset)
    for node in own_nodes(body):
        if not isinstance(node, ast.stmt) or (node.end_lineno or 0, node.end_col_offset or 0) > start:
            continue
        given = (
            {node.name}
            if isinstance(node, DEFS)
            else {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        )
        given |= {a.asname or a.name.partition(".")[0] for a in getattr(node, "names", ()) if isinstance(a, ast.alias)}
        if read.id in given and not (isinstance(node, ast.AnnAssign) and node.value is None):
            return True
    return False


def _names(call: ast.Call, i: int, name: str) -> bool:
    """The call's argument *i* is the string *name*."""
    arg = call.args[i] if len(call.args) > i else None
    return isinstance(arg, ast.Constant) and arg.value == name


def _creates(call: ast.Call) -> bool:
    """``patch(..., create=True)`` accepts a name that is not there."""
    return any(k.arg in ("create", None) for k in call.keywords)


def defers_annotations(tree: ast.Module) -> bool:
    """Whether the module has ``from __future__ import annotations``: its annotations are then never run."""
    return any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names) for n in tree.body
    )


def _children(node: ast.AST, at: Place, lazy: bool) -> Iterator[tuple[ast.AST, Place]]:
    for name, value in ast.iter_fields(node):
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, ast.AST):
                yield child, _placed(node, name, child, at, lazy)


def _placed(node: ast.AST, part: str, child: ast.AST, at: Place, lazy: bool) -> Place:
    """The place of a *child* that is the *part* of *node*."""
    if type(node) not in _PLACES and part not in ("annotation", "returns"):
        return at
    if part in ("annotation", "returns") and (lazy or (isinstance(node, ast.AnnAssign) and isinstance(at.scopes[-1], FUNCTIONS))):
        at = replace(at, unread=True)  # of a function's own variables Python reads none, in any version
    if isinstance(node, (*DEFS, ast.Lambda)):
        owners = (*at.owners, node.lineno) if isinstance(node, DEFS) else at.owners
        if part != "body":
            return replace(at, owners=owners)
        return Place((*at.scopes, node), owners, at.guards if isinstance(node, ast.ClassDef) else ())
    if isinstance(node, _COMPREHENSIONS):
        return replace(at, scopes=(*at.scopes, node))
    if isinstance(node, ast.comprehension) and part == "iter" and node is at.scopes[-1].generators[0]:  # type: ignore[attr-defined]
        return replace(at, scopes=at.scopes[:-1])
    if isinstance(node, ast.NamedExpr) and part == "target":
        outer = len(at.scopes)
        while isinstance(at.scopes[outer - 1], _COMPREHENSIONS):
            outer -= 1
        return replace(at, scopes=at.scopes[:outer])
    if isinstance(node, ast.If) and part == "orelse":
        return replace(at, guards=(*at.guards, Else(node)))
    guards = isinstance(node, (ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.If, ast.ExceptHandler))
    return replace(at, guards=(*at.guards, node)) if guards and part == "body" else at
