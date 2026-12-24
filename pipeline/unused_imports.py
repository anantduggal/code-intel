"""Unused imports: the import category of dead code.

Two passes. Per file, while its parse tree is at hand (pipeline/references.py), ``unread_imports`` lists the
imports whose bound name the file never reads. Over the repository (dead-code step 9b), ``mark_dead_imports`` keeps
those another module still uses through this one and records the rest on the File node as ``dead_imports``.

Only the whole repository can tell a re-export from an unused import: ruff F401 and pyflakes see one file.
"""

from __future__ import annotations

import functools
import math
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from code_intel.constants import MODULE_HOOKS, PYTHON_EXTENSIONS, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.languages.of_file import is_written_in
from pipeline.py_imports import PACKAGE_INITS, PyImport, imported_module, module_keys, records

#: Flags an unread import can carry (comma-joined in storage).
TRY = "try"  # in a ``try`` whose handler catches ImportError: an availability probe, removing it changes behaviour
TYPE_CHECKING = "tc"  # under ``if TYPE_CHECKING:``
NESTED = "nested"  # in a def or class body
CLASS_ATTR = "class"  # in a class body: also a class attribute, which ``self.json`` / ``C.json`` read
NOQA = "noqa"  # a comment for a linter, on the line or for all of the file, says that it stays
SHADOWED = "shadowed"  # a module- or class-level import whose name is read only where a function's own import of it is in scope
#: Flags that keep an unread import out of the report. SHADOWED: a text search finds the reads, ruff reports the
#: outer import, and human labelers split on it, so the evidence does not settle it.
_KEPT = frozenset({TRY, NOQA, SHADOWED, CLASS_ATTR})

_CATCHES_IMPORT_ERROR = re.compile(r"\b(ImportError|ModuleNotFoundError|Exception|BaseException)\b")
_NOQA_F401 = re.compile(r"#\s*noqa(?!\s*:)|#\s*noqa\s*:[^#]*\bF401\b", re.IGNORECASE)
# "Error suppression" of ruff, which reads flake8's mark, too; "Messages control" of pylint
_FILE_NOQA = re.compile(r"\s*#\s*(?:ruff|flake8)\s*:\s*noqa(?:\s*:(?P<codes>.*))?\s*$", re.IGNORECASE)
_CONTROL = re.compile(
    r"#.*?\bpylint\s*:\s*(?P<what>disable-next|disable|enable|skip-file)(?:\s*=\s*(?P<names>[\w\s,-]+))?"
    r"|\s*#\s*ruff\s*:\s*(?P<way>disable|enable)\s*\[(?P<codes>[^\]]*)\]"
)
_PYLINT_NAMES = frozenset({"unused-import", "W0611", "W", "all"})
_CODE = re.compile(r"\bF(?:4(?:01?)?)?\b")
_EVIDENCE = "`{bound}` is never read in this file, and no module imports it from here"
_RUNS_TOO = "; but the import also runs {path}, which does more than define things (line {line}): import that module alone if it is meant"
_COVERED_EVIDENCE = "`import {cover}` binds `{bound}` too, before any read of it, so this import adds nothing"


