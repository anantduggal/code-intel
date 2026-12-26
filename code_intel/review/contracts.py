"""Inbound contracts: what a function a change starts to rely on promises and requires.

A change that newly calls a function, or calls it on a line it rewrote, inherits that function's contract. The
function may return None as well as a value, raise, need an event loop or a framework context or the caller's
session, be deprecated, or write files, commit a transaction or call the network. Its own weak spots become the
change's too: a FIXME, an exception it swallows, a return type its annotation does not promise. None of that is in
the diff, and a bug that lives in the callee surfaces where the change calls it.

For each changed function, :func:`new_callees` lists the repository functions it calls in the HEAD graph that it did
not call before, or calls on a line the change added. :func:`contract_of` reads each callee's own body at HEAD with
Python's ``ast``. Nested functions and classes are skipped: a ``return`` there is not the callee's. Only facts read
from the callee's own code are reported. Nothing is inferred from names alone, except a parameter named ``session``,
``db``, ``conn``, ``connection`` or ``cursor``, which is reported as the caller-provided session it is.
"""

from __future__ import annotations

import ast
import re
import textwrap
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass, field, replace

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review.checks import Context, Index, qual_of
from code_intel.review.libraries import (
    DEPRECATION_WARNINGS,
    LIBRARIES,
    TRANSACTION_METHODS,
    Library,
    active,
    context_of,
    effect,
    own_names,
)
from code_intel.review.model import Evidence, Finding
from code_intel.review.python_sites import Source, absolute_imports
from pipeline.languages.of_file import is_python
from pipeline.source import parse_python

_SESSION_PARAMS = frozenset({"session", "db", "conn", "connection", "cursor"})
_WEAK_COMMENT = re.compile(r"#\s*(TODO|FIXME|XXX|HACK|BUG)\b[:\s]*(.*)", re.IGNORECASE)
_PRECONDITION = re.compile(r"[^.]*\b(must be called|caller must|callers must|must hold|requires? (?:a|an|the)\b)[^.]*\.", re.IGNORECASE)
_LINES_PER_SYMBOL = 6  # the header and five callees: callers, the stronger evidence, must stay in the prompt
_LINE_CHARS = 320
_AWAIT_NEED = "to be awaited in a running event loop (async def)"


@dataclass(frozen=True)
class Contract:
    """What one callee promises and requires, each fact with the line of the callee's code it comes from."""

    callee: str  # graph id
    returns_none: str = ""  # "returns None at L (and a value elsewhere)" / "annotated Optional"
    none_line: int = 0  # the callee's line that returns None (0: only its annotation admits None)
    raises: tuple[str, ...] = ()  # exception names it raises itself
    needs: tuple[str, ...] = ()  # what a caller must provide or be inside
    deprecated: str = ""
    effects: tuple[str, ...] = ()
    weak: tuple[str, ...] = ()  # pre-existing weak spots the change now exercises

    def facts(self) -> list[str]:
        """The contract as short phrases, strongest first; empty when the callee promises nothing notable."""
        out = [self.returns_none] if self.returns_none else []
        out += [f"raises {', '.join(self.raises)}"] if self.raises else []
        out += [f"needs {n}" for n in self.needs]
        out += [f"deprecated ({self.deprecated})"] if self.deprecated else []
        out += [f"side effect: {e}" for e in self.effects]
        out += [f"known weak: {w}" for w in self.weak]
        return out


@dataclass
class _Body:
    """The statements and expressions of one function's own body (no nested function or class)."""

    returns: list[ast.Return] = field(default_factory=list)
    raises: list[ast.Raise] = field(default_factory=list)
    calls: list[ast.Call] = field(default_factory=list)
    names: set[str] = field(default_factory=set)  # names read
    stored: set[str] = field(default_factory=set)  # names the function binds itself
    refs: set[str] = field(default_factory=set)  # dotted attribute chains read (``mod.attr.x``)
    handlers: list[ast.ExceptHandler] = field(default_factory=list)
    globals_: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Scope:
    """How the callee's names resolve: its file's imports, the names it binds itself, the libraries in play."""

    imports: dict[str, str]  # local name -> the dotted name it imports
    local: frozenset[str]  # parameters and names the function assigns: they shadow any import
    libraries: tuple[Library, ...]

    def resolve(self, name: str) -> str:
        return resolve(self.imports, name, self.local)


