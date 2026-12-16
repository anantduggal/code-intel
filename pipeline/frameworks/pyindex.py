"""Python name resolution for framework plug-ins: imports per file and dotted references to graph symbols.

Shared by every Python plug-in through ``py_index(ctx)`` so each file's imports are parsed once per stage.
"""

from __future__ import annotations

from collections import deque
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

    def lineage(self, cls: Node, limit: int = 16) -> list[Node]:
        """The class, then the in-repo classes it derives from, nearest first (breadth-first, cycle-safe).

        Each base is resolved through the imports of the file that names it. The context's name-only fallback
        would also take an unrelated in-repo class of the same simple name, and with it methods the view lacks.
        """
        memo = self.__dict__.setdefault("_lineage", {})
        if cls.id in memo:
            return memo[cls.id]
        out: list[Node] = []
        seen = {cls.id}
        queue = deque([cls])
        while queue and len(out) < limit:
            c = queue.popleft()
            out.append(c)
            for _name, written in self.ctx.base_refs(c):
                parent = self.resolve(c.file_path, written)
                if parent is not None and parent.kind == NodeKind.CLASS and parent.id not in seen:
                    seen.add(parent.id)
                    queue.append(parent)
        memo[cls.id] = out
        return out

    def inherited_members(self, cls: Node) -> dict[str, Node]:
        """Simple name -> the member a class has: its own, else the nearest in-repo base's (own ones first)."""
        out: dict[str, Node] = {}
        for c in self.lineage(cls):
            for m in self.ctx.members(c):
                out.setdefault(m.name.rsplit(".", 1)[-1], m)
        return out

    def handler(self, file_path: str, ref: str) -> Node | None:
        """Resolve a view/handler reference; ``Cls.as_view`` style refs resolve to the class."""
        node = self.resolve(file_path, ref)
        if node is None and "." in ref:
            node = self.resolve(file_path, ref.rsplit(".", 1)[0])
        if node is not None and node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT):
            return None
        return node


    # -- string constants --------------------------------------------------------------------------------

    def _assignments(self, file_path: str) -> dict[str, Any]:
        """Module-level ``NAME = value`` / ``NAME: T = value`` -> value node (last one wins)."""
        cache = self.__dict__.setdefault("_assign_cache", {})
        if file_path not in cache:
            root = self.tree(file_path)
            cache[file_path] = {n: v for n, v, _ in pyast.module_assignments(root)} if root is not None else {}
        return cache[file_path]

    def _class_attr(self, file_path: str, cls_name: str, attr: str) -> Any | None:
        root = self.tree(file_path)
        if root is None:
            return None
        for d in pyast.iter_definitions(root):
            if d.kind == "class" and d.local == cls_name:
                body = d.node.child_by_field_name("body")
                if body is not None:
                    found = {n: v for n, v, _ in pyast.module_assignments(body)}
                    return found.get(attr)
        return None

    def _name_value(self, file_path: str, name: str, depth: int) -> tuple[str, Any] | None:
        """Where a bare name's value is: (file, value node) in this module or the one it is imported from."""
        value = self._assignments(file_path).get(name)
        if value is not None:
            return file_path, value
        imp = self.imports(file_path).get(name)
        if imp is not None and imp.attr is not None and depth > 0:
            mf = self.ctx.py_module_file(imp.module, file_path)
            if mf is not None and mf != file_path:
                return self._name_value(mf, imp.attr, depth - 1)
        return None

    def const_str(self, file_path: str, node: Any, depth: int = 4) -> str | None:
        """The string a simple expression always evaluates to: literals, f-strings and ``+`` of them, module
        constants (also imported ones), ``module.CONST`` and ``settings.ATTR`` where ``settings = Settings()`` and
        ``ATTR`` has a string default in the class body. None when it cannot be known."""
        if node is None or depth < 0:
            return None
        t = node.type
        if t in ("string", "concatenated_string"):
            plain = pyast.string_value(node)
            if plain is not None:
                return plain
            if t == "string":
                out = []
                for child in node.children:
                    if child.type == "string_content":
                        out.append(pyast.txt(child))
                    elif child.type == "interpolation":
                        expr = next((c for c in child.named_children if c.type not in ("format_specifier", "type_conversion")), None)
                        val = self.const_str(file_path, expr, depth - 1)
                        if val is None:
                            return None
                        out.append(val)
                return "".join(out)
            return None
        if t == "binary_operator" and pyast.txt(node.child_by_field_name("operator")) == "+":
            left = self.const_str(file_path, node.child_by_field_name("left"), depth - 1)
            right = self.const_str(file_path, node.child_by_field_name("right"), depth - 1)
            return left + right if left is not None and right is not None else None
        if t == "identifier":
            found = self._name_value(file_path, pyast.txt(node), depth)
            return self.const_str(found[0], found[1], depth - 1) if found else None
        if t == "attribute":
            obj = node.child_by_field_name("object")
            attr = pyast.txt(node.child_by_field_name("attribute"))
            ref = pyast.dotted(obj)
            if ref is None:
                return None
            # module.CONST
            imp = self.imports(file_path).get(ref)
            if imp is not None:
                module = imp.module if imp.attr is None else f"{imp.module}.{imp.attr}"
                mf = self.ctx.py_module_file(module, file_path)
                if mf is not None and attr in self._assignments(mf):
                    return self.const_str(mf, self._assignments(mf)[attr], depth - 1)
            # instance.ATTR, the instance built from a class with a string default
            found = self._name_value(file_path, ref, depth) if "." not in ref else None
            if found is not None:
                call = pyast.as_call(found[1])
                if call is not None and call.func is not None and not call.args and "." not in call.func:
                    cls = self.resolve(found[0], call.func)
                    if cls is not None and cls.kind == NodeKind.CLASS:
                        from pipeline.frameworks.context import local_name

                        value = self._class_attr(cls.file_path, local_name(cls), attr)
                        return self.const_str(cls.file_path, value, depth - 1) if value is not None else None
        return None


def py_index(ctx: FrameworkCtx) -> PyIndex:
    idx = ctx.__dict__.get("_py_index")
    if idx is None:
        idx = ctx.__dict__["_py_index"] = PyIndex(ctx)
    return idx
