"""Small tree-sitter Python helpers shared by the Python framework plug-ins."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pipeline.call_tracer import _scope_nodes


def txt(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def string_value(node: Any) -> str | None:
    """The value of a plain string literal (also implicit concatenation); None for f-strings and non-strings."""
    if node is None:
        return None
    if node.type == "concatenated_string":
        parts = [string_value(c) for c in node.named_children]
        return None if any(p is None for p in parts) else "".join(parts)  # type: ignore[arg-type]
    if node.type != "string":
        return None
    raw = txt(node)
    prefix = raw[: len(raw) - len(raw.lstrip("rRbBuUfF"))].lower()
    if "f" in prefix or "b" in prefix:
        return None
    try:
        value = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def fstring_template(node: Any) -> str | None:
    """A string literal, or an f-string with each ``{expr}`` replaced by ``{}`` (for a prefix like f"{API}/v1")."""
    plain = string_value(node)
    if plain is not None:
        return plain
    if node is None or node.type != "string":
        return None
    out = []
    for child in node.children:
        if child.type == "string_content":
            out.append(txt(child))
        elif child.type == "interpolation":
            out.append("{}")
    return "".join(out)


def dotted(node: Any) -> str | None:
    """``a.b.c`` for identifier/attribute chains, else None."""
    if node is None:
        return None
    if node.type == "identifier":
        return txt(node)
    if node.type == "attribute":
        obj = dotted(node.child_by_field_name("object"))
        attr = node.child_by_field_name("attribute")
        return f"{obj}.{txt(attr)}" if obj and attr is not None else None
    return None


@dataclass(frozen=True)
class Call:
    node: Any
    func: str | None  # dotted callee text ("router.get", "path"), None when not a plain chain
    args: list[Any]  # positional argument nodes
    kwargs: dict[str, Any]  # keyword -> value node

    def arg(self, index: int, keyword: str | None = None) -> Any | None:
        if keyword is not None and keyword in self.kwargs:
            return self.kwargs[keyword]
        return self.args[index] if index < len(self.args) else None


def as_call(node: Any) -> Call | None:
    if node is None or node.type != "call":
        return None
    args_node = node.child_by_field_name("arguments")
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    if args_node is not None:
        for a in args_node.named_children:
            if a.type == "keyword_argument":
                name = a.child_by_field_name("name")
                value = a.child_by_field_name("value")
                if name is not None and value is not None:
                    kwargs[txt(name)] = value
            elif a.type not in ("comment", "list_splat", "dictionary_splat"):
                args.append(a)
    return Call(node=node, func=dotted(node.child_by_field_name("function")), args=args, kwargs=kwargs)


def decorator_call(dec: Any) -> tuple[str | None, Call | None]:
    """(dotted name, call) of a decorator node: ``@a.b(x)`` -> ("a.b", Call); ``@a.b`` -> ("a.b", None)."""
    expr = next((c for c in dec.named_children if c.type != "comment"), None)
    if expr is None:
        return None, None
    if expr.type == "call":
        call = as_call(expr)
        return (call.func if call else None), call
    return dotted(expr), None


def string_list(node: Any) -> list[str] | None:
    """``["GET", "POST"]`` / ``("GET",)`` / ``{"GET"}`` -> values (upper-cased by the caller); None if not literal."""
    if node is None or node.type not in ("list", "tuple", "set"):
        return None
    out = []
    for c in node.named_children:
        v = string_value(c)
        if v is None:
            return None
        out.append(v)
    return out


@dataclass(frozen=True)
class Definition:
    node: Any  # function_definition / class_definition
    kind: str  # "function" | "class"
    name: str
    local: str  # "Cls.method" style local name, as graph ids use
    parent_class: str | None
    decorators: list[Any]


def iter_definitions(root: Any, _prefix: str = "", _cls: str | None = None, *, functions: bool = False) -> Iterator[Definition]:
    """Every top-level and class-nested function/class definition, with its decorators.

    With *functions*, definitions nested in function bodies too (``create_app`` registering routes); their local
    name is ``outer.inner``, which no graph symbol has (the parser does not index nested functions).
    """
    for child in root.children:
        decorators: list[Any] = []
        actual = child
        if child.type == "decorated_definition":
            decorators = [c for c in child.children if c.type == "decorator"]
            actual = child.child_by_field_name("definition")
            if actual is None:
                continue
        if actual.type not in ("function_definition", "class_definition"):
            continue
        name_node = actual.child_by_field_name("name")
        if name_node is None:
            continue
        name = txt(name_node)
        local = f"{_prefix}{name}"
        kind = "function" if actual.type == "function_definition" else "class"
        yield Definition(actual, kind, name, local, _cls, decorators)
        body = actual.child_by_field_name("body")
        if body is None:
            continue
        if kind == "class":
            yield from iter_definitions(body, f"{local}.", local, functions=functions)
        elif functions:
            yield from _nested(body, f"{local}.")


def _nested(block: Any, prefix: str) -> Iterator[Definition]:
    """Definitions inside a function body, also under if/with/try/for blocks."""
    for child in block.children:
        if child.type in ("decorated_definition", "function_definition", "class_definition"):
            yield from iter_definitions(_Holder(child), prefix, None, functions=True)
        elif child.type in ("if_statement", "with_statement", "try_statement", "for_statement", "while_statement",
                            "block", "else_clause", "elif_clause", "except_clause", "finally_clause"):
            yield from _nested(child, prefix)


class _Holder:
    """A one-child stand-in so iter_definitions can take a single definition node."""

    def __init__(self, node: Any) -> None:
        self.children = [node]


def module_assignments(root: Any) -> Iterator[tuple[str, Any, Any]]:
    """(target name, value node, statement) for each top-level ``name = value`` / ``name: T = value``."""
    for child in root.children:
        stmt = child
        if child.type == "expression_statement":
            stmt = next((c for c in child.named_children), None)
        if stmt is None or stmt.type != "assignment":
            continue
        left = stmt.child_by_field_name("left")
        right = stmt.child_by_field_name("right")
        if left is not None and left.type == "identifier" and right is not None:
            yield txt(left), right, stmt


def innermost(defs: list[Definition], at: Any) -> Definition | None:
    """The innermost of *defs* whose node holds the node *at*."""
    around = [d for d in defs if d.node.start_byte <= at.start_byte and at.end_byte <= d.node.end_byte]
    return min(around, key=lambda d: d.node.end_byte - d.node.start_byte, default=None)


def walk(node: Any, types: frozenset[str] | set[str]) -> Iterator[Any]:
    """*node* and its descendants of one of *types*, a node before those it holds."""
    if node.type in types:
        yield node
    yield from _scope_nodes(node, tuple(sorted(types)))


@dataclass(frozen=True)
class ImportRef:
    module: str  # absolute dotted module ("orders.views"), relative ones resolved against the file
    attr: str | None  # the imported name for ``from m import attr``; None for ``import m``


def imports(root: Any, from_file: str, resolve_relative) -> dict[str, ImportRef]:
    """Local name -> where it comes from, for every import in the file (any depth: imports inside functions count)."""
    out: dict[str, ImportRef] = {}
    for stmt in walk(root, {"import_statement", "import_from_statement"}):
        if stmt.type == "import_statement":
            for name in stmt.named_children:
                if name.type == "dotted_name":
                    mod = txt(name)
                    out.setdefault(mod.split(".", 1)[0], ImportRef(mod.split(".", 1)[0], None))
                    out.setdefault(mod, ImportRef(mod, None))
                elif name.type == "aliased_import":
                    mod = txt(name.child_by_field_name("name"))
                    alias = txt(name.child_by_field_name("alias"))
                    out[alias] = ImportRef(mod, None)
            continue
        mod_node = stmt.child_by_field_name("module_name")
        if mod_node is None:
            continue
        if mod_node.type == "relative_import":
            level = 0
            inner = ""
            for c in mod_node.children:
                if c.type == "import_prefix":
                    level = txt(c).count(".")
                elif c.type == "dotted_name":
                    inner = txt(c)
            module = resolve_relative(from_file, level, inner)
        else:
            module = txt(mod_node)
        for name in stmt.named_children:
            if name == mod_node:
                continue
            if name.type == "dotted_name":
                attr = txt(name)
                out[attr] = ImportRef(module, attr)
            elif name.type == "aliased_import":
                attr = txt(name.child_by_field_name("name"))
                alias = txt(name.child_by_field_name("alias"))
                out[alias] = ImportRef(module, attr)
    return out


def imported_roots(root: Any) -> set[str]:
    """Top-level package names a file imports (``from flask import X`` -> "flask")."""
    out: set[str] = set()
    for stmt in walk(root, {"import_statement", "import_from_statement"}):
        if stmt.type == "import_statement":
            for name in stmt.named_children:
                target = name.child_by_field_name("name") if name.type == "aliased_import" else name
                if target is not None:
                    out.add(txt(target).split(".", 1)[0])
        else:
            mod = stmt.child_by_field_name("module_name")
            if mod is not None and mod.type == "dotted_name":
                out.add(txt(mod).split(".", 1)[0])
    return out
