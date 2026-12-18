"""Facts about a changed Python symbol's OWN body, base vs head: what the change did inside the function.

Every other review fact points outside the diff (callers, callees, tests, history), so a bug inside the changed body
got none: on the held-out set all 4 golds code-intel had nothing for sat inside the symbol the change edits. The diff
shows the lines; these facts say what they MEAN, in kinds a reviewer checks:

- ``guard_removed``: an early exit (``if ..: raise/return/continue/break``), an ``assert`` or a ``try`` is gone;
- ``condition_changed``: an ``if`` / ternary / ``assert`` test is different (``<`` to ``<=``, ``and`` to ``or``, ...);
- ``default_changed``: a parameter's default is different, or added or dropped;
- ``except_widened``: a handler now catches a broader class (``Exception``, ``BaseException``, bare);
- ``except_swallowed``: a handler that raised now passes or returns quietly, or a new ``try`` does;
- ``return_changed``: a return now gives another shape (``None``, a tuple of other arity, another literal type), or
  the function can now fall off its end;
- ``read_before_set``: a local set on every path at the base is set only inside a branch at the head, then read;
- ``loop_bounds_changed``: a ``for`` loop's iterable (``range`` arguments, a slice) or a ``while`` test changed;
- ``state_mutated``: the head mutates a parameter, ``self.<attr>`` or a global the base only read;
- ``name_renamed_one_side``: a string key or attribute name changed here while the old one is still used elsewhere
  in the file.

Model-free and read-only: :func:`body_facts` takes a file's base and head source and pairs functions by qualified
name. Locals are renamed in order of first use before comparing, so a consistent rename, a reformat, a comment or a
docstring edit gives no fact; an added guard gives none either (only a removed one does). A symbol on one side only
gets none here.
"""

from __future__ import annotations

import ast
import copy
import difflib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TypeVar, cast

KINDS = (
    "guard_removed",
    "condition_changed",
    "default_changed",
    "except_widened",
    "except_swallowed",
    "return_changed",
    "read_before_set",
    "loop_bounds_changed",
    "state_mutated",
    "name_renamed_one_side",
    "unguarded_optional",
    "constant_changed",
    "export_changed",
)

RISK = {
    "guard_removed": "inputs the guard stopped now run on: an error or a wrong result where it used to stop early",
    "condition_changed": "callers relying on the old condition get the other branch, at the boundary or always",
    "default_changed": "every caller that omits the argument now gets the new value",
    "except_widened": "errors the old handler let through (bugs, cancellations, typos) are now caught here",
    "except_swallowed": "the error no longer reaches callers: they see a normal return and carry on",
    "return_changed": "callers that use the result get another shape, or None",
    "read_before_set": "on that path the name is unbound when read: UnboundLocalError",
    "loop_bounds_changed": "the loop runs a different number of times: an off-by-one, or items skipped",
    "state_mutated": "a caller that passes the object and reuses it sees it changed",
    "name_renamed_one_side": "code still using the old name, here or in other files, now misses the value",
    "unguarded_optional": "when the value is None, the attribute, item or call raises (AttributeError / TypeError)",
    "constant_changed": "every reader of the module-level value now gets the new one",
    "export_changed": "`from module import *` and code naming the dropped entry lose it",
}
MODULE = "<module>"
_OPTIONAL_CALLS = frozenset({"get", "match", "search", "fullmatch", "getenv"})

_MUTATORS = frozenset(
    {"append", "extend", "insert", "update", "pop", "popitem", "remove", "clear", "setdefault", "add", "discard", "sort", "reverse"}
)
_BROAD = frozenset({"Exception", "BaseException"})
_CONSTRUCTORS = frozenset({"__init__", "__new__", "__post_init__"})  # they own self: setting its attributes is their job
_RENAME_CUTOFF = 0.6  # on names lower-cased with underscores dropped; pairs are 1:1, the old name must still be used
_QUIET_CALLS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "log", "print", "critical"})
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
Fn = ast.FunctionDef | ast.AsyncFunctionDef
_N = TypeVar("_N", bound=ast.AST)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


@dataclass(frozen=True)
class BodyFact:
    path: str
    line: int  # head line, inside the changed symbol's head span
    symbol: str  # qualified name, e.g. "Cart.total"
    kind: str  # one of KINDS
    what: str  # what changed, quoting base -> head
    risk: str  # what can break
    base_line: int | None = None  # the base line it came from (the removed guard, the old condition, ...)


def body_facts(path: str, base: str | None, head: str | None) -> list[BodyFact]:
    """The facts about each function defined on both sides of *path* whose body changed, sorted by (line, kind)."""
    if not head:
        return []  # a deleted (or empty) file: nothing to read
    base = base or ""  # a new file: every function in it is new code (head-only kinds)
    try:
        b_tree, h_tree = ast.parse(base), ast.parse(head)
    except (SyntaxError, ValueError, RecursionError):
        return []
    b_funcs, h_funcs = dict(_functions(b_tree)), dict(_functions(h_tree))
    out: list[BodyFact] = []
    for qual, h_fn in h_funcs.items():
        b_fn = b_funcs.get(qual)
        if b_fn is None:
            out += _added(path, qual, h_fn, h_tree)  # new code: head-only kinds
            continue
        pair = _Pair(path, qual, b_fn, h_fn, head)
        if not pair.same():
            out += pair.facts()
    out += _module(path, b_tree, h_tree, head)
    return sorted(set(out), key=lambda f: (f.line, f.kind, f.what))


