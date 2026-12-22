"""What code on the new side still uses a definition the diff removed, and whether that use can still work.

The new graph has no node for a removed definition, so nothing leads to its users. ``git grep`` finds the files that
name it. In Python each use is then settled by what it is a use of: a name by the import or module it comes from, an
attribute by the class of the object it is read from, looked up along that class's bases as they are now. An object
whose class the code does not tell is settled only by a name that nothing else defines; otherwise the use is unclear,
which is said, not guessed. Other languages have the name alone.
"""

from __future__ import annotations

import ast
import builtins
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from code_intel.constants import BUILTIN_BLOCKLIST, NodeKind
from code_intel.models import Node
from code_intel.review.checks import _COMMON_NAMES, _external_may_define, class_id_of, code_uses, module_file, qual_of
from code_intel.review.linemap import Diff
from code_intel.review.listed import DEFS
from code_intel.review.snapshot import git
from code_intel.review.sources import WORKTREE, read_blob

#: At most this many Python files are read per name; the uses in the rest are counted as unclear, from their text.
MAX_FILES = 200
#: Suffixes that can use each other's definitions; any other suffix is a family of its own.
_FAMILIES = (
    frozenset({".py", ".pyi"}),
    frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue"}),
    frozenset({".java", ".kt", ".kts"}),
    frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp"}),
)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


class Verdict(StrEnum):
    BROKEN = "broken"  # nothing defines the name there any more
    REBOUND = "rebound"  # a base class's definition now takes the use
    UNCLEAR = "unclear"


@dataclass(frozen=True)
class Use:
    path: str
    line: int
    verdict: Verdict
    certain: bool = True  # False: broken by its name alone
    owners: tuple[int, ...] = ()  # the first lines of the definitions around it, outermost first (Python)


class Queryable(Protocol):
    def query(self, cypher: str, params: dict[str, Any] | None = None) -> list[Any]: ...


def removed_uses(adapter: Queryable, repo: Path, diff: Diff, removed: list[Node]) -> dict[str, list[Use]]:
    """The uses left of each *removed* definition, by its id. Dunder methods are used without being named, and a
    function defined in another is used only there: neither is looked for."""
    wanted = [n for n in removed if not is_dunder(n.name) and not (n.kind == NodeKind.FUNCTION and "." in qual_of(n.id))]
    if not wanted:
        return {}
    hits = _grep(repo, diff.head, sorted({n.name for n in wanted}))
    head, gone = _Head(adapter, repo, diff), {n.id for n in removed}
    return {n.id: _uses_of(head, n, _related(hits.get(n.name, {}), n.file_path), class_id_of(n) in gone) for n in wanted}


def is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def named_in_code(adapter: Queryable, repo: Path, head: str, names: set[str]) -> set[str]:
    """Those of *names* that a file of the graph still has as a word (in a comment or a string too)."""
    files = {r[0] for r in adapter.query("MATCH (f:CodeNode) WHERE f.kind = 'File' RETURN f.file_path")}
    return {name for name, by_path in _grep(repo, head, sorted(names)).items() if files & by_path.keys()}


def _grep(repo: Path, head: str, names: list[str]) -> dict[str, dict[str, dict[int, str]]]:
    """name -> path -> line number -> text, for each line of the new side that has the name as a word."""
    at = ["--untracked"] if head == WORKTREE else []
    rev = [] if head == WORKTREE else [head]
    out: defaultdict[str, defaultdict[str, dict[int, str]]] = defaultdict(lambda: defaultdict(dict))
    if not names:
        return {}
    args = ("grep", "-z", "-n", "-I", "-w", "-F", *at, *(a for n in names for a in ("-e", n)), *rev, "--")
    rows = str(git(repo, *args, ok=(0, 1)))  # 1: nothing matches
    known = set(names)
    for row in rows.split("\n"):
        path, _, rest = row.partition("\0")
        line, _, text = rest.partition("\0")
        if line.isdigit():
            for name in known.intersection(re.findall(r"[\w$]+", text)):
                out[name][path.removeprefix(f"{head}:")][int(line)] = text
    return {name: dict(by_path) for name, by_path in out.items()}


def _related(by_path: dict[str, dict[int, str]], home: str) -> dict[str, dict[int, str]]:
    suffix = PurePosixPath(home).suffix
    family = next((f for f in _FAMILIES if suffix in f), frozenset({suffix}))
    return {p: lines for p, lines in by_path.items() if PurePosixPath(p).suffix in family}


