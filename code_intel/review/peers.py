"""Peers and contracts: facts outside the diff about what the change calls and the data it shares.

A reviewer reading a change sees its lines; the bugs it misses are often in what those lines rely on: a function that
can return None, an error a callee raises for the input now passed, the way every other caller handles the result, a
job elsewhere that fills the field the change now reads. One block, three parts, each capped and ranked:

- **contracts**: each function or class of the repository that a changed line calls (one the change also changes is
  left out: its new code is in the diff), with its signature, the first line of its docstring, its raise and assert
  lines (a raise with the ``if`` that guards it), the returns a caller may not expect (None, or a constant or an empty
  value, from a function that returns a value elsewhere), and whether it can fall off its end (returning None): the
  shape the installed packages' contracts use too, so a model reads one style.
  The ones with something to warn about (a raise, such a return, a fall off the end) come first;
- **siblings**: for each of those, up to ``SIBLINGS`` other places that call it, each with the lines after the call
  that use its result (code before tests, one per file before a second from the same file);
- **fields**: the other code that reads or writes the attributes, keys and fields the change reads or writes
  (:mod:`code_intel.review.data_sites`).

``code-intel review --peers`` (off until an A/B measures it) puts the block ahead of the reach context's code in a
whole-change prompt (:mod:`code_intel.review.context_sections`) and gives each unit the rows for its own lines
(:mod:`code_intel.review.unit_review`); ``--no-peers``, the default, leaves them out. A library's functions are not
in the graph and are not listed (their contracts are another part's).
"""

from __future__ import annotations

import ast
import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import TYPE_CHECKING

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import EdgeType, NodeKind
from code_intel.review import data_sites
from code_intel.review.checks import qual_of, span
from code_intel.review.reach import changed_symbols
from pipeline.source import parse_python

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context, Index
    from code_intel.review.sources import Snapshot

MAX_CALLEES = 6  # callees the whole-change block lists
SIBLINGS = 3  # other call sites per callee
AFTER = 2  # lines shown after a sibling's call line: how it uses the result
RAISES = RETURNS = 3  # lines of each kind a contract lists
CALLS_TOKENS = 1_400  # the contracts and siblings part's cap in the block (the fields part has its own)
LINE_CHARS = 160
SIGNATURE_CHARS = 240
_KINDS = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCS, ast.ClassDef, ast.Lambda)
_EXITS = frozenset({"sys.exit", "os._exit", "os.abort", "exit", "quit"})  # calls that leave the process
HEADING = "#### Peers and contracts (outside the diff): what the code the change calls promises, how other code calls it, and the data it shares\n"