def _functions(tree: ast.Module) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Module functions and class methods (nested classes too) by qualified name; functions nested in a function are
    part of it."""

    def walk(nodes: list[ast.stmt], prefix: str) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
        for n in nodes:
            if isinstance(n, _FUNCS):
                yield prefix + n.name, n
            elif isinstance(n, ast.ClassDef):
                yield from walk(n.body, f"{prefix}{n.name}.")
            elif isinstance(n, (ast.If, ast.Try)):  # platform / import-guarded definitions
                yield from walk([*n.body, *getattr(n, "orelse", [])], prefix)

    yield from walk(tree.body, "")


def _own(node: ast.AST) -> Iterator[ast.AST]:
    """*node*'s descendants, not entering nested functions, classes or lambdas."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        n = stack.pop(0)
        yield n
        if not isinstance(n, _SCOPES):
            stack.extend(ast.iter_child_nodes(n))


def _dump(node: ast.AST | None) -> str:
    return ast.dump(node, annotate_fields=False, include_attributes=False) if node is not None else ""


def _ln(node: object) -> int:
    return int(getattr(node, "lineno", 0) or 0)


def _text(node: ast.AST | None, limit: int = 80) -> str:
    if node is None:
        return ""
    s = " ".join(ast.unparse(node).split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _canonical(fn: Fn, *, rename: bool = False) -> tuple[Fn, dict[int, ast.AST]]:
    """A copy of *fn* with its docstring dropped and comparisons in one direction (``b > a`` is ``a < b``, ``range(n)``
    is ``range(0, n, 1)``), and a map from each copy node's id to the original node (for quoting and lines). *rename*:
    also parameters and locals renamed ``v0, v1, ...`` in order of first use, which only says whether two bodies are the
    same up to a consistent rename: comparing parts that way would let one new local renumber every later name."""
    clone = copy.deepcopy(fn)
    back = {id(c): o for c, o in zip(ast.walk(clone), ast.walk(fn), strict=True)}
    body = clone.body
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        clone.body = body[1:] or [ast.Pass()]  # the docstring
    local = {a.arg for a in ast.walk(clone.args) if isinstance(a, ast.arg)}
    local |= {n.id for n in _own(clone) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    names: dict[str, str] = {}
    for n in ast.walk(clone) if rename else ():
        if isinstance(n, ast.arg) and n.arg in local:
            n.arg = names.setdefault(n.arg, f"v{len(names)}")
        elif isinstance(n, ast.Name) and n.id in local:
            n.id = names.setdefault(n.id, f"v{len(names)}")
    for n in ast.walk(clone):  # `b > a` is `a < b`; `x == y` is `y == x`
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            op, other = n.ops[0], n.comparators[0]
            if isinstance(op, (ast.Gt, ast.GtE)):
                n.left, n.comparators[0] = other, n.left
                n.ops[0] = ast.Lt() if isinstance(op, ast.Gt) else ast.LtE()
            elif isinstance(op, (ast.Eq, ast.NotEq, ast.Is, ast.IsNot)) and _dump(other) < _dump(n.left):
                n.left, n.comparators[0] = other, n.left
        elif isinstance(n, (ast.For, ast.AsyncFor)):
            n.iter = _range_normal(n.iter)
    clone.name = "f"
    return clone, back


def _range_normal(it: ast.expr) -> ast.expr:
    """``range(n)`` and ``range(0, n)`` are ``range(0, n, 1)``."""
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and not it.keywords and 1 <= len(it.args) <= 2:
        args = [ast.Constant(0), *it.args] if len(it.args) == 1 else list(it.args)
        return ast.Call(func=it.func, args=[*args, ast.Constant(1)], keywords=[])
    return it


class _Pair:
    """One function's base and head, compared kind by kind."""

    def __init__(self, path: str, qual: str, base: Fn, head: Fn, head_src: str) -> None:
        self.path, self.qual = path, qual
        self.b, self.b_back = _canonical(base)
        self.h, self.h_back = _canonical(head)
        self.b_orig, self.h_orig = base, head
        self.head_lines = head_src.splitlines()

    def same(self) -> bool:
        """The same body up to a consistent rename of locals, docstrings and comparison direction aside."""
        return _dump(_canonical(self.b_orig, rename=True)[0]) == _dump(_canonical(self.h_orig, rename=True)[0])

    def facts(self) -> list[BodyFact]:
        return [
            *self._guards_and_conditions(),
            *self._defaults(),
            *self._handlers(),
            *self._returns(),
            *self._unset(),
            *self._loops(),
            *self._mutations(),
            *self._renames(),
        ]

    # -- helpers -------------------------------------------------------------------------------------------------
    def _fact(self, kind: str, line: int, what: str, base_line: int | None = None) -> BodyFact:
        return BodyFact(self.path, line, self.qual, kind, what, RISK[kind], base_line)

    def _head_line(self, base_line: int) -> int:
        """The head line where a base line's code would be: same offset from the def, at the next head statement."""
        want = self.h_orig.lineno + (base_line - self.b_orig.lineno)
        end = self.h_orig.end_lineno or self.h_orig.lineno
        starts = sorted({_ln(n) for n in _own(self.h_orig) if isinstance(n, ast.stmt)})
        return next((s for s in starts if s >= want), min(want, end))

    def _orig(self, side: str, node: _N) -> _N:
        return cast("_N", (self.b_back if side == "b" else self.h_back).get(id(node), node))

    # -- guards and conditions -------------------------------------------------------------------------------------
    def _guards_and_conditions(self) -> list[BodyFact]:
        b_tests, h_tests = _tests(self.b), _tests(self.h)
        b_guards, h_guards = _guards(self.b), _guards(self.h)
        out: list[BodyFact] = []
        # a test whose statement survives with another test is a changed condition, not a removed guard
        b_only = _unmatched(b_tests, h_tests)
        h_only = _unmatched(h_tests, b_tests)
        paired: set[int] = set()
        for bt in b_only:
            match = next((ht for ht in h_only if ht[0] == bt[0] and ht[3] == bt[3] and id(ht[2]) not in paired), None)
            if match is None:
                continue
            paired.add(id(match[2]))
            b_node, h_node = self._orig("b", bt[2]), self._orig("h", match[2])
            if _text(b_node) == _text(h_node):
                continue
            kind = "loop_bounds_changed" if bt[0] == "while" else "condition_changed"
            out.append(self._fact(kind, h_node.lineno, f"{bt[0]} test `{_text(b_node)}` -> `{_text(h_node)}`", b_node.lineno))
        changed_tests = {bt[1] for bt in b_only if any(id(ht[2]) in paired for ht in h_only if ht[0] == bt[0] and ht[3] == bt[3])}
        gone = [g for g in _unmatched(b_guards, h_guards) if g[1] not in changed_tests]  # else: a changed condition
        spans = [(_ln(self._orig("b", g[2])), getattr(self._orig("b", g[2]), "end_lineno", 0) or 0) for g in gone]
        for g, (a, z) in zip(gone, spans, strict=True):
            if any(a2 <= a and z <= z2 and (a2, z2) != (a, z) for a2, z2 in spans):
                continue  # inside another guard the change removed: that one says it
            node = self._orig("b", g[2])
            out.append(self._fact("guard_removed", self._head_line(_ln(node)), f"base guard `{_text(node, 100)}` is gone", _ln(node)))
        return out

    def _defaults(self) -> list[BodyFact]:
        b, h = _defaults(self.b_orig.args), _defaults(self.h_orig.args)
        out = []
        for name in sorted(set(b) & set(h)):
            if _dump(b[name]) != _dump(h[name]):
                old = _text(b[name]) if b[name] is not None else "(no default)"
                new = _text(h[name]) if h[name] is not None else "(no default)"
                out.append(
                    self._fact("default_changed", self.h_orig.lineno, f"parameter `{name}` default `{old}` -> `{new}`", self.b_orig.lineno)
                )
        return out

    def _handlers(self) -> list[BodyFact]:
        b_tries = [n for n in _own(self.b) if isinstance(n, ast.Try)]
        h_tries = [n for n in _own(self.h) if isinstance(n, ast.Try)]
        b_by = {_dump(t.body[0]) if t.body else "": t for t in b_tries}
        out = []
        for ht in h_tries:
            bt = b_by.get(_dump(ht.body[0]) if ht.body else "")
            for i, hh in enumerate(ht.handlers):
                bh = bt.handlers[i] if bt is not None and i < len(bt.handlers) else None
                oh = self._orig("h", hh)
                if bh is not None and _narrower(bh.type, hh.type):
                    ob = self._orig("b", bh)
                    out.append(
                        self._fact(
                            "except_widened",
                            oh.lineno,
                            f"`except {_text(ob.type) if ob.type else ''}` -> `except {_text(oh.type) if oh.type else ''}`".replace(
                                " `", "`"
                            ).replace("except`", "except `"),
                            ob.lineno,
                        )
                    )
                if _quiet(hh) and ((bh is None and bt is None) or (bh is not None and not _quiet(bh))):
                    was = "a new try whose handler" if bh is None else f"the handler that used to `{_text(self._orig('b', bh.body[0]))}`"
                    out.append(
                        self._fact(
                            "except_swallowed",
                            oh.lineno,
                            f"{was} now ends quietly: `{_text(oh.body[0])}`",
                            self._orig("b", bh).lineno if bh is not None else None,
                        )
                    )
        return out

    def _returns(self) -> list[BodyFact]:
        b_shapes = Counter(_shape(r.value) for r in _own(self.b) if isinstance(r, ast.Return))
        h_returns = [r for r in _own(self.h) if isinstance(r, ast.Return)]
        out = []
        seen = set()
        for r in h_returns:
            shape = _shape(r.value)
            if shape in b_shapes or shape in seen or not b_shapes or not _shape_change(shape, b_shapes):
                continue
            seen.add(shape)
            o = self._orig("h", r)
            out.append(
                self._fact(
                    "return_changed",
                    _ln(o),
                    f"a return now gives {shape} (`{_text(o)}`); the base returned {', '.join(sorted(b_shapes))}",
                )
            )
        if _ends_in_exit(self.b_orig.body) and not _ends_in_exit(self.h_orig.body) and b_shapes and "None" not in b_shapes:
            last = self.h_orig.body[-1]
            out.append(
                self._fact(
                    "return_changed",
                    last.end_lineno or _ln(last),
                    "the function can now fall off its end and return None; every base path returned a value",
                )
            )
        return out

    def _unset(self) -> list[BodyFact]:
        b_top, h_top = _top_assigned(self.b_orig), _top_assigned(self.h_orig)
        out = []
        for name in sorted(b_top - h_top):
            nested = _nested_assign(self.h_orig, name)
            if nested is None:
                continue
            holder = next(s for s in self.h_orig.body if any(m is nested for m in _own(s)))
            if _always_assigns(holder, name):
                continue
            read = next(
                (
                    n
                    for n in _own(self.h_orig)
                    if isinstance(n, ast.Name)
                    and n.id == name
                    and isinstance(n.ctx, ast.Load)
                    and _ln(n) > (holder.end_lineno or _ln(holder))
                ),
                None,
            )
            if read is None:
                continue
            out.append(
                self._fact(
                    "read_before_set",
                    _ln(read),
                    f"`{name}` is set only inside a branch (line {_ln(nested)}) and read here; the base set it on every path",
                    None,
                )
            )
        return out

    def _loops(self) -> list[BodyFact]:
        b_loops = {_dump(f.target): f for f in _own(self.b) if isinstance(f, (ast.For, ast.AsyncFor))}
        out = []
        for hf in (f for f in _own(self.h) if isinstance(f, (ast.For, ast.AsyncFor))):
            bf = b_loops.get(_dump(hf.target))
            if bf is not None and _dump(bf.iter) != _dump(hf.iter) and _shares_a_name(bf.iter, hf.iter):
                ob, oh = self._orig("b", bf), self._orig("h", hf)
                out.append(self._fact("loop_bounds_changed", oh.lineno, f"loop over `{_text(ob.iter)}` -> `{_text(oh.iter)}`", ob.lineno))
        return out

    def _mutations(self) -> list[BodyFact]:
        params = {a.arg for a in ast.walk(self.h_orig.args) if isinstance(a, ast.arg)}
        globs = {n for g in _own(self.h_orig) if isinstance(g, ast.Global) for n in g.names}
        b = {k for k, _ in _mutates(self.b_orig, params, globs)}
        out, seen = [], set()
        for key, node in _mutates(self.h_orig, params, globs):
            if key in b or key in seen or (key.startswith("self.") and self.h_orig.name in _CONSTRUCTORS):
                continue
            seen.add(key)
            out.append(self._fact("state_mutated", _ln(node), f"now mutates `{key}`: `{_text(node)}` (the base did not)"))
        return out

    def _renames(self) -> list[BodyFact]:
        b, h = _names_used(self.b_orig), _names_used(self.h_orig)
        gone, new = set(b) - set(h), set(h) - set(b)
        out = []
        file_rest = "\n".join(
            line for i, line in enumerate(self.head_lines, 1) if not (self.h_orig.lineno <= i <= (self.h_orig.end_lineno or 0))
        )
        taken: set[str] = set()
        for old in sorted(gone):
            close = _closest(old[1], [n[1] for n in new if n[0] == old[0] and n[1] not in taken])
            if not close or not _still_used(old, file_rest):
                continue
            taken.add(close[0])
            node = h[(old[0], close[0])]
            out.append(
                self._fact(
                    "name_renamed_one_side",
                    _ln(node),
                    f"{old[0]} `{old[1]}` -> `{close[0]}` here, while `{old[1]}` is still used elsewhere in the file",
                    b[old].lineno,
                )
            )
        return out


# -- new code (head only) ----------------------------------------------------------------------------------------------
def _added(path: str, qual: str, fn: Fn, tree: ast.Module) -> list[BodyFact]:
    """Head-only kinds for a function the base does not have."""
    fact = lambda kind, line, what: BodyFact(path, line, qual, kind, what, RISK[kind])  # noqa: E731
    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    globs = {n for g in _own(fn) if isinstance(g, ast.Global) for n in g.names} | _module_names(tree)
    out = [fact("unguarded_optional", line, what) for line, what in _unguarded(fn)]
    out += [
        fact("except_swallowed", h.lineno, f"a new handler `except {_text(h.type) if h.type else ''}` ends silently: `{_text(h.body[0])}`")
        for t in _own(fn)
        if isinstance(t, ast.Try)
        for h in t.handlers
        if _silent(h)
    ]
    out += [fact("read_before_set", line, what) for line, what in _unset_head(fn, params)]
    seen: set[str] = set()
    for key, node in _mutates(fn, params - {"self", "cls"}, globs & _globals_written(fn)):
        if key.startswith("self.") or key in seen:
            continue
        seen.add(key)
        out.append(fact("state_mutated", _ln(node), f"mutates `{key}`, which it does not own: `{_text(node)}`"))
    return out


def _module(path: str, base: ast.Module, head: ast.Module, head_src: str) -> list[BodyFact]:
    """The module body (statements outside any def or class) as one unit, ``<module>``."""
    fact = lambda kind, line, what, b=None: BodyFact(path, line, MODULE, kind, what, RISK[kind], b)  # noqa: E731
    out: list[BodyFact] = []
    b_consts, h_consts = _constants(base), _constants(head)
    for name, h_node in h_consts.items():
        b_node = b_consts.get(name)
        if b_node is None or _dump(b_node.value) == _dump(h_node.value):
            continue
        if name == "__all__":
            lost = _strings(b_node.value) - _strings(h_node.value)
            if lost:
                out.append(fact("export_changed", h_node.lineno, f"`__all__` no longer lists {', '.join(sorted(lost))}", b_node.lineno))
            continue
        if (name.startswith("__") and name.endswith("__")) or _docs_conf(path):
            continue  # `__version__` bumps every release; Sphinx settings are not code a caller reads
        renamed = _key_renames(b_node.value, h_node.value, head_src, h_node)
        out += [
            fact(
                "name_renamed_one_side",
                h_node.lineno,
                f"`{name}` key `{old}` -> `{new}`, while `{old}` is still read in this file",
                b_node.lineno,
            )
            for old, new in renamed
        ]
        if not renamed:
            out.append(
                fact("constant_changed", h_node.lineno, f"`{name}` = `{_text(b_node.value)}` -> `{_text(h_node.value)}`", b_node.lineno)
            )
    b_tries = {_dump(t.body[0]) if t.body else "": t for t in base.body if isinstance(t, ast.Try)}
    for ht in (t for t in head.body if isinstance(t, ast.Try)):
        bt = b_tries.get(_dump(ht.body[0]) if ht.body else "")
        for i, hh in enumerate(ht.handlers):
            bh = bt.handlers[i] if bt is not None and i < len(bt.handlers) else None
            if bh is not None and _narrower(bh.type, hh.type):
                out.append(
                    fact(
                        "except_widened",
                        hh.lineno,
                        f"`except {_text(bh.type) if bh.type else ''}` -> `except {_text(hh.type) if hh.type else ''}`",
                        bh.lineno,
                    )
                )
            if _silent(hh) and (bh is None or not _silent(bh)):
                out.append(
                    fact(
                        "except_swallowed",
                        hh.lineno,
                        f"a module-level handler now ends silently: `{_text(hh.body[0])}`",
                        bh.lineno if bh else None,
                    )
                )
    new_stmts = [
        s
        for s in head.body
        if not isinstance(s, (*_FUNCS, ast.ClassDef, ast.Import, ast.ImportFrom)) and _dump(s) not in {_dump(b) for b in base.body}
    ]
    if new_stmts:
        shell = ast.Module(body=new_stmts, type_ignores=[])
        out += [fact("unguarded_optional", line, what) for line, what in _unguarded(shell)]
    return out


# -- pure helpers ----------------------------------------------------------------------------------------------------
def _tests(fn: ast.AST) -> list[tuple[str, str, ast.expr, str]]:
    """(statement kind, test dump, test node, what the statement does) for every if / while / ternary / assert."""
    out = []
    for n in _own(fn):
        if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            kind = {ast.If: "if", ast.While: "while", ast.IfExp: "ternary", ast.Assert: "assert"}[type(n)]
            body = getattr(n, "body", None)
            then = _dump(body[0]) if isinstance(body, list) and body else _dump(body) if isinstance(body, ast.AST) else ""
            out.append((kind, _dump(n.test), n.test, then))
    return out


def _guards(fn: ast.AST) -> list[tuple[str, str, ast.stmt]]:
    """(kind, signature, node) for every early exit, assert and try in *fn*'s own body."""
    out = []
    for n in _own(fn):
        if isinstance(n, ast.If) and n.body and isinstance(n.body[-1], (ast.Raise, ast.Return, ast.Continue, ast.Break)):
            out.append(("if", _dump(n.test), n))
        elif isinstance(n, ast.Assert):
            out.append(("assert", _dump(n.test), n))
        elif isinstance(n, ast.Try) and n.handlers:
            out.append(("try", _dump(n.body[0]) if n.body else "", n))  # a handler change is except_widened
    return out


def _unmatched(xs: list, ys: list) -> list:
    """The items of *xs* (by their first two fields) that *ys* does not have, as many times as they are missing."""
    left = Counter((y[0], y[1]) for y in ys)
    out = []
    for x in xs:
        if left[(x[0], x[1])] > 0:
            left[(x[0], x[1])] -= 1
        else:
            out.append(x)
    return out


def _defaults(args: ast.arguments) -> dict[str, ast.expr | None]:
    pos = [*args.posonlyargs, *args.args]
    out: dict[str, ast.expr | None] = {a.arg: None for a in pos}
    for a, d in zip(pos[len(pos) - len(args.defaults) :], args.defaults, strict=True):
        out[a.arg] = d
    for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        out[a.arg] = d
    return out


def _names(t: ast.expr | None) -> set[str]:
    if t is None:
        return {""}
    elts = t.elts if isinstance(t, ast.Tuple) else [t]
    return {e.id if isinstance(e, ast.Name) else e.attr if isinstance(e, ast.Attribute) else _dump(e) for e in elts}


def _narrower(base: ast.expr | None, head: ast.expr | None) -> bool:
    """The head handler catches a broader class than the base one: bare, Exception or BaseException where it was not."""
    b, h = _names(base), _names(head)
    broad = lambda s: "" in s or bool(s & _BROAD)  # noqa: E731
    return (broad(h) and not broad(b)) or ("" in h and "" not in b)


def _quiet(handler: ast.ExceptHandler) -> bool:
    """A handler that ends without raising: only pass / continue / break / a constant return / a log call."""
    for s in handler.body:
        if isinstance(s, (ast.Pass, ast.Continue, ast.Break)):
            continue
        if isinstance(s, ast.Return) and (s.value is None or isinstance(s.value, ast.Constant)):
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant):
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call):
            f = s.value.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if name in _QUIET_CALLS:
                continue
        return False
    return True


