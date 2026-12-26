"""Where the name of a helper that a function had inside surely stands for something else now: a variable, an import, a parameter.

Nobody but the function around it can name such a helper, so its uses are all in there. A use has found something else where the name is
bound on every way to it, whatever binds it. For a use inside a further function these are the ways to each place that calls that one or
hands it on. Where one way has nothing, or what is called is known to be no function (a number, a module), nothing is said here.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from code_intel.review.listed import DEFS
from code_intel.review.py_names import FUNCTIONS, Import, Module, Place, own_nodes, params, qualified

_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NO_FUNCTIONS = (ast.Constant, ast.JoinedStr, ast.List, ast.Dict, ast.Set, ast.Tuple, *_COMPREHENSIONS)


def lines_bound_again(module: Module, around: str, name: str, no_function: Callable[[Import, str], bool]) -> set[int]:
    """The lines of the function *around* (its qualified name), and those that bind the *name*, when each use of it that is left has found
    something else. One that has not keeps them all: it can stand where no link of the graph leads, as in a default. *no_function*: whether
    what an import names, or an attribute of it, is known to be none."""
    functions = [n for n, at in module.nodes if isinstance(n, FUNCTIONS) and qualified(at, getattr(n, "name", "")) == around]
    if len(functions) != 1:
        return set()
    [function] = functions
    ways = _Ways(module, no_function)
    called = {id(n.func) for n, _ in module.nodes if isinstance(n, ast.Call)}
    lines = _lines(function)
    for node, at in module.nodes:
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load) and function in at.scopes:
            if not ways.lead_to(node, at) or (id(node) in called and ways.is_no_function(node, at)):
                return set()
            lines |= {line for statement in ways.binding(name, at) for line in _lines(statement)}
    texts = (n for n, _ in module.nodes if isinstance(n, ast.Constant) and isinstance(n.value, str) and name in n.value)
    return lines - {line for text in texts for line in _lines(text)}  # a text can name it, too


_CONDITIONS = (ast.If, ast.While, ast.IfExp, ast.Assert, ast.BoolOp, ast.Match, ast.Try, ast.TryStar)
_ENDS = (ast.Return, ast.Raise, ast.Break, ast.Continue)


def can_be_none(function: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    """Whether the *name* is a parameter that has nothing where nobody gives it: with ``None`` for its default, or without one."""
    given = _defaults(function.args).get(name)
    plain = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    return any(p.arg == name for p in plain) and (given is None or (isinstance(given, ast.Constant) and given.value is None))


def given_for_none(scope: ast.AST, statement: ast.Assign | ast.AnnAssign, name: str) -> ast.expr | None:
    """What a statement gives the *name* where it has nothing: of ``name = name or value``, and of ``if name is None: name = value`` with nothing else in it. In
    no other form, and not where the statement hangs on something more."""
    around = [
        n for n in own_nodes(scope) if isinstance(n, (*_CONDITIONS, ast.For, ast.AsyncFor)) and any(one is statement for one in ast.walk(n))
    ]
    match around, statement.value:
        case [], ast.BoolOp(op=ast.Or(), values=[ast.Name(id=asked), value]) if asked == name:
            return value
        case (
            [
                ast.If(
                    test=ast.Compare(left=ast.Name(id=asked), ops=[ast.Is()], comparators=[ast.Constant(value=None)]), body=[_], orelse=[]
                )
            ],
            value,
        ) if asked == name:
            return value
    return None


def comes_straight(given: ast.stmt, use: ast.AST, scope: ast.AST) -> bool:
    """Whether the *use* stands behind the statement *given*, and no other condition and no early end above it or around it: one can know what was given, also by a
    function that it calls."""
    nodes, place = list(own_nodes(scope)), (getattr(use, "lineno", 0), getattr(use, "col_offset", 0))
    own = {id(n) for n in ast.walk(given)} | {id(n) for n in nodes if isinstance(n, ast.If) and any(one is given for one in n.body)}
    asked = any(isinstance(n, _CONDITIONS) and id(n) not in own and (n.lineno, n.col_offset) <= place for n in nodes)
    ended = any(isinstance(n, _ENDS) and _end(n) <= place for n in nodes)
    return _end(given) <= place and not asked and not ended


@dataclass
class _Ways:
    module: Module
    no_function: Callable[[Import, str], bool]
    _flows: dict[tuple[int, str], _Flow] = field(default_factory=dict)

    def lead_to(self, use: ast.Name, at: Place) -> bool:
        """Whether the name has something on every way to its *use*."""
        found = self.module.binding(use.id, at)
        if found is None:
            return not self.module.stars and hasattr(builtins, use.id)
        scope = found[1].scopes[-1]
        if isinstance(scope, (ast.Lambda, *_COMPREHENSIONS)):
            return True  # its parameter, or its variable
        return self._bound_at(self.flow(scope, use.id), use, at, frozenset())

    def flow(self, scope: ast.AST, name: str) -> _Flow:
        if (id(scope), name) not in self._flows:
            flow = self._flows[id(scope), name] = _Flow(scope, name)
            flow.fails = {id(s) for s in self._binding(scope, name) if not self._can_run(s, scope, name)}
            withs = ((n, at) for n, at in self.module.nodes if isinstance(n, (ast.With, ast.AsyncWith)))
            flow.goes_on = {id(n) for n, at in withs for i in n.items if self._origin_of_call(i.context_expr, at) == "contextlib.suppress"}
            flow.end = flow.after(getattr(scope, "body", []), any(p.arg == name for p in params(scope)))
        return self._flows[id(scope), name]

    def _can_run(self, statement: ast.AST, scope: ast.AST, name: str) -> bool:
        """``text = make`` above ``make = ...`` in the same function fails."""
        lines = _lines(statement) if isinstance(statement, (ast.Assign, ast.AnnAssign)) else set()
        own = self.module.bound_in(scope)
        read = [n for n, at in self.module.nodes if isinstance(n, ast.Name) and at.scopes[-1] is scope and n.lineno in lines]
        return all(self.flow(scope, n.id).at(n) for n in read if isinstance(n.ctx, ast.Load) and n.id in own and n.id != name)

    def _bound_at(self, flow: _Flow, node: ast.AST, at: Place, seen: frozenset[int]) -> bool:
        """Whether the name of the *flow* is bound when the *node* runs."""
        inside = [s for s in at.scopes[at.scopes.index(flow.scope) + 1 :] if not isinstance(s, _COMPREHENSIONS)]
        if not any(isinstance(s, FUNCTIONS) for s in inside):
            return flow.at(node)
        holder = inside[0]  # it runs when this is called
        if id(holder) in seen:
            return True
        seen |= {id(holder)}
        name = holder.name if isinstance(holder, DEFS) else self._held_by(holder)
        if name is None or getattr(holder, "decorator_list", None):
            return flow.at(holder)
        if isinstance(flow.scope, ast.Module) and not flow.end:
            return False  # others call it when the file has run
        uses = [(n, p) for n, p in self.module.nodes if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)]
        return all(self._bound_at(flow, n, p, seen) for n, p in uses if flow.scope in p.scopes)

    def _origin_of_call(self, node: ast.expr, at: Place) -> str | None:
        return self.module.origin(node.func, at) if isinstance(node, ast.Call) else None

    def _held_by(self, function: ast.AST) -> str | None:
        """The variable that ``text = lambda n: ...`` gives it to."""
        for node, _ in self.module.nodes:
            match node:
                case ast.Assign(targets=[ast.Name(id=name)], value=value) if value is function:
                    return name
        return None

    def binding(self, name: str, at: Place) -> list[ast.AST]:
        found = self.module.binding(name, at)
        return self._binding(found[1].scopes[-1], name) if found is not None else []

    def _binding(self, scope: ast.AST, name: str) -> list[ast.AST]:
        """The parameter and the statements that give the *name* something in its *scope*."""
        given = [n for n, at in self.module.nodes if at.scopes[-1] is scope and isinstance(n, ast.stmt) and name in _given(n)]
        return [*(p for p in params(scope) if p.arg == name), *given]

    def is_no_function(self, value: ast.AST | None, at: Place, seen: frozenset[str] = frozenset()) -> bool:
        """Whether a value, or one of those that a name can have, is known to be nothing that can be called."""
        match value:
            case ast.Name(id=name) if name not in seen:
                found = self.module.binding(name, at)
                if found is None:
                    return not self.module.stars and hasattr(builtins, name) and not callable(getattr(builtins, name))
                if any(by is not None and self.no_function(by, "") for by in found[0]):
                    return True
                return any(self.is_no_function(given, found[1], seen | {name}) for given in self.binding(name, at))
            case ast.Attribute(value=ast.Name(id=on), attr=name) if (found := self.module.binding(on, at)) and (by := found[0][0]):
                return self.no_function(by, name)
            case ast.Assign(targets=[ast.Name()], value=held) | ast.AnnAssign(value=held):
                return self.is_no_function(held, at, seen)
            case ast.arg(arg=name, annotation=said):
                function = at.scopes[-1]
                assert isinstance(function, FUNCTIONS)
                outside = Place(at.scopes[:-1])
                kind = getattr(builtins, (self.module.origin(said, outside) or "").removeprefix("builtins."), None)
                of_a_kind = isinstance(kind, type) and kind is not object and not any("__call__" in vars(c) for c in kind.__mro__)
                many = value in (function.args.vararg, function.args.kwarg)
                return many or of_a_kind or self.is_no_function(_defaults(function.args).get(name), outside, seen)
        return isinstance(value, _NO_FUNCTIONS)


@dataclass
class _Flow:
    """On which statements of a *scope* a name surely has something. A way that ends (``return``, ``raise``) counts as one that has."""

    scope: ast.AST
    name: str
    before: dict[ast.stmt, bool] = field(default_factory=dict)
    fails: set[int] = field(default_factory=set)  # the statements that give the name something and cannot run
    goes_on: set[int] = field(default_factory=set)  # each ``with`` that can end anywhere in its body, and goes on behind it
    end: bool = False

    def at(self, node: ast.AST) -> bool:
        place = getattr(node, "lineno", 0), getattr(node, "col_offset", 0)
        around = [s for s in self.before if _start(s) <= place < _end(s)]
        return bool(around) and self.before[max(around, key=_start)]

    def after(self, body: list[ast.stmt], bound: bool) -> bool:
        for s in body:
            self.before[s] = self.before.get(s, True) and bound
            given = self.name in _given(s) and id(s) not in self.fails
            match s:
                case ast.Return() | ast.Raise() | ast.Continue() | ast.Break():
                    return True
                case ast.If(body=then, orelse=other):
                    bound = bound or given
                    bound = all([self.after(then, bound), self.after(other, bound)])
                case ast.For(body=each, orelse=other) | ast.AsyncFor(body=each, orelse=other) | ast.While(body=each, orelse=other):
                    once = self.after(each, bound or given)
                    self.after(each, given or (bound and once))
                    bound = self.after(other, bound and once)
                case ast.With(body=inner) | ast.AsyncWith(body=inner):
                    bound = self.after(inner, bound or given) and (bound or given or id(s) not in self.goes_on)
                case (
                    ast.Try(body=tried, handlers=handlers, orelse=other, finalbody=last)
                    | ast.TryStar(body=tried, handlers=handlers, orelse=other, finalbody=last)
                ):
                    whole = self.after(tried, bound)
                    ends = [self.after(other, whole)]
                    for h in handlers:
                        end = self.after(h.body, (bound and whole) or h.name == self.name)
                        ends.append(end and h.name != self.name)  # it is taken away at the end
                    self.after(last, bound and whole)
                    bound = self.after(last, all(ends))
                case ast.Match(cases=cases):
                    ends = [self.after(c.body, bound or self.name in _names(c.pattern)) for c in cases]
                    whole = any(isinstance(c.pattern, ast.MatchAs) and c.pattern.pattern is None and c.guard is None for c in cases)
                    bound = all(ends) and (bound or whole)
                case ast.Delete(targets=gone) if self.name in {n.id for n in gone if isinstance(n, ast.Name)}:
                    bound = False
                case _:
                    bound = bound or given
        return bound


def _given(s: ast.AST) -> set[str]:
    """The names that a statement itself gives something, and not a statement in it."""
    match s:
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return {name}
        case ast.Import(names=names) | ast.ImportFrom(names=names):
            return {a.asname or a.name.partition(".")[0] for a in names}
        case ast.Assign(targets=targets):
            return {name for target in targets for name in _names(target)}
        case ast.AnnAssign(target=target, value=ast.expr()) | ast.For(target=target) | ast.AsyncFor(target=target):
            return _names(target)
        case ast.With(items=items) | ast.AsyncWith(items=items):
            return {name for item in items if item.optional_vars is not None for name in _names(item.optional_vars)}
        case (
            ast.If(test=ast.NamedExpr(target=target))
            | ast.While(test=ast.NamedExpr(target=target))
            | ast.Expr(value=ast.NamedExpr(target=target))
        ):
            return _names(target)
    return set()


def _names(target: ast.AST) -> set[str]:
    return set(_each_name(target))


def _each_name(target: ast.AST) -> Iterator[str]:
    for n in ast.walk(target):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            yield n.id
        elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            yield n.name


def _defaults(a: ast.arguments) -> dict[str, ast.expr]:
    """The value that each parameter has when nobody gives one."""
    placed = [*a.posonlyargs, *a.args]
    last = placed[len(placed) - len(a.defaults) :]
    return {p.arg: d for p, d in [*zip(last, a.defaults, strict=True), *zip(a.kwonlyargs, a.kw_defaults, strict=True)] if d is not None}


def _start(s: ast.stmt) -> tuple[int, int]:
    return min((n.lineno, n.col_offset) for n in [s, *getattr(s, "decorator_list", [])])


def _end(node: ast.AST) -> tuple[int, int]:
    return getattr(node, "end_lineno", None) or 0, getattr(node, "end_col_offset", None) or 0


def _lines(node: ast.AST) -> set[int]:
    return set(range(getattr(node, "lineno", 0), _end(node)[0] + 1))
