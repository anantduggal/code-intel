"""TypeScript / JavaScript name resolution for framework plug-ins: module bindings and exports per file, and a
handler expression (``getOrder``, ``orders.list``, ``wrap(getOrder)``) to the graph symbol it names.

Shared by every TS plug-in through ``ts_index(ctx)``, so each file is parsed and its bindings read once per stage.
"""

from __future__ import annotations

import functools
import weakref
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from typing import Any, NamedTuple

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import tsast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.route_match import ANY
from pipeline.languages.ts_changed import Changes
from pipeline.own_clients import extending, reached
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import CLASSES, DECLARATIONS, FUNCTIONS, binder, names_bound_by, pattern_names
from pipeline.ts_texts import NAMES, Beyond, Declared, constants, is_text, member, text_of

LANG = "typescript"
_IN_PLACE = ("arrow_function", "function_expression", "generator_function", "method_definition")
_SETS = frozenset({"assignment_expression", "augmented_assignment_expression", "update_expression", "for_in_statement"})
_MAX_HOPS = 8  # names and files gone through from one to the next
_GIVES_TO = {
    "variable_declarator": "name",
    "assignment_expression": "left",
    "public_field_definition": "name",
    "required_parameter": "pattern",
}
_GIVES = frozenset(_GIVES_TO)

_KINDS = frozenset({"static", "get", "set"})  # of a method
_DECLARES = DECLARATIONS | {"variable_declarator", "method_definition"}
_CALLED = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT, NodeKind.HOOK})
_EITHER = {"ternary_expression": ("consequence", "alternative"), "binary_expression": ("left", "right")}

Place = tuple[str, str, int]  # (file, name, the function or block that binds it, the class of a field, or 0 for the file)


class Instance(NamedTuple):
    """An object of a class of the project: ``this``, or what ``new`` makes."""

    file: str
    of: Any  # the class
    made_in: str = ""
    made_by: Any | None = None  # the ``new``, in the file *made_in*; None for ``this``
    is_known: bool = True  # not so where a function gives it back: it may be another one each time