def _shape(v: ast.expr | None) -> str:
    if v is None or (isinstance(v, ast.Constant) and v.value is None):
        return "None"
    if isinstance(v, ast.Tuple):
        return f"a {len(v.elts)}-tuple"
    if isinstance(v, (ast.List, ast.ListComp)):
        return "a list"
    if isinstance(v, (ast.Dict, ast.DictComp)):
        return "a dict"
    if isinstance(v, (ast.Set, ast.SetComp)):
        return "a set"
    if isinstance(v, ast.Constant):
        return f"a {type(v.value).__name__} literal"
    if isinstance(v, ast.JoinedStr):
        return "a str literal"
    if isinstance(v, (ast.Compare, ast.BoolOp)) or (isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not)):
        return "a bool"
    return "a value"


def _shape_change(new: str, base: Counter[str]) -> bool:
    """*new* is a different shape from every base return: None and tuple arity always tell; against a base that
    returned an unknown value ("a value"), a literal of some type tells nothing."""
    if new == "None" or (new.endswith("-tuple") and any(b.endswith("-tuple") for b in base)):
        return True
    return "a value" not in base


def _ends_in_exit(body: list[ast.stmt]) -> bool:
    last = body[-1] if body else None
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return _ends_in_exit(last.body) and _ends_in_exit(last.orelse)
    if isinstance(last, ast.Try):
        return _ends_in_exit(last.body) and all(_ends_in_exit(h.body) for h in last.handlers)
    return False


