"""Check Python await contracts and synchronous I/O across the calls a change affects."""

from __future__ import annotations

import ast
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from code_intel.review.libraries import IMPLICIT_CALLS, LIBRARIES, active
from code_intel.review.model import Evidence, Finding
from code_intel.review.signatures import decorator_base

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.GeneratorExp)


def _provided(paths: Iterable[str]) -> Iterator[str]:
    """Exclude local modules and packages, including namespace packages under nested src directories."""
    for path in paths:
        if not path.endswith(".py"):
            continue
        _, src, rel = ("/" + path).rpartition("/src/")
        if src:
            yield rel.partition("/")[0].removesuffix(".py")
        elif "/" not in path:
            yield path.removesuffix(".py")
        elif path.endswith("/__init__.py") and path.count("/") == 1:
            yield path.partition("/")[0]


_BLOCKING_CALLS = frozenset(f"{lib.name}.{operation}" for lib in LIBRARIES for operation in lib.blocking)


@dataclass
class _BlockingCalls:
    index: Index

    @cached_property
    def _consumer_calls(self) -> frozenset[str]:
        files = self.index.snap.files or (n.file_path for n in self.index.nodes.values() if n.kind == NodeKind.FILE)
        return frozenset(f"{lib.name}.{op}" for lib in active(_provided(files)) for op in lib.blocking)

    def __contains__(self, name: str) -> bool:
        """Only inspect package layouts when a resolved call could block."""
        return name in _BLOCKING_CALLS and name in self._consumer_calls


def _scope(root: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """Walk expressions evaluated here. Nested functions and deferred generators run elsewhere."""
    stack = [root]
    while stack:
        parent = stack.pop()
        for child in ast.iter_child_nodes(parent):
            yield child, parent
            if not isinstance(child, _SCOPES):
                stack.append(child)


def _imports(nodes: Iterable[ast.AST]) -> dict[str, str]:
    names: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                top = item.name.partition(".")[0]
                names[item.asname or top] = item.name if item.asname else top
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            for item in node.names:
                names[item.asname or item.name] = f"{module}.{item.name}"
    return names


def _bindings(nodes: Iterable[ast.AST], outer: dict[str, str]) -> dict[str, str]:
    items = list(nodes)
    names = outer | _imports(items)
    for node in items:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.pop(node.id, None)
        elif isinstance(node, ast.arg):
            names.pop(node.arg, None)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.pop(node.name, None)
    return names


def _qualified(expr: ast.expr, names: dict[str, str]) -> str:
    if isinstance(expr, ast.Name):
        return names.get(expr.id, "")
    if isinstance(expr, ast.Attribute):
        return f"{_qualified(expr.value, names)}.{expr.attr}"
    if isinstance(expr, ast.Call):
        return f"{_qualified(expr.func, names)}()"
    return ""


@dataclass
class _Body:
    definition: _Function
    parents: dict[ast.AST, ast.AST]
    names: dict[str, str]
    blocking: _BlockingCalls

    @classmethod
    def from_definition(cls, definition: _Function, names: dict[str, str], blocking: _BlockingCalls) -> _Body:
        # Defaults, annotations and decorators are evaluated at definition time.
        parents = dict(_scope(ast.Module(body=definition.body, type_ignores=[])))
        args = (n for n in ast.walk(definition.args) if isinstance(n, ast.arg))
        return cls(definition, parents, _bindings([*parents, *args], names), blocking)

    def calls(self) -> Iterator[ast.Call]:
        return (node for node in self.parents if isinstance(node, ast.Call))

    def blockers(self) -> list[tuple[str, int]]:
        return sorted(
            ((name, c.lineno) for c in self.calls() if (name := _qualified(c.func, self.names)) in self.blocking), key=lambda x: x[1]
        )

    def is_generator(self) -> bool:
        return any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in self.parents)


