"""Contract changes of a changed function, checked where its callers use it: what it returns and what it raises.

A change can keep a function's signature and still break its callers, in files the diff never touches: it now returns
None on some path, it became a generator, it raises another exception, or it stopped raising one a caller handles.
The graph knows every caller and its call line; this check reads the changed function's body at both sides (Python's
``ast``) and, at each call site, how the caller uses the call.

- ``returns None``: the head returns None on a path (``return``, ``return None``, or the end of a body that elsewhere
  returns a value) where the base never did. At risk: a caller that uses the result (an attribute, an index,
  arithmetic, iteration, ``len``) with no None check of it in that function.
- ``generator``: the head yields where the base did not. At risk: a caller that indexes the result, takes its
  ``len``, compares it, or tests its truth (a generator is always true).
- ``raises``: the exception names raised directly in the body (not in nested functions), at both sides. At risk: a
  caller whose ``except`` around the call catches one the function no longer raises and none it now raises.
- ``keys``: every value it returns is a dict literal at both sides, and a key the base returned is gone. At risk: a
  caller that reads that key of the result (``result["key"]`` or ``result.get("key")``).

Each changed contract is one finding, when the function has callers. ``warning`` when a call site is at risk (the sites are its evidence), so a model
review checks it and ``--no-model`` reports it; ``info`` otherwise, listing the callers as evidence of who depends on
the old contract. Exception classes match through the project's class bases and Python's built-in hierarchy.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING

from code_intel.constants import PYTHON_EXTENSIONS, NodeKind
from code_intel.review.checks import by_name_alone, class_bases, qual_of, span
from code_intel.review.contracts import admits_none
from code_intel.review.model import Evidence, Finding
from pipeline.languages.of_file import is_written_in

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context
    from code_intel.review.python_sites import Sources

MAX_SITES = 8  # call sites listed as evidence of one contract change
_EQUALS = "asks whether the result equals something"
_NOT_OF_A_GENERATOR = ("indexes the result", "takes len() of the result", "compares the result", "tests the truth of the result")
_BROAD = {"Exception", "BaseException"}
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


@dataclass
class Contract:
    """What a function's body returns and raises."""

    none_lines: list[int] = field(default_factory=list)  # `return` / `return None`, and the end when a body falls off it
    returns_value: bool = False
    generator: bool = False
    yield_line: int | None = None
    raises: dict[str, int] = field(default_factory=dict)  # exception name -> its first raise line
    keys: dict[str, int] = field(default_factory=dict)  # keys of the dict literals it returns -> the first such line
    opaque: bool = False  # it returns a value that is not a dict literal of constant keys: its keys are unknown
    declares_none: bool = False  # its annotation says that the answer can be None

    @property
    def may_return_none(self) -> bool:
        return bool(self.none_lines) and self.returns_value and not self.generator


@dataclass
class Change:
    """One contract change of a function: what changed, the head line that shows it, and the call sites at risk."""

    kind: str  # returns None | generator | raises | keys
    what: str
    line: int
    names: tuple[str, ...] = ()  # the keys that are gone (keys)
    at_risk: list[Evidence] = field(default_factory=list)
    has_a_default: set[tuple[str, int]] = field(
        default_factory=set
    )  # of these the lines that go on without what is gone: ``result.get("key")``


def changed_contracts(ctx: Context) -> Iterator[tuple[Node, Change]]:
    """Of each changed Python function present at both sides: its contract changes, each checked at its callers."""
    for sid in sorted(ctx.modified_ids):
        head, base = ctx.hix.symbols.get(sid), ctx.bix.symbols.get(sid)
        if head is None or base is None or head.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or ctx.hix.is_test(head):
            continue
        new, old = contract_of(ctx.python_head, head), contract_of(ctx.python_base, base)
        if new is None or old is None:
            continue
        for change in _changes(new, old):
            change.at_risk = list(_at_risk(ctx, head, change, new, old))
            yield head, change


def check_contracts(ctx: Context) -> list[Finding]:
    """One finding for each contract that is another one now and that some caller depends on."""
    return [_finding(ctx, fn, change) for fn, change in changed_contracts(ctx) if change.at_risk or ctx.hix.callers(fn.id)]


