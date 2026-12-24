"""Where a name that is a key of an object literal can be read, by the grammar of TypeScript and JavaScript."""

from __future__ import annotations

from collections.abc import Collection, Iterator

from tree_sitter import Node

_READS_A_KEY = frozenset({"member_expression", "pair_pattern"})  # ``x.key``, ``{ key: mine } = x``: the key stands in a node of its own
_KEEPS_A_VALUE = frozenset({"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"})
_BLOCKS = frozenset({"statement_block", "program", "switch_body"})


def reads_a_key(name: Node) -> bool:
    """Whether the word at *name* is read off an object: ``x.key``, ``x["key"]``, ``{ key }`` taken apart. A field of a type, a key of
    another object and a variable of that name are none."""
    at = name.parent if name.type == "string_fragment" else name
    if at is None or at.parent is None:
        return False
    if at.type == "string":
        return at.parent.type == "subscript_expression"
    return at.type == "shorthand_property_identifier_pattern" or (at.type == "property_identifier" and at.parent.type in _READS_A_KEY)


def says_a_key(name: Node, readers: Collection[str]) -> bool:
    """Whether the word at *name* is a text that is handed to one of *readers* (:func:`read_by_a_key`): ``run("key")``."""
    text = name.parent
    if name.type != "string_fragment" or text is None or text.type != "string":
        return False
    of = next((n for n in _up(text, None) if n.type not in _KEEPS_A_VALUE), None)
    call = of.parent if of is not None and of.type == "arguments" else None
    called = call.child_by_field_name("function") if call is not None else None
    if called is not None and called.type == "member_expression":
        called = called.child_by_field_name("property")
    return called is not None and (called.text or b"").decode(errors="replace") in readers


def read_by_a_key(root: Node, line: int, name: str) -> frozenset[str]:
    """The functions that read the object with the key *name* on this *line* by a key that is handed to them, as ``run`` in
    ``const run = (key) => book[key]()``: whoever hands them the key uses what stands there."""
    if (held := _held(root, line, name)) is None:
        return frozenset()
    found = set()
    for n in _uses(*held):
        key = n.parent.child_by_field_name("index") if _only_read_from(n) and n.parent is not None else None
        while key is not None and key.type in _KEEPS_A_VALUE:
            key = key.named_children[0] if key.named_children else None
        if key is not None and key.type == "identifier" and (reader := _takes(key)):
            found.add(reader)
    return frozenset(found)


def _takes(key: Node) -> str:
    """The name of the function around *key* that has it as a parameter; "" when none has, or when it has no name."""
    for f in _up(key, None):
        given = f.child_by_field_name("parameters") or f.child_by_field_name("parameter")
        if given is None or not any(n.type == "identifier" and n.text == key.text for n in _walk(given)):
            continue
        named = f if f.child_by_field_name("name") is not None else f.parent
        said = named.child_by_field_name("name") or named.child_by_field_name("key") if named is not None else None
        return (said.text or b"").decode(errors="replace") if said is not None else ""
    return ""


def _held(root: Node, line: int, name: str) -> tuple[Node, Node] | None:
    """The name of the variable that holds the object with the key *name* on this *line*, and the block that declares it."""
    key = next((n for n in _walk(root) if n.start_point[0] == line - 1 and _is_key(n, name)), None)
    if key is None or key.parent is None:
        return None
    value = key.parent if key.parent.type in ("pair", "method_definition") else key
    while value.parent is not None and value.parent.type in ("object", "pair", *_KEEPS_A_VALUE):
        value = value.parent
    holder = value.parent
    variable = holder.child_by_field_name("name") if holder is not None and holder.type == "variable_declarator" else None
    if variable is None or variable.type != "identifier":
        return None
    block = next((n for n in _up(variable, None) if n.type in _BLOCKS), None)
    return (variable, block) if block is not None else None


def _uses(variable: Node, block: Node) -> list[Node]:
    kinds = ("identifier", "shorthand_property_identifier", "type_identifier")
    found = [n for n in _walk(block) if n.type in kinds and n.text == variable.text and n != variable]
    return [n for n in found if n.parent is None or n.parent.type != "type_query"]  # ``typeof book`` names its type


def _up(node: Node, end: Node | None) -> Iterator[Node]:
    at = node.parent
    while at is not None and at != end:
        yield at
        at = at.parent


def _only_read_from(n: Node) -> bool:
    of = n.parent
    return of is not None and of.type in ("member_expression", "subscript_expression") and of.child_by_field_name("object") == n


def _is_key(n: Node, name: str) -> bool:
    return n.type in ("property_identifier", "string") and (n.text or b"").decode(errors="replace").strip("'\"") == name


def _walk(node: Node) -> Iterator[Node]:
    todo = [node]
    while todo:
        yield (at := todo.pop())
        todo += reversed(at.named_children)