def _uses_of(head: _Head, gone: Node, hits: dict[str, dict[int, str]], with_its_class: bool) -> list[Use]:
    """*with_its_class*: the class of a method went too. An object of it can come only from code that uses the class,
    which is found by the class's own name, so a method name that others have too says nothing more."""
    hits = {p: lines for p, lines in hits.items() if p in head.files}
    distinctive = _distinctive(head, gone.name, hits)
    if with_its_class and not distinctive:
        return []
    if not gone.file_path.endswith((".py", ".pyi")):
        verdict = Verdict.BROKEN if distinctive else Verdict.UNCLEAR
        return [
            Use(path, line, verdict, certain=False)
            for path in sorted(hits)
            for line in code_uses(head.text(path).splitlines(), gone.name, python=False)
        ]
    near = head.near(gone) if len(hits) > MAX_FILES else set()
    order = sorted(hits, key=lambda p: (p not in near, p))
    out: list[Use] = []
    member = class_id_of(gone) if "." in qual_of(gone.id) else None
    for path in order[:MAX_FILES]:
        module = head.module(path)
        if module is not None:
            out += _in_module(head, module, gone, member, distinctive)
    attribute = re.compile(rf"\.{re.escape(gone.name)}\b")
    for path in order[MAX_FILES:]:
        lines = code_uses(head.text(path).splitlines(), gone.name, python=True)
        out += [Use(path, ln, Verdict.UNCLEAR) for ln in lines if member is None or attribute.search(hits[path].get(ln, ""))]
    return sorted(set(out), key=lambda u: (u.path, u.line))


def _distinctive(head: _Head, name: str, hits: dict[str, dict[int, str]]) -> bool:
    """Nothing else in the repository defines or sets the name, and it is no everyday word: ``.name`` alone tells."""
    if len(name) < 4 or name in _COMMON_NAMES or name in BUILTIN_BLOCKLIST or head.defines_anywhere(name):
        return False
    w = re.escape(name)
    binds = re.compile(rf"\b(?:self|cls|this)\.{w}\s*(?::[^=\n]*)?=(?!=)|^\s*(?:\w+\s+)*{w}\s*\??\s*(?::|=(?!=))")
    return not any(binds.search(text) for lines in hits.values() for text in lines.values())


def _in_module(head: _Head, module: _Module, gone: Node, member: str | None, distinctive: bool) -> Iterator[Use]:
    for ref in module.references(gone.name):
        if member is None:
            found = _name_verdict(head, module, ref, gone)
        else:
            found = _member_verdict(head, module, ref, gone.name, member)
        if found is Verdict.UNCLEAR and ref.on is not None and distinctive and member is not None and ref.untyped:
            yield Use(module.path, ref.line, Verdict.BROKEN, False, ref.owners)
        elif found is not None:
            yield Use(module.path, ref.line, found, True, ref.owners)


# -- one use ---------------------------------------------------------------------------------------------------------


@dataclass
class _Ref:
    """One place a module names the definition. ``on``: what the name is read from, None for a bare name or an import."""

    line: int
    scopes: tuple[ast.AST, ...]
    on: ast.expr | None = None
    imported: tuple[str, str] | None = None  # (module as written, name) for an import, or a name that import bound
    path: str | None = None  # the dotted text of a string such as "pkg.mod.name", without the name
    optional: bool = False  # getattr with a default, hasattr: it does not fail
    untyped: bool = False  # set when the object's class is not known

    @property
    def owners(self) -> tuple[int, ...]:
        return tuple(s.lineno for s in self.scopes if isinstance(s, DEFS))


def _name_verdict(head: _Head, module: _Module, ref: _Ref, gone: Node) -> Verdict | None:
    """A use of a removed module-level function or class."""
    if ref.path is not None:
        target = head.dotted_module(ref.path)
    elif ref.imported is not None:
        target = head.resolve_module(module.path, ref.imported[0])
    elif ref.on is None:
        if module.path != gone.file_path or module.binds_locally(ref.scopes, gone.name) or hasattr(builtins, gone.name):
            return None
        target = module.path
    else:
        thing = head.type_of(module, ref.on, ref.scopes)
        target = thing.id if thing is not None and thing.what == "module" else None
    if target is None or not head.lost(target, gone):
        return None
    return Verdict.UNCLEAR if ref.optional else Verdict.BROKEN


