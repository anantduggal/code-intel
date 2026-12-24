"""Stable names for repeated declarations in one source file."""

from collections import Counter


def by_turn(path: str, taken: set[str], turns: Counter[str], first: int) -> str:
    """Number a repeated name in declaration order, skipping names already in use."""
    turns[path] = max(turns[path] + 1, first)
    while f"{path}#{turns[path]}" in taken:
        turns[path] += 1
    return f"{path}#{turns[path]}"


class DefinitionIds:
    """Allocate a node ID and its corresponding name once per declaration, in file order."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.taken: set[str] = set()
        self.turns: Counter[str] = Counter()

    def __len__(self) -> int:
        return len(self.taken)

    def add(self, symbol: str, kind: str, qualified: str | None = None) -> tuple[str, str]:
        key = f"{kind}:{symbol}"
        unique = by_turn(key, self.taken, self.turns, 2) if key in self.taken else key
        self.taken.add(unique)
        suffix = unique[len(key) :]
        name = symbol if qualified is None else qualified
        return f"{self.path}:{symbol}{suffix}:{kind}", name + suffix
