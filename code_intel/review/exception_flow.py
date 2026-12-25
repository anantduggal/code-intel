"""New calls inside a try block whose broad handler silently consumes a possible exception."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.contract_changes import own_nodes
from code_intel.review.model import Evidence, Finding
from code_intel.review.python_sites import Function, Source, Sources
from pipeline.languages.of_file import is_python

if TYPE_CHECKING:
    from code_intel.models import Edge, Node
    from code_intel.review.checks import Context


def _owner(src: Source, node: ast.AST) -> Function | None:
    """Stay inside the same executable body. A nested try or context manager may handle the error."""
    while node in src.parent:
        node = src.parent[node]
        if isinstance(node, Function):
            return node
        if isinstance(node, ast.Try | ast.TryStar | ast.With | ast.AsyncWith | ast.Lambda | ast.ClassDef | ast.GeneratorExp):
            return None
    return None


def _raises(src: Source, fn: Function) -> Iterator[tuple[str, int]]:
    for node in own_nodes(fn):
        if isinstance(node, ast.Raise) and node.exc and _owner(src, node) is fn:
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(exc, ast.Name):
                yield exc.id, node.lineno


def _exception_type(src: Source, name: str) -> type | None:
    # A locally defined subclass can be classified by its built-in base without importing it.
    local = [n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    if local:
        bases = local[0].bases
        if len(local) != 1 or len(bases) != 1 or not isinstance(bases[0], ast.Name):
            return None
        name = bases[0].id
    actual = getattr(builtins, name, None)
    return actual if isinstance(actual, type) and issubclass(actual, BaseException) else None


def _catches(handler: ast.ExceptHandler, actual: type | None) -> bool | None:
    """True if a broad handler matches, False for a disjoint type, None for a specific match or uncertainty."""
    typ = handler.type
    if typ is None:
        return True
    types = typ.elts if isinstance(typ, ast.Tuple) else [typ]
    for item in types:
        if not isinstance(item, ast.Name):
            return None
        if item.id == "BaseException":
            return True
        caught = getattr(builtins, item.id, None)
        if actual is None or not isinstance(caught, type):
            return None
        if issubclass(actual, caught):
            return True if item.id == "Exception" else None
    return False


def _handlers(src: Source, call: ast.Call) -> list[ast.ExceptHandler]:
    child: ast.AST = call
    while child in src.parent:
        parent = src.parent[child]
        if isinstance(parent, ast.Try):
            return parent.handlers if child in parent.body and not parent.finalbody else []
        if isinstance(parent, Function | ast.Lambda | ast.GeneratorExp | ast.ClassDef | ast.With | ast.AsyncWith | ast.TryStar):
            break
        child = parent
    return []


def _silent(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Return):
        return stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
    return isinstance(stmt, ast.Pass)


@dataclass(frozen=True)
class _Raise:
    name: str
    path: str
    line: int
    kind: type | None
    via: int | None = None


def _body(src: Source, call: ast.Call, target: Node, sources: Sources) -> tuple[Source, Function] | None:
    other = sources.get(target.file_path)
    fn = other.function(target) if other else None
    if not other or not fn or (isinstance(fn, ast.AsyncFunctionDef) and not isinstance(src.parent[call], ast.Await)):
        return None
    if fn.decorator_list or any(isinstance(n, ast.Yield | ast.YieldFrom) for n in own_nodes(fn)):
        return None
    return other, fn


def _propagated(ctx: Context, src: Source, call: ast.Call, target: Node, sources: Sources) -> Iterator[_Raise]:
    """An explicit raise in the callee, or one more call through an unguarded wrapper."""
    body = _body(src, call, target, sources)
    if not body:
        return
    other, fn = body
    for name, line in _raises(other, fn):
        yield _Raise(name, target.file_path, line, _exception_type(other, name))
    for _, leaf, via in _callees(ctx, target):
        for inner in other.calls(via, leaf.name):
            if _owner(other, inner) is not fn:
                continue
            nested = _body(other, inner, leaf, sources)
            if nested:
                for name, line in _raises(*nested):
                    yield _Raise(name, leaf.file_path, line, _exception_type(nested[0], name), via)


def _risks(ctx: Context, src: Source, call: ast.Call, target: Node, sources: Sources) -> Iterator[tuple[_Raise, ast.ExceptHandler]]:
    handlers = _handlers(src, call)
    if not any(all(_silent(stmt) for stmt in h.body) for h in handlers):
        return
    for raised in _propagated(ctx, src, call, target, sources):
        for handler in handlers:
            match = _catches(handler, raised.kind)
            if match and all(_silent(stmt) for stmt in handler.body):
                yield raised, handler
            if match is not False:
                break


def _callees(ctx: Context, caller: Node) -> Iterator[tuple[Edge, Node, int]]:
    for edge in ctx.hix.outgoing.get(caller.id, ()):
        if edge.type != EdgeType.CALLS or edge.target_id == caller.id:
            continue
        target = ctx.hix.symbols.get(edge.target_id)
        line = (edge.metadata or {}).get("call_line")
        if line and target and target.kind in (NodeKind.FUNCTION, NodeKind.METHOD):
            yield edge, target, line


@dataclass(frozen=True)
class _Call:
    caller: Node
    target: Node
    source: Source
    expr: ast.Call
    confidence: float


def _new_calls(ctx: Context, caller: Node, sources: Sources) -> Iterator[_Call]:
    old = {e.target_id for e in ctx.bix.outgoing.get(caller.id, ()) if e.type == EdgeType.CALLS}
    for edge, target, line in _callees(ctx, caller):
        if target.id in old or not ctx.in_diff(caller.file_path, line):
            continue
        src = sources.get(caller.file_path)
        if src:
            for call in src.calls(line, target.name):
                yield _Call(caller, target, src, call, edge.confidence)


def _finding(ctx: Context, call: _Call, raised: _Raise, handler: ast.ExceptHandler) -> Finding:
    path, line = call.caller.file_path, call.expr.lineno
    name = raised.name
    sites = [(path, line, "new call inside try", "CALLS")]
    if raised.via:
        sites.append((call.target.file_path, raised.via, "unguarded call", "CALLS"))
    sites.append((raised.path, raised.line, f"can raise {name}", "raise"))
    sites.append((path, handler.lineno, "broad handler with no signal", "except"))
    evidence = [Evidence(p, n, note, ctx.head.line(p, n).strip(), fact=kind, in_diff=ctx.in_diff(p, n)) for p, n, note, kind in sites]
    return Finding(
        rule="swallowed-exception",
        severity="warning",
        confidence=call.confidence,
        title=f"The new call to {call.target.name} can fail silently with {name}",
        message=f"{call.target.name} can raise {name}. The broad handler at {path}:{handler.lineno} consumes it without reporting it.",
        path=path,
        line=line,
        symbol=call.caller.id,
        evidence=evidence,
        suggestion="Catch only expected failures or propagate the unexpected exception.",
        tags=["cross-file"] if any(e.path != path for e in evidence) else [],
    )


def check_exception_flow(ctx: Context) -> list[Finding]:
    """Check new direct CALLS edges on changed lines, without treating unrelated edits as new calls."""
    sources = Sources(ctx.head)
    out: list[Finding] = []
    for sid in sorted(ctx.modified_ids | ctx.added_ids):
        caller = ctx.hix.symbols.get(sid)
        if not caller or not is_python(caller) or ctx.hix.is_test(caller):
            continue
        for call in _new_calls(ctx, caller, sources):
            for raised, handler in _risks(ctx, call.source, call.expr, call.target, sources):
                out.append(_finding(ctx, call, raised, handler))
    return out
