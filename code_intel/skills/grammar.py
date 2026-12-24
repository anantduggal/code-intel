"""What stands at a place of a file, by the grammar that the build reads the file with: text or code, and a member or a bare name."""

from __future__ import annotations

import re
from collections.abc import Iterator
from enum import Enum
from typing import TYPE_CHECKING

from code_intel.mcp.code import _tree
from pipeline.ts_file_walker import _TS_EXTENSIONS

if TYPE_CHECKING:
    from tree_sitter import Node

#: Languages in which a method is only reached through what it belongs to, so a bare name is never one: Go (specification,
#: Selectors), Rust (reference, Method call expressions and Paths), JavaScript and TypeScript (ECMA-262, Property Accessors). In Java,
#: Kotlin or C++ a method calls one of its own class by the bare name.
_THROUGH_ITS_OWNER = frozenset({".go", ".rs", *_TS_EXTENSIONS})
#: How the grammars of these languages name a member: ``x.f``, ``x.#f``, a key ``f:``, and ``{ f } = x``.
_MEMBER = frozenset({"field_identifier", "property_identifier", "private_property_identifier", "shorthand_property_identifier_pattern"})
_CODE_IN_TEXT = ("interpolat", "substitution")  # code between the braces in a string, by the names of the grammars


class Stands(Enum):
    TEXT = "text"  # in a string or a comment, also one that began lines above
    ALONE = "alone"  # a bare name, where the language reaches a method only through what it belongs to
    CODE = "code"  # anything else, and what the grammar cannot tell


def stands_at(source: bytes, extension: str, line: int, column: int, name: str) -> Stands:
    """``line`` counts from 1, ``column`` in bytes from 0."""
    tree = _tree(source, extension)
    if tree is None:
        return Stands.CODE
    word = name.encode()
    node = tree.descendant_for_point_range((line - 1, column), (line - 1, column + len(word)))
    around = node
    while around is not None:
        if around.type == "ERROR":
            return Stands.CODE
        if any(word in around.type for word in _CODE_IN_TEXT):
            break
        if "string" in around.type or "comment" in around.type or around.type == "jsx_text":
            return Stands.TEXT
        around = around.parent
    if node is None or extension not in _THROUGH_ITS_OWNER or node.type in _MEMBER or _is_behind(source, node):
        return Stands.CODE
    return Stands.ALONE


def under_a_decorator(source: bytes, extension: str) -> Iterator[tuple[str, int, str, int]]:
    """TypeScript: each class and each member under a decorator, by its name and the line where it begins without that, with the name and the
    line of the decorator."""
    tree = _tree(source, extension) if extension in _TS_EXTENSIONS and b"@" in source else None
    for at in re.finditer(rb"@(?:[\w$]+\s*\.\s*)*([\w$]+)", source) if tree is not None else ():
        node = tree.descendant_for_byte_range(at.start(), at.start() + 1) if tree is not None else None
        while node is not None and node.type != "decorator":
            node = node.parent
        if node is None or node.start_byte != at.start() or (around := node.parent) is None:  # in a text, or an address
            continue
        beside = [part for part in around.children if part.start_byte > node.start_byte and part.type not in ("decorator", "comment")]
        if not beside:
            continue
        of = beside[0] if around.type == "class_body" else next((part for part in beside if "class" in part.type and part.is_named), around)
        name = of.child_by_field_name("name")
        if name is not None:
            yield (name.text or b"").decode(), beside[0].start_point.row + 1, at[1].decode(), node.start_point.row + 1


def _is_behind(source: bytes, node: Node) -> bool:
    """Whether the name stands behind a dot or a path. In a macro of Rust the grammar has only words, so the text decides."""
    end = node.start_byte
    while source[end - 1 : end].isspace():
        end -= 1
    return source.endswith((b".", b"::"), 0, end)