def resolve(imports: dict[str, str], name: str, local: frozenset[str] = frozenset()) -> str:
    """``rq.get`` -> ``requests.get`` through ``import requests as rq``; "" for a name no import binds, or one a
    local binding shadows."""
    head, _, rest = name.partition(".")
    if head in local or head not in imports:
        return ""
    return f"{imports[head]}.{rest}" if rest else imports[head]


def file_imports(lines: list[str]) -> dict[str, str]:
    """Local name -> dotted name, for every absolute import in a file (``import a.b as c``, ``from a import b``)."""
    try:
        tree = parse_python("\n".join(lines))
    except (SyntaxError, ValueError):
        return {}
    return absolute_imports(ast.walk(tree))


def _own_body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> _Body:
    body = _Body()
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        _collect(body, node)
        stack.extend(ast.iter_child_nodes(node))
    return body


def _collect(body: _Body, node: ast.AST) -> None:
    if isinstance(node, ast.Return):
        body.returns.append(node)
    elif isinstance(node, ast.Raise):
        body.raises.append(node)
    elif isinstance(node, ast.Call):
        body.calls.append(node)
    elif isinstance(node, ast.Name):
        (body.names if isinstance(node.ctx, ast.Load) else body.stored).add(node.id)
    elif isinstance(node, ast.Attribute) and dotted(node):
        body.refs.add(dotted(node))
    elif isinstance(node, ast.ExceptHandler):
        body.handlers.append(node)
    elif isinstance(node, ast.Global):
        body.globals_.extend(node.names)


def dotted(node: ast.AST) -> str:
    """``a.b.c`` for a name or attribute chain, else ""."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return ""


def parse_function(lines: list[str], node: Node) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, int] | None:
    """The function a graph node spans, parsed, with the line offset of its first line; None if it does not parse."""
    start, end = _function_lines(lines, node)
    try:
        tree = parse_python(textwrap.dedent("\n".join(lines[start - 1 : end])))
    except (SyntaxError, ValueError):
        return None
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)), None)
    return (fn, start - 1) if fn is not None else None


def _function_lines(lines: list[str], node: Node) -> tuple[int, int]:
    start, end = (node.start_line or 1), (node.end_line or node.start_line or 1)
    while start > 1 and lines[start - 2].lstrip().startswith("@"):  # decorators sit above the def line
        start -= 1
    return start, end


def _in_source(lines: list[str], node: Node, source: Source | None) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, int] | None:
    if source is not None and (fn := source.function(node)) is not None:
        first, last = _function_lines(lines, node)
        if (fn.end_lineno or fn.lineno) <= last:
            decorators = [dec for dec in fn.decorator_list if dec.lineno >= first]
            if len(decorators) != len(fn.decorator_list):
                fn = copy(fn)
                fn.decorator_list = decorators
            return fn, 0
    return parse_function(lines, node)


def contract_of(lines: list[str], node: Node, libraries: tuple[Library, ...] = LIBRARIES) -> Contract:
    """The contract of the function *node* spans in *lines* (the file's text at HEAD); library facts only from
    *libraries*, for names that resolve to them through the file's imports."""
    parsed = parse_function(lines, node)
    if parsed is None:
        return Contract(node.id)
    return _contract(lines, node, libraries, parsed, file_imports(lines))


def _contract_at(ctx: Context, node: Node, libraries: tuple[Library, ...]) -> Contract:
    lines = ctx.head.lines(node.file_path)
    source = ctx.python_head.get(node.file_path, python=True)
    parsed = _in_source(lines, node, source)
    if parsed is None:
        return Contract(node.id)
    return _contract(lines, node, libraries, parsed, source.imports if source is not None else {})


def _contract(
    lines: list[str],
    node: Node,
    libraries: tuple[Library, ...],
    parsed: tuple[ast.FunctionDef | ast.AsyncFunctionDef, int],
    imports: dict[str, str],
) -> Contract:
    fn, off = parsed
    body = _own_body(fn)
    scope = _Scope(imports, frozenset(body.stored | set(_params(fn))), libraries)
    return Contract(
        node.id,
        returns_none=_returns_none(fn, body, off),
        none_line=_none_line(body, off),
        raises=_raises(body),
        needs=_needs(fn, body, scope),
        deprecated=_deprecated(fn, body, off),
        effects=_effects(body, off, scope),
        weak=_weak(fn, body, lines, node, off),
    )


def _is_none_return(r: ast.Return) -> bool:
    return r.value is None or (isinstance(r.value, ast.Constant) and r.value.value is None)


def _returns_none(fn: ast.FunctionDef | ast.AsyncFunctionDef, body: _Body, off: int) -> str:
    """A function that returns a value on some paths and None on others; or one annotated as Optional."""
    none, valued = _split_returns(body)
    if none and valued:
        return f"returns None at line {none[0].lineno + off} (and a value elsewhere)"
    note = ast.unparse(fn.returns) if fn.returns is not None else ""
    return f"annotated `-> {note}`" if valued and admits_none(note) else ""


def _none_line(body: _Body, off: int) -> int:
    none, valued = _split_returns(body)
    return none[0].lineno + off if none and valued else 0


def _split_returns(body: _Body) -> tuple[list[ast.Return], list[ast.Return]]:
    """(returns of None, returns of a value)."""
    none = [r for r in body.returns if _is_none_return(r)]
    return none, [r for r in body.returns if r not in none]


def admits_none(annotation: str) -> bool:
    """Public: what a function gave back before a change is asked the same (contract_changes)."""
    return "Optional" in annotation or "None" in annotation


def _raises(body: _Body) -> tuple[str, ...]:
    names = []
    for r in body.raises:
        exc = r.exc.func if isinstance(r.exc, ast.Call) else r.exc
        name = dotted(exc) if exc is not None else ""
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]


