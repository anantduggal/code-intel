"""What stands under the name of a class with decorators: the class, or what one of them puts in its place.

``@register`` that ends in ``return cls`` leaves the class there; ``@once`` that ends in ``return cls()``, an object of it. The
decorator's code is read for that. A library's gives back what it was given: its code is not here.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol, TypeAlias

from code_intel.review.listed import DEFS
from code_intel.review.py_names import Module, Place, own_nodes, params


class Stands(Enum):
    CLASS = "class"
    OBJECT = "object"


class _Other(Enum):
    LIBRARY = "library"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Home:
    """Where a name is bound: in the innermost scope of ``inside``. ``on_object``: the name is a method, read from an object."""

    module: Module
    name: str
    inside: Place
    on_object: bool = False


@dataclass(frozen=True)
class _Function:
    module: Module
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
    outside: Place
    known: _Known = field(compare=False)
    first: tuple[_Values, ...] = ()  # arguments it has already: a method's object, what ``partial`` was given
    named: Mapping[str, _Values] = field(default_factory=dict, compare=False)


_Value: TypeAlias = Stands | _Other | _Function
#: Everything an expression can be. A constant is nothing: no method is taken from it.
_Values: TypeAlias = frozenset[_Value]
#: The parameters of the functions that are being called, by the function and the name.
_Known: TypeAlias = Mapping[tuple[int, str], _Values]

_Definition: TypeAlias = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef

_NOTHING: _Values = frozenset()
_LIBRARY: _Values = frozenset({_Other.LIBRARY})
_UNKNOWN: _Values = frozenset({_Other.UNKNOWN})
_Giver: TypeAlias = _Definition | ast.Assign | ast.AnnAssign
_PARTIAL = "functools.partial"


#: How much is read for one class: functions that call each other, and expressions. What needs more stays unknown.
_DEEP, _STEPS = 50, 1000


class Names(Protocol):
    def is_library(self, module: Module, node: ast.expr, at: Place) -> bool: ...

    def home_of(self, module: Module, node: ast.expr, at: Place) -> Home | None:
        """Where the repository binds what a name or an attribute reads."""
        ...


@dataclass
class Decorators:
    names: Names
    _open: set[object] = field(default_factory=set)  # what is being read: a circle adds nothing
    _givers: dict[int, dict[str, list[_Giver]]] = field(default_factory=dict)  # by the scope's id
    _steps: int = 0

    def stands(self, module: Module, node: ast.ClassDef, at: Place) -> Stands | None:
        """None when the code does not say, or can leave either there."""
        self._steps = 0
        held = {v for v in self._under(module, node, at, frozenset({Stands.CLASS}), {}) if not isinstance(v, _Function)}
        only = held.pop() if len(held) == 1 else None
        return only if isinstance(only, Stands) else None

    def _under(self, module: Module, node: _Definition, at: Place, value: _Values, known: _Known) -> _Values:
        """What the decorators of a definition make of its *value*."""
        for d in reversed(node.decorator_list):
            if module.origin(d, at) not in ("builtins.classmethod", "builtins.staticmethod"):
                value = self._called(self._callee(module, d, at, known), [value], {})
        return value

    def _value(self, module: Module, node: ast.expr, at: Place, known: _Known) -> _Values:
        def of(*nodes: ast.expr) -> _Values:
            return _NOTHING.union(*(self._value(module, n, at, known) for n in nodes))

        self._steps += 1
        if self._steps > _STEPS or len(self._open) > _DEEP:
            return _UNKNOWN
        if isinstance(node, ast.Constant):
            return _NOTHING
        if isinstance(node, ast.IfExp):
            return of(node.body, node.orelse)
        if isinstance(node, ast.BoolOp):
            return of(*node.values)
        if isinstance(node, ast.Tuple):
            return of(*node.elts)
        if isinstance(node, ast.NamedExpr):
            return of(node.value)
        if isinstance(node, ast.Lambda):
            return frozenset({_Function(module, node, at, known)})
        if isinstance(node, ast.Call):
            named = {k.arg or "": of(k.value) for k in node.keywords}
            if module.origin(node.func, at) == _PARTIAL and node.args:
                whole, *first = map(of, node.args)
                fill = (replace(f, first=(*f.first, *first), named={**f.named, **named}) if isinstance(f, _Function) else f for f in whole)
                return frozenset(fill)
            return self._called(self._callee(module, node.func, at, known), [of(a) for a in node.args], named)
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return _UNKNOWN
        home = self.names.home_of(module, node, at)
        if home is not None:
            return self._held(home, known)
        return _LIBRARY if self.names.is_library(module, node, at) else _UNKNOWN

    def _callee(self, module: Module, node: ast.expr, at: Place, known: _Known) -> _Values:
        """What is called. ``wraps(cls)`` and ``dataclass(frozen=True)`` give a function of the library, not what they were given."""
        if isinstance(node, ast.Call) and module.origin(node.func, at) != _PARTIAL:
            if self._callee(module, node.func, at, known) == _LIBRARY:
                return _LIBRARY
        method = self.names.home_of(module, ast.Attribute(node, "__call__", ast.Load()), at)
        return self._held(method, known) if method is not None and method.on_object else self._value(module, node, at, known)

    def _held(self, home: Home, known: _Known) -> _Values:
        """What a name holds: all that its scope binds it to."""
        module, name, inside = home.module, home.name, home.inside
        scope = inside.scopes[-1]
        key = (id(scope), name)
        if key in self._open:  # ``cls = dataclass(cls)``: what it was before
            return known.get(key, _NOTHING)
        self._open.add(key)
        try:
            out: set[_Value] = set()
            seen = 0
            if any(p.arg == name for p in params(scope)):
                out |= known.get(key, _UNKNOWN)
                seen += 1
            for node in self._givers_of(scope).get(name, []):
                seen += 1
                if isinstance(node, DEFS):
                    out |= self._defined(home, node, known)
                elif node.value is not None:
                    out |= self._value(module, node.value, inside, known)
            return frozenset(out) if seen == len(module.bound_in(scope).get(name, [])) else frozenset(out) | _UNKNOWN
        finally:
            self._open.discard(key)

    def _givers_of(self, scope: ast.AST) -> dict[str, list[_Giver]]:
        """The definitions and assignments of a scope by the names that they give, read once: each mention of a name asks for them."""
        if id(scope) not in self._givers:
            found: defaultdict[str, list[_Giver]] = defaultdict(list)
            for node in own_nodes(scope):
                if isinstance(node, DEFS):
                    found[node.name].append(node)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        if isinstance(target, ast.Name):
                            found[target.id].append(node)
            self._givers[id(scope)] = found
        return self._givers[id(scope)]

    def _defined(self, home: Home, node: _Definition, known: _Known) -> _Values:
        module, at = home.module, home.inside
        if isinstance(node, ast.ClassDef):
            bases = _NOTHING.union(*(self._value(module, b, at, known) for b in node.bases))
            return self._under(module, node, at, frozenset({Stands.CLASS}) if Stands.CLASS in bases else _UNKNOWN, known)
        by = {module.origin(d, at) for d in node.decorator_list}
        if "typing.overload" in by:
            return _NOTHING
        method = "builtins.classmethod" in by or (home.on_object and "builtins.staticmethod" not in by)
        return self._under(module, node, at, frozenset({_Function(module, node, at, known, (_UNKNOWN,) if method else ())}), known)

    def _called(self, functions: _Values, args: Sequence[_Values], named: Mapping[str, _Values]) -> _Values:
        out: set[_Value] = set()
        for f in functions:
            if isinstance(f, _Function):
                out |= self._returned(f, [*f.first, *args], {**f.named, **named})
            elif f is _Other.LIBRARY:
                out |= {v for v in _NOTHING.union(*args, *named.values()) if not isinstance(v, _Other)} or _LIBRARY
            else:
                out |= {Stands.OBJECT} if f is Stands.CLASS else _UNKNOWN
        return frozenset(out)

    def _returned(self, f: _Function, args: Sequence[_Values], named: Mapping[str, _Values]) -> _Values:
        if isinstance(f.node, ast.AsyncFunctionDef):
            return _UNKNOWN
        if f.node in self._open:
            return _NOTHING
        self._open.add(f.node)
        try:
            a = f.node.args
            by_place = [*a.posonlyargs, *a.args]
            unset = [*zip(reversed(by_place), reversed(a.defaults), strict=False), *zip(a.kwonlyargs, a.kw_defaults, strict=True)]
            got = {p.arg: self._value(f.module, d, f.outside, f.known) for p, d in unset if d is not None}
            got |= {p.arg: v for p, v in zip(by_place, args, strict=False)} | dict(named)
            known = {**f.known, **{(id(f.node), p.arg): got.get(p.arg, _UNKNOWN) for p in params(f.node)}}
            at = Place((*f.outside.scopes, f.node))
            if isinstance(f.node, ast.Lambda):
                return self._value(f.module, f.node.body, at, known)
            gives = [n.value for n in own_nodes(f.node) if isinstance(n, ast.Return) and n.value is not None]
            return _NOTHING.union(*(self._value(f.module, g, at, known) for g in gives))
        finally:
            self._open.discard(f.node)
