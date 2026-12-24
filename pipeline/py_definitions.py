"""What a name of a Python file can hold at the place where it is read, as far as the text says.

``tool = load(a)`` and further down ``tool = load(b)``: a use between the two has the first, one below them the second, and one after an
``if`` that sets it again may have either. A function that reads a name of the file has what the file leaves in it. Scopes are Python's own
(docs.python.org, "Execution model"): a parameter hides a name of the file, and what stands in a class is seen by its body only.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import NamedTuple

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
_FUNCTIONS = (*_DEFS, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_BRANCHES = ("body", "orelse", "handlers", "cases")
_COMPOUND = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.Match, ast.match_case, ast.ExceptHandler)
_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_LAST = (1 << 60, 0)  # a line below all others
Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


class Place(NamedTuple):
    """Where a node stands: its scope (the file, a function, a class or a comprehension), the branches in it that may not run, and the
    loops, each from the outside in."""

    scope: ast.AST | None
    branches: tuple[tuple[ast.AST, str], ...] = ()
    loops: tuple[ast.AST, ...] = ()


class Definition(NamedTuple):
    """One place that gives a name something. ``value``: the expression, or the function, class, parameter or import itself; None for what
    the text does not show, as of a loop."""

    value: ast.AST | None
    end: tuple[int, int]
    place: Place


class Definitions:
    """The names of one file, each with all that gives it something."""

    def __init__(self, tree: ast.Module) -> None:
        self.at: dict[ast.AST, Place] = {tree: Place(None)}
        self.calls: list[ast.Call] = []
        self.returned: dict[ast.AST, list[ast.expr]] = defaultdict(list)  # function -> what it gives back or yields
        self.functions: list[Function] = []
        self._names: dict[tuple[ast.AST, str], list[Definition]] = defaultdict(list)
        self._attributes: dict[tuple[ast.AST, str], list[tuple[ast.Attribute, Definition]]] = defaultdict(list)  # class, name
        self._set: dict[ast.AST, tuple[ast.expr, tuple[int, int]]] = {}  # a target -> what it is set to, and where that is done
        self._in_place: set[ast.AST] = set()  # what ``:=`` gives something
        self._elsewhere: dict[tuple[ast.AST, str], ast.AST] = {}  # function, name that it calls global or nonlocal -> the scope of it
        self._tree = tree
        self._read(tree)
        for found in self._names.values():
            found.sort(key=lambda each: each.end)
        self.calls.sort(key=lambda call: (call.lineno, call.col_offset))

    def _read(self, tree: ast.Module) -> None:
        todo: list[tuple[ast.AST, Place]] = [(child, Place(tree)) for child in ast.iter_child_nodes(tree)]
        attributes: list[tuple[ast.Attribute, Place]] = []
        while todo:
            node, place = todo.pop()
            self.at.setdefault(node, place)  # a parameter has the place that its function gave it
            self._note(node, place)
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                attributes.append((node, place))
            todo += self._parts(node, place)
        for node, place in attributes:
            if (cls := self.class_of(node.value)) is not None:
                value, end = self._set.get(node, (None, _end(node)))
                if end != (0, 0):
                    self._attributes[cls, node.attr].append((node, Definition(value, end, place)))

    def _parts(self, node: ast.AST, place: Place) -> Iterator[tuple[ast.AST, Place]]:
        own = Place(node)
        for field, value in ast.iter_fields(node):
            parts = [part for part in (value if isinstance(value, list) else [value]) if isinstance(part, ast.AST)]
            where = place
            if isinstance(node, _COMPREHENSIONS) or (isinstance(node, (*_FUNCTIONS, ast.ClassDef)) and field == "body"):
                where = own
            elif isinstance(node, _COMPOUND) and (field in _BRANCHES or (field == "target" and isinstance(node, _LOOPS))):
                field = "body" if field == "target" else field
                loops = (*place.loops, node) if isinstance(node, _LOOPS) and field == "body" else place.loops
                where = Place(place.scope, (*place.branches, (node, field)), loops)
            elif isinstance(node, ast.While):  # the condition is asked again
                where = place._replace(loops=(*place.loops, node))
            yield from ((part, where) for part in parts)

    def _note(self, node: ast.AST, place: Place) -> None:
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                self._set[target] = (node.value, _end(node))
            if isinstance(node, ast.NamedExpr):
                self._in_place.add(node.target)
        elif isinstance(node, ast.AnnAssign):
            self._set[node.target] = (node.annotation, (0, 0))  # says a type, and gives nothing
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            while node in self._in_place and isinstance(place.scope, _COMPREHENSIONS):  # ``:=`` gives it to what is around (PEP 572)
                place = self.at[place.scope]
            value, end = self._set.get(node, (None, _end(node)))
            if end != (0, 0):
                self._add(node.id, value, end, place)
        elif isinstance(node, (*_DEFS, ast.ClassDef)):
            self._add(node.name, node, _end(node), place)
            for each in _inside(node) if isinstance(node, _DEFS) else ():
                if isinstance(each, ast.Global | ast.Nonlocal):
                    outer = self._tree if isinstance(each, ast.Global) else self.function_around(node) or self._tree
                    self._elsewhere |= {(node, name): outer for name in each.names}
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                self._add(alias.asname or alias.name.partition(".")[0], alias, _end(node), place)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            self._add(node.name, None, (node.lineno, node.col_offset), place)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._add(node.rest, None, (node.lineno, node.col_offset), place)
        elif isinstance(node, ast.Return | ast.Yield) and node.value is not None:
            if (function := self.function_around(node)) is not None:
                self.returned[function].append(node.value)
        elif isinstance(node, ast.Call):
            self.calls.append(node)
        if isinstance(node, _FUNCTIONS):
            self.functions.append(node)
            if isinstance(node, ast.Lambda):
                self.returned[node].append(node.body)
            given = node.args
            for arg in (*given.posonlyargs, *given.args, *given.kwonlyargs, given.vararg, given.kwarg):
                if arg is not None:
                    self.at[arg] = Place(node)
                    self._names[node, arg.arg].append(Definition(arg, (0, 0), Place(node)))

    def _add(self, name: str, value: ast.AST | None, end: tuple[int, int], place: Place) -> None:
        scope = place.scope
        if scope is None:
            return
        self._names[scope, name].append(Definition(value, end, place))
        if (outer := self._elsewhere.get((scope, name))) is not None:  # whether the function has run by then, no one knows
            self._names[outer, name].append(Definition(value, end, Place(outer, ((scope, "body"),))))

    def function_around(self, node: ast.AST) -> Function | None:
        scope = self.at[node].scope
        while scope is not None and not isinstance(scope, _FUNCTIONS):
            scope = self.at[scope].scope
        return scope

    def of(self, name: ast.Name) -> list[Definition]:
        """What can have given the name what it holds here."""
        place, end = self.at[name], (name.lineno, name.col_offset)
        scope, at_once, left = place.scope, True, False
        while scope is not None:
            found = self._names.get((scope, name.id)) if not (left and isinstance(scope, ast.ClassDef)) else None
            if found and at_once:
                reaching = list(_reaching(found, place, end))
                if (scope, name.id) not in self._elsewhere or (reaching and _is_around(reaching[0].place, place)):
                    return reaching
            elif found:  # read by a function, which runs later: what a file leaves in a name, and in a function whatever it gets
                return list(_reaching(found, Place(scope), _LAST)) if isinstance(scope, ast.Module) else list(found)
            at_once, left = at_once and not isinstance(scope, _FUNCTIONS), left or isinstance(scope, (*_FUNCTIONS, *_COMPREHENSIONS))
            place, scope = self.at[scope], self.at[scope].scope
        return []

    def left_in_the_file(self, name: str) -> list[Definition]:
        """What a name of the file can hold once the file has run."""
        return list(_reaching(self._names.get((self._tree, name), ()), Place(self._tree), _LAST))

    def class_of(self, node: ast.AST) -> ast.ClassDef | None:
        """The class of ``self`` and ``cls``: of the first parameter of a method."""
        if not isinstance(node, ast.Name):
            return None
        function = self.function_around(node)
        while function is not None:
            given = [*function.args.posonlyargs, *function.args.args]
            if any(arg.arg == node.id for arg in (*given, *function.args.kwonlyargs)):
                cls = self.at[function].scope
                return cls if given[:1] and given[0].arg == node.id and isinstance(cls, ast.ClassDef) else None
            function = self.function_around(function)
        return None

    def of_attribute(self, node: ast.Attribute) -> list[Definition]:
        """What can have given ``self.name`` what it holds: what the function itself did before, else any method, or the body of the class;
        where its class gives it nothing, one above it in the file."""
        for cls in self._lineage(self.class_of(node.value)):
            found = self._attributes.get((cls, node.attr), [])
            function = self.function_around(node)
            here = [each for target, each in found if self.function_around(target) is function]
            reaching = list(_reaching(sorted(here, key=lambda each: each.end), self.at[node], (node.lineno, node.col_offset)))
            if reaching and _is_around(reaching[0].place, self.at[node]):
                return reaching
            if every := [*(each for _, each in found), *self._names.get((cls, node.attr), ())]:
                return every
        return []

    def _lineage(self, cls: ast.ClassDef | None) -> Iterator[ast.ClassDef]:
        todo, seen = [cls] if cls is not None else [], set[ast.AST]()
        while todo:
            each = todo.pop(0)
            if each not in seen:
                seen.add(each)
                yield each
                above = (d.value for base in each.bases if isinstance(base, ast.Name) for d in self.of(base))
                todo += [value for value in above if isinstance(value, ast.ClassDef)]


def _reaching(found: Iterable[Definition], place: Place, at: tuple[int, int]) -> Iterator[Definition]:
    """Of the definitions of a name in one scope, in their order, those that no other one replaces on every way to the place."""
    before = [each for each in found if each.end <= at]
    last = next((n for n in range(len(before) - 1, -1, -1) if _is_around(before[n].place, place)), None)
    certain = before[last] if last is not None else None
    yield from (each for each in before[last or 0 :] if not _exclude(each.place, place))
    for each in found:  # further down in a loop, and so before it in the next round
        if each.end > at and any(loop in each.place.loops and (certain is None or loop not in certain.place.loops) for loop in place.loops):
            yield each


def _is_around(place: Place, other: Place) -> bool:
    return place.branches == other.branches[: len(place.branches)]


def _exclude(place: Place, other: Place) -> bool:
    """Whether two places stand in two branches of one ``if`` or ``match``, and no loop comes from the one to the other."""
    if set(place.loops) & set(other.loops):
        return False
    parted = next(((one, two) for one, two in zip(place.branches, other.branches, strict=False) if one != two), None)
    if parted is None:
        return False
    (one, _), (two, _) = parted
    return (one is two and isinstance(one, ast.If)) or (isinstance(one, ast.match_case) and isinstance(two, ast.match_case))


def _end(node: ast.stmt | ast.expr) -> tuple[int, int]:
    return node.end_lineno or node.lineno, node.end_col_offset or node.col_offset


def _inside(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a function without those of the functions in it."""
    todo = list(ast.iter_child_nodes(function))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            todo += ast.iter_child_nodes(node)
