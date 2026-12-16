"""Locate a tool's claim in the original source, independently of graph coverage."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import tree_sitter_go
import tree_sitter_java
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

_GRAMMARS = {
    ".go": tree_sitter_go.language,
    ".java": tree_sitter_java.language,
    ".ts": tree_sitter_typescript.language_typescript,
    ".tsx": tree_sitter_typescript.language_tsx,
}
_DECLARATIONS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "method_definition",
        "method_declaration",
        "class_declaration",
        "abstract_class_declaration",
        "variable_declarator",
    }
)
_STRINGS = frozenset({"string", "string_literal", "interpreted_string_literal", "raw_string_literal", "template_string"})
_CONFIG = {".json", ".yaml", ".yml", ".toml", ".xml", ".properties", ".html"}


@dataclass(frozen=True, order=True)
class Claim:
    """A tool-reported identifier and one-based line relative to the repository."""

    file: str
    line: int
    name: str


@dataclass(frozen=True)
class Definition:
    """Byte offsets include modifiers, decorators and export syntax."""

    key: Claim
    start: int
    end: int
    public: bool


@cache
def _language(suffix: str) -> Language:
    return Language(_GRAMMARS[suffix]())


def _walk(root: Node):
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.named_children))


def _span(node: Node) -> tuple[int, int] | None:
    parent = node.parent
    if node.type == "variable_declarator":
        if parent is None or sum(c.type == node.type for c in parent.named_children) != 1:
            return None  # Removing the statement would silently delete siblings.
        node = parent
        parent = node.parent
    if parent is not None and parent.type == "export_statement":
        node = parent
    start = node.start_byte
    previous = node.prev_named_sibling
    while previous and previous.type == "decorator":
        start = previous.start_byte
        previous = previous.prev_named_sibling
    return start, node.end_byte


def _public(node: Node, suffix: str, name: str) -> bool:
    if suffix == ".go":
        return name[0].isupper()
    if suffix == ".java":
        return any(
            child.type in {"public", "protected"} for group in node.children if group.type == "modifiers" for child in group.children
        )
    parent = node.parent
    if node.type == "variable_declarator" and parent:
        parent = parent.parent
    return parent is not None and parent.type == "export_statement"


def definitions(file: str, source: bytes) -> list[Definition]:
    """Index only independently removable declarations with an unambiguous name."""
    suffix = Path(file).suffix
    if suffix not in _GRAMMARS:
        return []
    root = Parser(_language(suffix)).parse(source).root_node
    result = []
    for node in _walk(root):
        if node.type not in _DECLARATIONS or node.has_error:
            continue
        ident = node.child_by_field_name("name")
        if ident is None or ident.type in {"object_pattern", "array_pattern"}:
            continue
        span = _span(node)
        if span is not None:
            name = source[ident.start_byte : ident.end_byte].decode()
            key = Claim(file, ident.start_point.row + 1, name)
            result.append(Definition(key, *span, _public(node, suffix, name)))
    return result


def locate(claim: Claim, source: bytes) -> Definition | None:
    """Allow a reported line on a decorator, never a different overload or a guessed neighbour."""
    matches = []
    for item in definitions(claim.file, source):
        if item.key.name != claim.name:
            continue
        first = source.count(b"\n", 0, item.start) + 1
        if first <= claim.line <= item.key.line:
            matches.append(item)
    return matches[0] if len(matches) == 1 else None


def mentions(path: Path, name: str) -> bool:
    """Detect possible dynamic lookup in string literals or configuration, ignoring source comments."""
    if path.suffix not in _GRAMMARS and path.suffix not in _CONFIG:
        return False
    pattern = re.compile(rb"(?<![\w$])" + re.escape(name.encode()) + rb"(?![\w$])")
    source = path.read_bytes()
    if path.suffix in _CONFIG:
        return bool(pattern.search(source))
    if name.encode() not in source:
        return False
    root = Parser(_language(path.suffix)).parse(source).root_node
    return any(node.type in _STRINGS and pattern.search(source, node.start_byte, node.end_byte) for node in _walk(root))
