"""Classify the attribute a Python decorator installs, separately for each revision."""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import cached_property
from importlib.util import resolve_name
from pathlib import PurePosixPath

from code_intel.models import Node, is_property
from code_intel.review.contract_changes import _always_exits
from code_intel.review.listed import ROOTS
from code_intel.review.py_names import Module, Place, default_class_call, own_nodes
from pipeline.source import parse_python


@dataclass(frozen=True)
class Attribute:
    descriptor: bool | None = None
    callable_value: bool | None = None


_UNKNOWN = Attribute()
_METHOD = Attribute(False)


class Attributes:
    """Only a unique binding and unanimous return paths prove a change in how a member is used."""

    def __init__(self, read: Callable[[str], bytes], paths: Callable[[], Collection[str]]) -> None:
        self.read = read
        self.paths = paths
        self.modules: dict[str, Module | None] = {}
        self.results: dict[str, Attribute] = {}

    @cached_property
    def files(self) -> set[str]:
        return set(self.paths())

    def _module(self, path: str) -> Module | None:
        if path not in self.modules:
            try:
                self.modules[path] = Module(path, parse_python(self.read(path)))
            except (ValueError, SyntaxError):
                self.modules[path] = None
        return self.modules[path]

    def of(self, node: Node) -> Attribute:
        if not node.decorators:
            return _METHOD
        if node.id not in self.results:
            self.results[node.id] = self._of(node)
        return self.results[node.id]

    def _of(self, node: Node) -> Attribute:
        module = self._module(node.file_path)
        if module is None:
            return _UNKNOWN
        for fn, at in module.nodes:
            if not isinstance(fn, ast.FunctionDef) or fn.name != node.name or node.start_line is None:
                continue
            if not (fn.decorator_list and fn.decorator_list[0].lineno <= node.start_line <= fn.lineno):
                continue
            value = self._function(module, fn, at)
            for decorator in reversed(fn.decorator_list):
                value = self._apply(module, decorator, at, value, frozenset())
            return value
        return _UNKNOWN

    def _function(self, module: Module, fn: ast.FunctionDef, at: Place, forwarded: tuple[str, Attribute] | None = None) -> Attribute:
        """The function is callable. Its return determines callability only after descriptor access."""
        scope = Place((*at.scopes, fn))
        returns = [n.value for n in own_nodes(fn) if isinstance(n, ast.Return)]
        if not _always_exits(fn.body):
            returns.append(None)
        choices = set()
        for expr in returns:
            if (
                forwarded
                and isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id == forwarded[0]
                and (bound := module.binding(expr.func.id, scope))
                and bound[1].scopes == at.scopes
                and len(bound[0]) == 1
            ):
                choices.add(forwarded[1].callable_value)
            else:
                choices.add(self._callable(module, expr, scope))
        return Attribute(False, next(iter(choices)) if len(choices) == 1 else None)

    def _callable(self, module: Module, expr: ast.expr | None, at: Place, seen: frozenset[ast.AST] = frozenset()) -> bool | None:
        if expr is None or isinstance(expr, (ast.Constant, ast.List, ast.Set, ast.Dict, ast.Tuple, ast.JoinedStr)):
            return False
        if isinstance(expr, ast.Lambda):
            return True
        if expr in seen:
            return None
        seen = seen | {expr}
        if isinstance(expr, ast.Name) and (found := module.binding(expr.id, at)) and len(found[0]) == 1:
            where = found[1]
            for node in getattr(where.scopes[-1], "body", ()):
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and node.name == expr.id
                    and not node.decorator_list
                ):
                    return True
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(isinstance(t, ast.Name) and t.id == expr.id for t in targets):
                        return self._callable(module, node.value, where, seen)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and len(at.scopes) >= 2:
            owner, getter = at.scopes[-2:]
            if isinstance(owner, ast.ClassDef) and isinstance(getter, ast.FunctionDef) and self._receiver(getter) == expr.value.id:
                return self._field(module, owner, expr.attr, Place(at.scopes[:-1]), seen)
        return None

    @staticmethod
    def _receiver(fn: ast.FunctionDef) -> str | None:
        args = fn.args.posonlyargs + fn.args.args
        return args[0].arg if args else None

    def _field(self, module: Module, owner: ast.ClassDef, name: str, at: Place, seen: frozenset[ast.AST]) -> bool | None:
        values = []
        for fn in owner.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            receiver = self._receiver(fn)
            for node in own_nodes(fn):
                if not isinstance(node, ast.Attribute) or node.attr != name or isinstance(node.ctx, ast.Load):
                    continue
                if not isinstance(node.value, ast.Name) or node.value.id != receiver:
                    continue
                if fn.name != "__init__" or fn.decorator_list:
                    return None
                for stmt in fn.body:
                    if (isinstance(stmt, ast.Assign) and node in stmt.targets) or (isinstance(stmt, ast.AnnAssign) and stmt.target is node):
                        if stmt.value is None:
                            return None
                        values.append(self._callable(module, stmt.value, Place((*at.scopes, fn)), seen))
                        break
                else:
                    return None
        if values:
            return values[0] if len(values) == 1 else None
        return self._callable(module, ast.Name(id=name), at, seen) if name in module.bound_in(owner) else None

    @staticmethod
    def _external(name: str, value: Attribute) -> Attribute:
        # Keep the established spelling rule for decorators whose implementation is outside the project.
        return Attribute(True, value.callable_value) if is_property([name]) else value

    def _apply(self, module: Module, expr: ast.expr, at: Place, value: Attribute, seen: frozenset[ast.AST]) -> Attribute:
        if expr in seen:
            return _UNKNOWN
        seen = seen | {expr}
        origin = module.origin(expr, at)
        if origin in ("builtins.property", "functools.cached_property"):
            return Attribute(True, value.callable_value if value.descriptor is False else None)
        if isinstance(expr, ast.Name):
            return self._named(module, expr.id, at, value, seen)
        if isinstance(expr, ast.Attribute) and origin:
            path, _, name = origin.rpartition(".")
            return self._imported(module, path, name, value, seen)
        return _UNKNOWN

    def _imported(self, module: Module, path: str, name: str, value: Attribute, seen: frozenset[ast.AST]) -> Attribute:
        if path.startswith("."):
            try:
                path = resolve_name(path, ".".join(PurePosixPath(module.path).parent.parts))
            except ImportError:
                return _UNKNOWN
        stem = path.replace(".", "/")
        matches = [p for root in ROOTS for suffix in (".py", "/__init__.py") if (p := root + stem + suffix) in self.files]
        if not matches:
            return self._external(name, value)
        if len(matches) != 1 or (target := self._module(matches[0])) is None or target.tree in seen:
            return _UNKNOWN
        return self._named(target, name, Place((target.tree,)), value, seen | {target.tree})

    def _named(self, module: Module, name: str, at: Place, value: Attribute, seen: frozenset[ast.AST]) -> Attribute:
        found = module.binding(name, at)
        if found is None or (len(found[0]) != 1 and all(b is not None for b in found[0])):
            return self._external(name, value)
        if len(found[0]) != 1:
            return _UNKNOWN
        bindings, where = found
        by = bindings[0]
        if by is not None:
            if by.name is None or by.at.guards:
                return _UNKNOWN
            return self._imported(module, by.module, by.name, value, seen)
        scope = where.scopes[-1]
        for node in getattr(scope, "body", ()):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                return self._apply(module, node.value, where, value, seen)
            if not isinstance(node, (ast.FunctionDef, ast.ClassDef)) or node.name != name or node.decorator_list:
                continue
            if isinstance(node, ast.ClassDef):
                # A custom constructor or metaclass can return the decorated function itself.
                if not default_class_call(
                    module.bound_in(node).__contains__,
                    known_bases=all(module.origin(base, where) == "builtins.object" for base in node.bases),
                    default_metaclass=all(k.arg == "metaclass" and module.origin(k.value, where) == "builtins.type" for k in node.keywords),
                ):
                    return _UNKNOWN
                getter = next((n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == "__get__"), None)
                return Attribute(True, self._function(module, getter, Place((*where.scopes, node))).callable_value) if getter else _UNKNOWN
            args = node.args.posonlyargs + node.args.args
            if not args or not _always_exits(node.body):
                return _UNKNOWN
            inside = Place((*where.scopes, node))
            answers = {
                self._returned(module, n.value, inside, args[0].arg, value, seen) for n in own_nodes(node) if isinstance(n, ast.Return)
            }
            return next(iter(answers)) if len(answers) == 1 else _UNKNOWN
        return _UNKNOWN

    def _returned(
        self, module: Module, expr: ast.expr | None, at: Place, parameter: str, value: Attribute, seen: frozenset[ast.AST]
    ) -> Attribute:
        if isinstance(expr, ast.Name):
            if expr.id == parameter:
                return value if len(module.bound_in(at.scopes[-1]).get(parameter, ())) == 1 else _UNKNOWN
            for inner in own_nodes(at.scopes[-1]):
                if isinstance(inner, ast.FunctionDef) and inner.name == expr.id and not inner.decorator_list:
                    return self._function(module, inner, at, (parameter, value))
        if isinstance(expr, ast.Lambda):
            return Attribute(False)
        if isinstance(expr, ast.Call) and expr.args:
            arg = self._returned(module, expr.args[0], at, parameter, value, seen)
            return self._apply(module, expr.func, at, arg, seen)
        return _UNKNOWN
