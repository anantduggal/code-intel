"""Python name resolution for framework plug-ins: imports per file and dotted references to graph symbols.

Shared by every Python plug-in through ``py_index(ctx)`` so each file's imports are parsed once per stage.
"""

from __future__ import annotations

from typing import Any

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import pyast
from pipeline.frameworks.context import FrameworkCtx


class PyIndex:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._imports: dict[str, dict[str, pyast.ImportRef]] = {}
        self._roots: dict[str, set[str]] = {}

    def tree(self, file_path: str) -> Any | None:
        tree = self.ctx.tree(file_path, "python")
        return tree.root_node if tree is not None else None

    def imports(self, file_path: str) -> dict[str, pyast.ImportRef]:
        if file_path not in self._imports:
            root = self.tree(file_path)
            self._imports[file_path] = (
                pyast.imports(root, file_path, self.ctx.py_resolve_relative) if root is not None else {}
            )
        return self._imports[file_path]

    def imported_roots(self, file_path: str) -> set[str]:
        """Top-level packages the file imports; a cheap byte check first, so only candidate files are parsed."""
        if file_path not in self._roots:
            root = self.tree(file_path)
            self._roots[file_path] = pyast.imported_roots(root) if root is not None else set()
        return self._roots[file_path]

    def imports_any(self, file_path: str, packages: frozenset[str] | set[str]) -> bool:
        src = self.ctx.source(file_path)
        if src is None or not any(p.encode() in src for p in packages):
            return False
        return bool(self.imported_roots(file_path) & set(packages))

    # -- references ----------------------------------------------------------------------------------------

    def _symbol_in_module(self, module: str, local: str, near: str, depth: int) -> Node | None:
        mf = self.ctx.py_module_file(module, near)
        if mf is None:
            return None
        node = self.ctx.symbol(mf, local)
        if node is not None:
            return node
        if depth <= 0:
            return None
        # One re-export hop: ``from .views import order_list`` inside a package's __init__ (or any module)
        head, _, rest = local.partition(".")
        imp = self.imports(mf).get(head)
        if imp is not None:
            return self._from_import(imp, rest.split(".") if rest else [], mf, depth - 1)
        return None

    def _from_import(self, imp: pyast.ImportRef, rest: list[str], near: str, depth: int) -> Node | None:
        if imp.attr is not None:
            node = self._symbol_in_module(imp.module, ".".join([imp.attr, *rest]), near, depth)
            if node is not None:
                return node
            # ``from orders import views`` then ``views.order_list``: the attr is a submodule
            if rest:
                return self.resolve_absolute(".".join([imp.module, imp.attr, *rest]), near, depth)
            return None
        if not rest:
            return None
        return self.resolve_absolute(".".join([imp.module, *rest]), near, depth)

    def resolve_absolute(self, dotted: str, near: str | None = None, depth: int = 2) -> Node | None:
        """``orders.views.OrderList`` -> the symbol, trying each split of module path / local name."""
        parts = dotted.split(".")
        for k in range(len(parts) - 1, 0, -1):
            node = self._symbol_in_module(".".join(parts[:k]), ".".join(parts[k:]), near or "", depth)
            if node is not None:
                return node
        return None

    def resolve(self, file_path: str, ref: str, depth: int = 2) -> Node | None:
        """A dotted name as written in *file_path* (``views.order_list``, ``OrderView``) -> the symbol it names."""
        if not ref:
            return None
        node = self.ctx.symbol(file_path, ref)
        if node is not None:
            return node
        parts = ref.split(".")
        imps = self.imports(file_path)
        for i in range(len(parts), 0, -1):
            head = ".".join(parts[:i])
            imp = imps.get(head)
            if imp is not None:
                return self._from_import(imp, parts[i:], file_path, depth)
        return None

    def resolve_module_attr(self, file_path: str, ref: str) -> tuple[str, str] | None:
        """``orders.router`` / ``router`` (imported) -> (graph path, variable name) of a module-level object."""
        parts = ref.split(".")
        imps = self.imports(file_path)
        if len(parts) == 1:
            imp = imps.get(ref)
            if imp is None:
                return (file_path, ref)
            if imp.attr is None:
                return None
            mf = self.ctx.py_module_file(imp.module, file_path)
            return (mf, imp.attr) if mf else None
        head, var = ".".join(parts[:-1]), parts[-1]
        imp = imps.get(head)
        if imp is None:
            mf = self.ctx.py_module_file(head, file_path)
            return (mf, var) if mf else None
        module = imp.module if imp.attr is None else f"{imp.module}.{imp.attr}"
        mf = self.ctx.py_module_file(module, file_path)
        return (mf, var) if mf else None

    def handler(self, file_path: str, ref: str) -> Node | None:
        """Resolve a view/handler reference; ``Cls.as_view`` style refs resolve to the class."""
        node = self.resolve(file_path, ref)
        if node is None and "." in ref:
            node = self.resolve(file_path, ref.rsplit(".", 1)[0])
        if node is not None and node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT):
            return None
        return node


def py_index(ctx: FrameworkCtx) -> PyIndex:
    idx = ctx.__dict__.get("_py_index")
    if idx is None:
        idx = ctx.__dict__["_py_index"] = PyIndex(ctx)
    return idx
