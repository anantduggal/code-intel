"""Source evidence for callers broken by adding a field or variant."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from code_intel.review.call_fits import leaf_at
from pipeline.languages.rust_fields import initializers

if TYPE_CHECKING:
    from tree_sitter import Node, Tree


def syntax_at(tree: Tree, rows: list[bytes], line: int, column: int, kind: str) -> Node | None:
    """Find the syntax node of this kind whose first token is at the exact place."""
    leaf = leaf_at(tree, rows, line, column)
    if leaf is None:
        return None
    node = leaf
    while node.parent is not None and node.parent.start_point == leaf.start_point:
        node = node.parent
        if node.type == kind:
            return node if not node.has_error else None
    return None


def missing_rust_fields(literal: Node, added: Collection[str]) -> list[str]:
    body = literal.child_by_field_name("body")
    if body is None or any(part.type == "base_field_initializer" for part in body.named_children):
        return []
    given = {(name.text or b"").decode(errors="replace").removeprefix("r#") for name, _ in initializers(literal)}
    return [name for name in added if name.removeprefix("r#") not in given]


def go_struct_arity(tree: Tree, line: int, name: str) -> int | None:
    """Each slot in the old Go struct, including embedded, blank and grouped fields."""
    definition = _definition(tree, line, name, ("type_spec", "type_alias"))
    shape = definition.child_by_field_name("type") if definition is not None else None
    if shape is None or shape.type != "struct_type" or shape.has_error:
        return None
    return sum(
        max(1, len(decl.children_by_field_name("name")))
        for body in shape.named_children
        if body.type == "field_declaration_list"
        for decl in body.named_children
        if decl.type == "field_declaration"
    )


def rust_variants(tree: Tree, line: int, name: str) -> list[str] | None:
    """The direct Rust enum variants. Fields inside a variant belong to its payload."""
    definition = _definition(tree, line, name, ("enum_item",))
    body = definition.child_by_field_name("body") if definition is not None else None
    if body is None or body.has_error:
        return None
    return [
        (at.text or b"").decode("utf-8", "replace")
        for variant in body.named_children
        if variant.type == "enum_variant" and (at := variant.child_by_field_name("name")) is not None
    ]


def _definition(tree: Tree, line: int, name: str, kinds: tuple[str, ...]) -> Node | None:
    wanted = name.encode()
    todo = [tree.root_node]
    found = None
    while todo:
        node = todo.pop()
        if not node.start_point[0] < line <= node.end_point[0] + 1:
            continue
        if node.type in kinds and node.start_point[0] + 1 == line:
            named = node.child_by_field_name("name")
            if named is not None and named.text == wanted:
                if found is not None:
                    return None
                found = node
        todo.extend(node.named_children)
    return found
