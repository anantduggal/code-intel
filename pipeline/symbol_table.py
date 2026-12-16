"""Symbol table mapping qualified names to code graph nodes."""

from __future__ import annotations

from code_intel.models import Node
from code_intel.profiling import count_work


class SymbolTable:
    """Maps qualified_name -> Node for cross-phase symbol resolution.

    Enforces one-node-per-definition-site via dict overwrite semantics.
    """

    def __init__(self) -> None:
        self._symbols: dict[str, Node] = {}
        self._by_name: dict[str, list[Node]] = {}
        self._by_file: dict[str, list[str]] = {}

    def __setstate__(self, state: dict[str, object]) -> None:
        self.__dict__.update(state)
        if "_by_file" not in state:
            # Older graphs have no file index. Only currently visible definitions
            # can be removed, even when the bare-name bucket includes overloads.
            self._by_file = {}
            for qualified, node in self._symbols.items():
                self._by_file.setdefault(node.file_path, []).append(qualified)

    def add(self, node: Node) -> None:
        """Register a node by its qualified_name. Last-write-wins.

        Also updates the _by_name reverse index for O(1) bare-name lookups.
        """
        if node.qualified_name is None:
            return
        self._symbols[node.qualified_name] = node
        self._by_file.setdefault(node.file_path, []).append(node.qualified_name)
        bare = node.qualified_name.rsplit(":", 1)[-1]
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
            self._by_file = other._by_file
            return
        for _qname, node in other.items():
            self.add(node)

    def items(self) -> list[tuple[str, Node]]:
        """Return all (qualified_name, Node) pairs."""
        return list(self._symbols.items())

    def remove_for_files(self, file_paths: set[str]) -> int:
        """Remove all symbols whose node's file_path is in file_paths. Returns count removed."""
        removed: dict[str, set[int]] = {}
        checked = 0
        for path in file_paths:
            names = self._by_file.pop(path, ())
            checked += len(names)
            for name in names:
                node = self._symbols.get(name)
                if node is not None and node.file_path == path:
                    del self._symbols[name]
                    removed.setdefault(name.rsplit(":", 1)[-1], set()).add(id(node))

        # Distinct overloads can compare equal. Retain the original identity
        # semantics and order while filtering each affected bucket just once.
        count_work("qualified_names_checked", checked)
        return self._prune_names(removed)

    def _prune_names(self, removed: dict[str, set[int]]) -> int:
        checked = 0
        for bare, identities in removed.items():
            entries = self._by_name[bare]
            checked += len(entries)
            entries[:] = [node for node in entries if id(node) not in identities]
            if not entries:
                del self._by_name[bare]
        count_work("bare_name_entries_checked", checked)
        return sum(map(len, removed.values()))
