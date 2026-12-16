"""Unused imports: the import category of dead code.

Two passes. Per file, while its parse tree is at hand (pipeline/references.py), ``unread_imports`` lists the
imports whose bound name the file never reads. Over the repository (dead-code step 9b), ``mark_dead_imports`` keeps
those another module still uses through this one and records the rest on the File node as ``dead_imports``.

Only the whole repository can tell a re-export from an unused import: ruff F401 and pyflakes see one file.
"""

from __future__ import annotations

import functools
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.py_imports import PACKAGE_INITS, PyImport, imported_module, module_keys, records

#: Flags an unread import can carry (comma-joined in storage).
TRY = "try"  # in a ``try`` whose handler catches ImportError: an availability probe, removing it changes behaviour
TYPE_CHECKING = "tc"  # under ``if TYPE_CHECKING:``
NESTED = "nested"  # in a def or class body
NOQA = "noqa"  # the line has a noqa comment, bare or naming F401: kept on purpose
SHADOWED = "shadowed"  # a module- or class-level import whose name is read only where a function's own import of it is in scope
#: Flags that keep an unread import out of the report. SHADOWED: a text search finds the reads, ruff reports the
#: outer import, and human labelers split on it, so the evidence does not settle it.
_KEPT = frozenset({TRY, NOQA, SHADOWED})

_CATCHES_IMPORT_ERROR = re.compile(r"\b(ImportError|ModuleNotFoundError|Exception|BaseException)\b")
_NOQA_F401 = re.compile(r"#\s*noqa(?!\s*:)|#\s*noqa\s*:[^#]*\bF401\b", re.IGNORECASE)
_EVIDENCE = "`{bound}` is never read in this file, and no module imports it from here"


class UnreadImport(NamedTuple):
    """An import whose bound name its file never reads; stored as a list in ``metadata["unread_imports"]``."""

    symbol: str  # the import as written: ``os.path`` for ``import os.path``, ``Path`` for ``from pathlib import Path``
    line: int  # the line of that name
    bound: str  # the name it binds: ``os``, ``Path``, ``np`` for ``import numpy as np``
    flags: str  # comma-joined subset of TRY, TYPE_CHECKING, NESTED, NOQA, SHADOWED

    @property
    def flag_set(self) -> frozenset[str]:
        """The flags as a set: ``flags`` is stored comma-joined, so the record stays a flat row."""
        return frozenset(self.flags.split(",")) if self.flags else frozenset()


class DeadImport(NamedTuple):
    """An unused import, as dead-code output reports it; stored as a list in ``metadata["dead_imports"]``."""

    symbol: str
    line: int
    bound: str
    evidence: str


# ---------------------------------------------------------------------------------------------- per file


@dataclass(frozen=True)
class _Binding:
    symbol: str
    line: int
    bound: str
    flags: tuple[str, ...]
    plain: bool  # `import a` / `import a.b`, no alias
    scope: tuple[int, int] | None  # line span of the innermost enclosing function; None at module or class level

    @property
    def is_submodule(self) -> bool:
        """``import a.b``: it binds ``a``, which another ``import a.x`` may bind too."""
        return self.plain and "." in self.symbol

    @property
    def submodule(self) -> str:
        """``a.b`` for ``import a.b.c``: the chain that tells this import from another ``import a.x``."""
        return ".".join(self.symbol.split(".", 2)[:2])


def unread_imports(tree: Any, uses: Mapping[str, list[int]], source: bytes = b"") -> list[UnreadImport]:
    """The imports of a parsed Python file whose bound name the file never reads, by line.

    *uses* maps each name to the lines that use it as an import would be used: bare-name, attribute-object,
    ``__all__`` and string-annotation reads, and each ``name.attr`` chain. A read inside a function that imports the
    same name itself belongs to that function's import, as Python resolves it (a class body's import is not seen by
    its methods, so it takes no reads away from the module). When several ``import a.x`` statements bind the same
    ``a``, each needs its own ``a.x`` chain: ``import urllib.parse`` is unread when only ``urllib.request.urlopen``
    is. An explicit re-export (``import x as x``, ``from m import y as y``), ``*`` and ``__future__`` imports are
    never listed.
    """
    bindings = [b for stmt in _import_statements(tree) for b in _bindings(stmt)]
    scopes = _Scopes(bindings, uses)
    plain_roots = Counter(b.bound for b in bindings if b.plain)
    lines = source.splitlines()
    out: list[UnreadImport] = []
    for b in bindings:
        reached = scopes.reached(b.bound, b.scope)
        if reached and (plain_roots[b.bound] <= 1 or not b.is_submodule or scopes.reached(b.submodule, b.scope)):
            continue
        flags = [*b.flags, *_found_flags(b, reached, uses, lines)]
        out.append(UnreadImport(b.symbol, b.line, b.bound, ",".join(flags)))
    return sorted(out, key=lambda u: (u.line, u.symbol))


