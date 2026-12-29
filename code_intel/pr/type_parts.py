"""Source evidence for callers broken by adding a field or variant."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from code_intel.review.call_fits import leaf_at
from pipeline.languages.rust_fields import initializers

if TYPE_CHECKING:
    from tree_sitter import Node, Tree


def literal_at(tree: Tree, rows: list[bytes], line: int, column: int, kind: str) -> Node | None:
    """Find the literal starting at its resolved type, including a qualified name or an alias."""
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
