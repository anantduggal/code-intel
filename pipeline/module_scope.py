"""The names a Python module binds at module scope, read from its source.

``from m import n`` binds what m binds as n once m's body has run: a def or class, an assignment, m's own import of
n, or a name a star import brings in. Import resolution reads this when n has no node in m, to follow m's own import
of n to its definition, and to tell a name m binds without a node from one m does not bind at all (the import raises
ImportError). Before, it bound such a name to any definition of that name in the repository (astropy: ``from .core
import any``, after core.py dropped ``any``, bound to a vendored configobj's ``any``).
"""

from __future__ import annotations

import ast
import bisect
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from pipeline.source import is_left, python_tree, read_source

logger = logging.getLogger(__name__)

# Calls through which a module can bind names its source does not spell out (``globals()[key] = value``).
_DYNAMIC_CALLS = frozenset({"globals", "vars", "locals", "exec"})
# Fields holding a compound statement's nested statements: their bindings are module-scope bindings too.
_BLOCKS = ("body", "orelse", "finalbody", "handlers", "cases")


@dataclass(frozen=True)
class ModuleScope:
    """What a module binds at module scope."""

    names: frozenset[str]  # by a def, a class, an assignment, ``import x``, a ``global`` statement, ...
    imports: dict[str, tuple[int, str, str]]  # local name -> (dots, module, name) of the module's own ``from`` import
    stars: tuple[tuple[int, str], ...]  # (dots, module) of each ``from module import *``
    dynamic: bool  # a module ``__getattr__`` or ``globals()``/``exec``: any name may be bound
    listed: frozenset[str] | None = None  # the names in ``__all__``; None without one, or when it can't be read in full
    branched: bool = False  # an import stands in an ``if``, a ``try``, ...: it may not run, or not last
    replaced: dict[str, int] = field(default_factory=dict)  # name -> how many of ``stars`` stand before it is bound again
    after: dict[str, tuple[tuple[int, str], ...]] = field(default_factory=dict)  # name -> the ``stars`` that may take it over

    def gives(self, name: str) -> bool:
        """Whether ``from module import *`` takes *name*, if the module binds it."""
        return name in self.listed if self.listed is not None else not name.startswith("_")

    @property
    def given(self) -> frozenset[str]:
        """The names ``from module import *`` takes, without those that only the module's own star imports bring."""
        return self.listed if self.listed is not None else frozenset(n for n in self.names | self.imports.keys() if self.gives(n))


_cache: dict[tuple[str, int, int], ModuleScope | None] = {}


def read_module_scope(path: Path) -> ModuleScope | None:
    """The module scope of the file at path; None when it can't be read or parsed (what it binds is unknown)."""
    if is_left(path):  # its text is not the one on the disk
        return _read(path)
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _cache:
        _cache[key] = _read(path)
    return _cache[key]


def _read(path: Path) -> ModuleScope | None:
    try:
        tree = python_tree(read_source(path))
    except (OSError, SyntaxError, ValueError):
        # Unknown, not empty: a caller must not conclude the module lacks a name it can't read.
        logger.debug("Module scope of %s unreadable", path, exc_info=True)
        return None
    return module_scope(tree)


def module_scope(tree: ast.Module) -> ModuleScope:
    """The bindings of a parsed module: its statements, and those nested in its if/try/with/for/match blocks, in
    source order, so a later import of a name replaces an earlier one, as running the module would."""
    found = _Bindings()
    top = set(tree.body)
    branched = any(isinstance(node, ast.ImportFrom) and node not in top for node in found.add_all(tree.body))
    found.names.update(n for g in ast.walk(tree) if isinstance(g, ast.Global) for n in g.names)
    names = frozenset(found.names - found.imports.keys())
    after = _stars_after(tree) if found.stars else {}
    return ModuleScope(names, found.imports, tuple(found.stars), _is_dynamic(tree), _listed(tree), branched, _replaced(tree), after)


class Way(NamedTuple):
    """A statement that binds a name of a module."""

    source: (
        tuple[int, str, str] | None
    )  # of an import: the dots, the module and the name there, ``*`` for all of them; None: a value set here
    runs: bool  # whenever the module does, for it stands in no branch


class Binders:
    """The statements that bind the names of a module, with the place of each: read once, for all the names that are asked for."""

    def __init__(self, tree: ast.Module) -> None:
        self._of: defaultdict[str, list[tuple[int, Way]]] = defaultdict(list)
        self._stars: list[tuple[int, Way]] = []
        self._by_global = {name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names}
        place = 0
        for top in tree.body:
            for node in _Bindings().add_all([top]):
                place += 1
                found = _Bindings()
                found.add(node)
                runs = node is top and not isinstance(node, (ast.For, ast.AsyncFor, ast.Match))
                self._stars += [(place, Way((dots, module, "*"), runs)) for dots, module in found.stars]
                for name, source in found.imports.items():
                    self._of[name].append((place, Way(source, runs)))
                if not (isinstance(node, ast.AnnAssign) and node.value is None):
                    way = Way((0, "", "") if isinstance(node, ast.Import) else None, runs)
                    for name in found.names:
                        self._of[name].append((place, way))

    def ways_to(self, name: str) -> list[Way]:
        """The statements that may be the last to bind *name*, the last one first, up to one that surely runs. A star import may lack the
        name, so it ends nothing. What a function sets by ``global`` can come after them all."""
        own = self._of.get(name, [])
        since = next((n for n in range(len(own) - 1, -1, -1) if own[n][1].runs), 0)
        place = own[since][0] if own and own[since][1].runs else 0
        found = [*own[since:], *self._stars[bisect.bisect_left(self._stars, place, key=lambda star: star[0]) :]]
        return [Way(None, False)] * (name in self._by_global) + [way for _, way in sorted(found, key=lambda each: each[0], reverse=True)]


