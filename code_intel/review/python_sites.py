"""Resolve a review graph edge to a concrete Python call without executing repository code."""

from __future__ import annotations

import ast
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from pipeline.source import parse_python

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.snapshot import Snapshot

Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _Definitions:
    lines: list[int]
    items: list[tuple[int, Function]]

    def bounds(self, first: int, last: int) -> tuple[int, int]:
        return bisect_left(self.lines, first), bisect_right(self.lines, last)

    def nearest(self, first: int, last: int, at: int) -> Function:
        lo, hi = self.bounds(first, last)
        if lo == hi:
            lo, hi = 0, len(self.items)
        ahead = bisect_left(self.lines, at, lo, hi)
        choices = [self.items[ahead]] if ahead < hi else []
        if ahead > lo:
            # The previous line may hold more than one definition. Keep ast.walk's tie order.
            behind = bisect_left(self.lines, self.lines[ahead - 1], lo, ahead)
            choices.append(self.items[behind])
        return min(choices, key=lambda pair: (abs(pair[1].lineno - at), pair[0]))[1]


@dataclass
class Source:
    tree: ast.Module
    parent: dict[ast.AST, ast.AST]

    @cached_property
    def definitions(self) -> dict[str, _Definitions]:
        by_name: dict[str, list[tuple[int, Function]]] = defaultdict(list)
        for order, node in enumerate(self.parent):
            if isinstance(node, Function):
                by_name[node.name].append((order, node))
        for group in by_name.values():
            group.sort(key=lambda item: item[1].lineno)
        return {name: _Definitions([node.lineno for _, node in group], group) for name, group in by_name.items()}

    def function(self, node: Node) -> Function | None:
        if (named := self.definitions.get(node.name)) is None:
            return None
        lo, hi = named.bounds(node.start_line or 0, node.end_line or node.start_line or 0)
        return named.items[lo][1] if hi == lo + 1 else None

    def nearest_function(self, node: Node, first: int, last: int) -> Function | None:
        """Prefer the named definition inside the graph span, then the nearest one in the file."""
        if (named := self.definitions.get(node.name)) is None:
            return None
        return named.nearest(first, last, node.start_line or first)

    def function_on_line(self, node: Node) -> Function | None:
        at = node.start_line or 0
        if (named := self.definitions.get(node.name)) is None:
            return None
        lo, hi = named.bounds(at, at)
        return named.items[hi - 1][1] if lo < hi else None

    @cached_property
    def imports(self) -> dict[str, str]:
        return absolute_imports(self.parent)

    @cached_property
    def by_line(self) -> dict[int, list[ast.Call]]:
        calls: dict[int, list[ast.Call]] = {}
        for node in self.parent:
            if isinstance(node, ast.Call):
                calls.setdefault(node.lineno, []).append(node)
        return calls

    def calls(self, line: int, name: str) -> list[ast.Call]:
        return [
            call
            for call in self.by_line.get(line, ())
            if (isinstance(call.func, ast.Name) and call.func.id == name)
            or (isinstance(call.func, ast.Attribute) and call.func.attr == name)
        ]


class Sources:
    """One syntax tree per Python file, owned by the checks of one review side."""

    def __init__(self, head: Snapshot):
        self.head = head
        self.cache: dict[str, Source | None] = {}

    def get(self, path: str, *, python: bool = False) -> Source | None:
        if not python and not self.head.is_python(path):
            return None
        if path not in self.cache:
            self.cache[path] = self._parse(path)
        return self.cache[path]

    def _parse(self, path: str) -> Source | None:
        try:
            tree = parse_python("\n".join(self.head.lines(path)))
        except (SyntaxError, ValueError, RecursionError):
            return None
        return Source(tree, {child: n for n in ast.walk(tree) for child in ast.iter_child_nodes(n)})


def absolute_imports(nodes: Iterable[ast.AST]) -> dict[str, str]:
    """Local names bound by absolute imports, in the order ast.walk reads them."""
    found: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            found.update({alias.asname: alias.name for alias in node.names if alias.asname})
            found.update({alias.name.split(".")[0]: alias.name.split(".")[0] for alias in node.names if not alias.asname})
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.update({alias.asname or alias.name: f"{node.module}.{alias.name}" for alias in node.names})
    return found
