"""Check the input required by a finding against the arguments at known call sites.

An input claim names a parameter and one necessary condition for the reported failure.
A literal or an adjacent terminating guard can rule it out. Dynamic calls, escaped
functions, incomplete bindings and possible outside entry points keep their severity.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.python_sites import Function, Source, Sources

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context

_CONDITIONS = {"none", "empty", "negative", "zero", "malformed"}


def _literal_excludes(value: ast.expr, condition: str) -> bool:
    match value:
        case ast.List(elts=items) | ast.Tuple(elts=items) | ast.Set(elts=items):
            nonempty = any(not isinstance(e, ast.Starred) for e in items)
        case ast.Dict(keys=keys):
            nonempty = any(k is not None for k in keys)
        case ast.Constant(value=v):
            return _constant_excludes(v, condition)
        case _:
            return False
    return condition == "none" or (condition == "empty" and nonempty)


def _constant_excludes(value: object, condition: str) -> bool:
    if condition == "none":
        return value is not None
    if condition == "empty":
        return isinstance(value, str | bytes) and bool(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return (condition == "negative" and value >= 0) or (condition == "zero" and value != 0)
    return False


def _guard(stmt: ast.If, name: str, condition: str) -> bool:
    if stmt.orelse or not isinstance(stmt.body[-1], ast.Return | ast.Raise):
        return False
    match stmt.test:
        case ast.UnaryOp(op=ast.Not(), operand=ast.Name(id=arg)):
            return arg == name and condition in ("none", "empty", "zero")
        case ast.Compare(left=ast.Name(id=arg), ops=[op], comparators=[ast.Constant(value=rhs)]) if arg == name:
            return _comparison_excludes(op, rhs, condition)
    return False


def _comparison_excludes(op: ast.cmpop, rhs: object, condition: str) -> bool:
    if condition == "none":
        return isinstance(op, ast.Is) and rhs is None
    if rhs != 0:
        return False
    return (condition == "negative" and isinstance(op, ast.Lt | ast.LtE)) or (condition == "zero" and isinstance(op, ast.Eq | ast.LtE))


def _unpacked(call: ast.Call) -> bool:
    return any(isinstance(x, ast.Starred) for x in call.args) or any(k.arg is None for k in call.keywords)


def _argument(fn: Function, call: ast.Call, param: str) -> ast.expr | None:
    if _unpacked(call):
        return None
    named = [k.value for k in call.keywords if k.arg == param]
    if named:
        # A positional-only parameter's name can also be a key in **kwargs.
        if any(a.arg == param for a in fn.args.posonlyargs):
            return None
        return named[0]
    positional = [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args)]
    if param in positional:
        index = positional.index(param)
        if 0 <= index < len(call.args):
            return call.args[index]
    return None


def _previous(src: Source, call: ast.Call, name: str) -> ast.stmt | None:
    expr: ast.expr = call
    parent = src.parent[call]
    if isinstance(parent, ast.Await):
        expr = parent
    stmt = src.parent[expr]
    if not isinstance(stmt, ast.Return | ast.Expr | ast.Assign | ast.AnnAssign) or stmt.value is not expr:
        return None
    owner = src.parent[stmt]
    if not isinstance(owner, Function):
        return None
    for previous in reversed(owner.body[: owner.body.index(stmt)]):
        match previous:
            case ast.Assign(targets=[ast.Name(id=other)], value=ast.Constant()) if other != name:
                continue
        return previous
    return None


def _argument_site(src: Source, call: ast.Call, value: ast.expr, condition: str) -> tuple[ast.stmt | ast.expr, bool]:
    """Keep the building line even for a computation whose result we cannot prove."""
    if not isinstance(value, ast.Name):
        return value, _literal_excludes(value, condition)
    if any(isinstance(n, ast.NamedExpr) for n in ast.walk(call)):
        return value, False
    prev = _previous(src, call, value.id)
    match prev:
        case ast.If() if _guard(prev, value.id, condition):
            return prev, True
        case ast.AnnAssign(target=ast.Name(id=name), value=ast.expr() as rhs) | ast.Assign(targets=[ast.Name(id=name)], value=rhs):
            if name == value.id:
                return prev, _literal_excludes(rhs, condition)
    return value, False


def _escapes(src: Source, name: str, covered: set[ast.Call]) -> bool:
    """Do not infer a closed caller set if the function is passed as a value or referenced by name."""
    for node, parent in src.parent.items():
        match node:
            case ast.Constant(value=text) if text == name:
                return True
            case ast.alias(name=original, asname=alias) if original == name and alias:
                return True
            case ast.Name(id=ref) | ast.Attribute(attr=ref) if ref == name:
                if not isinstance(parent, ast.Call) or parent.func is not node or parent not in covered:
                    return True
    return False


@dataclass(frozen=True)
class _Input:
    function: Function
    parameter: str
    condition: str

    def excluded(self, src: Source, call: ast.Call) -> bool:
        arg = _argument(self.function, call, self.parameter)
        return bool(arg and _argument_site(src, call, arg, self.condition)[1])


def _resolve(fn: Function | None, claim: object) -> _Input | None:
    match claim:
        case {"parameter": str() as param, "condition": str() as condition} if fn and condition in _CONDITIONS:
            parameters = (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
            if param in {p.arg for p in parameters}:
                return _Input(fn, param, condition)
    return None


def _sites(ctx: Context, target: Node) -> tuple[set[tuple[str, int]], bool]:
    sites = set()
    missing = False
    production = False
    for edge in ctx.hix.incoming.get(target.id, ()):
        if edge.type != EdgeType.CALLS:
            continue
        line = (edge.metadata or {}).get("call_line")
        if not line:
            missing = True
            continue
        production |= not ctx.hix.is_test(ctx.hix.nodes.get(edge.source_id))
        sites.add((ctx.hix.file_of(edge.source_id), line))
    return sites, production and not missing


def _builders(src: Source, call: ast.Call) -> set[int]:
    if any(isinstance(n, ast.NamedExpr) for n in ast.walk(call)):
        return set()
    lines = set()
    for value in [*call.args, *(k.value for k in call.keywords)]:
        if not isinstance(value, ast.Name):
            continue
        prev = _previous(src, call, value.id)
        if isinstance(prev, ast.If) and any(_guard(prev, value.id, cond) for cond in _CONDITIONS):
            lines.add(prev.lineno)
            lines.add(prev.body[-1].lineno)
        else:
            origin, _ = _argument_site(src, call, value, "malformed")
            if origin is not value:
                lines.update(range(origin.lineno, (origin.end_lineno or origin.lineno) + 1))
    return lines


@dataclass
class CallerView:
    name: str
    public: bool
    closed: bool
    lines: list[tuple[str, int, str]] = field(default_factory=list)
    reason: str = ""
    structured: bool = False

    def prompt(self) -> str:
        status = "public or unknown, external input possible" if self.public else "internal"
        lines = [f"call sites of `{self.name}` ({status}):"]
        lines.extend(f"  {path}:{line}: {text}" for path, line, text in self.lines)
        if not self.lines:
            lines.append("  none in the graph (it may be called from outside the repository)")
        elif not self.closed and not self.public:
            lines.append("  input reachability unknown, caller evidence incomplete")
        return "\n".join(lines) + "\n"

    def add(self, ctx: Context, path: str, numbers: set[int], limit: int, width: int) -> None:
        for number in sorted(numbers):
            text = ctx.head.line(path, number).strip()
            if not text:
                continue
            if len(self.lines) >= limit:
                self.closed = False
                break
            self.closed &= len(text) <= width
            self.lines.append((path, number, text[:width]))


def _record(source: Source | None, view: CallerView, covered: set[ast.Call], line: int, claim: _Input | None) -> tuple[set[int], bool]:
    calls = source.calls(line, view.name) if source else []
    if not source or not calls:
        view.closed = False
        return {line}, False
    numbers: set[int] = set()
    excluded = True
    for call in calls:
        covered.add(call)
        view.closed &= not _unpacked(call)
        numbers.update(_builders(source, call))
        numbers.update(range(call.lineno, (call.end_lineno or call.lineno) + 1))
        excluded &= bool(claim and claim.excluded(source, call))
    return numbers, excluded


def caller_context(ctx: Context, target: Node, claim: object, limit: int, width: int, sources: Sources) -> CallerView:
    """Only complete, private caller lists can support an unreachable-input decision."""
    from code_intel.review.checks import entry_point

    src = sources.get(target.file_path)
    fn = src.function(target) if src else None
    public = not fn or bool(fn.decorator_list) or not target.name.startswith("_") or target.name.endswith("__")
    public = public or ctx.hix.is_public(target) or bool(entry_point(ctx.hix, target.id))
    sites, complete = _sites(ctx, target)
    closed = complete and not public and target.kind == NodeKind.FUNCTION and len(sites) <= limit
    view = CallerView(target.name, public, closed, structured=claim is not None)
    required = _resolve(fn, claim)
    covered: set[ast.Call] = set()
    excluded = bool(sites)
    for path, line in sorted(sites)[:limit]:
        numbers, safe = _record(sources.get(path), view, covered, line, required)
        view.add(ctx, path, numbers, limit, width)
        excluded &= safe
    paths = {target.file_path, *(path for path, _ in sites)}
    if view.closed and any(_escapes(item, target.name, covered) for path in paths if (item := sources.get(path))):
        view.closed = False
    if view.closed and excluded and required:
        view.reason = f"all known calls exclude {required.condition} for {required.parameter}"
    return view