class UnreadImport(NamedTuple):
    """An import whose bound name its file never reads; stored as a list in ``metadata["unread_imports"]``."""

    symbol: str  # the import as written: ``os.path`` for ``import os.path``, ``Path`` for ``from pathlib import Path``
    line: int  # the line of that name
    bound: str  # the name it binds: ``os``, ``Path``, ``np`` for ``import numpy as np``
    flags: str  # comma-joined subset of TRY, TYPE_CHECKING, NESTED, CLASS_ATTR, NOQA, SHADOWED
    covered_by: str = ""  # a plain ``import a`` made redundant: the ``a.x`` of the ``import a.x`` that binds ``a`` too

    @property
    def flag_set(self) -> frozenset[str]:
        """The flags as a set: ``flags`` is stored comma-joined, so the record stays a flat row."""
        return frozenset(self.flags.split(",")) if self.flags else frozenset()

    def row(self) -> list[Any]:
        """The stored row: four fields, and the fifth only when set, so rows without it read as before."""
        return list(self) if self.covered_by else list(self[:4])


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
    statement_line: int  # the first line of its statement: a noqa there covers a parenthesised multi-line import
    block: tuple[int, int]  # byte span of the block holding its statement: statements in one block run together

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
    its methods, so it takes no reads away from the module). When several ``import a.x`` statements in one scope bind the same
    ``a`` and every read of ``a`` there goes through one of those submodules, each needs its own ``a.x`` chain:
    ``import urllib.parse`` is unread when only ``urllib.request.urlopen`` is. When ``a`` is read any other way
    (``logging.getLogger()`` beside ``import logging.handlers`` and ``import logging.config``), deleting all of them
    would unbind ``a``, so none is listed. A plain ``import a`` is listed, with ``covered_by``, when an ``import a.x``
    in the same block binds ``a`` before any read of it and is not listed itself (``import torch`` beside ``import
    torch.nn``). An explicit re-export (``import x as x``, ``from m import y as y``), ``*`` and ``__future__`` imports
    are never listed.
    """
    bindings = [b for stmt in _import_statements(tree) for b in _bindings(stmt)]
    scopes = _Scopes(bindings, uses)
    submodules: dict[tuple[str, tuple[int, int] | None], set[str]] = defaultdict(set)
    for b in bindings:
        if b.plain:
            submodules[(b.bound, b.scope)].add(b.submodule)
    lines = _Lines(source)
    out: list[UnreadImport] = []
    for b in bindings:
        if scopes.reached(b.bound, b.scope) and _still_needed(b, scopes, submodules[(b.bound, b.scope)]):
            continue
        reached = scopes.reached(b.bound, b.scope)
        flags = [*b.flags, *_found_flags(b, reached, uses, lines)]
        out.append(UnreadImport(b.symbol, b.line, b.bound, ",".join(flags)))
    out += _covered(bindings, scopes, out, lines)
    return sorted(out, key=lambda u: (u.line, u.symbol))


def _covered(bindings: list[_Binding], scopes: _Scopes, listed: list[UnreadImport], lines: _Lines) -> list[UnreadImport]:
    """Plain ``import a`` statements that another import in the same block makes redundant (see unread_imports)."""
    gone = {(u.symbol, u.line) for u in listed}
    kept = [b for b in bindings if (b.symbol, b.line) not in gone]
    out: list[UnreadImport] = []
    for b in kept:
        if b.plain and not b.is_submodule and (cover := _cover(b, kept, scopes)) is not None:
            flags = [*b.flags, *_found_flags(b, True, {}, lines)]
            out.append(UnreadImport(b.symbol, b.line, b.bound, ",".join(flags), cover.symbol))
    return out


def _cover(b: _Binding, kept: list[_Binding], scopes: _Scopes) -> _Binding | None:
    """A kept ``import a.x`` in *b*'s block that binds ``a`` before the first read of ``a`` there. Another block
    (an ``if``, a ``try``, a function) may not run, and a read before it needs *b*."""
    first = scopes.first_read(b.bound, b.scope)
    return next((c for c in kept if c.is_submodule and c.bound == b.bound and c.block == b.block and c.line < first), None)


def _still_needed(b: _Binding, scopes: _Scopes, siblings: set[str]) -> bool:
    """For an import whose bound name is read in its scope: whether that read needs it. Only an ``import a.x`` that
    shares ``a`` with other submodule imports there, while ``a`` is read through those submodules alone, needs its
    own ``a.x`` chain."""
    if len(siblings) <= 1 or not b.is_submodule:
        return True
    # a plain `import a` beside it covers every other read of `a`
    if b.bound in siblings or scopes.only_through(b.bound, b.scope, siblings):
        return scopes.reached(b.submodule, b.scope)
    return True


def _found_flags(b: _Binding, reached: bool, uses: Mapping[str, list[int]], lines: _Lines) -> list[str]:
    """SHADOWED when a module- or class-level import's name is read but no read reaches it; NOQA when its line asks
    to keep it. A function's own unread import is not SHADOWED by reads elsewhere: it is unused, as ruff says too."""
    found = [SHADOWED] if not reached and b.scope is None and b.bound in uses else []
    return [*found, NOQA] if lines.keep(b.line) or lines.keep(b.statement_line) else found


