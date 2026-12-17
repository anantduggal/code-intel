"""Code that calls a function past its decorators reaches it.

A test often runs a decorated function without its decorators: ``checkout.__wrapped__(cart)``, the attribute
``functools.wraps`` sets, or a helper that follows it (``_unwrap(checkout)(cart)``, ``inspect.unwrap(checkout)``).
The call tracer sees a call to an attribute or to the helper, never to ``checkout``, so a route handler or view a
test covers this way showed no caller and no test. This step adds a CALLS edge (``resolution_tier`` ``"unwrap"``)
from the calling function to the function reached:

- ``X.__wrapped__``, called or passed on;
- ``h(X)``, where ``h`` is ``inspect.unwrap``, a helper whose name says unwrap (``_unwrap``, ``unwrap_view``), or a
  function of the repository whose body reads ``__wrapped__``;
- a module-level name bound to either (``raw_refund = _unwrap(refund)``) and called in a function of that file.

``X`` is a name or dotted path (``views.OrderView.get``) the Python index resolves to a function or method of the
repository; anything else (a parameter, inside the helper itself) adds nothing. Every build replaces these edges.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.frameworks import pyast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import PyIndex, py_index

TIER = "unwrap"
_CALLABLE = frozenset({NodeKind.FUNCTION, NodeKind.METHOD})


def link_wrapped_calls(graph: KnowledgeGraph, ctx: FrameworkCtx) -> int:
    """Replace every unwrap CALLS edge with those the current code gives; return how many."""
    graph.remove_edges([e for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER])
    idx, helpers, added = py_index(ctx), _Helpers(ctx), 0
    for fp in ctx.files("python", scan_only=False):
        src = ctx.source(fp) or b""
        if (b"__wrapped__" in src or b"unwrap" in src) and idx.tree(fp) is not None:
            for edge in _File(ctx, idx, helpers, fp).edges():
                graph.add_edge(edge)
                added += 1
    return added


class _Helpers:
    """Which called names unwrap their argument: by name, or by a body that reads ``__wrapped__``."""

    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._reads: dict[str, bool] = {}

    def unwraps(self, idx: PyIndex, fp: str, func: str | None) -> bool:
        if func is None:
            return False
        if "unwrap" in func.rsplit(".", 1)[-1].lower():
            return True
        node = idx.resolve(fp, func)
        return node is not None and node.kind in _CALLABLE and self._reads_wrapped(node)

    def _reads_wrapped(self, node: Node) -> bool:
        if node.id not in self._reads:
            lines = (self.ctx.source(node.file_path) or b"").splitlines()[node.start_line - 1 : node.end_line]
            self._reads[node.id] = any(b"__wrapped__" in line for line in lines)
        return self._reads[node.id]


class _File:
    """One file's calls past decorators, each tied to the function or method that makes it."""

    def __init__(self, ctx: FrameworkCtx, idx: PyIndex, helpers: _Helpers, fp: str) -> None:
        self.ctx, self.idx, self.helpers, self.fp = ctx, idx, helpers, fp
        self.root = idx.tree(fp)
        self.defs = [d for d in pyast.iter_definitions(self.root) if d.kind == "function"]

    def edges(self) -> Iterator[Edge]:
        aliases = self._aliases()
        seen: set[tuple[str, str]] = set()
        for node in pyast.walk(self.root, frozenset({"call", "attribute"})):
            found = self._reached(node) or self._alias_call(node, aliases)
            owner = self._owner(node) if found is not None else None
            if found is None or owner is None or (owner.id, found[0].id) in seen:
                continue
            seen.add((owner.id, found[0].id))
            yield _edge(owner.id, found[0].id, node, found[1])

    def _reached(self, node: Any) -> tuple[Node, str] | None:
        """(function, how) that ``X.__wrapped__`` or ``h(X)`` reaches past its decorators."""
        if node.type == "attribute":
            if pyast.txt(node.child_by_field_name("attribute")) != "__wrapped__":
                return None
            target = self._function(node.child_by_field_name("object"))
            return (target, "__wrapped__") if target is not None else None
        call = pyast.as_call(node)
        if call is None or not call.args or not self.helpers.unwraps(self.idx, self.fp, call.func):
            return None
        target = self._function(call.args[0])
        return (target, call.func or "") if target is not None else None

    def _alias_call(self, node: Any, aliases: dict[str, tuple[Node, str]]) -> tuple[Node, str] | None:
        """A call of a module-level name bound to a function past its decorators."""
        call = pyast.as_call(node)
        return aliases.get(call.func or "") if call is not None and call.func and "." not in call.func else None

    def _aliases(self) -> dict[str, tuple[Node, str]]:
        """Module-level ``name = _unwrap(X)`` / ``name = X.__wrapped__``: name -> (X, how)."""
        out = {}
        for stmt in self.root.children:
            assign = next((c for c in stmt.named_children if c.type == "assignment"), None) if stmt.type == "expression_statement" else None
            left = assign.child_by_field_name("left") if assign is not None else None
            found = self._reached(assign.child_by_field_name("right")) if left is not None and left.type == "identifier" else None
            if found is not None:
                out[pyast.txt(left)] = found
        return out

    def _function(self, expr: Any) -> Node | None:
        ref = pyast.dotted(expr)
        node = self.idx.resolve(self.fp, ref) if ref else None
        return node if node is not None and node.kind in _CALLABLE else None

    def _owner(self, at: Any) -> Node | None:
        """The innermost function or method the parser indexed that holds *at*; None at module level."""
        scope = pyast.innermost(self.defs, at)
        return self.ctx.symbol(self.fp, scope.local) if scope is not None else None


def _edge(caller: str, target: str, at: Any, how: str) -> Edge:
    line = at.start_point[0] + 1
    return Edge(
        source_id=caller,
        target_id=target,
        type=EdgeType.CALLS,
        confidence=0.9,
        metadata={
            "call_line": line,
            "source_line": line,
            "resolution_tier": TIER,
            "call_type": TIER,
            "is_method": False,
            "arg_count": 0,
            "via": how,
        },
    )