def _needs(fn: ast.FunctionDef | ast.AsyncFunctionDef, body: _Body, scope: _Scope) -> tuple[str, ...]:
    out = [_AWAIT_NEED] if isinstance(fn, ast.AsyncFunctionDef) else []
    out += [f"the caller's DB session or connection (`{p}`)" for p in _params(fn) if p in _SESSION_PARAMS][:1]
    out += _context_needs(body, scope)
    doc = ast.get_docstring(fn) or ""
    m = _PRECONDITION.search(doc.replace("\n", " "))
    out += [f'"{m.group(0).strip()[:110]}" (docstring)'] if m else []
    return tuple(out)


def _context_needs(body: _Body, scope: _Scope) -> list[str]:
    """A context a library's names need, for each such name the callee reads through an import of that library."""
    used: dict[tuple[str, str], tuple[Library, set[str]]] = {}
    for ref in sorted(body.names | body.refs):
        resolved = scope.resolve(ref)
        hit = context_of(scope.libraries, resolved) if resolved else None
        if hit is not None:
            used.setdefault((hit[0].name, hit[0].context), (hit[0], set()))[1].add(hit[1])
    return [f"{lib.context} ({lib.name}: uses {', '.join(sorted(names))})" for lib, names in used.values()]


def _deprecated(fn: ast.FunctionDef | ast.AsyncFunctionDef, body: _Body, off: int) -> str:
    """How the callee says it is deprecated: a ``@deprecated`` decorator, a deprecation warning, its docstring."""
    return _deprecated_decorator(fn, off) or _deprecation_warning(body, off) or _deprecated_docstring(fn)


def _deprecated_decorator(fn: ast.FunctionDef | ast.AsyncFunctionDef, off: int) -> str:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if dotted(target).rsplit(".", 1)[-1] == "deprecated":
            return f"@deprecated at line {dec.lineno + off}"
    return ""


def _deprecation_warning(body: _Body, off: int) -> str:
    for call in body.calls:
        if dotted(call.func) not in ("warnings.warn", "warn"):
            continue
        category = next((dotted(a) for a in (*call.args, *(k.value for k in call.keywords)) if dotted(a) in DEPRECATION_WARNINGS), "")
        if category:
            return f"warns {category} at line {call.lineno + off}"
    return ""


