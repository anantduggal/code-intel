"""The fields that TypeScript and JavaScript code declares, as symbols (docs/concepts.md: `Field`).

A field is a property of a class, one that its constructor makes of a parameter, ``constructor(private db: Db)``, a property of an interface or of an
object type, a member of an enum, or a key of a validator's object, ``const Order = z.object({ id: z.string() })``. In JavaScript, where a class need
not declare a field, the first ``this.count = 0`` of a class does. A field that holds a function is a method and has a symbol already.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
from typing import Any, NamedTuple

from tree_sitter import Language, Query, Tree
from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks.tsast import unwrap
from pipeline.languages.ts_builtins import SAME_MEMBERS
from pipeline.syntax_search import captures
from pipeline.ts_scopes import CLASSES, FUNCTIONS, member_key

MAX_TEXT = 400  # characters of a type, a default or a value that is written
_OWNERS = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.ENUM, NodeKind.CONSTANT})
PATTERNS = """[
  (class_body) @body (interface_body) @body (enum_body) @body (type_alias_declaration value: (_) @type)
  (variable_declarator value: (call_expression) @description) (variable_declarator) @variable
]"""
_SAID = ("readonly", "static", "declare", "override", "accessor")
EXTERNAL_LITERAL = "external_literal"
EXTERNAL_LITERAL_KEYS = "external_literal_keys"
CALLABLE_VALUE = "callable_value"


class Declared(NamedTuple):
    """One field as it is declared."""

    name: str
    place: SyntaxNode  # the declaration
    type: SyntaxNode | None = None
    default: SyntaxNode | None = None
    optional: bool = False
    external_literal: bool = False
    callable_value: bool = False


def one_line(node: SyntaxNode | None, source: bytes) -> str:
    """What is written there in *source*, on one line."""
    text = source[node.start_byte : node.end_byte].decode("utf-8", errors="replace") if node is not None else ""
    return re.sub(r"\s*\n\s*", " ", text)[:MAX_TEXT]


def fields_of(
    tree: Tree, source: bytes, file_path: str, symbols: list[Node], *, typed: bool, groups: dict[str, list[SyntaxNode]] | None = None
) -> list[Node]:
    """The fields of a file. *symbols*: its other symbols, of which each field gets its owner. A constant among them gets its written type
    and its value, as a field has them."""
    written = {
        tuple((n.metadata or {}).get("written_at", ())): n for n in symbols if n.kind == NodeKind.CLASS
    }  # classes whose exact written place identifies their owner
    owners = {
        (n.start_line, n.name): n
        for n in symbols
        if n.kind in _OWNERS and (n.kind != NodeKind.CLASS or not (n.metadata or {}).get("written_at"))
    }
    taken = {n.id.rsplit(":", 1)[0] for n in symbols}
    statics: dict[str, bool] = {}  # the path of each field -> whether it is one of the class
    found: list[Node] = []
    if groups is None:
        groups = captures(_query(tree.language), tree.root_node)
    imported = _imported(tree.root_node)
    holders = sorted(((n, how) for how, nodes in groups.items() for n in nodes), key=lambda each: each[0].start_byte)
    for holder, how in holders:
        if how == "variable":
            constant = owners.get(((holder.parent or holder).start_point.row + 1, _name(holder)))
            if constant is not None and constant.kind == NodeKind.CONSTANT:
                about = {"type": one_line(_written(holder), source), "default": one_line(holder.child_by_field_name("value"), source)}
                constant.metadata = {**(constant.metadata or {}), **{k: v for k, v in about.items() if v}}
            continue
        around = holder.parent
        owner = written.get((around.start_point.row + 1, around.start_point.column)) if around is not None else None
        if owner is None and (around is None or around.type != "class"):
            owner = _owner(holder, owners)
        if owner is None or (how == "description") != (owner.kind == NodeKind.CONSTANT):
            continue
        declared = (
            _of_a_description(holder, imported)
            if how == "description"
            else _of_a_type(holder)
            if how == "type"
            else _of_a_body(holder, typed)
        )
        for field in declared:
            if field.external_literal:
                meta = owner.metadata if owner.metadata is not None else {}
                meta.setdefault(EXTERNAL_LITERAL_KEYS, []).append([field.name, field.place.start_byte, field.place.end_byte])
                owner.metadata = meta
                continue
            path = f"{owner.id.rsplit(':', 1)[0]}.{field.name}"
            if path in statics and statics[path] != _has(field.place, "static"):  # ``static log`` beside ``private log`` of each object
                path += "#2"
            if path in taken:  # a method, a getter, or declared twice, as in two interfaces that are merged
                continue
            statics[path] = _has(field.place, "static")
            taken.add(path)
            found.append(_symbol(field, path, owner, file_path, source))
    return found


@functools.cache
def _query(language: Language) -> Query:
    return Query(language, PATTERNS)


def _symbol(field: Declared, path: str, owner: Node, file_path: str, source: bytes) -> Node:
    said = {word: True for word in _SAID if _has(field.place, word)}
    about = {"owner": owner.id, "type": one_line(field.type, source), "default": one_line(field.default, source)}
    typescript = {**said, **({"optional": True} if field.optional else {})}
    if field.external_literal:
        typescript[EXTERNAL_LITERAL] = True
    if field.callable_value:
        typescript[CALLABLE_VALUE] = True
    return Node(
        id=f"{path}:{NodeKind.FIELD}", name=field.name, kind=NodeKind.FIELD, file_path=file_path,
        start_line=field.place.start_point.row + 1, end_line=field.place.end_point.row + 1,
        qualified_name=path.split(":", 1)[1], source=one_line(field.place, source),
        metadata={"repo": "fe", **{k: v for k, v in about.items() if v}, **({"typescript": typescript} if typescript else {})},
    )  # fmt: skip


def external_literal_symbols(owner: Node, tree: Tree, source: bytes) -> Iterator[Node]:
    """Materialize fields of a plain description once it supplies a possible external result."""
    prefix = owner.id.rsplit(":", 1)[0]
    for name, start, end in (owner.metadata or {}).get(EXTERNAL_LITERAL_KEYS, ()):
        part = tree.root_node.descendant_for_byte_range(start, end)
        if part is None or (part.start_byte, part.end_byte) != (start, end):
            continue
        field = _literal_field(part)
        if field is not None and field.name == name:
            yield _symbol(field, f"{prefix}.{name}", owner, owner.file_path, source)


def is_external_literal(field: Node) -> bool:
    """Whether the tracer publishes this field only while a read cites it."""
    return field.kind == NodeKind.FIELD and bool(((field.metadata or {}).get("typescript") or {}).get(EXTERNAL_LITERAL))


def _has(member: SyntaxNode, word: str) -> bool:
    return any(c.type == word for c in member.children)


def description_owner(field: Node) -> str | None:
    """The constant declaring a field through a description supplied to a package."""
    if field.kind != NodeKind.FIELD:
        return None
    owner = (field.metadata or {}).get("owner")
    return owner if isinstance(owner, str) and owner.endswith(f":{NodeKind.CONSTANT}") else None


def is_static(field: Node) -> bool:
    return bool(((field.metadata or {}).get("typescript") or {}).get("static"))


def _owner(holder: SyntaxNode, owners: dict[tuple[int | None, str], Node]) -> Node | None:
    """The symbol whose fields these are: the declaration around them, or what holds a class that is written as a value."""
    node = holder.parent
    while node is not None and node.type not in ("program", "statement_block"):
        name = node.child_by_field_name("name") or node.child_by_field_name("key")
        if name is not None and (owner := owners.get((node.start_point.row + 1, member_key(name)))) is not None:
            return owner
        if node.type in ("class_body", "object_type", "interface_body") or (
            node.type == "variable_declarator" and holder.type != "class_body"
        ):
            node = node.parent if node.type == "variable_declarator" else None
            if node is not None and name is not None:
                return owners.get((node.start_point.row + 1, member_key(name)))
            continue
        node = node.parent
    return None


def _of_a_body(body: SyntaxNode, typed: bool) -> Iterator[Declared]:
    for member in body.named_children:
        kind = member.type
        if kind in ("public_field_definition", "property_signature"):
            yield from _property(member)
        elif kind == "method_definition" and _name(member) == "constructor":
            parameters = member.child_by_field_name("parameters")
            for p in parameters.named_children if parameters is not None else ():
                if any(c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in p.children):
                    pattern = p.child_by_field_name("pattern")
                    if pattern is not None and pattern.type == "identifier":
                        optional = p.type == "optional_parameter"
                        yield Declared(member_key(pattern), p, _written(p), p.child_by_field_name("value"), optional)
        elif kind == "enum_assignment":
            yield Declared(_name(member), member, default=member.child_by_field_name("value"))
        elif body.type == "enum_body" and kind in ("property_identifier", "string"):
            yield Declared(member_key(member), member)
    if body.type == "class_body" and not typed:
        yield from _set_on_this(body)


def _of_a_type(value: SyntaxNode) -> Iterator[Declared]:
    """``type Item = { id: string }``, also as a part of ``A & { id: string }`` and in ``Readonly<{ id: string }>``."""
    if value.type == "object_type":
        for member in value.named_children:
            if member.type == "property_signature":
                yield from _property(member)
    elif value.type == "generic_type" and member_key(value.child_by_field_name("name")) in SAME_MEMBERS:
        arguments = value.child_by_field_name("type_arguments")
        for given in arguments.named_children[:1] if arguments is not None else ():
            yield from _of_a_type(given)
    elif value.type in ("intersection_type", "parenthesized_type"):
        for part in value.named_children:
            yield from _of_a_type(part)


def alias_of(member: SyntaxNode) -> str:
    """The name of the type whose field a member of an object type is, the way back of :func:`_of_a_type`; "" for one that is written anywhere
    else, ``(item: { id: string })``, and for a type that stands in a function and is no symbol."""
    node = member.parent
    while node is not None and node.type != "type_alias_declaration":
        around = node.parent
        if around is not None and around.type == "type_arguments":
            of, first = around.parent, next((c for c in around.named_children if c.type != "comment"), None)
            if first != node or of is None or member_key(of.child_by_field_name("name")) not in SAME_MEMBERS:
                return ""
            around = of
        elif node.type not in ("object_type", "intersection_type", "parenthesized_type", "generic_type"):
            return ""
        node = around
    around = node.parent if node is not None else None
    if around is not None and around.type == "export_statement":
        around = around.parent
    return member_key(node.child_by_field_name("name")) if node is not None and around is not None and around.type == "program" else ""


def _property(member: SyntaxNode) -> Iterator[Declared]:
    name = member.child_by_field_name("name")
    if name is None or name.type == "computed_property_name":
        return
    yield Declared(
        member_key(name), member, _written(member), member.child_by_field_name("value"), any(c.type == "?" for c in member.children)
    )


def _set_on_this(body: SyntaxNode) -> Iterator[Declared]:
    """JavaScript: ``this.count = 0`` in a method declares ``count``."""
    todo = list(reversed(body.named_children))
    while todo:
        node = todo.pop()
        target = node.child_by_field_name("left") if node.type == "assignment_expression" else None
        if target is not None and target.type == "member_expression":
            on, name = target.child_by_field_name("object"), target.child_by_field_name("property")
            if on is not None and on.type == "this" and name is not None:
                yield Declared(member_key(name), node)
        if node.type not in CLASSES and node.type not in (
            "function_expression",
            "function_declaration",
        ):  # these have a ``this`` of their own
            todo.extend(reversed(node.named_children))


def _imported(root: SyntaxNode) -> dict[str, str]:
    """The names that a file imports from a package -> the package."""
    names: dict[str, str] = {}
    for statement in root.named_children:
        source = statement.child_by_field_name("source") if statement.type == "import_statement" else None
        package = member_key(source) if source is not None else ""
        if not package or package.startswith("."):
            continue
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        todo: list[Any] = [clause] if clause is not None else []
        while todo:
            part = todo.pop()
            if part.type == "import_specifier":
                names[member_key(part.child_by_field_name("alias") or part.child_by_field_name("name"))] = package
            elif part.type == "identifier":
                names[member_key(part)] = package
            else:
                todo.extend(part.named_children)
    return names


def _of_a_description(call: SyntaxNode, imported: dict[str, str]) -> Iterator[Declared]:
    """Keys supplied to a package, through a validator or a direct literal whose fields an opaque result may carry."""
    direct, plain = call, None
    while call.type == "call_expression":
        called, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
        given = [a for a in arguments.named_children if a.type != "comment"] if arguments is not None else []
        package = imported.get(_root(call))
        if package is not None:
            for argument in given:
                shape = unwrap(argument)
                if shape is None or shape.type != "object":
                    continue
                values = [(pair, pair.child_by_field_name("value")) for pair in shape.named_children if pair.type == "pair"]
                if not any(
                    inner.type == "call_expression" and imported.get(_root(inner)) == package
                    for _, value in values
                    if (inner := unwrap(value)) is not None
                ):
                    if call == direct and len(given) == 1:
                        plain = shape
                    continue
                for pair, value in values:
                    key = pair.child_by_field_name("key")
                    if key is not None and key.type != "computed_property_name":
                        yield Declared(member_key(key), pair, value)
                return
        inner = called.child_by_field_name("object") if called is not None and called.type == "member_expression" else None
        if inner is None or inner.type != "call_expression":
            break
        call = inner
    if plain is not None:
        for part in plain.named_children:
            if (field := _literal_field(part)) is not None:
                yield field


def _literal_field(part: SyntaxNode) -> Declared | None:
    if part.type == "shorthand_property_identifier":
        key = part
    else:
        key = part.child_by_field_name("key" if part.type == "pair" else "name")
    if key is None or key.type == "computed_property_name":
        return None
    value = unwrap(part.child_by_field_name("value"))
    callable_value = part.type == "method_definition" or (value is not None and value.type in FUNCTIONS)
    return Declared(member_key(key), part, default=value, external_literal=True, callable_value=callable_value)


def _root(node: SyntaxNode | None) -> str:
    """The name that ``z.string().min(1)`` begins with."""
    while node is not None and node.type in ("call_expression", "member_expression"):
        node = node.child_by_field_name("function" if node.type == "call_expression" else "object")
    return member_key(node) if node is not None and node.type == "identifier" else ""


def _written(node: SyntaxNode) -> SyntaxNode | None:
    """The type that an annotation names."""
    annotation = node.child_by_field_name("type")
    return next(iter(annotation.named_children), None) if annotation is not None else None


def _name(member: SyntaxNode) -> str:
    name = member.child_by_field_name("name")
    return member_key(name) if name is not None else ""