class _Sources:
    """Load just the Python files needed for this side of a single review."""

    def __init__(self, index: Index):
        self.index = index
        self.blocking = _BlockingCalls(index)
        self.files: dict[str, tuple[dict[int, _Function], dict[str, str]]] = {}
        self.bodies: dict[str, _Body] = {}

    def _parse(self, path: str) -> tuple[dict[int, _Function], dict[str, str]]:
        try:
            module = ast.parse("\n".join(self.index.snap.lines(path)))
        except (SyntaxError, ValueError, RecursionError):
            return {}, {}
        names = _bindings((n for n, _ in _scope(module)), IMPLICIT_CALLS)
        return {n.lineno: n for n in ast.walk(module) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}, names

    def body(self, sid: str) -> _Body | None:
        if sid in self.bodies:
            return self.bodies[sid]
        node = self.index.symbols.get(sid)
        if not node or not node.file_path.endswith(".py") or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            return None
        if node.file_path not in self.files:
            self.files[node.file_path] = self._parse(node.file_path)
        defs, names = self.files[node.file_path]
        definition = defs.get(node.start_line or 0)
        if not definition or definition.name != node.name:
            return None
        self.bodies[sid] = _Body.from_definition(definition, names, self.blocking)
        return self.bodies[sid]


def _site(edge: Edge, body: _Body, name: str) -> ast.Call | None:
    """Only attribute a use when the graph and one exact expression agree."""
    meta = edge.metadata
    if meta.get("resolution_tier") not in {"import_resolved", "same_file", "receiver_method"}:
        return None
    line = meta.get("call_line")
    matches = []
    for call in body.calls():
        if call.lineno != line:
            continue
        func = call.func
        spelling = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        original = body.names.get(spelling, "").rsplit(".", 1)[-1]
        if name in (spelling, original) or spelling == meta.get("via_alias"):
            matches.append(call)
    return matches[0] if len(matches) == 1 else None


def _declares_awaitable(body: _Body) -> bool:
    annotation = body.definition.returns
    return annotation is not None and any(t in ast.unparse(annotation) for t in ("Awaitable", "Coroutine", "Future", "Task"))


def _forwards_result(body: _Body) -> bool:
    # Dropping async can be deliberate when the wrapper now returns the underlying coroutine.
    if _declares_awaitable(body):
        return True
    return body.definition.returns is None and any(isinstance(n, ast.Return) and isinstance(n.value, ast.Call) for n in body.parents)


def _consumed_later(body: _Body, assignment: ast.Assign | ast.AnnAssign) -> bool:
    target = assignment.target if isinstance(assignment, ast.AnnAssign) else assignment.targets[0]
    if not isinstance(target, ast.Name):
        return True
    for node, parent in body.parents.items():
        if isinstance(node, ast.Name) and node.id == target.id and node.lineno >= assignment.lineno:
            if isinstance(parent, (ast.Await, ast.Call, ast.keyword)):
                return True
    return False


def _mismatch(body: _Body, call: ast.Call, became_async: bool) -> str:
    parent = body.parents[call]
    if isinstance(parent, ast.Await):
        return "" if became_async else "still awaits the now synchronous result"
    if not became_async:
        return ""
    # A call argument can be handed to a scheduler, a runner or a custom coroutine consumer.
    if isinstance(parent, (ast.Call, ast.keyword, ast.List, ast.Tuple, ast.Set, ast.Dict)):
        return ""
    if isinstance(parent, ast.Return) and _declares_awaitable(body):
        return ""
    if isinstance(parent, (ast.Assign, ast.AnnAssign)) and _consumed_later(body, parent):
        return ""
    scope = "async" if isinstance(body.definition, ast.AsyncFunctionDef) else "sync"
    return f"{scope} caller uses the coroutine without awaiting it"


def _evidence(ctx: Context, edge: Edge, line: int, note: str) -> Evidence:
    path = ctx.hix.file_of(edge.source_id)
    fact = f"CALLS ({edge.metadata['resolution_tier']}) from {edge.source_id} to {edge.target_id}"
    return Evidence(path, line, note, ctx.head.line(path, line).strip(), fact=fact, in_diff=ctx.in_diff(path, line))