def _found_flags(b: _Binding, reached: bool, uses: Mapping[str, list[int]], lines: list[bytes]) -> list[str]:
    """SHADOWED when a module- or class-level import's name is read but no read reaches it; NOQA when its line asks
    to keep it. A function's own unread import is not SHADOWED by reads elsewhere: it is unused, as ruff says too."""
    found = [SHADOWED] if not reached and b.scope is None and b.bound in uses else []
    return [*found, NOQA] if _says_noqa(lines, b.line) else found


class _Scopes:
    """Which import a read reaches: the innermost enclosing function that imports the name itself, else the module."""

    def __init__(self, bindings: list[_Binding], uses: Mapping[str, list[int]]) -> None:
        self._uses = uses
        self._local: dict[str, list[tuple[int, int]]] = defaultdict(list)  # name -> spans of defs importing it
        for b in bindings:
            if b.scope is not None:
                self._local[b.bound].append(b.scope)

    def reached(self, name: str, scope: tuple[int, int] | None) -> bool:
        """Whether a use of *name* (a bound name or an ``a.b`` chain) resolves to the import made in *scope*."""
        key = name.split(".", 1)[0]
        return any(self._owner(key, line) == scope for line in self._uses.get(name, ()))

    def _owner(self, name: str, line: int) -> tuple[int, int] | None:
        spans = [s for s in self._local.get(name, ()) if s[0] <= line <= s[1]]
        return max(spans, key=lambda s: s[0], default=None)


def _import_statements(tree: Any) -> list[Any]:
    from tree_sitter import QueryCursor

    captures = QueryCursor(_import_query(tree.language)).captures(tree.root_node)
    return sorted(captures.get("imp", []), key=lambda n: n.start_byte)


@functools.cache
def _import_query(language: Any) -> Any:
    from tree_sitter import Query

    return Query(language, "[(import_statement) (import_from_statement)] @imp")


def _bindings(stmt: Any) -> Iterator[_Binding]:
    flags, scope = _context(stmt)
    plain = stmt.type == "import_statement"
    for c in stmt.named_children if plain else stmt.children_by_field_name("name"):
        if c.type == "dotted_name":
            yield _Binding(_text(c), _line(c), _text(c).split(".", 1)[0], flags, plain, scope)
        elif c.type == "aliased_import":
            name, alias = c.child_by_field_name("name"), c.child_by_field_name("alias")
            if name is not None and alias is not None and _text(name) != _text(alias):
                yield _Binding(_text(name), _line(name), _text(alias), flags, False, scope)


def _context(stmt: Any) -> tuple[tuple[str, ...], tuple[int, int] | None]:
    """The flags an import statement's enclosing blocks give it, innermost first, and its function scope."""
    flags: list[str] = []
    scope: tuple[int, int] | None = None
    child, cur = stmt, stmt.parent
    while cur is not None:
        if scope is None and cur.type == "function_definition":
            scope = (_line(cur), cur.end_point[0] + 1)
        flags += [flag for flag, applies in _BLOCK_FLAGS if flag not in flags and applies(cur, child)]
        child, cur = cur, cur.parent
    return tuple(flags), scope


def _in_def(block: Any, _child: Any) -> bool:
    return block.type in ("function_definition", "class_definition")


def _in_import_probe(block: Any, child: Any) -> bool:
    if block.type != "try_statement" or child != block.child_by_field_name("body"):
        return False
    headers = (_text(c).split(":", 1)[0] for c in block.children if c.type in ("except_clause", "except_group_clause"))
    return any(h.strip() == "except" or _CATCHES_IMPORT_ERROR.search(h) for h in headers)


def _under_type_checking(block: Any, child: Any) -> bool:
    if block.type != "if_statement" or child != block.child_by_field_name("consequence"):
        return False
    cond = block.child_by_field_name("condition")
    return cond is not None and _text(cond).rsplit(".", 1)[-1] == "TYPE_CHECKING"


_BLOCK_FLAGS: tuple[tuple[str, Callable[[Any, Any], bool]], ...] = (
    (NESTED, _in_def),
    (TRY, _in_import_probe),
    (TYPE_CHECKING, _under_type_checking),
)


def _says_noqa(lines: list[bytes], line: int) -> bool:
    return 0 < line <= len(lines) and bool(_NOQA_F401.search(lines[line - 1].decode("utf-8", errors="replace")))


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace")


def _line(node: Any) -> int:
    return node.start_point[0] + 1