def _top_assigned(fn: Fn) -> set[str]:
    out = set()
    for s in fn.body:
        for t in (
            s.targets
            if isinstance(s, ast.Assign)
            else [s.target]
            if isinstance(s, (ast.AnnAssign, ast.AugAssign)) and s.value is not None
            else []
        ):
            out |= {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}
    return out


def _nested_assign(fn: Fn, name: str) -> ast.Name | None:
    """The first assignment of *name* inside a branch, loop, try or with of *fn* (not at its top level)."""
    top = {id(s) for s in fn.body}
    for s in fn.body:
        if id(s) in top and isinstance(s, (ast.If, ast.For, ast.While, ast.Try, ast.With, ast.AsyncFor, ast.AsyncWith)):
            for n in _own(s):
                if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store):
                    return n
    return None


def _root(node: ast.expr) -> ast.expr:
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node


def _key(target: ast.expr, params: set[str], globs: set[str]) -> str | None:
    """``x`` for a parameter or global *x* being mutated, ``self.attr`` for an attribute of self; else None."""
    root = _root(target)
    if not isinstance(root, ast.Name):
        return None
    if root.id == "self" and isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        return f"self.{target.attr}"
    if (root.id in params and root.id != "self") or root.id in globs:
        return root.id
    return None


def _mutates(fn: ast.AST, params: set[str], globs: set[str]) -> Iterator[tuple[str, ast.AST]]:
    for n in _own(fn):
        targets: list[ast.expr] = []
        if isinstance(n, (ast.Assign, ast.AugAssign)) or (isinstance(n, ast.AnnAssign) and n.value is not None):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            targets = [t for t in targets if isinstance(t, (ast.Attribute, ast.Subscript))]
        elif isinstance(n, ast.Delete):
            targets = [t for t in n.targets if isinstance(t, (ast.Attribute, ast.Subscript))]
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUTATORS:
            targets = [n.func.value]
        for t in targets:
            key = _key(t, params, globs)
            if key is not None:
                yield key, n