class _Scopes:
    """Which import a read reaches: the innermost enclosing function that imports the name itself, else the module."""

    def __init__(self, bindings: list[_Binding], uses: Mapping[str, list[int]]) -> None:
        self._uses = uses
        self._owned: dict[str, dict[tuple[int, int] | None, set[int]]] = {}
        self._local: dict[str, list[tuple[int, int]]] = defaultdict(list)  # name -> spans of defs importing it
        for b in bindings:
            if b.scope is not None:
                self._local[b.bound].append(b.scope)

    def reached(self, name: str, scope: tuple[int, int] | None) -> bool:
        """Whether a use of *name* (a bound name or an ``a.b`` chain) resolves to the import made in *scope*."""
        return bool(self._lines(name, scope))

    def only_through(self, root: str, scope: tuple[int, int] | None, submodules: set[str]) -> bool:
        """Whether *root* is read in *scope* only through *submodules* (``a.x`` chains of the ``import a.x`` there).
        A line that reads *root* with no chain on it, or a chain into anything else (``logging.getLogger``), reads the
        module itself."""
        chains = [k for k in self._uses if k.startswith(f"{root}.")]
        if any(self.reached(k, scope) for k in chains if ".".join(k.split(".", 2)[:2]) not in submodules):
            return False
        return self._lines(root, scope) <= set().union(*(self._lines(k, scope) for k in chains))

    def first_read(self, root: str, scope: tuple[int, int] | None) -> float:
        """The first line that reads *root*, bare or through a chain, where it resolves to the import made in *scope*."""
        keys = [k for k in self._uses if k == root or k.startswith(f"{root}.")]
        return min((line for k in keys for line in self._lines(k, scope)), default=math.inf)

    def _lines(self, name: str, scope: tuple[int, int] | None) -> set[int]:
        """The lines that use *name* where its first part resolves to the import made in *scope*."""
        if name not in self._owned:
            self._owned[name] = self._by_owner(name)
        return self._owned[name].get(scope, set())

    def _by_owner(self, name: str) -> dict[tuple[int, int] | None, set[int]]:
        """The lines that use *name*, by the innermost function around each that imports it. In one pass, since functions nest: with one
        search for each line and each import, a file of 1,000 functions that import one name took 15 s."""
        spans = sorted(set(self._local.get(name.split(".", 1)[0], ())))
        found: dict[tuple[int, int] | None, set[int]] = defaultdict(set)
        around: list[tuple[int, int]] = []
        begun = 0
        for line in sorted(self._uses.get(name, ())):
            while begun < len(spans) and spans[begun][0] <= line:
                around.append(spans[begun])
                begun += 1
            while around and around[-1][1] < line:
                around.pop()
            found[around[-1] if around else None].add(line)
        return found


def _import_statements(tree: Any) -> list[Any]:
    from tree_sitter import QueryCursor

    captures = QueryCursor(_import_query(tree.language)).captures(tree.root_node)
    return sorted(captures.get("imp", []), key=lambda n: n.start_byte)


@functools.cache
def _import_query(language: Any) -> Any:
    from tree_sitter import Query

    return Query(language, "[(import_statement) (import_from_statement)] @imp")


def _bindings(stmt: Any) -> Iterator[_Binding]:
    flags, func = _context(stmt)
    scope = (_line(func), func.end_point[0] + 1) if func is not None else None
    outer = _declared_outer(func) if func is not None else set()
    plain = stmt.type == "import_statement"
    block = (stmt.parent.start_byte, stmt.parent.end_byte) if stmt.parent is not None else (0, 0)
    for c in stmt.named_children if plain else stmt.children_by_field_name("name"):
        if (named := _imported_name(c, plain)) is None:
            continue
        symbol, line, bound, unaliased = named
        # `global np` / `nonlocal np` in the function: the import binds the outer name, which other scopes read
        yield _Binding(symbol, line, bound, flags, unaliased, None if bound in outer else scope, _line(stmt), block)


def _imported_name(c: Any, plain: bool) -> tuple[str, int, str, bool] | None:
    """(symbol, line, bound name, unaliased) of one name an import statement binds; None for anything else and for
    ``import x as x``, an explicit re-export."""
    if c.type == "dotted_name":
        return _text(c), _line(c), _text(c).split(".", 1)[0], plain
    if c.type != "aliased_import":
        return None
    name, alias = c.child_by_field_name("name"), c.child_by_field_name("alias")
    if name is None or alias is None or _text(name) == _text(alias):
        return None
    return _text(name), _line(name), _text(alias), False


