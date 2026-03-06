"""Symbol table mapping qualified names to code graph nodes."""

from __future__ import annotations

from code_intel.models import Node


class SymbolTable:
    """Maps qualified_name -> Node for cross-phase symbol resolution.

    Enforces one-node-per-definition-site via dict overwrite semantics.
    """

    def __init__(self) -> None:
        self._symbols: dict[str, Node] = {}

    def add(self, node: Node) -> None:
        """Register a node by its qualified_name. Last-write-wins."""
        if node.qualified_name is None:
            return
        self._symbols[node.qualified_name] = node

    def get(self, qualified_name: str) -> Node | None:
        """Look up a node by qualified name."""
        return self._symbols.get(qualified_name)

    def __len__(self) -> int:
        return len(self._symbols)

    def __contains__(self, qualified_name: str) -> bool:
        return qualified_name in self._symbols

    def items(self) -> list[tuple[str, Node]]:
        """Return all (qualified_name, Node) pairs."""
        return list(self._symbols.items())