def _names_used(fn: ast.AST) -> dict[tuple[str, str], ast.expr]:
    """String subscript keys and attribute names in *fn*'s own body, first use of each."""
    out: dict[tuple[str, str], ast.expr] = {}
    for n in _own(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
            out.setdefault(("key", n.slice.value), n)
        elif isinstance(n, ast.Dict):
            for k in n.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    out.setdefault(("key", k.value), k)
        elif isinstance(n, ast.Attribute):
            out.setdefault(("attribute", n.attr), n)
    return out


def _still_used(old: tuple[str, str], text: str) -> bool:
    """The old key (quoted) or attribute (a whole word after a dot) still appears in *text*."""
    kind, name = old
    if kind == "key":
        return f"'{name}'" in text or f'"{name}"' in text
    return re.search(rf"\.{re.escape(name)}\b", text) is not None


def _shares_a_name(a: ast.expr, b: ast.expr) -> bool:
    names = lambda e: {n.id for n in ast.walk(e) if isinstance(n, ast.Name)}  # noqa: E731
    return bool(names(a) & names(b))


def _silent(handler: ast.ExceptHandler) -> bool:
    """Only pass / continue / break / a constant return: no raise, and no logging of the exception."""
    return all(
        isinstance(s, (ast.Pass, ast.Continue, ast.Break))
        or (isinstance(s, ast.Return) and (s.value is None or isinstance(s.value, ast.Constant)))
        or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        for s in handler.body
    )


def _module_names(tree: ast.Module) -> set[str]:
    return {
        t.id
        for s in tree.body
        if isinstance(s, (ast.Assign, ast.AnnAssign))
        for t in (s.targets if isinstance(s, ast.Assign) else [s.target])
        if isinstance(t, ast.Name)
    }


def _globals_written(fn: ast.AST) -> set[str]:
    """Module names *fn* mutates in place (no ``global`` needed for ``X.append`` or ``X[k] = v``) or declares global."""
    roots = [_root(t) for t in _all_store_targets(fn)]
    return {n for g in _own(fn) if isinstance(g, ast.Global) for n in g.names} | {r.id for r in roots if isinstance(r, ast.Name)}


def _all_store_targets(fn: ast.AST) -> Iterator[ast.expr]:
    for n in _own(fn):
        if isinstance(n, ast.Assign):
            yield from (t for t in n.targets if isinstance(t, (ast.Attribute, ast.Subscript)))
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign)) and isinstance(n.target, (ast.Attribute, ast.Subscript)):
            yield n.target
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUTATORS:
            yield n.func.value