def _deprecated_docstring(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    doc = ast.get_docstring(fn) or ""
    return "its docstring says deprecated" if ".. deprecated::" in doc or doc.lower().startswith("deprecated") else ""


def _effects(body: _Body, off: int, scope: _Scope) -> tuple[str, ...]:
    out: dict[str, int] = {}
    for call in sorted(body.calls, key=lambda c: c.lineno):
        what = _effect_of(call, scope)
        if what and what not in out:
            out[what] = call.lineno + off
    for name in body.globals_:
        out.setdefault(f"rebinds the global `{name}`", 0)
    return tuple(f"{e} (line {ln})" if ln else e for e, ln in out.items())


def _effect_of(call: ast.Call, scope: _Scope) -> str:
    """What one call does outside the function: a library call's effect (the call resolved through the file's
    imports), a transaction method, a file opened to write."""
    name = dotted(call.func)
    if name == "open" and "open" not in scope.local:
        return "writes files" if _opens_for_writing(call) else ""
    resolved = scope.resolve(name)
    return (effect(scope.libraries, resolved) if resolved else "") or _transaction(name, call)


def _transaction(name: str, call: ast.Call) -> str:
    """``x.commit()`` / ``x.rollback()`` / ``x.flush()`` with no argument: what it does to x's transaction."""
    method = name.rsplit(".", 1)[-1]
    return TRANSACTION_METHODS.get(method, "") if "." in name and not call.args and not call.keywords else ""


def _opens_for_writing(call: ast.Call) -> bool:
    mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and bool(set(mode.value) & set("wax+"))


def _weak(fn: ast.FunctionDef | ast.AsyncFunctionDef, body: _Body, lines: list[str], node: Node, off: int) -> tuple[str, ...]:
    """Weak spots already in the callee: a FIXME-style comment, an exception it swallows, a None its annotation
    does not admit."""
    out = _weak_comments(lines, node)
    out += [f"swallows exceptions at line {h.lineno + off}" for h in body.handlers if _swallows(h)]
    out += _annotation_lie(fn, body, off)
    return tuple(out[:4])


def _weak_comments(lines: list[str], node: Node) -> list[str]:
    out = []
    for ln in range(node.start_line or 1, min(node.end_line or 0, len(lines)) + 1):
        m = _WEAK_COMMENT.search(lines[ln - 1])
        if m:
            out.append(f"{m.group(1).upper()} at line {ln}: {m.group(2).strip()[:80]}")
    return out


def _annotation_lie(fn: ast.FunctionDef | ast.AsyncFunctionDef, body: _Body, off: int) -> list[str]:
    """A return annotation that does not admit None, on a function that returns None."""
    note = ast.unparse(fn.returns) if fn.returns is not None else ""
    if not note or any(w in note for w in ("None", "Optional", "Any", "object")):
        return []
    bare = [r for r in body.returns if _is_none_return(r)]
    return [f"annotated `-> {note}` but returns None at line {bare[0].lineno + off}"] if bare else []


def _swallows(h: ast.ExceptHandler) -> bool:
    """``except:`` / ``except Exception:`` / ``except BaseException:`` whose body only passes or continues."""
    broad = h.type is None or dotted(h.type) in ("Exception", "BaseException")
    return broad and all(
        isinstance(s, ast.Pass | ast.Continue) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) for s in h.body
    )


def new_callees(ctx: Context, sid: str) -> Iterator[tuple[Node, int | None]]:
    """(callee, call line at HEAD) for each repository function *sid* calls in HEAD that it did not call in BASE,
    or calls on a line the change added; each callee once, first call first."""
    before = {e.target_id for e in _calls(ctx.bix, sid)}
    path = ctx.hix.file_of(sid)
    seen: set[str] = set()
    for e in sorted(_calls(ctx.hix, sid), key=_call_line):
        callee = ctx.hix.symbols.get(e.target_id)
        if callee is not None and callee.id not in seen and _relied_on(ctx, callee, e.target_id not in before, path, _call_line(e)):
            seen.add(callee.id)
            yield callee, _call_line(e)


def _calls(ix: Index, sid: str) -> list:
    """The CALLS edges out of *sid* to other symbols."""
    return [e for e in ix.outgoing.get(sid, []) if e.type == EdgeType.CALLS and e.target_id != sid]


def _call_line(e) -> int:
    return (e.metadata or {}).get("call_line") or 0


def _relied_on(ctx: Context, callee: Node, new: bool, path: str, line: int | None) -> bool:
    """A Python function of the repository that the change newly calls, or calls on a line it added."""
    return is_python(callee) and (new or ctx.in_diff(path, line))