def _stars_after(tree: ast.Module) -> dict[str, tuple[tuple[int, str], ...]]:
    """Name -> the star imports after the last statement that binds it: one that has the name takes it over. Not those in a branch,
    which may not run."""
    out: dict[str, tuple[tuple[int, str], ...]] = {}
    stars: tuple[tuple[int, str], ...] = ()
    for node in reversed(tree.body):
        found = _Bindings()
        found.add_all([node])
        if isinstance(node, ast.ImportFrom):
            stars = (*found.stars, *stars)
        if not (isinstance(node, ast.AnnAssign) and node.value is None):
            for name in found.names | found.imports.keys():
                out.setdefault(name, stars)
    return {name: following for name, following in out.items() if following}


def _replaced(tree: ast.Module) -> dict[str, int]:
    """The names the module binds after a star import, so that the star's definition is no longer meant. Not in a branch, which may
    not run, and not to a value made with the old one: ``fetch = cache(fetch)`` still runs it."""
    out: dict[str, int] = {}
    stars = 0
    for node in tree.body:
        found = _Bindings()
        found.add(node)
        stars += len(found.stars)
        if stars and not isinstance(node, ast.AugAssign) and not (isinstance(node, ast.AnnAssign) and node.value is None):
            used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            out |= dict.fromkeys(
                (found.names | found.imports.keys()) - (used if isinstance(node, (ast.Assign, ast.AnnAssign)) else set()), stars
            )
    return out


def _listed(tree: ast.Module) -> frozenset[str] | None:
    """The names ``__all__`` holds, when every statement that names it is a plain list or tuple of strings that sets it
    or is added to it with ``+=``."""
    listed: set[str] | None = None
    uses = sum(isinstance(n, ast.Name) and n.id == "__all__" for n in ast.walk(tree))
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        items = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else None
        if items is None:
            return None
        names = [i.value for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str)]
        if len(names) < len(items):
            return None
        listed = {*names, *((listed or ()) if isinstance(node, ast.AugAssign) else ())}
        uses -= 1
    return frozenset(listed) if listed is not None and not uses else None


@dataclass
class _Bindings:
    names: set[str] = field(default_factory=set)
    imports: dict[str, tuple[int, str, str]] = field(default_factory=dict)
    stars: list[tuple[int, str]] = field(default_factory=list)

    def add_all(self, statements: list[ast.stmt]) -> list[ast.AST]:
        """Record what these statements bind, and those nested in them; return them all, in source order."""
        seen: list[ast.AST] = []
        stack: list[ast.AST] = list(reversed(statements))
        while stack:
            seen.append(stack.pop())
            stack.extend(reversed(self.add(seen[-1])))
        return seen

    def add(self, node: ast.AST) -> list[ast.AST]:
        """Record what one statement binds; return the statements nested in it."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self.names.add(node.name)
        elif isinstance(node, ast.ImportFrom):
            self._import_from(node)
        elif isinstance(node, ast.Import):
            self.names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        else:
            return self._statement(node)
        return []

    def _import_from(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "*":
                self.stars.append((node.level, node.module or ""))
            else:
                self.imports[alias.asname or alias.name] = (node.level, node.module or "", alias.name)

    def _statement(self, node: ast.AST) -> list[ast.AST]:
        """An assignment, an expression, or a compound statement: its own targets, then its blocks."""
        if isinstance(node, ast.ExceptHandler) and node.name:
            self.names.add(node.name)
        nested: list[ast.AST] = []
        for name, value in ast.iter_fields(node):
            if name in _BLOCKS:
                nested.extend(value)
            elif isinstance(value, (ast.AST, list)):
                self.names.update(_stored_names(value))
        return nested


def _stored_names(value: ast.AST | list) -> set[str]:
    """Names a statement's own parts bind: assignment and loop targets, ``with ... as``, walrus, match captures."""
    roots = [r for r in (value if isinstance(value, list) else [value]) if isinstance(r, ast.AST)]
    return {name for root in roots for n in ast.walk(root) if (name := _bound_name(n))}


def _bound_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return node.id
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _is_dynamic(tree: ast.Module) -> bool:
    if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__getattr__" for n in tree.body):
        return True
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _DYNAMIC_CALLS for n in ast.walk(tree))
