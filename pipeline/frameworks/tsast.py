"""TypeScript / JavaScript syntax helpers for framework plug-ins (tree-sitter-typescript trees).

The counterpart of ``pyast.py``: string literals, calls, imports / ``require`` bindings, exports and decorators,
read straight from the tree so a plug-in never re-implements them. Every helper takes tree-sitter nodes and returns
plain values; a shape it does not recognise gives ``None`` / empty, never an exception.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import takewhile
from typing import Any

from pipeline.ts_recover import called

Node = Any  # tree_sitter.Node


def txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def walk(root: Node, types: set[str] | frozenset[str], language: Any = None) -> Iterator[Node]:
    """Every descendant of *root* (itself included) whose type is in *types*, in source order.

    Given the tree's *language*, tree-sitter's query engine finds them (in C: a Python visit of every node was most
    of the framework stage's time on a large NestJS app); without it, or for a type the grammar lacks, Python does.
    """
    query = _type_query(language, frozenset(types)) if language is not None else None
    if query is None:
        stack = [root]
        while stack:
            n = stack.pop()
            if n.type in types:
                yield n
            stack.extend(reversed(n.children))
        return
    from tree_sitter import QueryCursor

    found = QueryCursor(query).captures(root).get("n", [])
    yield from sorted(found, key=lambda n: (n.start_byte, -n.end_byte))  # pre-order: an outer node first


_TYPE_QUERIES: dict[tuple[Any, frozenset[str]], Any] = {}


def _type_query(language: Any, types: frozenset[str]) -> Any | None:
    key = (language, types)
    if key not in _TYPE_QUERIES:
        try:
            from tree_sitter import Query

            _TYPE_QUERIES[key] = Query(language, "[" + " ".join(f"({t})" for t in sorted(types)) + "] @n")
        except Exception:  # noqa: BLE001 - an older binding or a type this grammar lacks: walk in Python
            _TYPE_QUERIES[key] = None
    return _TYPE_QUERIES[key]


def string_value(node: Node | None) -> str | None:
    """A string literal, or a template literal without substitutions; ``None`` for anything else."""
    if node is None:
        return None
    if node.type == "string":
        return string_start(node)
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children):
        return string_start(node)
    return None


def string_start(node: Node) -> str:
    """The text of a string or a template literal, up to its first substitution."""
    parts = takewhile(lambda c: c.type != "template_substitution", node.named_children)
    return unescaped("".join(txt(c) for c in parts if c.type in ("string_fragment", "escape_sequence")))


_ESCAPE = re.compile(r"\\(?:u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(\r\n|[\s\S]))")
_CONTROL = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    **dict.fromkeys(("\n", "\r", "\r\n", "\u2028", "\u2029"), ""),
}


def unescaped(text: str) -> str:
    """What JavaScript makes of the escapes in a string or a name: ``ann\\u0075al`` is ``annual``."""
    if "\\" not in text:
        return text

    def character(found: re.Match[str]) -> str:
        if found[4] is not None:
            return _CONTROL.get(found[4], found[4])
        code = int(found[1] or found[2] or found[3], 16)
        return chr(code) if code <= sys.maxunicode else ""

    # two halves of one character may be written as two escapes; a single half is no text that a file or a database takes
    return _ESCAPE.sub(character, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


@dataclass
class Call:
    node: Node
    callee: Node  # the function expression
    args: list[Node]

    @property
    def name(self) -> str:
        """Callee text without whitespace (``router.get``, ``express.Router``)."""
        return "".join(txt(self.callee).split())

    @property
    def method(self) -> str | None:
        """The property name of a ``recv.method(...)`` call."""
        if self.callee.type == "member_expression":
            prop = self.callee.child_by_field_name("property")
            return txt(prop) if prop is not None else None
        return None

    @property
    def receiver(self) -> Node | None:
        return self.callee.child_by_field_name("object") if self.callee.type == "member_expression" else None


def as_call(node: Node | None) -> Call | None:
    """A ``call_expression`` (``new X()`` too) as callee + positional arguments; ``await`` is looked through."""
    if node is None:
        return None
    if node.type == "await_expression":
        node = node.named_children[0] if node.named_children else None
    if node is None or node.type not in ("call_expression", "new_expression"):
        return None
    callee = called(node) or node.child_by_field_name("constructor")
    args_node = node.child_by_field_name("arguments")
    if callee is None:
        return None
    args = [a for a in (args_node.named_children if args_node is not None else []) if a.type != "comment"]
    return Call(node, callee, args)


def object_value(node: Node | None, key: str) -> Node | None:
    """The value of ``key`` in an object literal (``{ path: "x" }``); the name in ``{ handler }``, and the method itself in ``{ handler() {} }``."""
    if node is None or node.type != "object":
        return None
    for pair in node.named_children:
        if pair.type == "pair" and txt(pair.child_by_field_name("key")).strip("'\"") == key:
            return pair.child_by_field_name("value")
        if pair.type == "shorthand_property_identifier" and txt(pair) == key:
            return pair
        if pair.type == "method_definition" and txt(pair.child_by_field_name("name")).strip("'\"") == key:
            return pair
    return None


# -- module bindings ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Binding:
    """What a local name refers to in another module: ``imported`` is ``"default"``, ``"*"`` or an export name."""

    module: str
    imported: str


@dataclass
class ModuleInfo:
    bindings: dict[str, Binding] = field(default_factory=dict)  # local name -> import / require
    default_export: str | None = None  # local name exported as default (``export default x``, ``module.exports = x``)
    named_exports: dict[str, str] = field(default_factory=dict)  # exported name -> local name
    default_node: Node | None = None  # the expression exported as default when it is not a plain name
    named_nodes: dict[str, Node] = field(default_factory=dict)  # exported name -> expression: ``exports.API = "/api"``
    hands_on: list[str] = field(default_factory=list)  # the modules of which all is exported again: ``export * from "./app"``


def module_info(root: Node, language: Any = None) -> ModuleInfo:
    """Imports, ``require`` bindings and exports of one module (top level, plus ``require`` anywhere)."""
    info = ModuleInfo()
    for node in root.named_children:
        if node.type == "import_statement":
            _import(node, info)
        elif node.type == "export_statement":
            _export(node, info)
        elif node.type == "expression_statement" and node.named_children:
            _cjs_export(node.named_children[0], info)
    for decl in walk(root, {"variable_declarator"}, language):
        req = _require_of(decl.child_by_field_name("value"))
        if req is None:
            continue
        name = decl.child_by_field_name("name")
        if name is None:
            continue
        if name.type == "identifier":
            info.bindings.setdefault(txt(name), Binding(req, "default"))
        elif name.type == "object_pattern":
            for part in name.named_children:
                if part.type == "shorthand_property_identifier_pattern":
                    info.bindings.setdefault(txt(part), Binding(req, txt(part)))
                elif part.type == "pair_pattern":
                    key, value = part.child_by_field_name("key"), part.child_by_field_name("value")
                    if value is not None and value.type == "identifier":
                        info.bindings.setdefault(txt(value), Binding(req, txt(key)))
    return info


def _require_of(node: Node | None) -> str | None:
    """``require("x")`` (and ``require("x").default``) -> ``"x"``."""
    if node is not None and node.type == "member_expression" and txt(node.child_by_field_name("property")) == "default":
        node = node.child_by_field_name("object")
    call = as_call(node)
    if call is None or call.name != "require" or len(call.args) != 1:
        return None
    return string_value(call.args[0])


def _import(node: Node, info: ModuleInfo) -> None:
    source = string_value(node.child_by_field_name("source"))
    if source is None:
        return
    for clause in node.named_children:
        if clause.type != "import_clause":
            continue
        for part in clause.named_children:
            if part.type == "identifier":
                info.bindings[txt(part)] = Binding(source, "default")
            elif part.type == "namespace_import":
                ident = next((c for c in part.named_children if c.type == "identifier"), None)
                if ident is not None:
                    info.bindings[txt(ident)] = Binding(source, "*")
            elif part.type == "named_imports":
                for spec in part.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                    info.bindings[txt(alias or name)] = Binding(source, txt(name))


def _export(node: Node, info: ModuleInfo) -> None:
    is_default = any(c.type == "default" for c in node.children)
    decl = node.child_by_field_name("declaration")
    value = node.child_by_field_name("value")
    if is_default:
        target = decl if decl is not None else value
        if target is None:
            return
        name = target.child_by_field_name("name") if target.type != "identifier" else target
        if name is not None and name.type in ("identifier", "type_identifier"):
            info.default_export = txt(name)
        else:
            info.default_node = target
        return
    if decl is not None:
        for name in _declared_names(decl):
            info.named_exports[name] = name
        return
    source = string_value(node.child_by_field_name("source"))
    if source is not None and not any(c.type in ("export_clause", "namespace_export") for c in node.named_children):
        info.hands_on.append(source)
    for clause in node.named_children:
        if clause.type == "namespace_export" and source is not None:  # export * as paths from "./paths"
            exported = txt(clause.named_children[0]) if clause.named_children else ""
            info.named_exports[exported] = _handed_on(info, source, "*")
        if clause.type == "export_clause":
            for spec in clause.named_children:
                if spec.type == "export_specifier":
                    name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                    exported = txt(alias or name)
                    local = txt(name) if source is None else _handed_on(info, source, txt(name))
                    if exported == "default":
                        info.default_export = local
                    else:
                        info.named_exports[exported] = local


def _handed_on(info: ModuleInfo, source: str, name: str) -> str:
    """The name by which ``export { app } from "./app"`` stands among those of the file; no variable can have it."""
    local = f"{source}:{name}"
    info.bindings[local] = Binding(source, name)
    return local


def _declared_names(decl: Node) -> list[str]:
    if decl.type in ("lexical_declaration", "variable_declaration"):
        return [
            txt(d.child_by_field_name("name"))
            for d in decl.named_children
            if d.type == "variable_declarator"
            and d.child_by_field_name("name") is not None
            and d.child_by_field_name("name").type == "identifier"
        ]
    name = decl.child_by_field_name("name")
    return [txt(name)] if name is not None else []


def _cjs_export(expr: Node, info: ModuleInfo) -> None:
    """``module.exports = x`` / ``module.exports.y = x`` / ``exports.y = x``."""
    if expr.type != "assignment_expression":
        return
    left, right = expr.child_by_field_name("left"), expr.child_by_field_name("right")
    target = "".join(txt(left).split())
    if target == "module.exports":
        if right is not None and right.type == "identifier":
            info.default_export = txt(right)
        else:
            info.default_node = right
    elif target.startswith(("module.exports.", "exports.")) and right is not None:
        if right.type == "identifier":
            info.named_exports[target.rsplit(".", 1)[-1]] = txt(right)
        else:
            info.named_nodes[target.rsplit(".", 1)[-1]] = right


# -- declarations ------------------------------------------------------------------------------------------


def const_values(root: Node) -> dict[str, Node]:
    """Top-level ``const NAME = <expression>`` (exported or not): name -> the expression, with ``as const`` /
    ``satisfies`` / parentheses taken off; and each enum by its name."""
    out: dict[str, Node] = {}
    for node in root.named_children:
        decl = node.child_by_field_name("declaration") if node.type == "export_statement" else node
        if decl is not None and decl.type == "enum_declaration":
            out[txt(decl.child_by_field_name("name"))] = decl
        if decl is None or decl.type not in ("lexical_declaration", "variable_declaration"):
            continue
        for d in decl.named_children:
            if d.type == "variable_declarator":
                name, value = d.child_by_field_name("name"), unwrap(d.child_by_field_name("value"))
                if name is not None and name.type == "identifier" and value is not None:
                    out[txt(name)] = value
    return out


def unwrap(node: Node | None) -> Node | None:
    """An expression without ``as T`` / ``satisfies T`` / ``(...)`` around it."""
    while node is not None and node.type in ("as_expression", "satisfies_expression", "parenthesized_expression"):
        node = node.named_children[0] if node.named_children else None
    return node


def decorators(node: Node) -> list[Node]:
    """Decorators of a class or method: its own ``decorator`` children and the ones written just before it.

    tree-sitter-typescript puts a method's decorators before it in the class body, and an exported class's
    inside the ``export`` statement, before the class: both are preceding siblings.
    """
    out = [c for c in node.children if c.type == "decorator"]
    prev = node.prev_named_sibling
    while prev is not None and prev.type == "decorator":
        out.insert(0, prev)
        prev = prev.prev_named_sibling
    return out


def decorator_call(dec: Node) -> tuple[str, list[Node]]:
    """``@Get(":id")`` -> ("Get", [":id" node]); ``@Injectable`` -> ("Injectable", [])."""
    expr = dec.named_children[0] if dec.named_children else None
    call = as_call(expr)
    if call is not None:
        return call.name.rsplit(".", 1)[-1], call.args
    return txt(expr).rsplit(".", 1)[-1], []