def contract_lines(ctx: Context, sid: str) -> list[str]:
    """The pack's lines for one changed symbol: the newly relied-on callees whose contracts say most, at most
    _LINES_PER_SYMBOL lines with the header, each cut at _LINE_CHARS."""
    path = ctx.hix.file_of(sid)
    libraries = consumer_libraries(ctx)
    caller = _parsed(ctx, sid)
    found = []
    for callee, line in new_callees(ctx, sid):
        contract = _at_site(_contract_at(ctx, callee, libraries), caller, callee.name, line)
        if contract.facts():
            found.append((_weight(contract), callee, line, contract))
    found.sort(key=lambda t: -t[0])
    out = [
        f"  - `{qual_of(callee.id)}` ({callee.file_path}:{callee.start_line}), called at {path}:{line}: " + "; ".join(contract.facts())
        for _, callee, line, contract in found[: _LINES_PER_SYMBOL - 1]
    ]
    return ["callees it newly relies on (their contracts):", *(o[:_LINE_CHARS] for o in out)] if out else []


def _parsed(ctx: Context, sid: str) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, int] | None:
    """The changed function's own code at HEAD (its def and its line offset), or None."""
    node = ctx.hix.symbols.get(sid)
    if node is None or not is_python(node):
        return None
    return _in_source(ctx.head.lines(node.file_path), node, ctx.python_head.get(node.file_path, python=True))


def _at_site(contract: Contract, caller: tuple[ast.AST, int] | None, name: str, line: int | None) -> Contract:
    """The contract as this call site leaves it: an `await` the call already has is no longer a need."""
    if _AWAIT_NEED in contract.needs and _all_awaited(caller, name, line):
        return replace(contract, needs=tuple(n for n in contract.needs if n != _AWAIT_NEED))
    return contract


def _all_awaited(caller: tuple[ast.AST, int] | None, name: str, line: int | None) -> bool:
    """Every call of *name* on *line* of the caller is awaited or handed on."""
    if caller is None or not line:
        return False
    fn, off = caller
    parents = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}
    calls = _calls_at(fn, off, line, name)
    return bool(calls) and all(_awaited(call, parents) for call in calls)


def _awaited(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    """The coroutine is awaited (``await f()``) or handed on to code that schedules it (``create_task(f())``,
    ``gather(f(), g())``); a bare ``f()`` is neither."""
    parent = parents.get(call)
    if isinstance(parent, ast.keyword):
        parent = parents.get(parent)
    return isinstance(parent, ast.Await) or (isinstance(parent, ast.Call) and call is not parent.func)


def consumer_libraries(ctx: Context) -> tuple[Library, ...]:
    """The library entries that apply to the repository under review: not the ones it is itself (once per review)."""
    cached = ctx.__dict__.get("_consumer_libraries")
    if cached is None:
        cached = ctx.__dict__["_consumer_libraries"] = active(own_packages(ctx))
    return cached


def own_packages(ctx: Context) -> set[str]:
    """The repository's own top-level import names at HEAD (:func:`~code_intel.review.libraries.own_names` of its
    files)."""
    return own_names(n.file_path for n in ctx.hix.nodes.values() if n.kind == NodeKind.FILE)


def _weight(c: Contract) -> int:
    """How much a contract matters to a caller: weak spots and None first, then deprecation and raises, then the rest."""
    return 3 * (bool(c.weak) + bool(c.returns_none)) + 2 * (bool(c.deprecated) + bool(c.raises)) + len(c.needs) + len(c.effects)


# ---------------------------------------------------------------------------
# A contract the change breaks: a result that may be None, used unchecked
# ---------------------------------------------------------------------------

_GUARDS = (ast.If, ast.While, ast.Assert, ast.IfExp, ast.BoolOp, ast.Compare, ast.match_case)


def check_unchecked_none(ctx: Context) -> list[Finding]:
    """A changed function newly calls a function that returns None on some paths, and a line the change added uses
    the result (``x.attr`` / ``x[...]``) with no check of it between the call and the use."""
    out: list[Finding] = []
    contracts: dict[str, Contract] = {}
    for sid in sorted(ctx.added_ids | ctx.modified_ids):
        caller = ctx.hix.symbols.get(sid)
        if caller is None or caller.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or ctx.hix.is_test(caller):
            continue
        for callee, line in new_callees(ctx, sid):
            if callee.id not in contracts:
                contracts[callee.id] = _contract_at(ctx, callee, consumer_libraries(ctx))
            found = _unchecked_use(ctx, caller, callee.name, line) if contracts[callee.id].none_line else None
            if found is not None:
                out.append(_none_finding(ctx, caller, callee, contracts[callee.id], line, found))
    return out


def _unchecked_use(ctx: Context, caller: Node, name: str, call_line: int | None) -> tuple[int, str] | None:
    """(line, what) of the first use of the call's result on an added line with no None check before it."""
    parsed = _in_source(ctx.head.lines(caller.file_path), caller, ctx.python_head.get(caller.file_path)) if call_line else None
    if parsed is None or not call_line:
        return None
    fn, off = parsed
    parents = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}
    for call in _calls_at(fn, off, call_line, name):
        found = _use_of(ctx, caller.file_path, fn, off, call_line, name, parents.get(call))
        if found is not None:
            return found
    return None


