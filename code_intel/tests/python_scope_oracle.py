"""What Python itself says a class inherits from, to grade EXTENDS edges against (never against our own graph).

Two independent sources:

- ``runtime_bases`` runs a file and reads every class's ``__bases__``. Classes defined in functions only exist while the
  function runs, so the file is executed under a ``__build_class__`` that records each one, and the caller's file calls
  its functions itself.
- ``same_file_bases`` reads a file that cannot be run (a Django test module) with ``ast`` alone and applies the
  language's name rules: the scope the ``class`` statement is in, then the enclosing functions, then the module. A class
  body is seen only by the statements directly in it. The binding used is the last one before the statement when both
  run together, else the last one in the scope.

A class is named ``(qualified name without <locals>, line)`` by the second, and ``(bare name, line)`` by the first: a
class a function declares ``global`` has no qualifier when it runs.
"""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass, field
from types import FunctionType

ClassKey = tuple[str, int]


def runtime_bases(source: str) -> dict[ClassKey, list[ClassKey | str]]:
    """Each class the file creates -> its bases: a class of the file by its key, any other by its bare name."""
    made: dict[type, ClassKey] = {}
    real = builtins.__build_class__

    def record(func: FunctionType, name: str, *bases: type, **kwargs: object) -> type:
        cls = real(func, name, *bases, **kwargs)
        made[cls] = (cls.__name__, func.__code__.co_firstlineno)
        return cls

    scope: dict[str, object] = {"__name__": "oracle_subject", "__builtins__": {**vars(builtins), "__build_class__": record}}
    exec(compile(source, "oracle_subject.py", "exec"), scope)
    return {key: [made.get(b, b.__name__) for b in cls.__bases__ if b is not object] for cls, key in made.items()}


@dataclass
class _Scope:
    kind: str  # module, function or class
    qual: str
    parent: _Scope | None
    #: name -> [(line of the binding, the class it binds or None for anything else, inside if/try/loop)]
    bound: dict[str, list[tuple[int, ClassKey | None, bool]]] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)  # global / nonlocal names
    #: what this function binds to those names: its own later statements read them back
    own: dict[str, list[tuple[int, ClassKey | None, bool]]] = field(default_factory=dict)


@dataclass(frozen=True)
class BaseLink:
    source: ClassKey
    name: str
    target: ClassKey | None  # None: something other than a class of this file
    certain: bool  # False when branches bind the name differently, so which class it is depends on the run


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_BRANCHES = (ast.If, ast.Try, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Match)


def same_file_bases(source: str) -> list[BaseLink]:
    """Every base written as a bare name, with the class of this file it names, by Python's scoping rules."""
    tree = ast.parse(source)
    pending: list[tuple[_Scope, ast.ClassDef, ClassKey]] = []
    module = _Scope("module", "", None)

    def qual(scope: _Scope, name: str) -> str:
        return f"{scope.qual}.{name}" if scope.qual else name

    def bind(scope: _Scope, name: str, line: int, cls: ClassKey | None, branch: bool) -> None:
        if name in scope.skipped:  # ``global C`` in a function: its ``class C`` binds the module's name
            module.bound.setdefault(name, []).append((line, cls, True))
            scope.own.setdefault(name, []).append((line, cls, False))
            return
        scope.bound.setdefault(name, []).append((line, cls, branch))

    def visit(scope: _Scope, node: ast.AST, branch: bool) -> None:
        if isinstance(node, ast.ClassDef):
            key = (qual(scope, node.name), node.lineno)
            pending.append((scope, node, key))
            bind(scope, node.name, node.lineno, key, branch)
            inner = _Scope("class", key[0], scope)
            for child in node.body:
                visit(inner, child, False)
        elif isinstance(node, _FUNCTIONS):
            bind(scope, node.name, node.lineno, None, branch)
            inner = _Scope("function", qual(scope, node.name), scope)
            a = node.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, *filter(None, (a.vararg, a.kwarg))]:
                bind(inner, arg.arg, node.lineno, None, False)
            for child in node.body:
                visit(inner, child, False)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                bind(scope, alias.asname or alias.name.split(".")[0], node.lineno, None, branch)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            scope.skipped.update(node.names)
        elif isinstance(node, ast.Lambda):
            return
        else:
            if isinstance(node, ast.ExceptHandler) and node.name:
                bind(scope, node.name, node.lineno, None, True)
            inside = branch or isinstance(node, _BRANCHES)
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    bind(scope, child.id, child.lineno, None, inside)
                visit(scope, child, inside)

    for child in tree.body:
        visit(module, child, False)

    links = []
    for scope, node, key in pending:
        for base in node.bases:
            value = base.value if isinstance(base, ast.Subscript) else base  # ``Base[int]``
            if isinstance(value, ast.Name):
                target, certain = _lookup(scope, value.id, node.lineno)
                links.append(BaseLink(key, value.id, target, certain))
    return links


def _lookup(scope: _Scope, name: str, line: int) -> tuple[ClassKey | None, bool]:
    at: _Scope | None = scope
    together = True  # the scope's own statements run in order with the class statement
    while at is not None:
        usable = at.kind != "class" or at is scope
        if name in at.skipped:
            own = [b for b in at.own.get(name, []) if b[0] < line]
            if own:
                return own[-1][1], True
            usable = False
        found = at.bound.get(name, []) if usable else []
        earlier = [b for b in found if b[0] < line] if together else found
        if found and not earlier and at.kind == "function":
            return None, True  # a local read before it is bound: UnboundLocalError
        if earlier:
            last = earlier[-1]
            rivals = {b[1] for b in earlier}
            return last[1], len(rivals) == 1 or not any(b[2] for b in earlier)
        together = together and at.kind != "function"
        at = at.parent
    return None, True