# -- a function's contract -------------------------------------------------------------------------------------------


def contract_of(sources: Sources, n: Node) -> Contract | None:
    """What *n* (a Python function or method) returns and raises on this review side."""
    fn = _function(sources, n)
    if fn is None:
        return None
    c = Contract(declares_none=fn.returns is not None and admits_none(ast.unparse(fn.returns)))
    for node in own_nodes(fn):
        if isinstance(node, ast.Return):
            answers = list(_answers(node.value))
            if not all(answers):
                c.none_lines.append(node.lineno)
            if any(answers):
                c.returns_value = True
                _keys(c, node)
        elif isinstance(node, ast.Yield | ast.YieldFrom):
            c.generator, c.yield_line = True, c.yield_line or node.lineno
        elif isinstance(node, ast.Raise) and (name := _exc_name(node.exc)):
            c.raises.setdefault(name, node.lineno)
    if c.returns_value and not _always_exits(fn.body):
        c.none_lines.append(fn.end_lineno or fn.lineno)  # the end of the body: an implicit None
    return c


def _answers(value: ast.expr | None) -> Iterator[ast.expr | None]:
    """What a ``return`` can give, each branch of ``a if b else c`` by itself; None for a None."""
    if isinstance(value, ast.IfExp):
        yield from _answers(value.body)
        yield from _answers(value.orelse)
    else:
        yield None if value is None or _none(value) else value


def _keys(c: Contract, ret: ast.Return) -> None:
    """Record the constant keys of a returned dict literal (``{...}`` or ``dict(k=...)``); anything else is opaque."""
    v = ret.value
    if isinstance(v, ast.Dict) and all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in v.keys):
        found = [str(k.value) for k in v.keys if isinstance(k, ast.Constant)]
    elif isinstance(v, ast.Call) and _callee(v.func) == "dict" and not v.args and all(k.arg for k in v.keywords):
        found = [str(k.arg) for k in v.keywords]
    else:
        c.opaque = True
        return
    for key in found:
        c.keys.setdefault(key, ret.lineno)


def _changes(new: Contract, old: Contract) -> Iterator[Change]:
    if new.may_return_none and not (old.may_return_none or old.declares_none):
        yield Change("returns None", "now returns None on a path where it returned a value before", new.none_lines[0])
    if new.generator and not old.generator and new.yield_line:
        yield Change("generator", "is now a generator (it yields), where it returned a value before", new.yield_line)
    added = sorted(set(new.raises) - set(old.raises))
    removed = sorted(set(old.raises) - set(new.raises))
    if added or removed:
        parts = ([f"now raises {', '.join(added)}"] if added else []) + ([f"no longer raises {', '.join(removed)}"] if removed else [])
        line = new.raises[added[0]] if added else min(new.raises.values(), default=0)
        yield Change("raises", " and ".join(parts), line)
    gone = sorted(set(old.keys) - set(new.keys)) if new.keys and old.keys and not (new.opaque or old.opaque) else []
    if gone:
        what = f"no longer returns the key(s) {', '.join(map(repr, gone))} in its result"
        yield Change("keys", what, min(new.keys.values()), tuple(gone))


def _function(sources: Sources, n: Node) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The definition of *n* nearest its start line."""
    if not is_written_in(n, "python", PYTHON_EXTENSIONS):
        return None
    parsed = sources.get(n.file_path, python=True)
    return parsed.nearest_function(n, *span(n)) if parsed is not None else None


def own_nodes(fn: ast.AST) -> Iterator[ast.AST]:
    """The nodes of *fn*'s body, not those of functions, lambdas or classes nested in it (public: other checks that
    read one function's own body use it)."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _SCOPES):
            todo.extend(ast.iter_child_nodes(node))


