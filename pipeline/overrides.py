"""Methods that a base class defined outside the repository calls: overrides are dead-code roots.

A torch ``nn.Module`` subclass's ``forward``, a transformers ``Trainer`` subclass's ``compute_loss`` and an
``http.server.HTTPServer`` subclass's ``handle_error`` have no caller in the repository: the base's own code calls
them. A stdlib or builtin base is read from the running interpreter, so only a real override counts (a helper method of
an ``Exception`` subclass is not one). A third-party base is not installed where the graph is built and its methods
cannot be listed, so every method of a class built on one is kept, with the base named. Bases are followed through
in-repo parent classes.

TypeScript and JavaScript say it in the class, too: React calls ``componentDidCatch`` of a ``React.Component``, Node ``_transform`` of a
stream, the browser ``connectedCallback`` of an ``HTMLElement``. The call tracer, which follows the names, notes such a base
(``outside_bases``); what it defines is not known here, so all methods but the private ones are kept.

Why: on the DEV repositories of a public labelled benchmark (skylos-groundtruth), overrides of Trainer, nn.Module and
HTTPServer methods were reported dead, and so was everything only they call.
"""

from __future__ import annotations

import builtins
import functools
import importlib
import importlib.util
import logging
import os
import re
import sys
import sysconfig
import warnings
from collections import defaultdict
from itertools import chain
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.languages.of_file import is_python
from pipeline.py_imports import bound_names, imported_module, module_keys, records
from pipeline.source import read_source_text

logger = logging.getLogger(__name__)

#: On a class or interface of TypeScript or JavaScript: the bases in its head that are none of the project's, each with its ``name`` and
#: the ``package`` that exports it, or, where it cannot be followed, what is written there (``unknown``)
OUTSIDE_BASES = "outside_bases"

#: Stdlib modules not imported to list a base class's methods: importing them has visible effects.
_NO_INTROSPECT = frozenset(
    {
        "antigravity",
        "this",
        "idlelib",
        "turtle",
        "turtledemo",
        "tkinter",
    }
)


class _Base(NamedTuple):
    expr: str  # as written in the class statement: ``nn.Module``
    methods: frozenset[str] | None  # what the base defines; None: a third-party base, which cannot be listed
    where: str = "defined outside the repo"


