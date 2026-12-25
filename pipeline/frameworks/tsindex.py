"""TypeScript / JavaScript name resolution for framework plug-ins: module bindings and exports per file, and a
handler expression (``getOrder``, ``orders.list``, ``wrap(getOrder)``) to the graph symbol it names.

Shared by every TS plug-in through ``ts_index(ctx)``, so each file is parsed and its bindings read once per stage.
"""

from __future__ import annotations

from typing import Any

from code_intel.models import Node
from pipeline.frameworks import tsast
from pipeline.frameworks.context import FrameworkCtx

LANG = "typescript"
_IN_PLACE = ("arrow_function", "function_expression", "generator_function", "method_definition")
_NAMES = ("identifier", "shorthand_property_identifier")


class TsIndex:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._modules: dict[str, tsast.ModuleInfo] = {}
        self._consts: dict[str, dict[str, str]] = {}
        self._values: dict[str, dict[str, Any]] = {}

    def tree(self, file_path: str) -> Any | None:
        tree = self.ctx.tree(file_path, LANG)
        return tree.root_node if tree is not None else None

    def find(self, file_path: str, types: set[str] | frozenset[str]) -> list[Any]:
        """Every node of these types in a file, in source order (tree-sitter's query engine finds them)."""
        tree = self.ctx.tree(file_path, LANG)
        if tree is None:
            return []
        return list(tsast.walk(tree.root_node, types, getattr(tree, "language", None)))

    def module(self, file_path: str) -> tsast.ModuleInfo:
        if file_path not in self._modules:
            tree = self.ctx.tree(file_path, LANG)
            self._modules[file_path] = (
                tsast.module_info(tree.root_node, getattr(tree, "language", None)) if tree is not None else tsast.ModuleInfo()
            )
        return self._modules[file_path]

    def consts(self, file_path: str) -> dict[str, str]:
        if file_path not in self._consts:
            root = self.tree(file_path)
            self._consts[file_path] = tsast.string_consts(root) if root is not None else {}
        return self._consts[file_path]

    def string(self, file_path: str, node: Any) -> str | None:
        """A literal, a constant holding one, or a string enum member (``RouteKey.Asset``), in this file or imported
        by name from another."""
        node = tsast.unwrap(node)
        s = tsast.string_value(node)
        if s is not None or node is None:
            return s
        if node.type in _NAMES:
            name, member = tsast.txt(node), ""
        elif (
            node.type == "member_expression"
            and (obj := node.child_by_field_name("object")) is not None
            and obj.type == "identifier"
            and (prop := node.child_by_field_name("property")) is not None
        ):
            name, member = tsast.txt(obj), "." + tsast.txt(prop)
        else:
            return None
        if name + member in self.consts(file_path):
            return self.consts(file_path)[name + member]
        target = self.imported(file_path, name)
        if target is None:
            return None
        if target[1] == "*":  # import * as paths: paths.ORDERS is that module's export ORDERS
            found = self.export(target[0], member[1:]) if member else None
            return self.consts(found[0]).get(found[1]) if found is not None else None
        return self.consts(target[0]).get(target[1] + member)

    def value(self, file_path: str, node: Any) -> tuple[str, Any] | None:
        """(file, expression) a node stands for: itself, or the value of the constant an identifier names, in this
        file or imported by name from another."""
        node = tsast.unwrap(node)
        if node is None or node.type != "identifier":
            return (file_path, node) if node is not None else None
        name = tsast.txt(node)
        if name in self.values(file_path):
            return (file_path, self.values(file_path)[name])
        target = self.imported(file_path, name)
        if target is not None and target[1] in self.values(target[0]):
            return (target[0], self.values(target[0])[target[1]])
        return None

    def values(self, file_path: str) -> dict[str, Any]:
        if file_path not in self._values:
            root = self.tree(file_path)
            self._values[file_path] = tsast.const_values(root) if root is not None else {}
        return self._values[file_path]

    def imported(self, file_path: str, local: str) -> tuple[str, str] | None:
        """(file, local name there) that an imported / required name refers to, through one re-export hop."""
        binding = self.module(file_path).bindings.get(local)
        if binding is None:
            return None
        target = self.ctx.ts_module_file(binding.module, file_path)
        if target is None:
            return None
        return self.export(target, binding.imported)

    def export(self, file_path: str, exported: str, depth: int = 2) -> tuple[str, str] | None:
        """(file, local name) behind an export of *file_path* (``"default"`` for the default export)."""
        info = self.module(file_path)
        if exported == "*":
            return (file_path, "*")
        local = info.default_export if exported == "default" else info.named_exports.get(exported)
        if local is None:
            return None
        if local in info.bindings and depth > 0:  # export { x } from an import, or a re-exported default
            hop = self.imported(file_path, local)
            if hop is not None:
                return hop
        return (file_path, local)

    def symbol(self, file_path: str, local: str) -> Node | None:
        return self.ctx.symbol(file_path, local)

    def handler(self, file_path: str, expr: Any) -> Node | None:
        """The graph symbol a handler expression names, or the function written in its place; ``None`` for anything unresolved."""
        expr = tsast.unwrap(expr)
        if expr is None:
            return None
        if expr.type in _IN_PLACE:
            row, column = expr.start_point
            return self.ctx.by_place.get((file_path, row + 1, column)) or self.symbol(file_path, _held_as(expr))
        if expr.type in _NAMES:
            name = tsast.txt(expr)
            node = self.symbol(file_path, name)
            if node is not None:
                return node
            target = self.imported(file_path, name)
            return self.symbol(*target) if target is not None and target[1] != "*" else None
        if expr.type == "member_expression":  # orders.list / OrdersController.list
            obj, prop = expr.child_by_field_name("object"), expr.child_by_field_name("property")
            if obj is None or prop is None or obj.type != "identifier":
                return None
            name, attr = tsast.txt(obj), tsast.txt(prop)
            local = self.symbol(file_path, f"{name}.{attr}")
            if local is not None:
                return local
            binding = self.module(file_path).bindings.get(name)
            if binding is None:
                return None
            target_file = self.ctx.ts_module_file(binding.module, file_path)
            if target_file is None:
                return None
            if binding.imported in ("*", "default"):  # import * as orders / const orders = require("./orders")
                found = self.export(target_file, attr)
                if found is not None and self.symbol(*found) is not None:
                    return self.symbol(*found)
                if binding.imported == "default":  # module.exports = { list }, or a default-exported class
                    cls = self.module(target_file).default_export
                    if cls is not None and self.symbol(target_file, f"{cls}.{attr}") is not None:
                        return self.symbol(target_file, f"{cls}.{attr}")
                return None
            found = self.export(target_file, binding.imported)  # import { OrdersController } ... .list
            return self.symbol(found[0], f"{found[1]}.{attr}") if found is not None else None
        call = tsast.as_call(expr)  # asyncHandler(getOrder), wrap(orders.list)
        if call is not None and len(call.args) == 1:
            return self.handler(file_path, call.args[0])
        return None

    @staticmethod
    def is_sure(expr: Any) -> bool:
        """Whether the function that ``handler`` finds is the handler. One that is written in its place and handed to another function
        may be: ``asyncHandler(async (req, res) => …)``, or give it options: ``createHandler(() => ({ db }))``."""
        call = tsast.as_call(tsast.unwrap(expr))
        while call is not None and len(call.args) == 1:
            given = tsast.unwrap(call.args[0])
            if given is not None and given.type in _IN_PLACE:
                return False
            call = tsast.as_call(given)
        return True


def _held_as(function: Any) -> str:
    """``route.handler`` for the function in ``const route = { handler: async () => ... }``; "" for one that no constant holds so."""
    names: list[str] = []
    at = function
    while at is not None and at.type != "variable_declarator":
        if at.type in ("pair", "method_definition"):
            names.append(tsast.txt(at.child_by_field_name("key") or at.child_by_field_name("name")).strip("'\""))
        elif at.type in ("arguments", "array", "statement_block") or (at != function and at.type in _IN_PLACE):
            return ""
        at = at.parent
    return ".".join([tsast.txt(at.child_by_field_name("name")), *reversed(names)]) if at is not None else ""


def ts_index(ctx: FrameworkCtx) -> TsIndex:
    idx = ctx.__dict__.get("_ts_index")
    if idx is None:
        idx = ctx.__dict__["_ts_index"] = TsIndex(ctx)
    return idx
