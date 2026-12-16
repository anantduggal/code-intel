"""Methods that a base class defined outside the repository calls: overrides are dead-code roots.

A torch ``nn.Module`` subclass's ``forward``, a transformers ``Trainer`` subclass's ``compute_loss`` and an
``http.server.HTTPServer`` subclass's ``handle_error`` have no caller in the repository: the base's own code calls
them. A stdlib or builtin base is read from the running interpreter, so only a real override counts (a helper method of
an ``Exception`` subclass is not one). A third-party base is not installed where the graph is built and its methods
cannot be listed, so every method of a class built on one is kept, with the base named. Bases are followed through
in-repo parent classes.

Why: on the DEV repositories of a public labelled benchmark (skylos-groundtruth), overrides of Trainer, nn.Module and
HTTPServer methods were reported dead, and so was everything only they call.
"""

from __future__ import annotations

import builtins
import functools
import importlib
import logging
import sys
import warnings
from collections import defaultdict
from typing import Any, NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.py_imports import bound_names, module_keys

logger = logging.getLogger(__name__)

#: Stdlib modules not imported to list a base class's methods: importing them has visible effects.
_NO_INTROSPECT = frozenset(
    {
        "antigravity",
        "this",
        "__hello__",
        "__phello__",
        "idlelib",
        "turtle",
        "turtledemo",
        "tkinter",
        "__main__",
    }
)


class _Base(NamedTuple):
    expr: str  # as written in the class statement: ``nn.Module``
    methods: frozenset[str] | None  # what the base defines; None: a third-party base, which cannot be listed


def override_roots(graph: KnowledgeGraph, symbol_by_id: dict[str, Node]) -> dict[str, str]:
    """Method id -> ``alive_override: ...`` reason, for each method that may override a method of a base class
    defined outside the repository."""
    classes = _Classes(graph, symbol_by_id)
    roots: dict[str, str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        method = symbol_by_id.get(edge.target_id)
        if method is not None and method.kind == NodeKind.METHOD and edge.source_id in symbol_by_id:
            reason = classes.override_reason(edge.source_id, method.name.rsplit(".", 1)[-1])
            if reason:
                roots[edge.target_id] = reason
    return roots


class _Classes:
    """Each in-repo class's bases outside the repository, its own and its in-repo ancestors'."""

    def __init__(self, graph: KnowledgeGraph, symbol_by_id: dict[str, Node]) -> None:
        self._symbols = symbol_by_id
        self._files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        self._own_modules = {key for fp in self._files if fp.endswith((".py", ".pyi")) for key in module_keys(fp)}
        self._parents: dict[str, set[str]] = defaultdict(set)
        for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
            target = symbol_by_id.get(edge.target_id)
            if target is not None and target.kind == NodeKind.CLASS:
                self._parents[edge.source_id].add(edge.target_id)
        self._bound: dict[str, dict[str, str]] = {}
        self._inherited: dict[str, list[_Base]] = {}

    def override_reason(self, class_id: str, method: str) -> str | None:
        """Why *method* of *class_id* may be called through a base class defined outside the repo; None if it cannot."""
        for base in self._inherited_bases(class_id):
            if base.methods is None:
                return f"alive_override: may override a method of {base.expr} (defined outside the repo)"
            if method in base.methods:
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
        node = self._symbols[class_id]
        internal = {self._symbols[p].name.rsplit(".", 1)[-1] for p in self._parents.get(class_id, ())}
        bound = self._bound_in(node.file_path)
        out = []
        for base in (node.metadata or {}).get("base_classes") or ():
            expr = base.split("[", 1)[0].strip()
            if "=" in base or expr in ("", "object") or expr.rsplit(".", 1)[-1] in internal:
                continue
            target = self._outside_target(expr, bound)
            if target is not None:
                out.append(_Base(expr, _stdlib_methods(target)))
        return out

    def _bound_in(self, file_path: str) -> dict[str, str]:
        if file_path not in self._bound:
            self._bound[file_path] = bound_names(self._files.get(file_path))
        return self._bound[file_path]

    def _outside_target(self, expr: str, bound: dict[str, str]) -> str | None:
        """The dotted path of a base outside the repository, or None: in the repository (one the resolver did not
        link), or defined in the class's own file by an assignment, which cannot be followed."""
        root, _, rest = expr.partition(".")
        if root not in bound:
            return f"builtins.{expr}" if hasattr(builtins, root) else None
        target = bound[root] + (f".{rest}" if rest else "")
        parts = target.split(".")
        if target.startswith(".") or any(".".join(parts[:i]) in self._own_modules for i in range(1, len(parts))):
            return None
        return target


@functools.cache
def _stdlib_methods(dotted: str) -> frozenset[str] | None:
    """Method names, dunders left out, of a stdlib or builtin class; None when *dotted* is not one."""
    parts = dotted.split(".")
    if parts[0] != "builtins" and (parts[0] not in sys.stdlib_module_names or parts[0] in _NO_INTROSPECT):
        return None
    for cut in range(len(parts) - 1, 0, -1):  # the longest importable module prefix, then attributes
        obj = _import_attribute(".".join(parts[:cut]), parts[cut:])
        if obj is not None:
            return frozenset(n for n in dir(obj) if not (n.startswith("__") and n.endswith("__"))) if isinstance(obj, type) else None
    return None


def _import_attribute(module: str, attrs: list[str]) -> Any:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # deprecated stdlib modules warn on import
            obj: Any = importlib.import_module(module)
        for attr in attrs:
            obj = getattr(obj, attr)
    except Exception:  # noqa: BLE001 - unimportable, or no such attribute: the caller tries a shorter module prefix
        logger.debug("no %s in stdlib module %s", ".".join(attrs) or "module", module, exc_info=True)
        return None
    return obj
