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
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import PyIndex, py_index

TIER = "unwrap"
_CALLABLE = frozenset({NodeKind.FUNCTION, NodeKind.METHOD})


def link_wrapped_calls(graph: KnowledgeGraph, ctx: FrameworkCtx) -> int:
    """Replace every unwrap CALLS edge with those the current code gives; return how many."""
    graph.remove_edges([e for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER])
    idx, added = py_index(ctx), 0
    for fp in ctx.files("python"):
        noted = idx.web(fp, "unwraps")
        for edge in _edges(ctx, idx, fp, noted) if "calls" in noted else ():
            graph.add_edge(edge)
            added += 1
    return added


def _edges(ctx: FrameworkCtx, idx: PyIndex, fp: str, noted: dict[str, list[Any]]) -> Iterator[Edge]:
    """One file's calls past decorators, each tied to the function or method that makes it."""
    bound: dict[str, tuple[Node, str]] = {}  # module-level ``name = _unwrap(X)`` / ``name = X.__wrapped__``
    for name, helper, function in noted.get("names", ()):
        reached = _reached(idx, fp, helper, function)
        if reached is not None:
            bound[name] = reached
    seen: set[tuple[str, str]] = set()
    for helper, function, caller, line in noted["calls"]:
        found = _reached(idx, fp, helper, function) or bound.get(helper)
        owner = ctx.symbol(fp, caller) if found is not None else None
        if found is None or owner is None or (owner.id, found[0].id) in seen:
            continue
        seen.add((owner.id, found[0].id))
        yield _edge(owner.id, found[0].id, line, found[1])


def _reached(idx: PyIndex, fp: str, helper: str, function: str | None) -> tuple[Node, str] | None:
    """(function, how) that ``X.__wrapped__`` (``helper`` "") or ``h(X)`` reaches past its decorators."""
    if function is None or (helper and not _unwraps(idx, fp, helper)):
        return None
    target = idx.resolve(fp, function)
    return (target, helper or "__wrapped__") if target is not None and target.kind in _CALLABLE else None


def _unwraps(idx: PyIndex, fp: str, helper: str) -> bool:
    """Whether a called name unwraps its argument: by name, or by a body that reads ``__wrapped__``."""
    if "unwrap" in helper.rsplit(".", 1)[-1].lower():
        return True
    node = idx.resolve(fp, helper)
    if node is None or node.kind not in _CALLABLE:
        return False
    return any((node.start_line or 1) <= line <= (node.end_line or line) for line in idx.web(node.file_path, "unwraps").get("lines", ()))


def _edge(caller: str, target: str, line: int, how: str) -> Edge:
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