def _declared_outer(func: Any) -> set[str]:
    """Names a function declares ``global`` or ``nonlocal`` in its own body (nested defs left out)."""
    names: set[str] = set()
    todo = list(func.named_children)
    while todo:
        node = todo.pop()
        if node.type in ("global_statement", "nonlocal_statement"):
            names.update(_text(c) for c in node.named_children if c.type == "identifier")
        elif node.type not in ("function_definition", "class_definition"):
            todo += node.named_children
    return names


def _context(stmt: Any) -> tuple[tuple[str, ...], Any]:
    """The flags an import statement's enclosing blocks give it, innermost first, and its innermost enclosing
    function (None at module or class level)."""
    flags: list[str] = []
    func = None
    child, cur = stmt, stmt.parent
    while cur is not None:
        if func is None and cur.type == "function_definition":
            func = cur
        flags += [flag for flag, applies in _BLOCK_FLAGS if flag not in flags and applies(cur, child)]
        child, cur = cur, cur.parent
    if func is None and NESTED in flags:  # nested, yet in no function: a class body
        flags.append(CLASS_ATTR)
    return tuple(flags), func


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


class _Lines:
    """The comments for linters in a file: which of its lines they say to leave as they are."""

    def __init__(self, source: bytes) -> None:
        self._lines = source.splitlines()

    def keep(self, line: int) -> bool:
        return self._kept is None or line in self._kept or (0 < line <= len(self._lines) and bool(_NOQA_F401.search(self._text(line))))

    def _text(self, line: int) -> str:
        return self._lines[line - 1].decode("utf-8", errors="replace")

    @functools.cached_property
    def _kept(self) -> set[int] | None:
        """The lines that a comment beside a ``noqa`` keeps; None: all of them. One that stands alone counts from there on, to the end of its
        block, or until the check is switched on again."""
        kept: set[int] = set()
        off: list[int] = []  # how far in each comment stands that switched it off, those of the blocks around first
        for number, raw in enumerate(self._lines, 1):
            text = raw.decode("utf-8", errors="replace") if b"#" in raw else ""
            code, indent = raw.strip(), len(raw) - len(raw.lstrip())
            while off and code and not code.startswith(b"#") and indent < off[-1]:
                off.pop()
            alone = code.startswith(b"#")
            if alone and (found := _FILE_NOQA.match(text)) and (found["codes"] is None or _CODE.search(found["codes"])):
                return None
            if text and (found := _CONTROL.search(text)):
                what = found["what"] or found["way"]
                if what == "skip-file":
                    return None
                if _CODE.search(found["codes"] or "") or _PYLINT_NAMES & set(re.split(r"[\s,]+", found["names"] or "")):
                    if what == "disable-next":
                        kept.add(number + 1)
                    elif not alone:
                        kept |= {number} if what == "disable" else set()
                        if what == "disable" and raw.split(b"#", 1)[0].rstrip().endswith(b":"):
                            off.append(indent + 1)  # beside ``def load():`` it is about the body
                    else:
                        off = [*off, indent] if what == "disable" else []
            if off:
                kept.add(number)
        return kept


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


class Runs(NamedTuple):
    """What an import runs that does something: where the first of it stands, and whether the import names a module or a name in one."""

    path: str
    line: int
    is_module: bool


RunBy = Callable[[str, Iterable[tuple[str, int]]], Mapping[tuple[str, int], Runs]]


def mark_dead_imports(graph: KnowledgeGraph, run_by: RunBy) -> int:
    """Record each Python file's unused imports as ``metadata["dead_imports"]`` (DeadImport rows); returns how many.

    An unread import is still used when another module takes the name from this one (``from shop.cart import
    Money`` where cart only imports Money: a re-export), star-imports this module, or imports it and reads the
    name as its attribute (``cart.Money``). Flagged ones (_KEPT) and every import in a package ``__init__`` are not
    reported: such an import is a re-export for whoever imports the package, which a library's users and an app's
    plug-ins do from outside the repository. Nor is one that names a module of the repository which does something as it runs, such as
    registering its tasks, when no import above it that stays has run it already. One that names something in such a module is reported, and its
    evidence says what else goes with it. What an import runs is told by *run_by* (``ModuleEffects.run_by``): to read an import needs none of that.
    """
    files = _python_files(graph)
    unread = _unread_by_file(files)
    uses = _module_uses(files) if unread else defaultdict(_ModuleUses)
    dead = 0
    for fp, imports in unread.items():
        may_go = [u for u in imports if not u.flag_set & _KEPT and not _is_module_hook(u) and not uses[fp].keeps(u.bound, files)]
        runs = run_by(fp, [(u.symbol, u.line) for u in may_go])
        found = [_dead(u, does) for u in may_go if (does := runs.get((u.symbol, u.line))) is None or not does.is_module]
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