def override_roots(
    graph: KnowledgeGraph, symbol_by_id: dict[str, Node], repo_path: Path, framework_classes: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Method id -> ``alive_override: ...`` reason, for each method that may override a method of a base class
    defined outside the repository.

    *framework_classes* are classes a framework plug-in claims (a Django model, a routed view). The plug-in knows
    which of their methods the framework calls, so a third-party base does not keep all of them alive; a stdlib base's
    real overrides still count."""
    classes = _Classes(graph, symbol_by_id, repo_path)
    roots: dict[str, str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        method = symbol_by_id.get(edge.target_id)
        if method is None or method.kind != NodeKind.METHOD or (method.metadata or {}).get("private"):
            continue
        if edge.source_id in symbol_by_id:
            # of a TypeScript class a plug-in knows its own calls alone, not what the base calls (``getInitialProps`` of Next's Document)
            listed_only = edge.source_id in framework_classes and is_python(method)
            reason = classes.override_reason(edge.source_id, method.name.rsplit(".", 1)[-1], listed_only)
            if reason:
                roots[edge.target_id] = reason
    return roots


class _Classes:
    """Each in-repo class's bases outside the repository, its own and its in-repo ancestors'."""

    def __init__(self, graph: KnowledgeGraph, symbol_by_id: dict[str, Node], repo_path: Path) -> None:
        self._symbols = symbol_by_id
        self._repo = repo_path
        self._files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        self._module_files = _module_files(self._files)
        self._defined = _top_level_names(symbol_by_id)
        self._parents: dict[str, dict[str, None]] = defaultdict(dict)  # in the order of the links: that of a set hangs on the process
        for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
            target = symbol_by_id.get(edge.target_id)
            if target is not None and target.kind == NodeKind.CLASS:
                self._parents[edge.source_id][edge.target_id] = None
        self._outside = {
            n.id: [_outside_base(base) for base in bases] for n in graph.iter_nodes() if (bases := (n.metadata or {}).get(OUTSIDE_BASES))
        }
        if self._outside:  # an interface can stand between a class and such a base
            for edge in chain(graph.get_edges(edge_type=EdgeType.EXTENDS), graph.get_edges(edge_type=EdgeType.IMPLEMENTS)):
                if (edge.metadata or {}).get("language") == "typescript":
                    self._parents[edge.source_id][edge.target_id] = None
        self._bound: dict[str, dict[str, str]] = {}
        self._inherited: dict[str, list[_Base]] = {}

    def override_reason(self, class_id: str, method: str, listed_only: bool = False) -> str | None:
        """Why *method* of *class_id* may be called through a base class defined outside the repo; None if it cannot.
        With *listed_only*, only a base whose methods can be listed counts."""
        for base in self._inherited_bases(class_id):
            if base.methods is None and not listed_only:
                return f"alive_override: may override a method of {base.expr} ({base.where})"
            if base.methods is not None and method in base.methods:
                return f"alive_override: overrides {base.expr}.{method}"
        return None

    def _inherited_bases(self, class_id: str) -> list[_Base]:
        if class_id not in self._inherited:
            seen, todo, out = {class_id}, [class_id], []
            while todo:
                cur = todo.pop()
                out += self._own_bases(cur)
                todo += [p for p in self._parents.get(cur, ()) if p not in seen]
                seen.update(self._parents.get(cur, ()))
            self._inherited[class_id] = out
        return self._inherited[class_id]

    def _own_bases(self, class_id: str) -> list[_Base]:
        node = self._symbols.get(class_id)
        written = (node.metadata or {}).get("base_classes") if node is not None else None
        if node is None or not written:  # only Python's parser writes these
            return self._outside.get(class_id, [])
        internal = {self._symbols[p].name.rsplit(".", 1)[-1] for p in self._parents.get(class_id, ())}
        bound = self._bound_in(node.file_path)
        out = []
        for base in written:
            expr = base.split("[", 1)[0].strip()
            if "=" in base or expr in ("", "object") or expr.rsplit(".", 1)[-1] in internal:
                continue
            target = self._outside_target(expr, bound, node.file_path)
            if target is not None:
                out.append(_Base(expr, _stdlib_methods(target)))
        return out

    def _bound_in(self, file_path: str) -> dict[str, str]:
        if file_path not in self._bound:
            self._bound[file_path] = bound_names(self._files.get(file_path))
        return self._bound[file_path]

    def _outside_target(self, expr: str, bound: dict[str, str], file_path: str) -> str | None:
        """The dotted path of a base outside the repository, or None: in the repository (one the resolver did not
        link), or defined in the class's own file by an assignment, which cannot be followed."""
        root, _, rest = expr.partition(".")
        if root in bound:
            target = bound[root] + (f".{rest}" if rest else "")
            return None if target.startswith(".") or self._in_repo(target) else target
        if hasattr(builtins, root):
            return f"builtins.{expr}"
        return self._star_target(expr, root, file_path)

    def _star_target(self, expr: str, root: str, file_path: str) -> str | None:
        """``from torch.nn import *`` then ``class Encoder(Module)``: the base came from a star import of a module
        outside the repository, unless the file assigns the name itself (``Base = Plugin``), which cannot be
        followed."""
        stars = [f"{m}.{expr}" for m in self._star_modules(file_path)]
        outside = next((t for t in stars if not self._in_repo(t)), None)
        return None if outside is None or self._assigns(file_path, root) else outside

    def _in_repo(self, target: str) -> bool:
        """Whether *target* lies in a module of the repository: whatever it names there, a class or a name bound to
        one (``Base = declarative_base()``), is not outside it.

        The longest leading part that is a repository module decides, and only if that module holds the next part
        (as a submodule, or a name it defines, imports or assigns). A test folder named like a third-party package
        (``tests/sphinx/``) is importable as ``sphinx`` from ``tests/``, but it defines no ``writers``, so
        ``sphinx.writers.html.HTMLTranslator`` stays the installed package's."""
        parts = target.split(".")
        for i in range(len(parts) - 1, 0, -1):
            files = self._module_files.get(".".join(parts[:i]))
            if files:
                return ".".join(parts[: i + 1]) in self._module_files or any(self._binds(fp, parts[i]) for fp in files)
        return False

    def _binds(self, file_path: str, name: str) -> bool:
        """Whether the module *file_path* may hold *name*: a top-level def or class, an import, an assignment, or a
        star import that may bring it."""
        if name in self._defined.get(file_path, ()) or name in self._bound_in(file_path):
            return True
        return bool(self._star_modules(file_path)) or self._assigns(file_path, name)

    def _assigns(self, file_path: str, name: str) -> bool:
        try:
            source = read_source_text(self._repo / file_path, encoding="utf-8", errors="replace")
        except OSError:
            return True  # unreadable: do not claim the name came from outside
        return re.search(rf"^{re.escape(name)}\s*(?::[^=\n]*)?=(?!=)", source, re.MULTILINE) is not None

    def _star_modules(self, file_path: str) -> list[str]:
        node = self._files.get(file_path)
        if node is None:
            return []
        return [m for rec in records(node) if rec.get("is_star") and (m := imported_module(file_path, rec))]


def _outside_base(noted: dict[str, str]) -> _Base:
    if "unknown" in noted:
        return _Base(noted["unknown"], None, "which cannot be followed")
    return _Base(" of ".join(part for part in (noted["name"], noted.get("package")) if part), None)


def _module_files(files: dict[str, Node]) -> dict[str, list[str]]:
    """A dotted module name -> the repository files an absolute import of it may mean."""
    out: dict[str, list[str]] = defaultdict(list)
    for fp in files:
        if fp.endswith((".py", ".pyi")):
            for key in _own_keys(fp):
                out[key].append(fp)
    return out


def _top_level_names(symbol_by_id: dict[str, Node]) -> dict[str, set[str]]:
    """File -> the names of the classes and functions it defines at module level."""
    out: dict[str, set[str]] = defaultdict(set)
    for node in symbol_by_id.values():
        if "." not in node.name:
            out[node.file_path].add(node.name)
    return out


def _own_keys(file_path: str) -> list[str]:
    """The dotted names an absolute import can mean *file_path* by. A path suffix whose top part is a stdlib module
    is left out: in Python 3 ``import http.server`` is the stdlib's, not ``app/http/server.py``."""
    keys = module_keys(file_path)
    return keys[:1] + [k for k in keys[1:] if k.split(".", 1)[0] not in sys.stdlib_module_names]


@functools.cache
def _stdlib_methods(dotted: str) -> frozenset[str] | None:
    """Method names, dunders left out, of a stdlib or builtin class; None when *dotted* is not one.

    The names come from the namespaces along the class's MRO, not dir(): a metaclass may narrow dir(), as Enum's does
    to the members, which hid the hooks the base calls (``_generate_next_value_``, ``_missing_``)."""
    parts = dotted.split(".")
    for cut in range(len(parts) - 1, 0, -1):  # the longest importable module prefix, then attributes
        if not _importable(parts[:cut]):
            continue
        obj = _import_attribute(".".join(parts[:cut]), parts[cut:])
        if obj is not None:
            return _class_attributes(obj) if isinstance(obj, type) else None
    return None


def _importable(module: list[str]) -> bool:
    """Whether the dotted name is that of a public stdlib module, so that importing it only defines things. The code that
    is read chooses the name. A name with a leading underscore, in any part, is an internal one (PEP 8): a ``__main__``
    is a program that starts when it is imported, others load a library of the system."""
    public = not any(part.startswith("_") for part in module)
    return public and module[0] in sys.stdlib_module_names and module[0] not in _NO_INTROSPECT and _comes_with_python(module[0])


@functools.cache
def _comes_with_python(name: str) -> bool:
    """Whether the top module *name* is found, and it is not run for that, in the interpreter or in its own folders. A name
    of the stdlib that this machine lacks (winreg) can be a file of the repository, where that is on the import path."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return False
    if spec is None or spec.origin in ("built-in", "frozen"):
        return spec is not None
    compiled = sysconfig.get_path("platstdlib", vars={"platbase": sys.base_exec_prefix})  # not that of a virtualenv
    folders = (sysconfig.get_path("stdlib"), compiled, os.path.join(compiled, "lib-dynload"))
    at = [*(spec.submodule_search_locations or ()), spec.origin or ""][0]  # the folder of a package, else the file
    return os.path.realpath(os.path.dirname(at)) in {os.path.realpath(folder) for folder in folders}


@functools.cache
def types_of_module(module: str) -> dict[type, frozenset[str]]:
    """The classes that a module of Python's library has, by name in it, each with the names of all its attributes; none for another module."""
    if not _importable(module.split(".")):
        return {}
    there = _import_attribute(module, [])
    found = [vars(there)[name] for name in sorted(vars(there))] if isinstance(there, ModuleType) else []
    return {each: frozenset(name for above in each.__mro__ for name in vars(above)) for each in found if isinstance(each, type)}


def _class_attributes(cls: type) -> frozenset[str]:
    """The names *cls* and its bases define, dunders left out."""
    names = {name for klass in cls.__mro__ for name in vars(klass)}
    return frozenset(n for n in names if not (n.startswith("__") and n.endswith("__")))


def _import_attribute(module: str, attrs: list[str]) -> object:
    """What *attrs* name in the stdlib module, None when they name nothing."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # deprecated stdlib modules warn on import
            obj: object = importlib.import_module(module)
            for attr in attrs:
                obj = _named(obj, attr)
    except (Exception, SystemExit):  # noqa: BLE001 - unimportable: the caller tries a shorter module prefix
        logger.debug("cannot read %s of stdlib module %s", ".".join(attrs) or "it", module, exc_info=True)
        return None
    return obj


def _named(obj: object, name: str) -> object:
    """What *name* is in a module or a class, None for any other object. It is looked up and not asked for with getattr,
    which runs code: the code that is read chooses the name, and ctypes.cdll loads the library of any name it is asked for.
    Only a name that a module itself lists is asked for, since some load a class no sooner (concurrent.futures)."""
    if isinstance(obj, ModuleType) and name in getattr(obj, "__all__", ()):
        return getattr(obj, name)
    spaces = obj.__mro__ if isinstance(obj, type) else (obj,) if isinstance(obj, ModuleType) else ()
    return next((vars(space)[name] for space in spaces if name in vars(space)), None)