def _optional_source(v: ast.expr | None) -> bool:
    """A value that can be None: ``x.get(k)`` (no non-None default), ``re.match(..)``, ``os.getenv(..)``, ``next(it, None)``."""
    if not isinstance(v, ast.Call):
        return False
    f = v.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if name == "next":
        return len(v.args) == 2 and isinstance(v.args[1], ast.Constant) and v.args[1].value is None
    if name == "get" or name == "getenv":
        return len(v.args) < 2 or (isinstance(v.args[1], ast.Constant) and v.args[1].value is None)
    return name in _OPTIONAL_CALLS


def _unguarded(scope: ast.AST) -> list[tuple[int, str]]:
    """Names bound to a maybe-None value (or a parameter defaulting to None) then used as ``x.attr`` / ``x[..]`` /
    ``x(..)`` with no test of that name anywhere before the use."""
    maybe: dict[str, int] = {}
    args = getattr(scope, "args", None)
    if isinstance(args, ast.arguments):
        for name, d in _defaults(args).items():
            if isinstance(d, ast.Constant) and d.value is None:
                maybe[name] = _ln(scope)
    for n in _own(scope):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and _optional_source(n.value):
            maybe.setdefault(n.targets[0].id, _ln(n))
    tested = {}
    for n in _own(scope):
        test = n.test if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)) else n if isinstance(n, ast.BoolOp) else None
        if test is not None:
            for m in ast.walk(test):
                if isinstance(m, ast.Name):
                    tested.setdefault(m.id, _ln(n))
    out, seen = [], set()
    for n in _own(scope):
        base = n.value if isinstance(n, (ast.Attribute, ast.Subscript)) else n.func if isinstance(n, ast.Call) else None
        if isinstance(base, ast.Name) and base.id in maybe and base.id not in seen and _ln(n) >= maybe[base.id]:
            if tested.get(base.id, 10**9) <= _ln(n):
                continue
            seen.add(base.id)
            out.append((_ln(n), f"`{base.id}` can be None (set line {maybe[base.id]}) and is used unchecked: `{_text(n)}`"))
    return out