def unread_imports_of(file_node: Node) -> list[UnreadImport]:
    """The imports that a file never reads, as they are stored on it."""
    return [UnreadImport(*row) for row in (file_node.metadata or {}).get("unread_imports") or ()]


def _is_module_hook(u: UnreadImport) -> bool:
    """``from shop.tools import find as __getattr__`` at the top of a module: Python itself reads that name."""
    return u.bound in MODULE_HOOKS and NESTED not in u.flag_set


def _dead(u: UnreadImport, does: Runs | None = None) -> DeadImport:
    if u.covered_by:
        return DeadImport(u.symbol, u.line, u.bound, _COVERED_EVIDENCE.format(cover=u.covered_by, bound=u.bound))
    unread = u.symbol if u.symbol.startswith(f"{u.bound}.") else u.bound  # of ``import a.b`` beside a read ``a``, ``a.b``
    evidence = _EVIDENCE.format(bound=unread)
    if does is not None:
        evidence += _RUNS_TOO.format(path=does.path, line=does.line)
    return DeadImport(u.symbol, u.line, u.bound, evidence)


def _python_files(graph: KnowledgeGraph) -> dict[str, Node]:
    """Python File nodes by path, with any earlier run's ``dead_imports`` cleared."""
    files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and is_written_in(n, "python", PYTHON_EXTENSIONS)}
    for node in files.values():
        if node.metadata:
            node.metadata.pop("dead_imports", None)
    return files


class _Modules:
    """The repository's modules by dotted name (every path suffix, so any import root matches), and each package's
    direct submodules."""

    def __init__(self, files: Mapping[str, Node]) -> None:
        self.files: defaultdict[str, set[str]] = defaultdict(set)
        self.children: defaultdict[str, dict[str, set[str]]] = defaultdict(dict)
        for fp in files:
            for key in module_keys(fp):
                self.files[key].add(fp)
        for key, fps in list(self.files.items()):
            parent, _, name = key.rpartition(".")
            if parent:
                self.children[parent].setdefault(name, set()).update(fps)


def _module_uses(files: Mapping[str, Node]) -> defaultdict[str, _ModuleUses]:
    modules = _Modules(files)
    uses: defaultdict[str, _ModuleUses] = defaultdict(_ModuleUses)
    for importer, node in files.items():
        reads = (node.metadata or {}).get("name_reads") or {}
        for rec in records(node):
            if dotted := imported_module(importer, rec):
                _record_use(uses, modules, importer, rec, dotted, reads)
    return uses


def _record_use(
    uses: defaultdict[str, _ModuleUses], modules: _Modules, importer: str, rec: PyImport, dotted: str, reads: Mapping[str, Any]
) -> None:
    where = f"{importer}:{rec.get('line', 0)}"
    if rec.get("is_star"):
        for target in modules.files.get(dotted, ()):
            uses[target].starred_by = uses[target].starred_by or where
    elif rec.get("style") == "import":
        _record_module_import(uses, modules, importer, dotted, reads)
    else:
        _record_from_import(uses, modules, where, rec, dotted)


def _record_module_import(
    uses: defaultdict[str, _ModuleUses], modules: _Modules, importer: str, dotted: str, reads: Mapping[str, Any]
) -> None:
    # `import a.b` binds `a`: a/__init__ and a/b are both read through it
    parts = dotted.split(".")
    for i in range(1, len(parts) + 1):
        for target in modules.files.get(".".join(parts[:i]), ()):
            uses[target].readers.add(importer)
    # `import app` then `app.money.Decimal`: a submodule whose name the importer reads is read through the package
    for name, targets in modules.children.get(dotted, {}).items():
        if name in reads:
            for target in targets:
                uses[target].readers.add(importer)


def _record_from_import(uses: defaultdict[str, _ModuleUses], modules: _Modules, where: str, rec: PyImport, dotted: str) -> None:
    importer = where.rsplit(":", 1)[0]
    for name, _alias in rec.get("names") or []:
        for target in modules.files.get(dotted, ()):
            uses[target].taken.setdefault(str(name), where)
        for target in modules.files.get(f"{dotted}.{name}", ()):  # `from shop import cart`: a module
            uses[target].readers.add(importer)
