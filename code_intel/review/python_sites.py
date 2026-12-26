"""Resolve a review graph edge to a concrete Python call without executing repository code."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from pipeline.source import parse_python

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.snapshot import Snapshot

Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass
class Source:
    tree: ast.Module
    parent: dict[ast.AST, ast.AST]

    def function(self, node: Node) -> Function | None:
        matches = [
            fn
            for fn in self.parent
            if isinstance(fn, Function)
            and fn.name == node.name
            and (node.start_line or 0) <= fn.lineno <= (node.end_line or node.start_line or 0)
        ]
        return matches[0] if len(matches) == 1 else None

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
    """One syntax tree per file used by a check, released with that check."""

    def __init__(self, head: Snapshot):
        self.head = head
        self.cache: dict[str, Source | None] = {}

    def get(self, path: str) -> Source | None:
        if path not in self.cache:
            self.cache[path] = self._parse(path)
        return self.cache[path]

    def _parse(self, path: str) -> Source | None:
        if not self.head.is_python(path):
            return None
        try:
            tree = parse_python("\n".join(self.head.lines(path)))
        except (SyntaxError, ValueError, RecursionError):
            return None
        return Source(tree, {child: n for n in ast.walk(tree) for child in ast.iter_child_nodes(n)})
