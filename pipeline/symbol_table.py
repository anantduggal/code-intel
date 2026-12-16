"""Symbol table mapping qualified names to code graph nodes."""

from __future__ import annotations

from code_intel.models import Node


class SymbolTable:
    """Maps qualified_name -> Node for cross-phase symbol resolution.

    Enforces one-node-per-definition-site via dict overwrite semantics.
    """

    def __init__(self) -> None:
        self._symbols: dict[str, Node] = {}
        self._by_name: dict[str, list[Node]] = {}

    def add(self, node: Node) -> None:
        """Register a node by its qualified_name. Last-write-wins.

        Also updates the _by_name reverse index for O(1) bare-name lookups.
        """
        if node.qualified_name is None:
            return
        self._symbols[node.qualified_name] = node
        bare = node.qualified_name.rsplit(":", 1)[-1] if ":" in node.qualified_name else node.qualified_name
        self._by_name.setdefault(bare, []).append(node)

    def get(self, qualified_name: str) -> Node | None:
        """Look up a node by qualified name."""
        return self._symbols.get(qualified_name)

    def get_by_name(self, name: str) -> list[Node]:
        """Look up nodes by bare name (part after last colon in qualified_name).

        Returns all nodes whose bare name matches. O(1) via _by_name index.
        """
        return self._by_name.get(name, [])

    def __len__(self) -> int:
        return len(self._symbols)

    def __contains__(self, qualified_name: str) -> bool:
        return qualified_name in self._symbols

    def merge(self, other: SymbolTable) -> None:
        """Add another table's symbols (one language's, into the build's shared table).

        An empty table takes the other's indexes as they are, so the first language's table is used exactly as
        built (bare-name entries of overwritten definitions included). A non-empty table adds the other's current
        symbols, last write winning.
        """
        if not self._symbols and not self._by_name:
            self._symbols = other._symbols
            self._by_name = other._by_name
            return
        for _qname, node in other.items():
            self.add(node)

    def items(self) -> list[tuple[str, Node]]:
        """Return all (qualified_name, Node) pairs."""
        return list(self._symbols.items())

    def remove_for_files(self, file_paths: set[str]) -> int:
        """Remove all symbols whose node's file_path is in file_paths. Returns count removed."""
        to_remove = [qname for qname, node in self._symbols.items() if node.file_path in file_paths]
        for qname in to_remove:
            node = self._symbols.pop(qname)
            # Clean up _by_name reverse index
            bare = qname.rsplit(":", 1)[-1] if ":" in qname else qname
            if bare in self._by_name:
                entries = self._by_name[bare]
                entries[:] = [n for n in entries if n is not node]
                if not entries:
                    del self._by_name[bare]
        return len(to_remove)