def _member_verdict(head: _Head, module: _Module, ref: _Ref, name: str, owner: str) -> Verdict | None:
    """A use of a removed method (or nested class) of the class *owner*."""
    if ref.path is not None:
        cid = head.dotted_class(ref.path)
        return head.lookup(cid, name, owner) if cid else None
    if ref.on is None:
        return None
    thing = head.type_of(module, ref.on, ref.scopes)
    if thing is None:
        ref.untyped = True
        return Verdict.UNCLEAR
    if thing.what in ("module", "external"):
        return None
    found = head.lookup(thing.id, name, owner, above=thing.what == "super")
    return Verdict.UNCLEAR if found is Verdict.BROKEN and ref.optional else found


# -- one module --------------------------------------------------------------------------------------------------------


class _Module:
    """One Python file of the new side: what it binds, and where it names something."""

    def __init__(self, path: str, tree: ast.Module) -> None:
        self.path = path
        self.tree = tree

    @cached_property
    def bound(self) -> set[str]:
        """The names the module itself binds, imports included."""
        return _bound(self.tree.body)

    @cached_property
    def open(self) -> bool:
        """It can have names its text does not show: a star import, a module ``__getattr__``, ``globals()``."""
        return "__getattr__" in self.bound or any(
            (isinstance(n, ast.ImportFrom) and n.names[0].name == "*")
            or (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "globals")
            for n in ast.walk(self.tree)
        )

    @cached_property
    def imports(self) -> dict[str, tuple[str, str | None]]:
        """local name -> (module as written, name in it), or (module, None) for ``import module``. File-wide."""
        out: dict[str, tuple[str, str | None]] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    out[a.asname or a.name.partition(".")[0]] = (a.name if a.asname else a.name.partition(".")[0], None)
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    out[a.asname or a.name] = ("." * node.level + (node.module or ""), a.name)
        return out

    @cached_property
    def classes(self) -> dict[str, ast.ClassDef]:
        """Qualified name -> class statement."""
        out: dict[str, ast.ClassDef] = {}

        def walk(body: list[ast.stmt], prefix: str) -> None:
            for node in body:
                if isinstance(node, DEFS):
                    if isinstance(node, ast.ClassDef):
                        out.setdefault(prefix + node.name, node)
                    walk(node.body, f"{prefix}{node.name}.")
                elif isinstance(node, (ast.If, ast.Try, ast.With)):
                    walk([s for s in ast.iter_child_nodes(node) if isinstance(s, ast.stmt)], prefix)

        walk(self.tree.body, "")
        return out

    def binds_locally(self, scopes: tuple[ast.AST, ...], name: str) -> bool:
        return any(name in _local(s) for s in scopes if isinstance(s, _FUNCTIONS))

    def references(self, name: str) -> Iterator[_Ref]:
        aliases = {local: src for local, src in self.imports.items() if src[1] == name}
        todo: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(self.tree, ())]
        while todo:
            node, scopes = todo.pop()
            if isinstance(node, (*DEFS, ast.Lambda)):
                scopes = (*scopes, node)
            todo.extend((child, scopes) for child in ast.iter_child_nodes(node))
            ref = self._reference(node, name, aliases, scopes)
            if ref is not None:
                yield ref

    def _reference(self, node: ast.AST, name: str, aliases: dict[str, tuple[str, str | None]], scopes: tuple[ast.AST, ...]) -> _Ref | None:
        if isinstance(node, ast.ImportFrom):
            hit = next((a for a in node.names if a.name == name), None)
            return _Ref(hit.lineno, scopes, imported=("." * node.level + (node.module or ""), name)) if hit else None
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            src = aliases.get(node.id)
            if src is not None and not _rebinds(scopes, node.id):
                return _Ref(node.lineno, scopes, imported=(src[0], name))
            return _Ref(node.lineno, scopes) if node.id == name else None
        if isinstance(node, ast.Attribute) and node.attr == name and not isinstance(node.ctx, ast.Store):
            return _Ref(node.end_lineno or node.lineno, scopes, on=node.value)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "hasattr") and len(node.args) > 1:
            if isinstance(node.args[1], ast.Constant) and node.args[1].value == name:
                return _Ref(node.lineno, scopes, on=node.args[0], optional=node.func.id == "hasattr" or len(node.args) > 2)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(f".{name}"):
            owner = node.value[: -len(name) - 1]
            return _Ref(node.lineno, scopes, path=owner) if re.fullmatch(r"\w+(\.\w+)*", owner) else None
        return None


