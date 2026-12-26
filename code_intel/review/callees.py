"""Follow calls from a changed symbol and cite one concrete behavior in each reachable definition."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from textwrap import dedent

from code_intel.advanced.resolve import edge_line
from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review.checks import Context, Index, qual_of
from code_intel.review.contract_changes import own_nodes
from pipeline.languages.of_file import is_python
from pipeline.source import parse_python

MAX_DEPTH = 3


@dataclass(frozen=True)
class Behavior:
    """A line in the callee itself. An operation is a reading cue, never a defect verdict."""

    line: int
    action: str
    code: str
    priority: int


@dataclass(frozen=True)
class Route:
    """One shortest forward call path, with the source line of every hop."""

    calls: tuple[tuple[str, int | None], ...]
    target: str
    behavior: Behavior | None
    definition_in_diff: bool

    def describe(self, path: str) -> str:
        """Show the calling symbols in order and the line supporting the behavior label."""
        steps = [f"{qual_of(sid)}:{line}" if line else qual_of(sid) for sid, line in self.calls]
        chain = " → ".join([*steps, self.target])
        if self.behavior is None:
            return chain
        b = self.behavior
        return f"{chain} — {path}:{b.line} {b.action}: {b.code}"


def _return_value(value: ast.expr | None) -> tuple[int, str]:
    if value is None or (isinstance(value, ast.Constant) and value.value is None):
        return 1, "returns None"
    if isinstance(value, ast.Constant) and value.value is False:
        return 1, "returns False"
    return 4, "returns a value"


def _action(node: ast.AST) -> tuple[int, str] | None:
    if isinstance(node, ast.Raise):
        return 0, "raises"
    if isinstance(node, ast.Return):
        return _return_value(node.value)
    if isinstance(node, ast.Await | ast.AsyncFor | ast.AsyncWith):
        return 1, "waits asynchronously (possible I/O)"
    if isinstance(node, ast.With):
        return 2, "enters a context (possible I/O)"
    if isinstance(node, ast.Attribute | ast.Subscript) and isinstance(node.ctx, ast.Store):
        return 1, "writes an attribute or item"
    if isinstance(node, ast.Call):
        return 5, "calls"
    return None


def _definition(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    return next((f for f in tree.body if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef) and f.name == name), None)


def _behavior(ctx: Context, node: Node) -> Behavior | None:
    if not node.start_line or not node.end_line:
        return None
    if not is_python(node) or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
        return None
    offset = node.start_line - 1
    lines = ctx.head.lines(node.file_path)[offset : node.end_line]
    try:
        tree = parse_python(dedent("\n".join(lines)))
    except (SyntaxError, ValueError, RecursionError):
        return None
    fn = _definition(tree, node.name)
    if fn is None:
        return None
    return _representative(fn, lines, offset, ctx.added_by_file.get(node.file_path, set()))


def _representative(fn: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str], offset: int, changed: set[int]) -> Behavior | None:
    choices = []
    for item in own_nodes(ast.Module(body=fn.body, type_ignores=[])):
        action = _action(item)
        if action is not None and isinstance(item, ast.stmt | ast.expr):
            priority, what = action
            choices.append(Behavior(offset + item.lineno, what, lines[item.lineno - 1].strip()[:160], priority))
    return min(choices, key=lambda b: (b.line not in changed, b.priority, b.line), default=None)


def _targets(ix: Index, sid: str) -> Iterator[tuple[str, int | None]]:
    for edge in ix.outgoing.get(sid, ()):
        node = ix.symbols.get(edge.target_id)
        if edge.type == EdgeType.CALLS and node and not ix.is_test(node):
            yield node.id, edge_line(edge.metadata)


_Path = tuple[tuple[str, int | None], ...]


def _advance(ix: Index, frontier: dict[str, _Path], seen: set[str]) -> dict[str, _Path]:
    following = {}
    for src, prefix in frontier.items():
        for dst, line in sorted(_targets(ix, src), key=lambda pair: (pair[1] or 0, pair[0])):
            if dst not in seen:
                seen.add(dst)
                following[dst] = (*prefix, (src, line))
    return following


class Callees:
    """Share behavior analysis across changed roots for one review, including overlapping subgraphs."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self._behaviors: dict[str, Behavior | None] = {}

    def routes(self, sid: str) -> Iterator[tuple[Node, Route]]:
        """Traverse local wrappers too, and emit a third hop only when it reaches another file."""
        ix = self.ctx.hix
        seen = {sid}
        frontier: dict[str, _Path] = {sid: ()}
        for depth in range(1, MAX_DEPTH + 1):
            following = _advance(ix, frontier, seen)
            for dst, calls in following.items():
                node = ix.symbols[dst]
                if depth == MAX_DEPTH and node.file_path == ix.file_of(sid):
                    continue
                if dst not in self._behaviors:
                    self._behaviors[dst] = _behavior(self.ctx, node)
                visible = self.ctx.in_diff(node.file_path, node.start_line)
                yield node, Route(calls, qual_of(dst), self._behaviors[dst], visible)
            frontier = following