def _unset_head(fn: Fn, params: set[str]) -> list[tuple[int, str]]:
    """New code: a local set only inside a branch, loop, try or with, then read at the top level after it."""
    top = _top_assigned(fn)
    out = []
    names = {n.id for n in _own(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)} - top - params
    for name in sorted(names):
        nested = _nested_assign(fn, name)
        if nested is None:
            continue
        holder = next(s for s in fn.body if any(m is nested for m in _own(s)))
        if isinstance(holder, (ast.For, ast.AsyncFor)) and isinstance(holder.target, ast.Name) and holder.target.id == name:
            continue  # a loop variable
        later = [s for s in fn.body if s.lineno > (holder.end_lineno or _ln(holder))]
        read = next(
            (m for s in later for m in [s, *_own(s)] if isinstance(m, ast.Name) and m.id == name and isinstance(m.ctx, ast.Load)), None
        )
        if read is not None and not _always_assigns(holder, name):
            out.append((_ln(read), f"`{name}` is set only inside the block at line {_ln(holder)} and read here"))
    return out


def _always_assigns(block: ast.stmt, name: str) -> bool:
    """Every path through *block* assigns *name* or leaves (return / raise / continue / break)."""
    return _all_paths_assign([block], name)


def _all_paths_assign(body: list[ast.stmt], name: str) -> bool:
    for s in body:
        if _assigns_here(s, name) or isinstance(s, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
            return True
        if isinstance(s, ast.If) and _all_paths_assign(s.body, name) and _all_paths_assign(s.orelse, name):
            return True
        if isinstance(s, ast.Try) and (
            _all_paths_assign(s.finalbody, name)
            or (_all_paths_assign(s.body, name) and all(_all_paths_assign(h.body, name) for h in s.handlers))
        ):
            return True
        if isinstance(s, (ast.With, ast.AsyncWith)) and _all_paths_assign(s.body, name):
            return True
    return False


def _assigns_here(s: ast.stmt, name: str) -> bool:
    """*s* itself binds *name* (not a statement nested in it): an assignment, a ``with .. as``, an import."""
    targets: list[ast.AST] = []
    if isinstance(s, ast.Assign):
        targets = list(s.targets)
    elif isinstance(s, (ast.AnnAssign, ast.AugAssign)) and (s.value is not None or isinstance(s, ast.AugAssign)):
        targets = [s.target]
    elif isinstance(s, (ast.With, ast.AsyncWith)):
        targets = [i.optional_vars for i in s.items if i.optional_vars is not None]
    elif isinstance(s, (ast.Import, ast.ImportFrom)):
        return any((a.asname or a.name.split(".")[0]) == name for a in s.names)
    return any(isinstance(m, ast.Name) and m.id == name for t in targets for m in ast.walk(t))


def _constants(tree: ast.Module) -> dict[str, ast.Assign]:
    """Module-level ``NAME = <literal>`` (a constant, or a dict / list / tuple / set of literals), by name."""
    out = {}
    for s in tree.body:
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            try:
                ast.literal_eval(s.value)
            except (ValueError, TypeError, SyntaxError, RecursionError):
                continue
            out[s.targets[0].id] = s
    return out


def _strings(v: ast.expr) -> set[str]:
    return {e.value for e in ast.walk(v) if isinstance(e, ast.Constant) and isinstance(e.value, str)}


def _key_renames(b: ast.expr, h: ast.expr, head_src: str, h_node: ast.stmt) -> list[tuple[str, str]]:
    """Dict keys renamed between *b* and *h* whose old name is still read elsewhere in the head file."""
    if not (isinstance(b, ast.Dict) and isinstance(h, ast.Dict)):
        return []
    keys = lambda d: {k.value for k in d.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}  # noqa: E731
    gone, new = keys(b) - keys(h), keys(h) - keys(b)
    rest = "\n".join(
        line for i, line in enumerate(head_src.splitlines(), 1) if not (h_node.lineno <= i <= (h_node.end_lineno or h_node.lineno))
    )
    out = []
    for old in sorted(gone):
        close = _closest(old, sorted(new - {n for _, n in out}))
        if close and _still_used(("key", old), rest):
            out.append((old, close[0]))
    return out


def _closest(name: str, candidates: list[str]) -> list[str]:
    """The candidate most like *name* (``user_id`` ~ ``userId``), as a one-item list, or []."""
    norm = lambda x: x.lower().replace("_", "")  # noqa: E731
    by_norm = {norm(c): c for c in candidates}
    hit = difflib.get_close_matches(norm(name), list(by_norm), n=1, cutoff=_RENAME_CUTOFF)
    return [by_norm[hit[0]]] if hit else []


def _docs_conf(path: str) -> bool:
    parts = path.split("/")
    return parts[-1] == "conf.py" and any(p.startswith("doc") for p in parts[:-1])