def _calls_at(fn: ast.AST, off: int, line: int, name: str) -> list[ast.Call]:
    """The calls of *name* on one line of the function."""
    return [n for n in ast.walk(fn) if isinstance(n, ast.Call) and n.lineno + off == line and dotted(n.func).rsplit(".", 1)[-1] == name]


def _use_of(ctx: Context, path: str, fn: ast.AST, off: int, call_line: int, name: str, holder: ast.AST | None) -> tuple[int, str] | None:
    """Where the result of one call is used unchecked on an added line: the call itself (``f().x``), or the name it
    is assigned to."""
    if isinstance(holder, ast.Attribute | ast.Subscript):
        return (call_line, f"`{name}(...)` is used directly") if ctx.in_diff(path, call_line) else None
    var = _assigned_name(holder)
    use = _first_use(fn, var, off, call_line) if var else 0
    if not use or not ctx.in_diff(path, use) or _guarded(fn, var, off, call_line, use):
        return None
    return use, f"`{var}` is used"


def _assigned_name(holder: ast.AST | None) -> str:
    """The plain name a call's result is assigned to (``x = f()``), else ""."""
    target = (
        holder.targets[0]
        if isinstance(holder, ast.Assign) and len(holder.targets) == 1
        else (holder.target if isinstance(holder, ast.AnnAssign) else None)
    )
    return target.id if isinstance(target, ast.Name) else ""


def _first_use(fn: ast.AST, var: str, off: int, after: int) -> int:
    """The first line past *after* that reads ``var.attr`` or ``var[...]``; 0 when none does."""
    lines = [
        n.lineno + off
        for n in ast.walk(fn)
        if isinstance(n, ast.Attribute | ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == var and n.lineno + off > after
    ]
    return min(lines, default=0)


def _guarded(fn: ast.AST, var: str, off: int, start: int, end: int) -> bool:
    """Whether a condition, assertion or ``or`` between the call and the use reads *var* (a None check)."""
    for node in ast.walk(fn):
        if isinstance(node, _GUARDS) and start <= getattr(node, "lineno", 0) + off <= end:
            test = getattr(node, "test", node)
            if any(isinstance(n, ast.Name) and n.id == var for n in ast.walk(test)):
                return True
    return False


def _none_finding(ctx: Context, caller: Node, callee: Node, contract: Contract, call_line: int | None, found: tuple[int, str]) -> Finding:
    line, what = found
    return Finding(
        rule="unchecked-none",
        severity="warning",
        confidence=0.75,
        title=f"`{qual_of(callee.id)}` can return None, and {what} unchecked at line {line}",
        message=(
            f"`{qual_of(caller.id)}` newly calls `{qual_of(callee.id)}`, which {contract.returns_none}; "
            f"{what} at line {line} with no check for None in between."
        ),
        path=caller.file_path,
        line=line,
        side="RIGHT",
        symbol=caller.id,
        evidence=[
            Evidence(
                callee.file_path,
                contract.none_line,
                "returns None here",
                ctx.head.line(callee.file_path, contract.none_line).strip(),
                "RIGHT",
                "callee contract (ast)",
            ),
            Evidence(
                caller.file_path,
                call_line,
                "the call",
                ctx.head.line(caller.file_path, call_line).strip(),
                "RIGHT",
                "CALLS edge new at HEAD",
                ctx.in_diff(caller.file_path, call_line),
            ),
        ],
        facts={"callee": callee.id, "none_line": contract.none_line},
        suggestion="Check the result for None before using it, or make the callee raise instead of returning None.",
    )