# ---------------------------------------------------------------------------------------------- repository


@dataclass
class _ModuleUses:
    """How the rest of the repository uses one module's names."""

    taken: dict[str, str] = field(default_factory=dict)  # name -> "importer:line" of `from <module> import name`
    readers: set[str] = field(default_factory=set)  # files importing the module itself: they may read module.name
    starred_by: str = ""  # "importer:line" of a `from <module> import *`

    def keeps(self, bound: str, files: Mapping[str, Node]) -> bool:
        """Whether another module still uses *bound* through this module."""
        if bound in self.taken or (self.starred_by and not bound.startswith("_")):
            return True
        return any(bound in ((files[reader].metadata or {}).get("name_reads") or {}) for reader in self.readers)


def mark_dead_imports(graph: KnowledgeGraph) -> int:
    """Record each Python file's unused imports as ``metadata["dead_imports"]`` (DeadImport rows); returns how many.

    An unread import is still used when another module takes the name from this one (``from shop.cart import
    Money`` where cart only imports Money: a re-export), star-imports this module, or imports it and reads the
    name as its attribute (``cart.Money``). Flagged ones (_KEPT) and every import in a package ``__init__`` are not
    reported: such an import is a re-export for whoever imports the package, which a library's users and an app's
    plug-ins do from outside the repository.
    """
    files = _python_files(graph)
    unread = _unread_by_file(files)
    uses = _module_uses(files) if unread else defaultdict(_ModuleUses)
    dead = 0
    for fp, imports in unread.items():
        found = [_dead(u) for u in imports if not u.flag_set & _KEPT and not uses[fp].keeps(u.bound, files)]
        if found:
            files[fp].metadata = {**(files[fp].metadata or {}), "dead_imports": [list(d) for d in found]}
            dead += len(found)
    return dead


def _unread_by_file(files: Mapping[str, Node]) -> dict[str, list[UnreadImport]]:
    """The unread imports of each file that is not a package ``__init__``."""
    out: dict[str, list[UnreadImport]] = {}
    for fp, node in files.items():
        rows = (node.metadata or {}).get("unread_imports")
        if rows and not fp.endswith(PACKAGE_INITS):
            out[fp] = [UnreadImport(*row) for row in rows]
    return out


def _dead(u: UnreadImport) -> DeadImport:
    return DeadImport(u.symbol, u.line, u.bound, _EVIDENCE.format(bound=u.bound))


def _python_files(graph: KnowledgeGraph) -> dict[str, Node]:
    """Python File nodes by path, with any earlier run's ``dead_imports`` cleared."""
    files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith((".py", ".pyi"))}
    for node in files.values():
        if node.metadata:
            node.metadata.pop("dead_imports", None)
    return files


def _module_uses(files: Mapping[str, Node]) -> defaultdict[str, _ModuleUses]:
    modules: dict[str, set[str]] = defaultdict(set)
    for fp in files:
        for key in module_keys(fp):
            modules[key].add(fp)
    uses: defaultdict[str, _ModuleUses] = defaultdict(_ModuleUses)
    for importer, node in files.items():
        for rec in records(node):
            if dotted := imported_module(importer, rec):
                _record_use(uses, modules, importer, rec, dotted)
    return uses


def _record_use(uses: defaultdict[str, _ModuleUses], modules: Mapping[str, set[str]], importer: str, rec: PyImport, dotted: str) -> None:
    where = f"{importer}:{rec.get('line', 0)}"
    if rec.get("is_star"):
        for target in modules.get(dotted, ()):
            uses[target].starred_by = uses[target].starred_by or where
    elif rec.get("style") == "import":
        _record_module_import(uses, modules, importer, dotted)
    else:
        _record_from_import(uses, modules, where, rec, dotted)


def _record_module_import(uses: defaultdict[str, _ModuleUses], modules: Mapping[str, set[str]], importer: str, dotted: str) -> None:
    # `import a.b` binds `a`: a/__init__ and a/b are both read through it
    parts = dotted.split(".")
    for i in range(1, len(parts) + 1):
        for target in modules.get(".".join(parts[:i]), ()):
            uses[target].readers.add(importer)


def _record_from_import(
    uses: defaultdict[str, _ModuleUses], modules: Mapping[str, set[str]], where: str, rec: PyImport, dotted: str
) -> None:
    importer = where.rsplit(":", 1)[0]
    for name, _alias in rec.get("names") or []:
        for target in modules.get(dotted, ()):
            uses[target].taken.setdefault(str(name), where)
        for target in modules.get(f"{dotted}.{name}", ()):  # `from shop import cart`: a module
            uses[target].readers.add(importer)