def _mismatches(ctx: Context, head: _Sources, node: Node, became_async: bool) -> Iterator[Evidence]:
    for edge in ctx.hix.callers(node.id):
        body = head.body(edge.source_id)
        if not body or not (call := _site(edge, body, node.name)):
            continue
        if note := _mismatch(body, call, became_async):
            yield _evidence(ctx, edge, call.lineno, note)


def _transition(ctx: Context, head: _Sources, node: Node, became_async: bool) -> Finding | None:
    sites = list(_mismatches(ctx, head, node, became_async))
    if not sites:
        return None
    sites.sort(key=lambda e: (ctx.changed_file(e.path), e.path, e.line or 0))
    first = sites[0]
    mismatch = "missing await" if became_async else "caller still awaits the result"
    change = "became async" if became_async else "became synchronous"
    risk = (
        "Calling the function now produces a coroutine instead of the result."
        if became_async
        else "Awaiting a non-awaitable value raises TypeError."
    )
    return Finding(
        "async-contract",
        "warning",
        0.9,
        f"{node.name} {change}, {mismatch} at {first.path}:{first.line}",
        f"{len(sites)} call site(s) still use the previous contract. {risk}",
        node.file_path,
        ctx.anchor_head(node),
        symbol=node.id,
        evidence=sites,
        facts={
            "change": change,
            "callers": ctx.hix.fan_in(node.id),
            "sites_outside_diff": sum(not ctx.changed_file(s.path) for s in sites),
        },
        suggestion="Await the result or schedule the coroutine."
        if became_async
        else "Remove the await if the new return value is synchronous.",
    )


def _plain_function(node: Node, body: _Body) -> bool:
    if body.is_generator():
        return False
    return all(
        decorator_base(d) in {"classmethod", "staticmethod", "override", "typing.override", "final", "typing.final"}
        for d in node.decorators or ()
    )


def _new_operations(ctx: Context, node: Node, after: _Body, before: _Body | None) -> Iterator[tuple[str, int]]:
    """A rewritten line alone does not make an existing blocking operation new."""
    ops = after.blockers()
    if node.is_async and before is not None and isinstance(before.definition, ast.FunctionDef):
        yield from ops
        return
    new = Counter(name for name, _ in ops)
    if before:
        new.subtract(name for name, _ in before.blockers())
    for name, line in ops:
        if new[name] > 0 and ctx.in_diff(node.file_path, line):
            yield name, line
            new[name] -= 1


def _direct_callers(ctx: Context, head: _Sources, node: Node) -> Iterator[tuple[Node, Evidence]]:
    for edge in ctx.hix.callers(node.id):
        caller = ctx.hix.symbols.get(edge.source_id)
        body = head.body(edge.source_id)
        if not caller or not body or not (call := _site(edge, body, node.name)):
            continue
        # A decorator on a synchronous wrapper may move the work to another thread.
        if not caller.is_async and not _plain_function(caller, body):
            continue
        scope = "async" if caller.is_async else "sync"
        yield caller, _evidence(ctx, edge, call.lineno, f"{scope} caller invokes {node.name} directly")


def _async_path(ctx: Context, head: _Sources, node: Node) -> list[Evidence]:
    """Return one shortest synchronous path to an async caller, even through recursive helpers."""
    pending = deque([node])
    toward_io: dict[str, tuple[str, Evidence]] = {}
    while pending:
        target = pending.popleft()
        for caller, site in _direct_callers(ctx, head, target):
            if caller.id == node.id or caller.id in toward_io:
                continue
            toward_io[caller.id] = (target.id, site)
            if caller.is_async:
                path = []
                sid = caller.id
                while sid != node.id:
                    sid, evidence = toward_io[sid]
                    path.append(evidence)
                return path
            pending.append(caller)
    return []


def _io_site(ctx: Context, node: Node, name: str, line: int) -> Evidence:
    path = node.file_path
    return Evidence(
        path,
        line,
        f"synchronous {name}",
        ctx.head.line(path, line).strip(),
        fact="Python call and import binding",
        in_diff=ctx.in_diff(path, line),
    )


