"""Symbol table mapping qualified names to code graph nodes."""

from __future__ import annotations

from collections.abc import Iterable

from code_intel.models import Node, is_listed
from code_intel.profiling import count_work


class SymbolTable:
    """Maps qualified_name -> Node for cross-phase symbol resolution.

    Several definitions can have one qualified name. In a file the last one has it. Of two files, ``cart.py`` and
    ``cart/__init__.py``, the one whose path sorts last has it: a package is found before a module of its name. The others
    are kept, for when that one goes.
    """

    def __init__(self) -> None:
        self._symbols: dict[str, Node] = {}
        self._by_name: dict[str, list[Node]] = {}
        self._by_file: dict[str, list[str]] = {}

    @classmethod
    def of(cls, nodes: Iterable[Node]) -> SymbolTable:
        """The table of a stored graph as the build had it: every symbol that has a qualified name, in the order of the files and their
        lines, without those that are there for one question only: no stage registers them."""
        table = cls()
        for node in sorted(
            (n for n in nodes if n.qualified_name is not None and is_listed(n)), key=lambda n: (n.file_path, n.start_line or 0, n.id)
        ):
            table.add(node)
        return table

    def add(self, node: Node) -> None:
        """Register a node by its qualified_name.

        Also updates the _by_name reverse index for O(1) bare-name lookups.
        """
        if node.qualified_name is None:
            return
        self._choose(node)
        self._by_file.setdefault(node.file_path, []).append(node.qualified_name)
        bare = node.qualified_name.rsplit(":", 1)[-1]
        self._by_name.setdefault(bare, []).append(node)

    def _choose(self, node: Node) -> None:
        have = self._symbols.get(node.qualified_name or "")
        if have is None or node.file_path >= have.file_path:
            self._symbols[node.qualified_name or ""] = node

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
        """Add every definition of another table (one language's, into the build's shared table; what an update read again).
        An empty table takes the other's indexes as they are."""
        if not self._symbols and not self._by_name:
            self._symbols = other._symbols
            self._by_name = other._by_name
            self._by_file = other._by_file
            return
        for node in other.definitions():
            self.add(node)

    def definitions(self) -> list[Node]:
        """Every definition, also one whose qualified name another file's definition has."""
        return [node for nodes in self._by_name.values() for node in nodes]

    def items(self) -> list[tuple[str, Node]]:
        """Each qualified name with the definition that has it."""
        return list(self._symbols.items())

    def remove_for_files(self, file_paths: set[str]) -> int:
        """Remove every symbol of the files; a name that another file defines too is then that one's. Returns the count of
        names the files had."""
        gone: dict[str, set[str]] = {}  # bare name -> the qualified names that lose a definition
        checked = removed = 0
        for path in file_paths:
            names = self._by_file.pop(path, ())
            checked += len(names)
            for name in names:
                gone.setdefault(name.rsplit(":", 1)[-1], set()).add(name)
                node = self._symbols.get(name)
                if node is not None and node.file_path == path:
                    del self._symbols[name]
                    removed += 1
        count_work("qualified_names_checked", checked)
        self._prune_names(gone, file_paths)
        return removed

    def _prune_names(self, gone: dict[str, set[str]], file_paths: set[str]) -> None:
        checked = 0
        for bare, names in gone.items():
            entries = self._by_name.get(bare, [])
            checked += len(entries)
            entries[:] = [node for node in entries if node.file_path not in file_paths]
            for node in entries:
                if node.qualified_name in names:
                    self._choose(node)
            if not entries:
                self._by_name.pop(bare, None)
        count_work("bare_name_entries_checked", checked)