def _always_exits(body: list[ast.stmt]) -> bool:
    """Every path through *body* ends in a return or a raise (or an endless loop)."""
    if not body:
        return False
    last = body[-1]
    if isinstance(last, ast.Return | ast.Raise):
        return True
    if isinstance(last, ast.If):
        return _always_exits(last.body) and _always_exits(last.orelse)
    if isinstance(last, ast.While):
        return isinstance(last.test, ast.Constant) and bool(last.test.value)
    if isinstance(last, ast.With | ast.AsyncWith):
        return _always_exits(last.body)
    if isinstance(last, ast.Try):
        ends = _always_exits(last.orelse or last.body) and all(_always_exits(h.body) for h in last.handlers)
        return ends or _always_exits(last.finalbody)
    return False


def _exc_name(exc: ast.expr | None) -> str:
    target = exc.func if isinstance(exc, ast.Call) else exc
    if isinstance(target, ast.Name):
        return target.id
    return target.attr if isinstance(target, ast.Attribute) else ""


# -- the call sites at risk ------------------------------------------------------------------------------------------


def _at_risk(ctx: Context, fn: Node, change: Change, new: Contract, old: Contract) -> Iterator[Evidence]:
    seen = 0
    for e in ctx.hix.callers(fn.id):
        caller, line = ctx.hix.nodes.get(e.source_id), (e.metadata or {}).get("call_line")
        if caller is None or not line or seen >= MAX_SITES or by_name_alone(e):
            continue
        for call, parents, scope in _calls(ctx, caller, line, fn.name):
            why = _risk(change, call, parents, scope, new, old, ctx)
            if why:
                seen += 1
                if change.kind == "keys" and all(is_asked for _, is_asked in _gone_keys(call, parents, scope, change.names)):
                    change.has_a_default.add((caller.file_path, line))
                text = ctx.head.line(caller.file_path, line).strip()[:160]
                yield Evidence(
                    caller.file_path,
                    line,
                    f"`{qual_of(caller.id)}` {why}",
                    text,
                    "RIGHT",
                    "call site (CALLS edge)",
                    ctx.in_diff(caller.file_path, line),
                )
                break