def _bound(body: list[ast.stmt]) -> set[str]:
    """The names statements bind in their own scope (not inside a def or class they contain)."""
    out: set[str] = set()
    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        if isinstance(node, DEFS):
            out.add(node.name)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out.update(a.asname or a.name.partition(".")[0] for a in node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            out.add(node.name)
        if not isinstance(node, ast.Lambda):
            todo.extend(ast.iter_child_nodes(node))
    return out


def _params(fn: ast.AST) -> list[ast.arg]:
    if not isinstance(fn, _FUNCTIONS):
        return []
    a = fn.args
    return [*a.posonlyargs, *a.args, *a.kwonlyargs, *(x for x in (a.vararg, a.kwarg) if x)]


def _local(fn: ast.AST) -> set[str]:
    """The names a function binds for itself."""
    body = fn.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
    shared = {n for s in body for x in ast.walk(s) if isinstance(x, (ast.Global, ast.Nonlocal)) for n in x.names}
    return ({p.arg for p in _params(fn)} | _bound(body)) - shared


def _rebinds(scopes: tuple[ast.AST, ...], name: str) -> bool:
    """A function around binds *name* itself, by something other than an import."""
    for fn in scopes:
        if isinstance(fn, _FUNCTIONS) and name in _local(fn):
            body = fn.body if isinstance(fn.body, list) else []
            imported = {a.asname or a.name for s in body for x in ast.walk(s) if isinstance(x, ast.ImportFrom) for a in x.names}
            return name not in imported
    return False


# -- the new side ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Thing:
    """What an expression is. ``what``: ``module`` (id: its file), ``class``, ``instance`` or ``super`` (id: the
    class's), or ``external``: something this repository does not define."""

    what: str
    id: str = ""


_EXTERNAL = _Thing("external")


@dataclass
class _Head:
    adapter: Queryable
    repo: Path
    diff: Diff
    _modules: dict[str, _Module | None] = field(default_factory=dict)

    @cached_property
    def files(self) -> set[str]:
        return {r[0] for r in self.adapter.query("MATCH (f:CodeNode) WHERE f.kind = 'File' RETURN f.file_path")}

    @cached_property
    def _by_tail(self) -> dict[str, list[str]]:
        out: defaultdict[str, list[str]] = defaultdict(list)
        for path in self.files:
            out[PurePosixPath(path).name].append(path)
        return out

    @cached_property
    def _changed(self) -> set[str]:
        return {f.new_path for f in self.diff.files if f.new_path}

    @cached_property
    def _deleted(self) -> set[str]:
        return {f.old_path for f in self.diff.files if f.old_path and f.old_path != f.new_path} - self.files

    def text(self, path: str) -> str:
        if self.diff.head == WORKTREE:
            full = self.repo / path
            return full.read_text(encoding="utf-8", errors="replace") if full.is_file() else ""
        return (read_blob(self.repo, self.diff.head, path) or b"").decode("utf-8", "replace")

    def module(self, path: str) -> _Module | None:
        """The parsed file; None when it is not there or this Python cannot parse it."""
        if path not in self._modules:
            try:
                self._modules[path] = _Module(path, ast.parse(self.text(path))) if path in self.files else None
            except (SyntaxError, ValueError, RecursionError):
                self._modules[path] = None
        return self._modules[path]

    def defines_anywhere(self, name: str) -> bool:
        rows = self.adapter.query("MATCH (n:CodeNode) WHERE n.name = $name RETURN DISTINCT n.kind", {"name": name})
        return any(r[0] not in ("File", "Folder", "ExternalModule", "Community", "Process") for r in rows)

    def near(self, gone: Node) -> set[str]:
        """The files most likely to use it: its own, and those of the code linked to its class or file."""
        home = f"{gone.file_path}:{PurePosixPath(gone.file_path).name}:File"
        cid = class_id_of(gone) or home
        ids = [home, cid, *self._below(cid)]
        rows = self.adapter.query(
            "MATCH (s:CodeNode)-[:CodeRelation]->(t:CodeNode) WHERE t.id IN $ids RETURN DISTINCT s.file_path", {"ids": ids}
        )
        return {gone.file_path, *(r[0] for r in rows)}

    # -- modules

    def resolve_module(self, path: str, written: str) -> str | None:
        """The file of the module an import in *path* names (``..pkg.mod``, ``pkg.mod``)."""
        found = module_file(lambda p: p in self.files or p in self._deleted, path, written)
        if found is not None or written.startswith(".") or not written:
            return found
        stem = written.replace(".", "/")
        tail = PurePosixPath(stem).name
        ends = [p for p in self._by_tail.get(f"{tail}.py", []) if p.endswith(f"/{stem}.py")]
        ends += [p for p in self._by_tail.get("__init__.py", []) if p.endswith(f"/{stem}/__init__.py")]
        return ends[0] if len(ends) == 1 else None

    def dotted_module(self, dotted: str) -> str | None:
        return self.resolve_module("", dotted)

    def dotted_class(self, dotted: str) -> str | None:
        parts = dotted.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            path = self.dotted_module(".".join(parts[:cut]))
            if path is not None:
                return self._class_in(path, ".".join(parts[cut:]))
        return None

    def lost(self, path: str, gone: Node, depth: int = 5) -> bool:
        """The module at *path* had *gone*'s name, or took part in this change, and no longer has it. A module that
        imports the name from one that lost it has lost it too: its own import fails."""
        if path in self._deleted:
            return path == gone.file_path
        module = self.module(path)
        if module is None or module.open or (path != gone.file_path and path not in self._changed):
            return False
        if gone.name not in module.bound:
            return self._submodule(path, gone.name) is None
        src = module.imports.get(gone.name)
        if src is None or src[1] is None or depth == 0:
            return False
        origin = self.resolve_module(path, src[0])
        return origin is not None and origin != path and src[1] == gone.name and self.lost(origin, gone, depth - 1)

    def _submodule(self, path: str, name: str) -> str | None:
        folder = PurePosixPath(path)
        if folder.name != "__init__.py":
            return None
        return next(
            (p for p in (f"{folder.parent}/{name}.py", f"{folder.parent}/{name}/__init__.py") if p in self.files or p in self._deleted),
            None,
        )

    def _class_in(self, path: str, qual: str, depth: int = 5) -> str | None:
        """The id of the class *qual* that the module at *path* defines or imports."""
        module = self.module(path)
        if module is None:
            return None
        if qual in module.classes:
            return f"{path}:{qual}:{NodeKind.CLASS}"
        first, _, rest = qual.partition(".")
        src = module.imports.get(first)
        if src is None or src[1] is None or depth == 0:
            return None
        origin = self.resolve_module(path, src[0])
        return self._class_in(origin, ".".join(x for x in (src[1], rest) if x), depth - 1) if origin else None

    # -- what an expression is

    def type_of(self, module: _Module, node: ast.expr, scopes: tuple[ast.AST, ...]) -> _Thing | None:
        """What *node* is, when the code says so; None when it does not."""
        if isinstance(node, ast.Name):
            return self._name(module, node.id, scopes)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "super":
                cid = self._class_around(module, scopes)
                return _Thing("super", cid) if cid else None
            made = self.type_of(module, node.func, scopes)
            return _Thing("instance", made.id) if made is not None and made.what == "class" else None
        if isinstance(node, ast.Attribute):
            on = self.type_of(module, node.value, scopes)
            if on is None or on.what == "external":
                return on
            return self._in_module(on.id, node.attr) if on.what == "module" else None
        return None

    def _in_module(self, path: str, name: str) -> _Thing | None:
        sub = self._submodule(path, name)
        if sub is not None:
            return _Thing("module", sub)
        cid = self._class_in(path, name)
        if cid is not None:
            return _Thing("class", cid)
        module = self.module(path)
        src = module.imports.get(name) if module is not None else None
        return self._imported(path, src) if src is not None else None

    def _imported(self, path: str, src: tuple[str, str | None]) -> _Thing | None:
        written, name = src
        origin = self.resolve_module(path, written)
        if name is None:
            return _Thing("module", origin) if origin else self._package(written)
        if origin is not None:
            return self._in_module(origin, name) if origin != path else None
        inner = self.resolve_module(path, f"{written}{'' if written.endswith('.') else '.'}{name}")
        return _Thing("module", inner) if inner else self._package(written)

    def _package(self, written: str) -> _Thing | None:
        """An import that names no file: another library, unless a folder of this repository has that name."""
        first = written.lstrip(".").partition(".")[0]
        return None if written.startswith(".") or any(first in PurePosixPath(p).parts for p in self.files) else _EXTERNAL

    def _class_around(self, module: _Module, scopes: tuple[ast.AST, ...]) -> str | None:
        """The id of the class whose method the innermost function of *scopes* is in."""
        at = next((i for i in range(len(scopes) - 1, -1, -1) if isinstance(scopes[i], ast.ClassDef)), None)
        if at is None or at == len(scopes) - 1:
            return None
        qual = ".".join(s.name for s in scopes[: at + 1] if isinstance(s, DEFS))
        return f"{module.path}:{qual}:{NodeKind.CLASS}"

    def _name(self, module: _Module, name: str, scopes: tuple[ast.AST, ...]) -> _Thing | None:
        for i in range(len(scopes) - 1, -1, -1):
            fn = scopes[i]
            if isinstance(fn, _FUNCTIONS) and name in _local(fn):
                return self._variable(module, fn, name, scopes[: i + 1])
        src = module.imports.get(name)
        if src is not None:
            return self._imported(module.path, src)
        if name in module.classes:
            return _Thing("class", f"{module.path}:{name}:{NodeKind.CLASS}")
        return self._assigned(module, _body(module.tree), name, ()) if name in module.bound else None

    def _variable(self, module: _Module, fn: ast.AST, name: str, scopes: tuple[ast.AST, ...]) -> _Thing | None:
        """What a function's own name is: ``self`` or ``cls``, an annotated parameter, or a new object."""
        params = _params(fn)
        body = _body(fn)
        param = next((p for p in params if p.arg == name), None)
        if param is None:
            src = module.imports.get(name)
            if src is not None and not _rebinds((fn,), name):
                return self._imported(module.path, src)
            return self._assigned(module, body, name, scopes)
        if name in _bound(body):
            return None
        if param is params[0] and len(scopes) > 1 and isinstance(scopes[-2], ast.ClassDef) and not isinstance(fn, ast.Lambda):
            how = {d.id for d in getattr(fn, "decorator_list", []) if isinstance(d, ast.Name)}
            if "staticmethod" not in how:
                cid = self._class_around(module, scopes)
                is_class = "classmethod" in how or getattr(fn, "name", "") in ("__new__", "__init_subclass__", "__class_getitem__")
                return _Thing("class" if is_class else "instance", cid) if cid else None
        return self._annotated(module, param.annotation, scopes[:-1])

    def _assigned(self, module: _Module, body: list[ast.stmt], name: str, scopes: tuple[ast.AST, ...]) -> _Thing | None:
        """The class of a variable whose every binding in *body* makes an object of it, or is annotated with it."""
        found: set[_Thing | None] = set()
        bindings = 0
        for node in _own_nodes(body):
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store):
                bindings += 1
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                names_itself = any(isinstance(x, ast.Name) and x.id == name for x in ast.walk(node.value))
                found.add(None if names_itself else self.type_of(module, node.value, scopes))
                bindings -= 1
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
                found.add(self._annotated(module, node.annotation, scopes))
                bindings -= 1
        return found.pop() if len(found) == 1 and bindings == 0 else None

    def _annotated(self, module: _Module, annotation: ast.expr | None, scopes: tuple[ast.AST, ...]) -> _Thing | None:
        """An object of the one class an annotation names: ``C``, ``"C"``, ``Optional[C]``, ``C | None``."""
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(annotation, ast.BinOp):
            sides = [s for s in (annotation.left, annotation.right) if not (isinstance(s, ast.Constant) and s.value is None)]
            return self._annotated(module, sides[0], scopes) if len(sides) == 1 else None
        if isinstance(annotation, ast.Subscript):
            of = annotation.value
            optional = (of.attr if isinstance(of, ast.Attribute) else of.id if isinstance(of, ast.Name) else "") == "Optional"
            return self._annotated(module, annotation.slice, scopes) if optional else None
        if not isinstance(annotation, (ast.Name, ast.Attribute)):
            return None
        named = self.type_of(module, annotation, scopes)
        return _Thing("instance", named.id) if named is not None and named.what == "class" else None

    # -- classes

    @cached_property
    def _extends(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """class -> its bases, and base -> its subclasses, as the graph has them."""
        up: defaultdict[str, list[str]] = defaultdict(list)
        down: defaultdict[str, list[str]] = defaultdict(list)
        rows = self.adapter.query(
            "MATCH (c:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type IN ['EXTENDS', 'IMPLEMENTS'] AND c.kind = 'Class' RETURN c.id, b.id"
        )
        for c, b in rows:
            up[c].append(b)
            down[b].append(c)
        return up, down

    def _line(self, cid: str) -> list[str]:
        """The class and its ancestors, nearest first."""
        out = [cid]
        for c in out:
            out += [b for b in self._extends[0].get(c, []) if b not in out]
        return out

    def _below(self, cid: str) -> list[str]:
        out = [cid]
        for c in out:
            out += [d for d in self._extends[1].get(c, []) if d not in out]
        return out[1:]

    def _statement(self, cid: str) -> ast.ClassDef | None:
        path, qual, _ = cid.rsplit(":", 2)
        module = self.module(path)
        return module.classes.get(qual) if module is not None else None

    def _has(self, cid: str, name: str) -> bool | None:
        """The class itself defines or sets *name*; None when that cannot be known (a base outside the repository, a
        ``__getattr__``, a metaclass)."""
        _, qual, kind = cid.rsplit(":", 2)
        if kind != NodeKind.CLASS:
            return None if _external_may_define(qual, name) else False
        node = self._statement(cid)
        if node is None:
            return None
        bound = _bound(node.body)
        if name in bound or name in _set_on_self(node):
            return True
        known = {b.rsplit(":", 2)[1].rsplit(".", 1)[-1] for b in self._extends[0].get(cid, [])}
        dynamic = {"__getattr__", "__getattribute__"} & bound or any(
            k.arg != "metaclass" or _tail(k.value) != "ABCMeta" for k in node.keywords
        )
        return None if dynamic or any(_tail(b) not in known and _external_may_define(_tail(b) or "?", name) for b in node.bases) else False

    def lookup(self, cid: str, name: str, owner: str, *, above: bool = False) -> Verdict | None:
        """What a use of *name* on the class *cid* finds now that the class *owner* lost it; None when the use was
        never *owner*'s, or still finds what it found before. *above*: the search starts past the class itself."""
        line = self._line(cid)
        if owner not in line:
            return self._through_subclasses(cid, name, owner)
        unknown = False
        for i, c in enumerate(line):
            has = False if above and i == 0 else self._has(c, name)
            if has:
                return (Verdict.UNCLEAR if unknown else Verdict.REBOUND) if i > line.index(owner) else None
            unknown = unknown or has is None
        if unknown or (not above and any(self._has(d, name) for d in self._below(cid))):
            return Verdict.UNCLEAR
        return Verdict.BROKEN

    def _through_subclasses(self, cid: str, name: str, owner: str) -> Verdict | None:
        """A mixin uses what a class beside it brings: broken when a subclass that has both no longer finds it."""
        if any(self._has(c, name) for c in self._line(cid)):
            return None
        found = [self.lookup(d, name, owner) for d in self._below(cid) if owner in self._line(d)]
        return next((v for v in (Verdict.BROKEN, Verdict.UNCLEAR, Verdict.REBOUND) if v in found), None)

    def closed(self, cid: str) -> bool:
        """Every ancestor of the class is a class of this repository, or one that reads nothing of it."""
        return self._has(cid, "") is not None and all(self._has(c, "") is not None for c in self._line(cid))


def _body(fn: ast.AST) -> list[ast.stmt]:
    body = getattr(fn, "body", [])
    return body if isinstance(body, list) else []


def _own_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node of *body* outside the defs, classes and lambdas in it."""
    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (*DEFS, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))


def _set_on_self(cls: ast.ClassDef) -> set[str]:
    """The attributes its methods set: ``self.x = …``."""
    return {
        n.attr
        for n in ast.walk(cls)
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name) and n.value.id in ("self", "cls")
    }


def _tail(node: ast.expr) -> str:
    while isinstance(node, ast.Subscript):
        node = node.value
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def unnoticed(adapter: Queryable, repo: Path, diff: Diff, dropped: dict[str, frozenset[str]]) -> set[str]:
    """The classes of *dropped* (class -> the plain attributes it lost) that nothing can miss: no file of the graph has
    the names any more, and no base from outside the repository could read them."""
    names = {name for lost in dropped.values() for name in lost}
    if not names:
        return set()
    named, head = named_in_code(adapter, repo, diff.head, names), _Head(adapter, repo, diff)
    return {cid for cid, lost in dropped.items() if lost and not lost & named and head.closed(cid)}