def _blocking_finding(ctx: Context, node: Node, operation: Evidence, callers: list[Evidence]) -> Finding:
    site = callers[0] if callers else operation
    anchor = operation if node.file_path == operation.path and not node.is_async else site
    return Finding(
        "blocking-in-async",
        "warning",
        0.9,
        f"{operation.note} at {operation.path}:{operation.line} can block the event loop"
        + (f" from {site.path}:{site.line}" if callers else ""),
        f"The path through {node.name} reaches {operation.note} without a worker boundary.",
        node.file_path,
        anchor.line if anchor.in_diff else ctx.anchor_head(node),
        symbol=node.id,
        evidence=[operation, *callers],
        facts={"operation": operation.note, "callers": ctx.hix.fan_in(node.id)},
        suggestion="Use a nonblocking API or run the synchronous operation in a worker thread.",
    )


def _new_helper_calls(ctx: Context, node: Node, converted: bool) -> Iterator[tuple[Edge, Node]]:
    """An existing helper becomes relevant when an async function starts calling it."""
    previous = {e.target_id for e in ctx.bix.outgoing.get(node.id, []) if e.type == EdgeType.CALLS}
    for edge in ctx.hix.outgoing.get(node.id, []):
        if edge.type != EdgeType.CALLS or (not converted and edge.target_id in previous):
            continue
        target = ctx.hix.symbols.get(edge.target_id)
        if target and not target.is_async and target.id not in ctx.added_ids:
            yield edge, target


def _helper_io(ctx: Context, head: _Sources, node: Node, body: _Body, converted: bool) -> Iterator[Finding]:
    for edge, target in _new_helper_calls(ctx, node, converted):
        call = _site(edge, body, target.name)
        if not call or not (converted or ctx.in_diff(node.file_path, call.lineno)):
            continue
        helper = head.body(target.id)
        if not helper or not _plain_function(target, helper):
            continue
        for name, line in helper.blockers():
            if ctx.in_diff(target.file_path, line):
                continue  # New operations are attributed to the helper itself.
            caller = _evidence(ctx, edge, call.lineno, f"async caller invokes {target.name} directly")
            yield _blocking_finding(ctx, node, _io_site(ctx, target, name, line), [caller])


def _changed_contract(ctx: Context, node: Node, before: _Body | None, after: _Body) -> bool:
    if not before or not _plain_function(node, after):
        return False
    old = ctx.bix.symbols[node.id]
    if old.is_async == node.is_async or not _plain_function(old, before):
        return False
    return not (_declares_awaitable(before) if node.is_async else _forwards_result(after))


def _blocking(ctx: Context, head: _Sources, node: Node, before: _Body | None, after: _Body) -> Iterator[Finding]:
    if not node.is_async and not _plain_function(node, after):
        return
    ops = list(_new_operations(ctx, node, after, before))
    if ops:
        callers = [] if node.is_async else _async_path(ctx, head, node)
        if node.is_async or callers:
            yield _blocking_finding(ctx, node, _io_site(ctx, node, *ops[0]), callers)
    if node.is_async:
        converted = bool(before and isinstance(before.definition, ast.FunctionDef))
        yield from _helper_io(ctx, head, node, after, converted)


def check_async_contracts(ctx: Context) -> list[Finding]:
    """Trace async contract changes to their callers and new blocking calls to their async entry points."""
    base, head = _Sources(ctx.bix), _Sources(ctx.hix)
    findings = []
    added = ctx.added_ids - set(ctx.moved.values()) - set(ctx.renamed.values())
    for sid in sorted(ctx.modified_ids | added):
        after = head.body(sid)
        if not after:
            continue
        node = ctx.hix.symbols[sid]
        before = base.body(sid)
        if _changed_contract(ctx, node, before, after):
            if finding := _transition(ctx, head, node, bool(node.is_async)):
                findings.append(finding)
        findings.extend(_blocking(ctx, head, node, before, after))
    return findings