class TsIndex:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._modules: dict[str, tsast.ModuleInfo] = {}
        self._exports: dict[tuple[str, str], tuple[str, str] | None] = {}
        self._values: dict[str, dict[str, Any]] = {}
        self._again: dict[str, Set[str]] = {}
        self._given: dict[str, dict[tuple[str, int], list[Any]]] = {}
        self._own_names: dict[str, Set[str]] = {}
        self._definitions: dict[int, dict[str, Any]] = {}  # a file or a block -> what is declared directly in it
        self._places: dict[int, Place | None] = {}
        self._instances: dict[Place, Instance | None] = {}
        self._methods: dict[int, dict[tuple[str, str], Any]] = {}  # a class -> its own methods
        self._cut = False  # whether a question was left open since, for it was asked already
        self._asking: set[int] = set()  # expressions that ``instance_of`` is asked for now: one may be made of itself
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

    def module(self, file_path: str) -> tsast.ModuleInfo:
        if file_path not in self._modules:
            tree = self.ctx.tree(file_path, LANG)
            self._modules[file_path] = (
                tsast.module_info(tree.root_node, getattr(tree, "language", None)) if tree is not None else tsast.ModuleInfo()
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
        module = self._whole_module(file_path, holder)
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

    def _whole_module(self, file_path: str, node: Any) -> str | None:
        """The file whose exports are the members of a name: ``import * as paths``, and ``require("./paths")`` of one that exports by name."""
        name = tsast.txt(node)
        binding = self.module(file_path).bindings.get(name) if node.type == "identifier" else None
        if binding is None or binder(node, name, self.binds(file_path)) is not None:
            return None
        target = self.ctx.ts_module_file(binding.module, file_path)
        whole = self._whole_behind(target, binding.imported) if target is not None else None
        if whole is not None or target is None or binding.imported != "default":
            return whole
        info = self.module(target)
        return target if info.default_export is None and info.default_node is None else None

    def _whole_behind(self, file_path: str, exported: str) -> str | None:
        """The file of which an import takes all: ``import * as paths``, and ``paths`` of a file that says ``export * as paths from "./paths"``."""
        found = self.export(file_path, exported)
        return found[0] if found is not None and found[1] == "*" else None

    def definition(self, file_path: str, node: Any, hops: int = 0) -> tuple[str, Any] | None:
        """(file, function or class) that an expression is, or that it names where it stands: one of a block around it, of the file or of
        another file, ``require("./routes")`` among them, or a method of an object."""
        node = unwrap_expression(node)
        if node is None or hops > _MAX_HOPS:
            return None
        if node.type in FUNCTIONS or node.type in CLASSES:
            return (file_path, node)
        required = tsast._require_of(node)
        if required is not None:
            return self._defined_by(self.ctx.ts_module_file(required, file_path), "default", hops + 1)
        if node.type in NAMES:
            around = binder(node, tsast.txt(node), self.binds(file_path))
            if around is None:
                return self._defined(file_path, tsast.txt(node), hops + 1)
            return self.definition(file_path, self._defined_in(around, tsast.txt(node)), hops + 1)
        holder = unwrap_expression(node.child_by_field_name("object")) if node.type == "member_expression" else None
        if holder is None:
            return None
        module, name = self._whole_module(file_path, holder), tsast.txt(node.child_by_field_name("property"))
        if module is not None:
            return self._defined_by(module, name, hops + 1)
        return self._method(file_path, holder, name, hops=hops + 1)

    def run_for(self, file_path: str, node: Any) -> tuple[str, Any, Any | None] | None:
        """(file, function, what it is asked of) of the function of the project that a call runs, or that runs where a member is read like a field."""
        call = node.child_by_field_name("function") if node.type == "call_expression" else None
        callee = unwrap_expression(call) if call is not None else node
        holder = unwrap_expression(callee.child_by_field_name("object")) if callee.type == "member_expression" else None
        if call is not None:
            found = self.definition(file_path, callee)
        elif holder is not None and self.place_of(file_path, node) is None and self._whole_module(file_path, holder) is None:
            found = self._method(file_path, holder, tsast.txt(node.child_by_field_name("property")), "get")
        else:
            return None
        return (*found, holder) if found is not None and found[1].type in FUNCTIONS else None

    def may_be_ours(self, file_path: str, callee: Any) -> bool:
        """Whether a function or a class of the project may be called so, by its name alone, or by a module that it is taken of, for one may have no
        name there: ``exports.attach = (app) => ..``. A quick no for most calls: ``expect(app)``."""
        name = tsast.txt(callee.child_by_field_name("property") if callee.type == "member_expression" else callee)
        if callee.type not in (*NAMES, "member_expression") or name in self._called_so or name in self._declared_in(file_path):
            return True
        root = callee
        while root is not None and root.type == "member_expression":
            root = unwrap_expression(root.child_by_field_name("object"))
        binding = self.module(file_path).bindings.get(tsast.txt(root)) if root is not None and root.type in NAMES else None
        required = tsast._require_of(root) if binding is None else binding.module
        return required is not None and self.ctx.ts_module_file(required, file_path) is not None

    @functools.cached_property
    def _called_so(self) -> frozenset[str]:
        return frozenset(node.name.rsplit(".", 1)[-1] for node in self.ctx.graph.iter_nodes() if node.kind in _CALLED)

    def _declared_in(self, file_path: str) -> Set[str]:
        """The names that a file gives a variable, a function, a class or a method, wherever they stand: not each is a symbol of its own."""
        if file_path not in self._own_names:
            found = self.find(file_path, _DECLARES)
            self._own_names[file_path] = {tsast.txt(node.child_by_field_name("name")) for node in found}
        return self._own_names[file_path]

    def _method(self, file_path: str, holder: Any, name: str, kind: str = "", hops: int = 0) -> tuple[str, Any] | None:
        """(file, method) that a member is of the object or the class that *holder* is, or of what this extends; with "get" as *kind* one that is
        read like a field: ``get app() { return this._app }``."""
        one = self.instance_of(file_path, holder) if holder.type != "this" or not _is_of_the_class(holder) else None
        if one is None:
            of = (file_path, class_around(holder)) if holder.type == "this" else self.definition(file_path, holder, hops)
            if of is None or of[1] is None or of[1].type not in CLASSES:
                return None
            one, kind = Instance(*of), f"static {kind}".strip()
        of_each = ((file, self._methods_of(each).get((name, kind))) for file, each in self._extended(one.file, one.of))
        return next(((file, method) for file, method in of_each if method is not None), None)

    def _methods_of(self, of: Any) -> dict[tuple[str, str], Any]:
        """Those in the code of a class, by their name and what stands before it: "static", "get", "static get", "set", or nothing."""
        if of.id not in self._methods:
            body = of.child_by_field_name("body")
            own = [c for c in body.named_children if c.type == "method_definition"] if body is not None else []
            self._methods[of.id] = {
                (tsast.txt(method.child_by_field_name("name")), " ".join(c.type for c in method.children if c.type in _KINDS)): method
                for method in reversed(own)
            }
        return self._methods[of.id]

    def _defined(self, file_path: str, name: str, hops: int) -> tuple[str, Any] | None:
        own = self._defined_in(self.tree(file_path), name)
        if own is not None:
            return self.definition(file_path, own, hops + 1)
        binding = self.module(file_path).bindings.get(name)
        return (
            self._defined_by(self.ctx.ts_module_file(binding.module, file_path), binding.imported, hops + 1)
            if binding is not None
            else None
        )

    def _defined_in(self, block: Any, name: str) -> Any | None:
        if block is not None and block.id not in self._definitions:
            self._definitions[block.id] = _definitions(block)
        return self._definitions[block.id].get(name) if block is not None else None

    def _defined_by(self, file_path: str | None, exported: str, hops: int) -> tuple[str, Any] | None:
        if file_path is None or hops > _MAX_HOPS:
            return None
        found = self.export(file_path, exported)
        if found is not None:
            return self._defined(*found, hops + 1) if found[1] != "*" else None
        return self.definition(file_path, self._exported_node(file_path, exported), hops + 1)

    def _exported_node(self, file_path: str, exported: str) -> Any | None:
        """The expression that a file exports without a name of its own: ``module.exports = { API: "/api" }``, ``exports.API = "/api"``."""
        info = self.module(file_path)
        return info.default_node if exported == "default" else info.named_nodes.get(exported) or member(info.default_node, exported)

    def place_of(self, file_path: str, node: Any) -> Place | None:
        """Where it is noted what a name, or a field of a class, is given (``given``): in this file or in the one that it is imported from."""
        if node.id not in self._places:
            was_cut, self._cut = self._cut, False
            place = self._place_of(file_path, node)
            if not self._cut:
                self._places[node.id] = place
            self._cut |= was_cut
            return place
        return self._places[node.id]

    def _place_of(self, file_path: str, node: Any) -> Place | None:
        name = tsast.txt(node)
        if node.type in NAMES:
            around = binder(node, name, self.binds(file_path))
            if around is not None or (name, 0) in self._given_in(file_path):
                return file_path, name, around.id if around is not None else 0
            binding = self.module(file_path).bindings.get(name)
            module, name = (self.ctx.ts_module_file(binding.module, file_path), binding.imported) if binding is not None else (None, name)
        elif node.type == "member_expression":
            holder, name = unwrap_expression(node.child_by_field_name("object")), tsast.txt(node.child_by_field_name("property"))
            module = self._whole_module(file_path, holder)
            one = self.instance_of(file_path, holder) if module is None else None
            if one is not None:
                in_one = ((file, name, each.id) for file, each in self._extended(one.file, one.of))
                return next((place for place in in_one if place[1:] in self._given_in(place[0])), None)
        else:
            return None
        found = self.export(module, name) if module is not None else None
        return (*found, 0) if found is not None and found[1] != "*" else None

    def made_of(self, file_path: str, node: Any) -> list[tuple[str, Any]]:
        """(file, expression) of each value that an expression may have, one step nearer to where it is made: what a name is given, here or in
        the file it is imported from, a member of a module, of an object, of ``this`` or of an instance, and what a function of the project gives
        back. A parameter of a constructor that is a field, too, is its own name. Nothing where that is not known."""
        node = unwrap_expression(node)
        place = self.place_of(file_path, node) if node is not None else None
        if node is None or place is not None:
            return [(place[0], value) for value in self._given_in(place[0]).get(place[1:], ())] if place is not None else []
        if node.type == "await_expression":  # of a function of the project; what ``await app.register(cors)`` gives is no app
            node = unwrap_expression(next(iter(node.named_children), None))
            if node is None or node.type != "call_expression":
                return []
        if node.type in _EITHER:  # ``app || express()``; of ``a && b`` the first is no object
            sides = _EITHER[node.type][tsast.txt(node.child_by_field_name("operator")) not in ("", "||", "??") :]
            return [(file_path, side) for part in sides if (side := node.child_by_field_name(part)) is not None]
        required, module, name = tsast._require_of(node), None, "default"
        if required is not None:
            module = self.ctx.ts_module_file(required, file_path)
            found = self.export(module, name) if module is not None else None
            if found is not None:
                return [(found[0], value) for value in self._given_in(found[0]).get((found[1], 0), ())]
        elif node.type == "call_expression":
            made_by = self.definition(file_path, node.child_by_field_name("function"))
            return [(made_by[0], value) for value in _given_back_by(made_by[1])] if made_by is not None else []
        elif node.type in NAMES:  # ``module.exports = { app: express() }``
            binding = self.module(file_path).bindings.get(tsast.txt(node))
            module, name = (self.ctx.ts_module_file(binding.module, file_path), binding.imported) if binding is not None else (None, name)
        elif node.type == "member_expression":
            holder, name = unwrap_expression(node.child_by_field_name("object")), tsast.txt(node.child_by_field_name("property"))
            module = self._whole_module(file_path, holder)
            held = self.value(file_path, holder) if module is None else None
            value = member(held[1], name) if held is not None else None
            if held is not None and value is not None:
                return [(held[0], value)]
            read = self._method(file_path, holder, name, "get") if module is None and holder is not None else None
            if read is not None:
                return [(read[0], value) for value in _given_back_by(read[1])]
        value = self._exported_node(module, name) if module is not None else None
        return [(module, value)] if module is not None and value is not None else []

    def instance_of(self, file_path: str, node: Any) -> Instance | None:
        """The object of a class of the project that ``this`` is, or that a value is which ``new`` makes."""
        if node is None or node.type == "this":
            around = class_around(node) if node is not None else None
            return Instance(file_path, around) if around is not None else None
        if node.id in self._asking or len(self._asking) > _MAX_HOPS:
            self._cut = True
            return None
        place = self.place_of(file_path, node)
        if place in self._instances:
            return self._instances[place]
        was_cut, self._cut = self._cut, False
        self._asking.add(node.id)
        ways, seen, found = [(file_path, node, True)], set[int](), None
        while ways:
            at, value, is_known = ways.pop()
            value = unwrap_expression(value)
            if value is None or value.id in seen or len(seen) > _MAX_HOPS:
                continue
            seen.add(value.id)
            if value.type == "new_expression":
                made = self.definition(at, value.child_by_field_name("constructor"))
                found = Instance(*made, at, value, is_known) if made is not None and made[1].type in CLASSES else None
                break
            is_known = is_known and self.run_for(at, value) is None
            ways += [(*way, is_known) for way in self.made_of(at, value)]
        self._asking.discard(node.id)
        if place is not None and not self._cut:  # else it hangs on what was asked first
            self._instances[place] = found
        self._cut |= was_cut
        return found

    def may_be_anothers(self, file_path: str, node: Any) -> bool:
        """Whether ``this.app`` in the code of a class is another one for some of its objects: ``class Admin extends Shop { app = Router() }``."""
        holder = unwrap_expression(node.child_by_field_name("object")) if node.type == "member_expression" else None
        around = class_around(holder) if holder is not None and holder.type == "this" else None
        of = self.symbol(file_path, tsast.txt(around.child_by_field_name("name"))) if around is not None else None
        name = tsast.txt(node.child_by_field_name("property")) if of is not None else ""
        for below in reached(of.id, self._extending) if of is not None else ():
            one = self.ctx.graph.get_node(below)
            its = self._defined_in(self.tree(one.file_path), one.name) if one is not None else None
            if one is not None and its is not None and (name, its.id) in self._given_in(one.file_path):
                return True
        return False

    @functools.cached_property
    def _extending(self) -> Mapping[str, list[str]]:
        return extending(self.ctx.graph).below

    def _extended(self, file_path: str, of: Any) -> Iterator[tuple[str, Any]]:
        """(file, class) of a class, and of each that it extends, one after the other."""
        found: tuple[str, Any] | None = (file_path, of)
        for _ in range(_MAX_HOPS):
            if found is None or found[1].type not in CLASSES:
                break
            yield found
            clauses = [c for part in found[1].named_children if part.type == "class_heritage" for c in part.named_children]
            base = next((c.child_by_field_name("value") for c in clauses if c.type == "extends_clause"), None)
            found = self.definition(found[0], base)

    def _given_in(self, file_path: str) -> Mapping[tuple[str, int], list[Any]]:
        """What each name of a file is given: (name, the block or function that binds it, or 0 for the file) -> the expressions; and each field:
        (name, the class) -> those, and a parameter that is one: ``constructor(private app: Express)``."""
        if file_path not in self._given:
            binds, out = self.binds(file_path), defaultdict[tuple[str, int], list[Any]](list)
            for node in self.find(file_path, _GIVES):
                target, value = (
                    node.child_by_field_name(_GIVES_TO[node.type]),
                    node.child_by_field_name("right") or node.child_by_field_name("value"),
                )
                while value is not None and value.type == "assignment_expression":  # var app = module.exports = express()
                    value = value.child_by_field_name("right")
                if node.type == "required_parameter":
                    is_field = any(c.type in ("accessibility_modifier", "readonly") for c in node.children)
                    around, value = class_around(node) if is_field else None, target
                elif node.type == "public_field_definition":
                    around = class_around(node)
                elif target is not None and target.type == "member_expression" and target.child_by_field_name("object").type == "this":
                    around, target = class_around(target), target.child_by_field_name("property")
                elif target is not None and target.type == "identifier" and value is not None:
                    around = binder(target, tsast.txt(target), binds)
                    out[tsast.txt(target), around.id if around is not None else 0].append(value)
                    continue
                else:
                    continue
                if around is not None and value is not None:
                    out[tsast.txt(target), around.id].append(value)
            self._given[file_path] = dict(out)
        return self._given[file_path]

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
        if file_path not in self._binds:
            self._binds[file_path] = functools.cache(names_bound_by)
        return self._binds[file_path]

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
        return name in self.module(at).bindings or name in self.values(at) or self._defined_in(self.tree(at), name) is not None

    def function_named(self, at: str, name: str, block: Any = None) -> tuple[str, Any] | None:
        found = self._defined_in(block if block is not None else self.tree(at), name)
        return (at, found) if found is not None else None

    def package_of(self, at: str, name: str) -> str | None:
        binding = self.module(at).bindings.get(name)
        is_file = binding is None or self.ctx.ts_module_file(binding.module, at) is not None
        return self.ctx.ts_package_of(binding.module, at) if binding is not None and not is_file else None

    def is_of_a_module(self, at: str, member: Any) -> bool:
        holder = unwrap_expression(member.child_by_field_name("object")) if member.type == "member_expression" else None
        return holder is not None and self._whole_module(at, holder) is not None

    def field(self, at: str, member: Any) -> tuple[str, Any] | None:
        given = self.made_of(at, member)
        return given[0] if len(given) == 1 else None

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
            for file in self.importing.get(todo.pop(), ()):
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

    def that_see(self, files: Iterable[str]) -> set[str]:
        """These files, and those that import them, over any others between."""
        todo, seen = [*files], set[str]()
        while todo:
            if (file := todo.pop()) not in seen:
                seen.add(file)
                todo += self.importing.get(file, ())
        return seen

    @functools.cached_property
    def importing(self) -> dict[str, list[str]]:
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


def _definitions(block: Any) -> dict[str, Any]:
    """The functions and the classes, and what each ``const name =`` holds, that are declared directly in a file or a block."""
    out: dict[str, Any] = {}
    for node in block.named_children:
        decl = node.child_by_field_name("declaration") if node.type == "export_statement" else node
        if decl is not None and decl.type in DECLARATIONS:
            out.setdefault(tsast.txt(decl.child_by_field_name("name")), decl)
        for each in decl.named_children if decl is not None and decl.type in ("lexical_declaration", "variable_declaration") else ():
            if each.type == "variable_declarator" and (value := each.child_by_field_name("value")) is not None:
                out.setdefault(tsast.txt(each.child_by_field_name("name")), value)
    return out


def _given_back_by(function: Any) -> list[Any]:
    """What a function gives back: each ``return`` of its own, or the expression that an arrow function is."""
    body = function.child_by_field_name("body") if function.type in FUNCTIONS else None
    if body is None or body.type != "statement_block":
        return [body] if body is not None else []
    out, todo = [], [body]
    while todo:
        node = todo.pop()
        if node.type == "return_statement":
            out += [c for c in node.named_children if c.type != "comment"][:1]
        elif node.type not in FUNCTIONS and node.type not in CLASSES:
            todo += reversed(node.named_children)
    return out


def class_around(node: Any) -> Any | None:
    """The class whose object ``this`` is at a place."""
    around = node.parent
    while around is not None and around.type not in CLASSES:
        of_its_own = around.type in FUNCTIONS and around.type not in ("arrow_function", "method_definition")
        if of_its_own or (around.type == "method_definition" and around.parent.type != "class_body"):
            return None
        around = around.parent
    return around


def is_of_an_object(node: Any) -> bool:
    """Whether an expression is a member of ``this`` where that is an object, and not the class itself."""
    holder = node.child_by_field_name("object") if node.type == "member_expression" else None
    return holder is not None and holder.type == "this" and not _is_of_the_class(holder)


def _is_of_the_class(this: Any) -> bool:
    """Whether ``this`` is the class itself: ``static start() { this.create() }``."""
    around = this
    while around is not None and (around.parent is None or around.parent.type != "class_body"):
        around = around.parent
    return around is not None and any(c.type == "static" for c in around.children)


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