@dataclass
class Callee:
    """A function or class of the repository a changed line calls: where the change calls it, its contract rows, and
    its other call sites (caller id, path, call line), ranked."""

    sid: str
    path: str
    line: int  # its def line
    calls: list[tuple[str, int]]
    contract: list[str] = field(default_factory=list)
    notable: bool = False
    siblings: list[tuple[str, str, int]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return qual_of(self.sid)


@dataclass
class Peers:
    callees: list[Callee]
    sites: data_sites.Sites


_FOUND, _FOUND_LOCK = "_review_peers", "_review_peers_lock"  # where find keeps a review's peers on its context


def find(ctx: Context) -> Peers:
    """The change's callees (contracts and siblings) and its names' other readers and writers, once per review: the
    first call keeps them on the review's own context, and every later call, the whole-change block's or the units'
    in any thread, gets the same. A context is built for one review and never shared, so no other review sees them;
    a copy of one (``dataclasses.replace``) starts without them."""
    found = ctx.__dict__.get(_FOUND)
    if found is not None:
        return found
    with ctx.__dict__.setdefault(_FOUND_LOCK, threading.Lock()):  # one search, even when both passes ask at once
        found = ctx.__dict__.get(_FOUND)
        if found is None:
            found = ctx.__dict__[_FOUND] = Peers(callees=callees(ctx), sites=data_sites.find(ctx))
    return found


# --- the callees of the changed lines --------------------------------------------------------------------------------


def callees(ctx: Context) -> list[Callee]:
    """Each function or class of the repository a changed line calls, the change's own changed symbols left out,
    those with something to warn about first, then in diff order."""
    ix = ctx.hix
    changed = changed_symbols(ctx)
    calls: defaultdict[str, set[tuple[str, int]]] = defaultdict(set)
    for sid in sorted(changed):
        for dst, line in _new_calls(ctx, ix, sid):
            if dst not in changed:
                calls[dst].add((ix.symbols[sid].file_path, line))
    trees: dict[str, ast.Module | None] = {}
    out = [_callee(ctx, ix, dst, sorted(at), trees) for dst, at in calls.items()]
    return sorted(out, key=lambda c: (not c.notable, c.calls[0], c.sid))


def _new_calls(ctx: Context, ix: Index, sid: str) -> Iterator[tuple[str, int]]:
    """(callee id, call line) of each call on a changed line of *sid* to a function, method or class outside tests."""
    added = ctx.added_by_file.get(ix.symbols[sid].file_path, set())
    for e in ix.outgoing.get(sid, []):
        line = (e.metadata or {}).get("call_line")
        dst = ix.symbols.get(e.target_id)
        if e.type == EdgeType.CALLS and line in added and dst is not None and dst.kind in _KINDS and not ix.is_test(dst):
            yield dst.id, line


def _callee(ctx: Context, ix: Index, sid: str, calls: list[tuple[str, int]], trees: dict[str, ast.Module | None]) -> Callee:
    node = ix.symbols[sid]
    c = Callee(sid, node.file_path, node.start_line or 1, calls)
    c.contract, c.notable = contract(ctx.head, node, _tree(ctx.head, node.file_path, trees))
    c.siblings = _siblings(ctx, ix, sid)
    return c


def _tree(snap: Snapshot, path: str, trees: dict[str, ast.Module | None]) -> ast.Module | None:
    if path not in trees:
        try:
            trees[path] = parse_python("\n".join(snap.lines(path)))
        except (SyntaxError, ValueError, RecursionError):
            trees[path] = None
    return trees[path]


def _siblings(ctx: Context, ix: Index, sid: str) -> list[tuple[str, str, int]]:
    """The other call sites of *sid* (not on the change's own lines), code before tests, files outside the change
    first, one per file before a second from the same file; at most SIBLINGS."""
    found: dict[tuple[str, int], str] = {}
    for e in ix.callers(sid):
        src = ix.symbols.get(e.source_id)
        line = (e.metadata or {}).get("call_line")
        if src is not None and line and line not in ctx.added_by_file.get(src.file_path, set()):
            found.setdefault((src.file_path, line), src.id)
    ranked = sorted(found.items(), key=lambda kv: (ix.is_test(ix.symbols[kv[1]]), ctx.changed_file(kv[0][0]), kv[0]))
    seen: set[str] = set()
    first, second = [], []
    for (path, line), src in ranked:
        (second if path in seen else first).append((src, path, line))
        seen.add(path)
    return (first + second)[:SIBLINGS]


# --- a contract ------------------------------------------------------------------------------------------------------


def contract(snap: Snapshot, node: Node, tree: ast.Module | None) -> tuple[list[str], bool]:
    """A callee's contract rows (its signature; ``doc:``, ``raises at N:``, ``returns at N:``; ``may fall off the
    end``) and whether one of them warns (a raise, a None / constant / empty return, a fall off the end). A class is
    read through its ``__init__``, with the class's own docstring first."""
    found = _def_of(tree, node) if tree is not None else None
    if found is None:
        return [snap.line(node.file_path, node.start_line).strip()[:SIGNATURE_CHARS]], False
    fn, doc = _read_through(found)
    lines = snap.lines(node.file_path)
    own = sorted(_own(fn), key=lambda n: getattr(n, "lineno", 0))
    warns = _raise_rows(own, lines) + _return_rows(own) + (["may fall off the end: returns None"] if _falls_off(fn, own) else [])
    return [_signature(lines, fn), *(["doc: " + doc] if doc else []), *warns], bool(warns)


_Def = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _read_through(found: _Def) -> tuple[_Def, str]:
    """The def a contract reads (a class's ``__init__`` when it has one) and the first docstring line ("" for none):
    the class's own, else its ``__init__``'s."""
    init = None
    if isinstance(found, ast.ClassDef):
        init = next((f for f in found.body if isinstance(f, _FUNCS) and f.name == "__init__"), None)
    doc = ast.get_docstring(found) or (ast.get_docstring(init) if init else None) or ""
    return init or found, (doc.strip().splitlines() or [""])[0][:LINE_CHARS]


def _raise_rows(own: list[ast.AST], lines: list[str]) -> list[str]:
    """``raises at N: <line>`` per raise or assert, a raise first in an ``if`` with that ``if``'s line before it."""
    guard = {id(b): n.lineno for n in own if isinstance(n, ast.If) for b in n.body[:1] if isinstance(b, ast.Raise)}
    rows = []
    for n in own:
        if isinstance(n, (ast.Raise, ast.Assert)):
            at = guard.get(id(n))
            text = _at(lines, n.lineno) if at in (None, n.lineno) else f"{_at(lines, at)} {_at(lines, n.lineno)}"
            rows.append(f"raises at {n.lineno}: {text}")
    return rows[:RAISES]


def _return_rows(own: list[ast.AST]) -> list[str]:
    """``returns at N: <value> (a value elsewhere)`` per return a caller may not expect: None from a function that
    returns a value elsewhere, a constant or an empty value from one that computes its value elsewhere. A predicate's
    True and False and a procedure's bare returns are not listed."""
    returns = [n for n in own if isinstance(n, ast.Return)]
    some = any(not _none(n.value) for n in returns)  # a value other than None somewhere
    real = any(not _plain(n.value) for n in returns)  # a computed value somewhere
    odd = [n for n in returns if (some if _none(n.value) else real and _plain(n.value))]
    return [f"returns at {n.lineno}: {_shown_value(n.value)} (a value elsewhere)" for n in odd][:RETURNS]


def _shown_value(value: ast.expr | None) -> str:
    return ast.unparse(value) if value is not None else "None"


def _none(value: ast.expr | None) -> bool:
    return value is None or (isinstance(value, ast.Constant) and value.value is None)


def _def_of(tree: ast.Module, node: Node) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
    a, b = span(node)
    for n in ast.walk(tree):
        if isinstance(n, (*_FUNCS, ast.ClassDef)) and n.name == node.name and a <= n.lineno <= b:
            return n
    return None


def _signature(lines: list[str], fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    """The def (or class) header, its lines joined: from its def line to the line before its body."""
    end = max(fn.lineno, fn.body[0].lineno - 1) if fn.body else fn.lineno
    text = " ".join(_at(lines, n) for n in range(fn.lineno, end + 1))
    return " ".join(text.split())[:SIGNATURE_CHARS]


def _own(fn: ast.AST) -> Iterator[ast.AST]:
    """Every node of *fn*'s body, nested defs, classes and lambdas left out."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        n = stack.pop()
        if isinstance(n, _SCOPES):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def _plain(value: ast.expr | None) -> bool:
    """A return of None, a constant, or an empty list, tuple, set or dict: what a caller may not expect."""
    if value is None or isinstance(value, ast.Constant):
        return True
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return not value.elts
    return isinstance(value, ast.Dict) and not value.keys


def _falls_off(fn: ast.AST, own: list[ast.AST]) -> bool:
    """A function that returns a value somewhere and can also reach its end (so returns None there); not a generator
    or ``__init__``. Only a plain last statement, a loop that can end, or an ``if`` with a branch that does so counts:
    a ``try`` or ``match`` at the end is never called a fall, nor a last call that leaves the process or an
    ``assert False``."""
    if not isinstance(fn, _FUNCS) or fn.name == "__init__" or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in own):
        return False
    gives = any(isinstance(n, ast.Return) and not _none(n.value) for n in own)
    return gives and _reaches_end(fn.body)


def _reaches_end(body: list[ast.stmt]) -> bool:
    last = body[-1] if body else None
    if last is None or isinstance(last, (ast.Return, ast.Raise, ast.Try, ast.Match)) or _stops(last):
        return False
    if isinstance(last, ast.If):
        return not last.orelse or _reaches_end(last.body) or _reaches_end(last.orelse)
    if isinstance(last, (ast.With, ast.AsyncWith)):
        return _reaches_end(last.body)
    if isinstance(last, (ast.For, ast.AsyncFor, ast.While)):
        return _loop_reaches_end(last)
    return True


def _stops(stmt: ast.stmt) -> bool:
    """A statement after which nothing runs: a call that leaves the process (``sys.exit``...), ``assert False``."""
    if isinstance(stmt, ast.Assert):
        return isinstance(stmt.test, ast.Constant) and not stmt.test.value
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and _dotted(stmt.value.func) in _EXITS


def _loop_reaches_end(loop: ast.For | ast.AsyncFor | ast.While) -> bool:
    """A loop with a ``break`` of its own can end past itself; else ``while True`` never ends, and a loop with an
    ``else`` ends where its ``else`` does."""
    if _breaks(loop):
        return True
    if isinstance(loop, ast.While) and isinstance(loop.test, ast.Constant) and loop.test.value:
        return False
    return _reaches_end(loop.orelse) if loop.orelse else True


def _breaks(loop: ast.For | ast.AsyncFor | ast.While) -> bool:
    """A ``break`` of this loop's own: in its body, not in a nested loop, def, class or lambda."""
    stack: list[ast.AST] = list(loop.body)
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Break):
            return True
        if not isinstance(n, (ast.For, ast.AsyncFor, ast.While, *_SCOPES)):
            stack.extend(ast.iter_child_nodes(n))
    return False


def _dotted(func: ast.expr) -> str:
    """``sys.exit`` for ``sys.exit``; "" for a callee that is not a dotted name."""
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    return ".".join([func.id, *reversed(parts)]) if isinstance(func, ast.Name) else ""


def _at(lines: list[str], n: int) -> str:
    return lines[n - 1].strip()[:LINE_CHARS] if 1 <= n <= len(lines) else ""


# --- what a prompt shows ---------------------------------------------------------------------------------------------


def contract_text(c: Callee) -> str:
    """``price (shop/pricing.py:4), called at shop/cart.py:9:`` then each contract row, indented."""
    where = ", ".join(f"{p}:{n}" for p, n in c.calls[:3]) + (", …" if len(c.calls) > 3 else "")
    return f"{c.name} ({c.path}:{c.line}), called at {where}:" + "".join(f"\n    {row}" for row in c.contract)


def sibling_text(ctx: Context, c: Callee, src: str, path: str, line: int) -> str:
    """``path:line in caller calls price:  <call line>`` and the AFTER lines that follow it in the caller."""
    lines = ctx.head.lines(path)
    end = min(span(ctx.hix.symbols[src])[1], line + AFTER)
    return f"{path}:{line} in {qual_of(src)} calls {c.name}:  {_at(lines, line)}" + "".join(
        f"\n    {_at(lines, n)}" for n in range(line + 1, end + 1) if _at(lines, n)
    )


def section(ctx: Context, peers: Peers | None = None) -> tuple[str, set[str]]:
    """The whole-change block: the contracts of the change's callees, each with its siblings (the best first, while
    they fit CALLS_TOKENS and MAX_CALLEES), then the fields part. ("", set()) when there is nothing to show."""
    peers = peers if peers is not None else find(ctx)
    calls, files = _calls_part(ctx, peers.callees)
    fields, field_files = data_sites.part(ctx, peers.sites)
    if not calls and not fields:
        return "", set()
    return HEADING + calls + fields, files | field_files


def _calls_part(ctx: Context, found: list[Callee]) -> tuple[str, set[str]]:
    head = "The repository's functions the change calls: their contracts, and how other code calls them:\n"
    blocks, files, left = [], set(), 0
    for c in found:
        also = "".join("\n    also " + sibling_text(ctx, c, *s).replace("\n", "\n    ") for s in c.siblings)
        block = "- " + contract_text(c) + also + "\n"
        if len(blocks) >= MAX_CALLEES or estimate_tokens(head + "".join(blocks) + block) > CALLS_TOKENS:
            left += 1
            continue
        blocks.append(block)
        files |= {c.path, *(p for _, p, _ in c.siblings)}
    if not blocks:
        return "", set()
    return head + "".join(blocks) + (f"- ({left} more called functions)\n" if left else ""), files


def for_unit(peers: Peers, spans: Iterable[tuple[str, int, int, str]]) -> tuple[list[Callee], list[tuple[Callee, tuple[str, str, int]]]]:
    """For one unit (*spans*: its shown spans; ``diff`` ones are its head changed lines): the callees its own changed
    lines call, and their siblings in turns (every callee's first, then every one's second...)."""
    own = [(path, a, b) for path, a, b, part in spans if part == "diff"]
    mine = [c for c in peers.callees if _called_in(c, own)]
    turns = zip_longest(*[[(c, s) for s in c.siblings] for c in mine])
    return mine, [pair for turn in turns for pair in turn if pair is not None]


def _called_in(c: Callee, own: list[tuple[str, int, int]]) -> bool:
    return any(p == path and a <= n <= b for p, n in c.calls for path, a, b in own)