def _calls(ctx: Context, caller: Node, line: int, name: str) -> Iterator[tuple[ast.Call, dict[ast.AST, ast.AST], ast.AST]]:
    """The calls of *name* on *line* inside *caller*, with the parent links of the caller's body and that body."""
    scope = _function(ctx.python_head, caller) if caller.kind in (NodeKind.FUNCTION, NodeKind.METHOD) else None
    if scope is None:
        return
    parents = {child: node for node in ast.walk(scope) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(scope):
        if isinstance(node, ast.Call) and node.lineno == line and _callee(node.func) == name:
            yield node, parents, scope


def _risk(
    change: Change, call: ast.Call, parents: dict[ast.AST, ast.AST], scope: ast.AST, new: Contract, old: Contract, ctx: Context
) -> str:
    """How the caller's use of *call* depends on the old contract, or "" when it does not."""
    if change.kind == "raises":
        return _stale_handler(call, parents, new, old, ctx)
    if change.kind == "keys":
        return _gone_key(call, parents, scope, change.names)
    use, var = _use(call, parents)
    if var:  # the result is kept in a name: its later uses (for None, unless the caller checks it)
        if change.kind == "returns None" and _guarded(scope, var):
            return ""
        use = next(
            (u for n in _loads(scope, var, call.lineno) if (u := _use_of(n, parents)) and (change.kind != "returns None" or u != _EQUALS)),
            "",
        )
    if change.kind == "returns None":
        return f"{use} without a None check" if use and use not in ("tests the truth of the result", _EQUALS) else ""
    return use if use in (*_NOT_OF_A_GENERATOR, _EQUALS) else ""


def _gone_key(call: ast.Call, parents: dict[ast.AST, ast.AST], scope: ast.AST, gone: tuple[str, ...]) -> str:
    """The caller reads a key of the result that is gone."""
    return next((f"reads the key {key!r} of the result" for key, _ in _gone_keys(call, parents, scope, gone)), "")


def _gone_keys(call: ast.Call, parents: dict[ast.AST, ast.AST], scope: ast.AST, gone: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    """Each key of the result that the caller reads (directly, or through the name it keeps it in) and that is *gone*; and whether it only asks for it."""
    _, var = _use(call, parents)
    for node in _loads(scope, var, call.lineno) if var else [call]:
        key, is_asked = _read_key(node, parents)
        if key in gone:
            yield key, is_asked


def _read_key(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> tuple[str, bool]:
    """The constant key *node* is read with: ``node["key"]`` or ``node.get("key")``; "" for anything else. And whether it is the second, which goes on without it."""
    parent = parents.get(node)
    if isinstance(parent, ast.Subscript) and parent.value is node:
        key, is_asked = parent.slice, False
    elif isinstance(parent, ast.Attribute) and parent.attr == "get" and isinstance(call := parents.get(parent), ast.Call) and call.args:
        key, is_asked = call.args[0], True
    else:
        return "", False
    return (key.value, is_asked) if isinstance(key, ast.Constant) and isinstance(key.value, str) else ("", False)


def _use(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> tuple[str, str]:
    """What the caller does with the call's result directly, and the name it keeps it in (if any)."""
    parent = parents.get(call)
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
        return "", parent.targets[0].id
    if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
        return "", parent.target.id
    return _use_of(call, parents), ""


def _use_of(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    parent = parents.get(node)
    if isinstance(parent, ast.Attribute) and parent.value is node:
        return f"uses `.{parent.attr}` of the result"
    if isinstance(parent, ast.Subscript) and parent.value is node:
        return "indexes the result"
    if isinstance(parent, ast.BinOp):
        return "does arithmetic on the result"
    if isinstance(parent, ast.For | ast.comprehension) and parent.iter is node:
        return "iterates the result"
    if isinstance(parent, ast.Call) and _callee(parent.func) == "len":
        return "takes len() of the result"
    if isinstance(parent, ast.Compare):
        return _compared(node, parent)
    if isinstance(parent, ast.If | ast.While | ast.IfExp | ast.BoolOp | ast.UnaryOp):
        return "tests the truth of the result"
    return ""


def _compared(node: ast.AST, parent: ast.Compare) -> str:
    """A None has no order and nothing is in it; it can be asked whether it is something, and ``is None`` is the very check."""
    sides = [parent.left, *parent.comparators]
    for op, (left, right) in zip(parent.ops, pairwise(sides), strict=True):
        if isinstance(op, ast.Lt | ast.LtE | ast.Gt | ast.GtE) and node in (left, right):
            return "compares the result"
        if isinstance(op, ast.In | ast.NotIn) and node is right:
            return "looks for something in the result"
    return "" if any(_none(side) for side in sides) else _EQUALS


def _loads(scope: ast.AST, var: str, after: int) -> list[ast.Name]:
    return sorted(
        (n for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id == var and isinstance(n.ctx, ast.Load) and n.lineno >= after),
        key=lambda n: (n.lineno, n.col_offset),
    )


def _guarded(scope: ast.AST, var: str) -> bool:
    """The caller checks *var* somewhere: against None, by its truth, or with isinstance."""
    for node in ast.walk(scope):
        if isinstance(node, ast.Compare) and _is(node.left, var) and any(_is(c, var) or _none(c) for c in node.comparators):
            return True
        if isinstance(node, ast.If | ast.While | ast.IfExp | ast.Assert) and _names_var(node.test, var):
            return True
        if isinstance(node, ast.BoolOp) and any(_is(v, var) for v in node.values):
            return True
        if isinstance(node, ast.Call) and _callee(node.func) == "isinstance" and node.args and _is(node.args[0], var):
            return True
    return False


def _names_var(test: ast.expr, var: str) -> bool:
    return (
        _is(test, var)
        or (isinstance(test, ast.UnaryOp) and _is(test.operand, var))
        or (isinstance(test, ast.Compare) and _is(test.left, var))
    )


def _stale_handler(call: ast.Call, parents: dict[ast.AST, ast.AST], new: Contract, old: Contract, ctx: Context) -> str:
    """The caller's ``except`` around *call* catches what the function no longer raises, and none of what it raises."""
    removed = set(old.raises) - set(new.raises)
    for handler in _handlers(call, parents):
        names = _handler_names(handler)
        if not names or names & _BROAD:
            return ""  # a bare or broad except still catches whatever it raises now
        stale = sorted(n for n in names if any(_catches(n, r, ctx) for r in removed))
        if stale and not any(_catches(n, r, ctx) for n in names for r in new.raises):
            return f"catches {', '.join(stale)} around the call, which it no longer raises"
    return ""


def _handlers(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> Iterator[ast.ExceptHandler]:
    """The except clauses whose try body holds *call*, innermost first."""
    child, node = call, parents.get(call)
    while node is not None:
        if isinstance(node, ast.Try) and child in node.body:
            yield from node.handlers
        child, node = node, parents.get(node)


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    t = handler.type
    items = t.elts if isinstance(t, ast.Tuple) else [t] if t is not None else []
    return {name for item in items if (name := _exc_name(item))}


def _catches(handler: str, raised: str, ctx: Context) -> bool:
    """``except handler`` catches *raised*: the same name, a built-in subclass, or a project class based on it."""
    if handler == raised:
        return True
    h, r = getattr(builtins, handler, None), getattr(builtins, raised, None)
    if isinstance(h, type) and isinstance(r, type):
        return issubclass(r, h)
    return handler in _project_bases(raised, ctx)


def _project_bases(name: str, ctx: Context, depth: int = 6) -> set[str]:
    """The base names of the project's class *name*, through its parents' bases, at the head."""
    out: set[str] = set()
    todo = [name]
    while todo and depth:
        depth -= 1
        bases = {b.rsplit(".", 1)[-1] for c in ctx.hix.by_name.get(todo.pop(), []) if c.kind == NodeKind.CLASS for b in class_bases(c)}
        todo += sorted(bases - out)
        out |= bases
    return out


def _callee(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _is(node: ast.AST, var: str) -> bool:
    return isinstance(node, ast.Name) and node.id == var


def _none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


# -- the finding -----------------------------------------------------------------------------------------------------


def _finding(ctx: Context, fn: Node, change: Change) -> Finding:
    name, risky = qual_of(fn.id), change.at_risk
    callers = ctx.hix.callers(fn.id)
    outside = {ctx.hix.file_of(e.source_id) for e in callers} - {fn.file_path}
    shown = ctx.head.line(fn.file_path, change.line).strip()[:160]
    here = Evidence(
        fn.file_path, change.line, "the changed contract", shown, "RIGHT", f"`{name}` {change.what}", ctx.in_diff(fn.file_path, change.line)
    )
    if risky:
        first = risky[0]
        title = f"`{name}` {change.what}; {first.note} ({first.path}:{first.line})" + (
            f", and {len(risky) - 1} more call site(s)" if len(risky) > 1 else ""
        )
    else:
        title = f"`{name}` {change.what}; {len(callers)} call site(s) depend on it, {len(outside)} other file(s)"
    return Finding(
        rule="contract-change",
        severity="warning" if risky else "info",
        confidence=0.7 if risky else 0.3,
        title=title,
        message=f"The contract of `{name}` changed: it {change.what}. "
        + (
            "These callers use it as before: " + "; ".join(f"{e.path}:{e.line} {e.note}" for e in risky)
            if risky
            else "No call site was found to rely on the old contract; the callers are listed as evidence."
        ),
        path=fn.file_path,
        line=change.line,
        symbol=fn.id,
        evidence=[here, *(risky or _callers(ctx, fn))],
        facts={
            "contract": change.kind,
            "callers": len({e.source_id for e in callers}),
            "caller_files_elsewhere": len(outside),
            "at_risk": len(risky),
        },
        suggestion=f"Make each caller handle the new contract of `{name}`, or keep the old one.",
        tags=["cross-file"] if outside else [],
    )


def _callers(ctx: Context, fn: Node) -> list[Evidence]:
    out = []
    for e in ctx.hix.callers(fn.id)[:MAX_SITES]:
        path, line = ctx.hix.file_of(e.source_id), (e.metadata or {}).get("call_line")
        out.append(
            Evidence(
                path,
                line,
                f"caller `{qual_of(e.source_id)}`",
                ctx.head.line(path, line).strip()[:160],
                "RIGHT",
                "call site (CALLS edge)",
                ctx.in_diff(path, line),
            )
        )
    return out
