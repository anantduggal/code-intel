"""TypeScript / JavaScript name resolution for framework plug-ins: module bindings and exports per file, and a
handler expression (``getOrder``, ``orders.list``, ``wrap(getOrder)``) to the graph symbol it names.

Shared by every TS plug-in through ``ts_index(ctx)``, so each file is parsed and its bindings read once per stage.
"""

from __future__ import annotations

import functools
import weakref
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Set
from typing import Any

from code_intel.models import Node
from pipeline.frameworks import tsast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.route_match import ANY
from pipeline.languages.ts_changed import Changes
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import DECLARATIONS, binder, names_bound_by, pattern_names
from pipeline.ts_texts import NAMES, Beyond, Declared, constants, is_text, member, text_of

LANG = "typescript"
_IN_PLACE = ("arrow_function", "function_expression", "generator_function", "method_definition")
_SETS = frozenset({"assignment_expression", "augmented_assignment_expression", "update_expression", "for_in_statement"})
_MAX_HOPS = 8  # names and files gone through from one to the next


class TsIndex:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._modules: dict[str, tsast.ModuleInfo] = {}
        self._exports: dict[tuple[str, str], tuple[str, str] | None] = {}
        self._values: dict[str, dict[str, Any]] = {}
        self._again: dict[str, Set[str]] = {}
        self._binds: dict[str, Callable[[Any], Set[str]]] = {}
        self.changes: Changes[str] = Changes(weakref.proxy(self))  # the two would hold each other
        self._goes_on = False  # whether an object that was read since goes on to a function that may write into it

    def tree(self, file_path: str) -> Any | None:
        tree = self.ctx.tree(file_path, LANG)
        return tree.root_node if tree is not None else None

    def find(self, file_path: str, types: set[str] | frozenset[str]) -> list[Any]:
        """Every node of these types in a file, in source order (tree-sitter's query engine finds them)."""
        tree = self.ctx.tree(file_path, LANG)
        if tree is None:
            return []
        return list(tsast.walk(tree.root_node, types, getattr(tree, "language", None)))

    def module(self, file_path: str, *, declarations: list[tsast.Node] | None = None, calls: tsast.Calls | None = None) -> tsast.ModuleInfo:
        if file_path not in self._modules:
            tree = self.ctx.tree(file_path, LANG)
            self._modules[file_path] = (
                tsast.module_info(tree.root_node, getattr(tree, "language", None), declarations=declarations, calls=calls)
                if tree is not None
                else tsast.ModuleInfo()
            )
        return self._modules[file_path]

    def text(self, file_path: str, node: Any, declared: Declared[str] | None = None, beyond: Beyond[str] | None = None) -> str:
        """The text of an expression, with ANY for each part that is computed when the code runs, and before all of it where an object that says
        it goes on to a function that may change it: the front of the path is open then. *declared* and *beyond*: what else can be read."""
        self._goes_on = False
        text = text_of(file_path, node, declared or self.declared, beyond)
        return ANY + text if self._goes_on else text

    def texts(self, file_path: str, node: Any) -> list[str]:
        """The same for each one of a list."""
        found = self.value(file_path, node)
        if found is not None and found[1].type == "array":
            if self.changes.is_written(*found):  # what it is given beside them, ``PATHS.push("/v2")``, takes none away
                return [ANY]
            return [self.text(found[0], each) for each in found[1].named_children if each.type != "comment"]
        return [self.text(file_path, node)]

    def string(self, file_path: str, node: Any) -> str | None:
        """The text of an expression when all of it is known."""
        text = self.text(file_path, node)
        return text if ANY not in text else None

    def is_text(self, file_path: str, node: Any) -> bool:
        return is_text(file_path, node, self.declared)

    def is_unknown(self, file_path: str, node: Any) -> bool:
        """Whether nothing is known of what a name stands for: a parameter, what is set again, a member of either. A function, a class, and what a
        package gives are known."""
        node = root = unwrap_expression(node)
        while root is not None and root.type == "member_expression":
            root = unwrap_expression(root.child_by_field_name("object"))
        if root is None or node.type not in (*NAMES, "member_expression") or self.value(file_path, node) or self.handler(file_path, node):
            return False
        around = binder(root, tsast.txt(root), self.binds(file_path)) if root.type in NAMES else None
        if around is not None:
            return all(tsast.txt(c.child_by_field_name("name")) != tsast.txt(root) for c in around.named_children if c.type in DECLARATIONS)
        binding = self.module(file_path).bindings.get(tsast.txt(root))
        return binding is None or self.ctx.ts_module_file(binding.module, file_path) is not None

    def value(self, file_path: str, node: Any) -> tuple[str, Any] | None:
        """(file, expression) that a node stands for: itself, or what the constant holds that it names, here or in another file."""
        found = (file_path, unwrap_expression(node))
        for _ in range(_MAX_HOPS):
            if found is None or found[1] is None or found[1].type not in (*NAMES, "member_expression"):
                break
            found = self.declared(*found)
        return found if found is not None and found[1] is not None else None

    def declared(self, file_path: str, node: Any) -> tuple[str, Any] | None:
        """(file, expression) that a name stands for: a constant of a block around it, of the file or of another file; or a member of a constant
        object, of an enum, or of a module that is taken whole. None for a parameter, for what is set again or written into, here or in a file that
        imports it, and for what is no name."""
        if node.type in NAMES:
            around = binder(node, tsast.txt(node), self.binds(file_path))
            if around is None:
                return self._constant(file_path, tsast.txt(node))
            value = next((value for name, value in constants(around) if name == tsast.txt(node)), None)
            return (file_path, value) if value is not None else None
        holder = unwrap_expression(node.child_by_field_name("object")) if node.type == "member_expression" else None
        if holder is None:
            return None
        name = tsast.txt(node.child_by_field_name("property"))
        module = self._import_namespace(file_path, holder)
        if module is not None:
            return self._exported(module, name)
        held = self.declared(file_path, holder)
        return self._member(*held, name) if held is not None else None

    def _member(self, file_path: str, holder: Any, name: str) -> tuple[str, Any] | None:
        value = member(holder, name)
        if value is None or (holder.type == "object" and self.changes.is_written(file_path, holder, name)):
            return None
        if holder.type == "object" and self.changes.may_differ(file_path, holder, name):
            self._goes_on = True
        return (file_path, value)

    def _constant(self, file_path: str, name: str, hops: int = 0) -> tuple[str, Any] | None:
        """(file, expression) of a name at the top of a file: its own constant, or one that it imports."""
        value = self.values(file_path).get(name)
        if value is not None and tsast._require_of(value) is None:  # ``const paths = require("./paths")`` is an import
            return (file_path, value) if name not in self._set_again(file_path) else None
        binding = self.module(file_path).bindings.get(name)
        target = self.ctx.ts_module_file(binding.module, file_path) if binding is not None and hops < _MAX_HOPS else None
        return self._exported(target, binding.imported, hops + 1) if target is not None and binding is not None else None

    def _exported(self, file_path: str, name: str, hops: int = 0) -> tuple[str, Any] | None:
        """(file, expression) behind an export, also of ``module.exports = { API }`` and ``exports.API = "/api"``."""
        found, info = self.export(file_path, name), self.module(file_path)
        if found is not None:
            return self._constant(*found, hops)
        value = unwrap_expression(info.default_node if name == "default" else info.named_nodes.get(name))
        if value is None and info.default_node is not None:
            return self._member(file_path, unwrap_expression(info.default_node), name)
        return (file_path, value) if value is not None else None

    def _import_namespace(self, file_path: str, node: Any) -> str | None:
        """The file of a namespace import, including a barrel and a CommonJS module with only named exports."""
        name = tsast.txt(node)
        binding = self.module(file_path).bindings.get(name) if node.type == "identifier" else None
        if binding is None or binder(node, name, self.binds(file_path)) is not None:
            return None
        target = self.ctx.ts_module_file(binding.module, file_path)
        whole = self._whole_behind(target, binding.imported) if target is not None else None
        if whole is not None or target is None or binding.imported != "default":
            return whole
        return target if self.module(target).whole_import == "*" else None

    def _whole_behind(self, file_path: str, exported: str) -> str | None:
        """The file of which an import takes all: ``import * as paths``, and ``paths`` of a file that says ``export * as paths from "./paths"``."""
        found = self.export(file_path, exported)
        return found[0] if found is not None and found[1] == "*" else None

    def _set_again(self, file_path: str) -> Set[str]:
        """The names at the top of a file that stand for more than the value they are declared with: one that is set later, or declared twice. An
        object that is written into is a matter of its keys (``changes``)."""
        if file_path not in self._again:
            binds, names = self.binds(file_path), set[str]()
            for node in self.find(file_path, _SETS):
                into = set[str]()
                pattern_names(node.child_by_field_name("left") or node.child_by_field_name("argument"), into)
                names |= {name for name in into if binder(node, name, binds) is None}
            given = Counter(tsast.txt(node.child_by_field_name("name")) for node in self.find(file_path, {"variable_declarator"})
                            if node.parent.type == "variable_declaration" and _is_at_the_top(node.parent))  # fmt: skip
            self._again[file_path] = names | {name for name, times in given.items() if times > 1}
        return self._again[file_path]

    def binds(self, file_path: str) -> Callable[[Any], Set[str]]:
        """The names that a block or a function of a file binds, each looked up once."""
        return self._binds.setdefault(file_path, functools.cache(names_bound_by))

    def values(self, file_path: str) -> dict[str, Any]:
        if file_path not in self._values:
            root = self.tree(file_path)
            self._values[file_path] = tsast.const_values(root) if root is not None else {}
        return self._values[file_path]

    # -- the names of a file, for ``changes`` (its ``Names``) -----------------------------------------------------------

    def place(self, at: str) -> tuple[str, Any]:
        return at, self.tree(at)

    def scope_of(self, at: str, name: Any) -> Any | None:
        return binder(name, tsast.txt(name), self.binds(at))

    def bound_in(self, at: str, scope: Any) -> Set[str]:
        return self.binds(at)(scope)

    def is_known(self, at: str, name: str) -> bool:
        return name in self.module(at).bindings or name in self.values(at) or _defined_in(self.tree(at), name) is not None

    def function_named(self, at: str, name: str, block: Any = None) -> tuple[str, Any] | None:
        found = _defined_in(block if block is not None else self.tree(at), name)
        return (at, found) if found is not None else None

    def package_of(self, at: str, name: str) -> str | None:
        binding = self.module(at).bindings.get(name)
        is_file = binding is None or self.ctx.ts_module_file(binding.module, at) is not None
        return self.ctx.ts_package_of(binding.module, at) if binding is not None and not is_file else None

    def is_of_a_module(self, at: str, member: Any) -> bool:
        holder = unwrap_expression(member.child_by_field_name("object")) if member.type == "member_expression" else None
        return holder is not None and self._import_namespace(at, holder) is not None

    def field(self, at: str, member: Any) -> tuple[str, Any] | None:
        return None

    @property
    def sees_writes_alone(self) -> bool:
        return False

    def importers(self, at: str, literal: Any) -> Iterator[tuple[str, str, tuple[str, ...]]]:
        """Also through files that hand it on. What a test does to it says nothing of the application."""
        info, wanted = self.module(at), (at, literal)
        keys = [
            tsast.txt(c.child_by_field_name("key") or c)
            for c in (info.default_node.named_children if info.default_node is not None else ())
        ]
        names = [name for name in ("default", *info.named_exports, *info.named_nodes, *keys) if self._held(at, name) == wanted]
        todo, seen = [at] if names else [], {at}
        while todo:
            for file in self.importing(todo.pop()):
                if file in seen or (self.ctx.loaded_by_tests(file) and not self.ctx.loaded_by_tests(at)):
                    continue
                seen.add(file)
                info = self.module(file)
                for local, binding in info.bindings.items():
                    target = self.ctx.ts_module_file(binding.module, file)
                    if target is None:
                        continue
                    whole = self._whole_behind(target, binding.imported)
                    if whole is None and self._held(target, binding.imported) == wanted:
                        yield file, local, ()
                    elif whole is not None or binding.imported == "default":  # import * as paths, const paths = require("./paths")
                        inside = (name for name in names if name != "default" and self._held(whole or target, name) == wanted)
                        yield from ((file, local, (name,)) for name in inside)
                if info.hands_on or not info.bindings.keys().isdisjoint((*info.named_exports.values(), info.default_export)):
                    todo.append(file)

    def _held(self, file_path: str, exported: str) -> tuple[str, Any] | None:
        """(file, expression) of an export, behind the names that it goes through."""
        goes_on = self._goes_on
        found = self._exported(file_path, exported)
        for _ in range(_MAX_HOPS):
            if found is None or found[1].type not in NAMES:
                break
            found = self.declared(*found)
        self._goes_on = goes_on  # it is asked which object an export is, and nothing is read from it
        return found

    def importing(self, path: str) -> list[str]:
        return self._importing.get(path, [])

    @functools.cached_property
    def _importing(self) -> dict[str, list[str]]:
        """A file -> those that import it, or hand on what it exports."""
        out: dict[str, dict[str, None]] = defaultdict(dict)
        for file in self.ctx.files(LANG):
            for item in self.ctx.noted(file).get("imports", ()):
                target = self.ctx.ts_module_file(item["source"], file) if not item.get("type_only") else None
                if target is not None:
                    out[target][file] = None
        return {target: [*files] for target, files in out.items()}

    # -- what a name of another file is ---------------------------------------------------------------------------------

    def imported(self, file_path: str, local: str) -> tuple[str, str] | None:
        """(file, local name there) that an imported / required name refers to, through each file that hands it on."""
        binding = self.module(file_path).bindings.get(local)
        if binding is None:
            return None
        target = self.ctx.ts_module_file(binding.module, file_path)
        if target is None:
            return None
        return self.export(target, binding.imported)

    def export(self, file_path: str, exported: str) -> tuple[str, str] | None:
        """(file, local name) behind an export of *file_path* (``"default"`` for the default export), also where that hands it on: ``export * from
        "./paths"``. Files may hand on to each other in a circle: each is asked once."""
        key = (file_path, exported)
        if key not in self._exports:
            self._exports[key] = self._behind(file_path, exported)
        return self._exports[key]

    def _behind(self, file_path: str, exported: str) -> tuple[str, str] | None:
        found: tuple[str, str] | None = None
        todo: list[tuple[str | None, str]] = [(file_path, exported)]
        seen: set[tuple[str, str]] = set()
        while todo:
            at, name = todo.pop()
            if at is None or (at, name) in seen:
                continue
            seen.add((at, name))
            if name == "*":
                return (at, name)
            info = self.module(at)
            local = info.default_export if name == "default" else info.named_exports.get(name)
            if local is None:
                handed_on = reversed(info.hands_on) if name != "default" else ()  # ``export *`` leaves that one out
                todo += [(self.ctx.ts_module_file(source, at), name) for source in handed_on]
                continue
            found, binding = (at, local), info.bindings.get(local)
            if binding is None:
                break
            todo = [(self.ctx.ts_module_file(binding.module, at), binding.imported)]  # there, or it is a package's
        return found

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
        if expr.type in NAMES:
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


def _defined_in(block: Any, name: str) -> Any | None:
    """The function or the class that is declared directly in a file or a block."""
    for node in block.named_children if block is not None else ():
        decl = node.child_by_field_name("declaration") if node.type == "export_statement" else node
        if decl is not None and decl.type in DECLARATIONS and tsast.txt(decl.child_by_field_name("name")) == name:
            return decl
    return None


def _is_at_the_top(statement: Any) -> bool:
    around = statement.parent
    return around.type == "program" or (around.type == "export_statement" and around.parent.type == "program")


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
