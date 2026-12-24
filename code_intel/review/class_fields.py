"""Which lines of a source file belong to a field of a class, struct, interface or enum, and which to any other code.

A change that stays within fields says which ones changed. Any other line counts as before, as a change of the whole class:
its header, a base class, a Go type that is embedded, a statement in the class body. Python, TypeScript/JavaScript, Go and
Rust are read, by the names their grammars (tree-sitter-python, -typescript, -go, -rust) give a field.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from pipeline.languages import go, rust
from pipeline.languages.engine import Grammar
from pipeline.languages.of_file import as_text_says
from pipeline.ts_parser import _TS_EXTENSIONS, _TS_GRAMMAR_EXTENSIONS, TS_LANGUAGE, TSX_LANGUAGE

_PYTHON = Language(tree_sitter_python.language())
#: The nodes that declare one or more fields, each under its ``name``. An enum's member is one too: code reads it by name.
_DECLARES = frozenset(
    {
        "field_declaration",  # Go, Rust
        "enum_variant",  # Rust
        "public_field_definition",
        "property_signature",
        "method_signature",  # the same as a property with a function type: a member that one line declares
        "enum_assignment",  # TypeScript
    }
)
_NAMES = frozenset({"field_identifier", "identifier", "property_identifier", "private_property_identifier"})
_COMMENTS = frozenset({"comment", "line_comment", "block_comment"})


@dataclass(frozen=True)
class Field:
    name: str
    first: int
    last: int
    code: tuple[str, ...]  # its declaration, token by token: no layout, no comment


@dataclass(frozen=True)
class FieldLines:
    fields: list[Field] = field(default_factory=list)
    other: frozenset[int] = frozenset()  # the lines with code that is no field's

    def within(self, spans: list[tuple[int, int]]) -> list[Field]:
        return [f for f in self.fields if any(a <= f.first and f.last <= b for a, b in spans)]

    def at(self, line: int) -> set[str]:
        """The fields the line belongs to: of a field that holds others (``Inner struct { Deep int }``), the nearest."""
        around = [f for f in self.fields if f.first <= line <= f.last]
        least = min((f.last - f.first for f in around), default=0)
        return {f.name for f in around if f.last - f.first == least}


def field_lines(path: str, source: bytes) -> FieldLines | None:
    """The fields of every class of the file; None for a language not read here, or a file its grammar cannot read whole."""
    language = _language(PurePosixPath(as_text_says(path, source)).suffix)
    if language is None:
        return None
    root = Parser(language).parse(source).root_node
    if root.has_error:
        return None
    out = FieldLines()
    other: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in (*_COMMENTS, "pass_statement") or _is_docstring(node):
            continue
        names = _declared(node)
        if names:
            out.fields.extend(_fields(node, names))
            stack.extend(n for n in _nested(node) if _declared(n))
        elif _belongs_to_next_field(node):
            continue
        elif node.child_count:
            stack.extend(node.children)
        elif node.is_named or (node.text or b"").strip(b"{}()[],;: \t\r\n"):
            other.update(range(node.start_point[0] + 1, node.end_point[0] + 2))
    return FieldLines(sorted(out.fields, key=lambda f: (f.first, f.name)), frozenset(other))


def _language(suffix: str) -> Any | None:
    if suffix in (".py", ".pyi"):
        return _PYTHON
    if suffix in _TS_EXTENSIONS:
        return TS_LANGUAGE if suffix in _TS_GRAMMAR_EXTENSIONS else TSX_LANGUAGE
    spec = next((s for s in (go.SPEC, rust.SPEC) if suffix in s.extensions), None)
    return Grammar(spec).language if spec is not None else None


def _declared(node: Any) -> list[Any]:
    """The names *node* declares as fields; none where it is no field, or one that code uses without naming it (a Go type
    that is embedded, a computed name, Python's ``__slots__``)."""
    if node.type in _DECLARES:
        return [n for n in node.children_by_field_name("name") if n.type in _NAMES]
    if node.type == "property_identifier" and node.parent.type == "enum_body":
        return [node]
    if node.type != "expression_statement" or node.parent.type != "block" or node.parent.parent.type != "class_definition":
        return []
    names, step = [], node.named_children[0]
    while step is not None and step.type == "assignment":
        names.append(step.child_by_field_name("left"))
        step = step.child_by_field_name("right")
    plain = all(n.type == "identifier" and not (n.text.startswith(b"__") and n.text.endswith(b"__")) for n in names)
    return names if plain else []


def _fields(node: Any, names: list[Any]) -> Iterator[Field]:
    code = tuple(leaf.text.decode("utf-8", "replace") for leaf in _leaves(node))
    before = node.prev_named_sibling
    first = node
    while before is not None and (before.type in _COMMENTS or _belongs_to_next_field(before)):
        if before.type not in _COMMENTS:
            first, code = before, (*(leaf.text.decode("utf-8", "replace") for leaf in _leaves(before)), *code)
        before = before.prev_named_sibling
    for name in names:
        yield Field(name.text.decode("utf-8", "replace"), first.start_point[0] + 1, node.end_point[0] + 1, code)


def _belongs_to_next_field(node: Any) -> bool:
    """Rust's ``#[serde(rename = "t")]`` stands before the field it is about."""
    if node.type != "attribute_item" or node.parent.type not in ("field_declaration_list", "enum_variant_list"):
        return False
    after = node.next_named_sibling
    while after is not None and (after.type == "attribute_item" or after.type in _COMMENTS):
        after = after.next_named_sibling
    return after is not None and bool(_declared(after))


def _is_docstring(node: Any) -> bool:
    return node.type == "expression_statement" and node.named_child_count == 1 and node.named_children[0].type == "string"


def _nested(node: Any) -> Iterator[Any]:
    stack = list(node.children)
    while stack:
        inner = stack.pop()
        yield inner
        stack.extend(inner.children)


def _leaves(node: Any) -> Iterator[Any]:
    stack = [node]
    while stack:
        inner = stack.pop()
        if inner.type in _COMMENTS:
            continue
        if inner.child_count and "string" not in inner.type:
            stack.extend(reversed(inner.children))
        elif inner.text not in (b",", b";"):
            yield inner


@dataclass(frozen=True)
class ChangedField:
    name: str
    change: str  # ``added``, ``removed``, ``changed`` or ``moved``


def changed_fields(before: list[Field], after: list[Field], lost: set[str], gained: set[str]) -> list[ChangedField]:
    """What became of the fields on changed lines (*lost*: of the old side, *gained*: of the new one). One whose code and
    place among the others are what they were changed in a comment alone, and is left out."""
    was, now = _by_name(before), _by_name(after)
    order_before, order_after = [n for n in was if n in now], [n for n in now if n in was]
    out = []
    for name in dict.fromkeys(n for n in (*was, *now) if n in lost | gained):
        if name not in now:
            out.append(ChangedField(name, "removed"))
        elif name not in was:
            out.append(ChangedField(name, "added"))
        elif was[name] != now[name]:
            out.append(ChangedField(name, "changed"))
        elif order_before != order_after:
            out.append(ChangedField(name, "moved"))
    return out


def _by_name(fields: list[Field]) -> dict[str, list[tuple[str, ...]]]:
    out: dict[str, list[tuple[str, ...]]] = {}
    for f in fields:
        out.setdefault(f.name, []).append(f.code)
    return out
