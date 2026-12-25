"""Python name resolution for framework plug-ins: imports per file and dotted references to graph symbols.

Shared by every Python plug-in through ``py_index(ctx)``. It has no syntax tree: what a file says comes from the parser's records and
from the notes of ``pynotes.py``, so a file that is as it was is not parsed again.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence, Set
from typing import Any, NamedTuple

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import pynotes
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pynotes import Said
from pipeline.py_imports import PyImport


class ImportRef(NamedTuple):
    module: str  # absolute dotted module ("orders.views"), relative ones resolved against the file
    attr: str | None  # the imported name for ``from m import attr``; None for ``import m``


class PyIndex:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._imports: dict[str, dict[str, ImportRef]] = {}
        self._lineage: dict[str, list[Node]] = {}

    def web(self, file_path: str, finder: str) -> Any:
        """What a finder's reader found in a file (``pynotes.py``); something empty where that is nothing."""
        return self.ctx.note(file_path, pynotes.web).get(finder, {})

    def imports(self, file_path: str) -> dict[str, ImportRef]:
        """Local name -> where it comes from, for every import in the file (any depth: imports inside functions count), as the
        parser has noted them."""
        if file_path not in self._imports:
            out = self._imports[file_path] = {}
            for rec in self._import_records(file_path):
                module, names = rec.get("module_path", ""), rec.get("names", [])
                if rec.get("style") == "import":
                    if names:
                        out[names[0][1] or ""] = ImportRef(module, None)
                    else:
                        out.setdefault(module.split(".", 1)[0], ImportRef(module.split(".", 1)[0], None))
                        out.setdefault(module, ImportRef(module, None))
                    continue
                if rec.get("is_relative"):
                    module = self.ctx.py_resolve_relative(file_path, rec.get("dot_count", 0), module)
                out.update({alias or name or "": ImportRef(module, name) for name, alias in names if not rec.get("is_star")})
        return self._imports[file_path]

    def _import_records(self, file_path: str) -> Sequence[PyImport]:
        return self.ctx.noted(file_path).get("py_imports") or ()

    def imports_any(self, file_path: str, packages: Set[str]) -> bool:
        """Whether the file imports one of these top-level packages."""
        records = self._import_records(file_path)
        return any(not rec.get("is_relative") and rec.get("module_path", "").split(".", 1)[0] in packages for rec in records)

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

    def _from_import(self, imp: ImportRef, rest: list[str], near: str, depth: int) -> Node | None:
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
        if cls.id in self._lineage:
            return self._lineage[cls.id]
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
        self._lineage[cls.id] = out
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

    def _values(self, file_path: str) -> dict[str, Said]:
        return self.ctx.note(file_path, pynotes.values)

    def _name_value(self, file_path: str, name: str, depth: int) -> tuple[str, Said] | None:
        """Where a bare name's value is: (file, value) in this module or the one it is imported from."""
        if name in self._values(file_path):
            return file_path, self._values(file_path)[name]
        imp = self.imports(file_path).get(name)
        if imp is not None and imp.attr is not None and depth > 0:
            mf = self.ctx.py_module_file(imp.module, file_path)
            if mf is not None and mf != file_path:
                return self._name_value(mf, imp.attr, depth - 1)
        return None

    def module_value(self, file_path: str, name: str) -> Said:
        """What a module-level name is given in its own file."""
        return self._values(file_path).get(name)

    def const_str(self, file_path: str, said: Said, depth: int = 4) -> str | None:
        """The string a simple expression (:func:`pynotes.said`) always evaluates to: literals, f-strings and ``+`` of them, module
        constants (also imported ones), ``module.CONST`` and ``settings.ATTR`` where ``settings = Settings()`` and
        ``ATTR`` has a string default in the class body. None when it cannot be known."""
        if said is None or depth < 0:
            return None
        if said[0] == "text":
            return said[1]
        if said[0] == "format":
            return _joined(part if isinstance(part, str) else self.const_str(file_path, part, depth - 1) for part in said[1])
        if said[0] == "+":
            return _joined(self.const_str(file_path, side, depth - 1) for side in said[1:])
        if said[0] == "name":
            holder, _, name = said[1].rpartition(".")
            if holder:
                return self._attribute(file_path, holder, name, depth)
            found = self._name_value(file_path, name, depth)
            return self.const_str(*found, depth - 1) if found else None
        return None

    def _attribute(self, file_path: str, holder: str, attr: str, depth: int) -> str | None:
        """``module.CONST``, or ``instance.ATTR``, the instance built from a class with a string default."""
        imp = self.imports(file_path).get(holder)
        if imp is not None:
            module = imp.module if imp.attr is None else f"{imp.module}.{imp.attr}"
            mf = self.ctx.py_module_file(module, file_path)
            if mf is not None and attr in self._values(mf):
                return self.const_str(mf, self._values(mf)[attr], depth - 1)
        found = self._name_value(file_path, holder, depth) if "." not in holder else None
        if found is None or found[1] is None or found[1][0] != "call":
            return None
        _call, made_by, has_arguments = found[1]
        cls = self.resolve(found[0], made_by) if made_by and "." not in made_by and not has_arguments else None
        if cls is None or cls.kind != NodeKind.CLASS:
            return None
        return self.const_str(cls.file_path, self.ctx.note(cls.file_path, pynotes.class_values).get(local_name(cls), {}).get(attr), depth - 1)


def _joined(parts: Iterable[str | None]) -> str | None:
    """The parts as one string; None where one of them is not known."""
    known = list(parts)
    return None if None in known else "".join(part for part in known if part is not None)


def py_index(ctx: FrameworkCtx) -> PyIndex:
    idx = ctx.__dict__.get("_py_index")
    if idx is None:
        idx = ctx.__dict__["_py_index"] = PyIndex(ctx)
    return idx
