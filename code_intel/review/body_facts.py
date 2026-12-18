"""Facts about a changed Python symbol's OWN body, base vs head: what the change did inside the code it edits.

Every other review fact points outside the diff (callers, callees, tests, history), so a bug inside the changed body
got none: on the held-out set all 4 golds code-intel had nothing for sat inside the code the change edits, most of
them in module-level statements, some in new code. The diff shows the lines; these facts say what they MEAN, in kinds
a reviewer checks. Three settings:

A function on both sides (base vs head):

- ``guard_removed``: an early exit (``if ..: raise/return/continue/break``), an ``assert`` or a ``try`` is gone (only
  the outermost of guards removed together);
- ``condition_changed``: an ``if`` / ternary / ``assert`` test is different (``<`` to ``<=``, ``and`` to ``or``, ...),
  not when one helper it names was only renamed in the file;
- ``default_changed``: a parameter's default is different or dropped (one added changes no existing caller);
- ``except_widened``: a handler now catches a broader class (``Exception``, ``BaseException``, bare);
- ``except_swallowed``: a handler that raised now ends quietly, or a new ``try`` does;
- ``return_changed``: a return now gives another shape (``None``, a tuple of other arity, another literal type), or
  the function can now fall off its end;
- ``read_before_set``: a local set on every path at the base is set only inside a branch at the head, then read;
- ``loop_bounds_changed``: a ``for`` loop's iterable (``range`` arguments, a slice) or a ``while`` test changed;
- ``state_mutated``: the head mutates a parameter or a global (never ``self`` or ``cls``: a method's own object);
- ``name_renamed_one_side``: a string key or attribute name changed here while the old one is still used elsewhere
  in the file.

A function the base does not have (head only): ``unguarded_optional`` (a maybe-None value used unchecked),
``except_swallowed``, ``read_before_set``, ``state_mutated`` (a parameter or a global, never self).

The module body as one unit, ``<module>``: ``constant_changed``, ``export_changed`` (``__all__`` lost an entry), a
config key renamed on one side (``name_renamed_one_side``), a module-level handler widened or swallowed, and
``unguarded_optional`` in new module statements.

Module statements (their own switch, ``MODULE_KINDS``): ``import_time_effect`` (a module-level call or expression that
now runs at import, new or changed; moved is the same), ``module_value_changed`` (a module or class value changed where
``constant_changed`` does not reach: annotated, computed, an ``X["k"]`` item, inside if / try / with, a class default),
``constant_added`` (a new UPPER_CASE name computed at import) and ``import_retargeted`` (a name now imported from
another module). Statements under ``if __name__ == "__main__":`` never run at import and are left out.

Model-free and read-only: :func:`body_facts` takes a file's base and head source and pairs functions by qualified
name. A body the same up to a consistent rename of its locals, a reformat, a comment or a docstring gives no fact;
an added guard gives none either (only a removed one does). A new file is all new code. Inside a function, a test is
paired with its base twin by kind and by the first statement it guards, and a try by its first statement; when that
statement changed too, the tests (or tries) left over are paired one kind at a time in line order when both sides have
as many, so a test changed with its branch is a changed condition and a try with a new first statement is no removed
guard.
"""

from __future__ import annotations

import ast
import copy
import difflib
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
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
    "import_time_effect",
    "module_value_changed",
    "constant_added",
    "import_retargeted",
)
MODULE_KINDS = frozenset({"import_time_effect", "module_value_changed", "constant_added", "import_retargeted"})  # their own switch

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
    "import_time_effect": "it runs whenever the module is imported, in every importer, tests and tools included: a registration, "
    "patch, I/O or environment read at import",
    "module_value_changed": "every reader of the module or class value now gets the new one",
    "constant_added": "computed once at import and fixed for the process: if what it reads (environment, files, other modules) "
    "differs or is not ready then, every reader gets that value",
    "import_retargeted": "every use of the name in this file now gets the other module's object, with its own behaviour",
}
MODULE = "<module>"

_OPTIONAL_CALLS = frozenset({"get", "match", "search", "fullmatch", "getenv"})
_MUTATORS = frozenset(
    {"append", "extend", "insert", "update", "pop", "popitem", "remove", "clear", "setdefault", "add", "discard", "sort", "reverse"}
)
_BROAD = frozenset({"Exception", "BaseException"})
_RECEIVERS = frozenset({"self", "cls"})  # a method's own object: setting its state is the method's job
_RENAME_CUTOFF = 0.6  # on names lower-cased with underscores dropped; pairs are 1:1, the old name must still be used
_QUIET_CALLS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "log", "print", "critical"})
_EXITS = (ast.Raise, ast.Return, ast.Continue, ast.Break)
_TRY_STAR: tuple[type, ...] = (ast.TryStar,) if hasattr(ast, "TryStar") else ()
_BUILTIN_TYPES = frozenset(
    {"list", "dict", "tuple", "set", "frozenset", "type", "int", "str", "bytes", "float", "bool", "complex", "object"}
)
_TYPING_HOMES = frozenset({"typing", "typing_extensions", "collections.abc", "collections"})
# calls whose result is a module-level helper, not a value read at import: typing constructs and loggers
_QUIET_MAKERS = frozenset(
    {"TypeVar", "ParamSpec", "TypeVarTuple", "NewType", "NamedTuple", "namedtuple", "TypedDict", "TypeAliasType", "getLogger", "get_logger"}
)
_BLOCKS = (ast.If, ast.For, ast.While, ast.Try, ast.With, ast.AsyncFor, ast.AsyncWith)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_TEST_KIND: dict[type, str] = {ast.If: "if", ast.While: "while", ast.IfExp: "ternary", ast.Assert: "assert"}
_SHAPES: tuple[tuple[tuple[type, ...], str], ...] = (
    ((ast.List, ast.ListComp), "a list"),
    ((ast.Dict, ast.DictComp), "a dict"),
    ((ast.Set, ast.SetComp), "a set"),
    ((ast.JoinedStr,), "a str literal"),
    ((ast.Compare, ast.BoolOp), "a bool"),
)
Fn = ast.FunctionDef | ast.AsyncFunctionDef
_N = TypeVar("_N", bound=ast.AST)
_Test = tuple[str, str, ast.expr, str]  # (statement kind, test dump, test node, what the statement does)
_Guard = tuple[str, str, ast.stmt]  # (kind, signature, node)
_Place = Callable[[ast.AST], str]  # a node -> the kinds of the statements holding it in its function


@dataclass(frozen=True)
class BodyFact:
    path: str
    line: int  # head line, inside the changed symbol's head span
    symbol: str  # qualified name, e.g. "Cart.total", or "<module>"
    kind: str  # one of KINDS
    what: str  # what changed, quoting base -> head
    risk: str  # what can break
    base_line: int | None = None  # the base line it came from (the removed guard, the old condition, ...)
    name: str = ""  # module statements: the module-level name whose readers matter ("" = the whole module)


def body_facts(path: str, base: str | None, head: str | None) -> list[BodyFact]:
    """The facts about each changed function, each new function and the module body of *path*, by (line, kind)."""
    if not head:
        return []  # a deleted (or empty) file: nothing to read
    try:
        b_tree, h_tree = ast.parse(base or ""), ast.parse(head)  # no base: a new file, all of it new code
    except (SyntaxError, ValueError, RecursionError):
        return []
    b_funcs, names = _paired_defs(b_tree), _file_names(h_tree)
    out: list[BodyFact] = []
    for key, h_fn in _paired_defs(h_tree).items():
        qual, b_fn = key[0], b_funcs.get(key)
        if b_fn is None:
            out += _added(path, qual, h_fn, h_tree)
        else:
            out += _Pair(path, qual, b_fn, h_fn, head, names).facts()
    out += _module(path, b_tree, h_tree, head)
    return sorted(set(out), key=lambda f: (f.line, f.kind, f.what))


# -- reading the trees -------------------------------------------------------------------------------------------------
def _functions(tree: ast.Module) -> Iterator[tuple[str, Fn]]:
    """Module functions and class methods (nested classes too) by qualified name; a function nested in a function is
    part of it. Definitions under a module-level ``if`` / ``try`` (platform or import guards) count too."""

    def walk(nodes: list[ast.stmt], prefix: str) -> Iterator[tuple[str, Fn]]:
        for n in nodes:
            if isinstance(n, _FUNCS):
                yield prefix + n.name, n
            elif isinstance(n, ast.ClassDef):
                yield from walk(n.body, f"{prefix}{n.name}.")
            elif isinstance(n, (ast.If, ast.Try)):
                yield from walk([*n.body, *n.orelse], prefix)

    yield from walk(tree.body, "")


def _paired_defs(tree: ast.Module) -> dict[tuple[str, str, int], Fn]:
    """Each def keyed by (qualified name, role, k): the k-th def of that name in that role, so an ``@overload`` stub,
    a property's getter and its setter, or a def per platform branch each meet their own counterpart at the base."""
    seen: Counter[tuple[str, str]] = Counter()
    out: dict[tuple[str, str, int], Fn] = {}
    for qual, fn in _functions(tree):
        role = (qual, _role(fn))
        out[(*role, seen[role])] = fn
        seen[role] += 1
    return out


def _role(fn: Fn) -> str:
    """``overload``, ``getter``, ``setter`` or ``deleter`` from the def's decorators; '' for any other def."""
    names = (d.attr if isinstance(d, ast.Attribute) else d.id if isinstance(d, ast.Name) else "" for d in fn.decorator_list)
    return next((n for n in names if n in _ROLES), "")


_ROLES = frozenset({"overload", "getter", "setter", "deleter"})


_Names = tuple[frozenset[str], frozenset[str]]  # a file's (defined, every identifier)


def _file_names(tree: ast.Module) -> _Names:
    """The names the file defines (a def or class at any depth) or imports (as bound), and every identifier it uses
    at all: those, names, attributes, parameters and keywords."""
    defined: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, (*_FUNCS, ast.ClassDef)):
            defined.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            defined |= {(a.asname or a.name).split(".")[0] for a in n.names}
    return frozenset(defined), frozenset(defined | _idents(tree))


def _renamed_in_file(b: ast.expr, h: ast.expr, names: _Names) -> bool:
    """*h* is *b* with one identifier (a name or an attribute) renamed throughout, to a name the head file defines or
    imports, while the old one appears nowhere in the head file (not even as a parameter): the helper was renamed, the
    condition is the same. A parameter or local swapped for an imported name is a real change."""
    defined, every = names
    old, new = _idents(b) - _idents(h), _idents(h) - _idents(b)
    if len(old) != 1 or len(new) != 1 or not new <= defined or old <= every:
        return False
    (o,), (n,) = old, new
    renamed = copy.deepcopy(b)
    for m in ast.walk(renamed):
        if isinstance(m, ast.Name) and m.id == o:
            m.id = n
        elif isinstance(m, ast.Attribute) and m.attr == o:
            m.attr = n
    return _dump(renamed) == _dump(h)


def _idents(e: ast.AST) -> set[str]:
    """The identifiers under *e*: names, attributes, parameters and keyword arguments."""
    return {i for m in ast.walk(e) for i in [_ident(m)] if i}


def _ident(m: ast.AST) -> str | None:
    if isinstance(m, ast.Name):
        return m.id
    if isinstance(m, ast.Attribute):
        return m.attr
    return m.arg if isinstance(m, (ast.arg, ast.keyword)) else None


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


def _end(node: object) -> int:
    return int(getattr(node, "end_lineno", 0) or 0) or _ln(node)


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
    _drop_docstring(clone)
    if rename:
        _rename_locals(clone)
    for n in ast.walk(clone):
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            _one_direction(n)
        elif isinstance(n, (ast.For, ast.AsyncFor)):
            n.iter = _range_normal(n.iter)
    clone.name = "f"
    return clone, back


def _drop_docstring(fn: Fn) -> None:
    first = fn.body[0] if fn.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        fn.body = fn.body[1:] or [ast.Pass()]


def _locals(fn: Fn) -> set[str]:
    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    return params | {n.id for n in _own(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _rename_locals(fn: Fn) -> None:
    local = _locals(fn)
    names: dict[str, str] = {}
    for n in ast.walk(fn):
        if isinstance(n, ast.arg) and n.arg in local:
            n.arg = names.setdefault(n.arg, f"v{len(names)}")
        elif isinstance(n, ast.Name) and n.id in local:
            n.id = names.setdefault(n.id, f"v{len(names)}")


def _one_direction(n: ast.Compare) -> None:
    """``b > a`` becomes ``a < b``; an equality or identity test puts its operands in one order. In place, so the
    original node is still found by id for quoting."""
    op, other = n.ops[0], n.comparators[0]
    if isinstance(op, (ast.Gt, ast.GtE)):
        n.left, n.comparators[0] = other, n.left
        n.ops[0] = ast.Lt() if isinstance(op, ast.Gt) else ast.LtE()
    elif isinstance(op, (ast.Eq, ast.NotEq, ast.Is, ast.IsNot)) and _dump(other) < _dump(n.left):
        n.left, n.comparators[0] = other, n.left


def _range_normal(it: ast.expr) -> ast.expr:
    """``range(n)`` and ``range(0, n)`` are ``range(0, n, 1)``."""
    if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and not it.keywords):
        return it
    if not 1 <= len(it.args) <= 2:
        return it
    args = [ast.Constant(0), *it.args] if len(it.args) == 1 else list(it.args)
    return ast.Call(func=it.func, args=[*args, ast.Constant(1)], keywords=[])


# -- a function on both sides ------------------------------------------------------------------------------------------
class _Pair:
    """One function's base and head, compared kind by kind."""

    def __init__(self, path: str, qual: str, base: Fn, head: Fn, head_src: str, names: _Names) -> None:
        self.path, self.qual = path, qual
        self.b, self.b_back = _canonical(base)
        self.h, self.h_back = _canonical(head)
        self.b_orig, self.h_orig = base, head
        self.head_lines = head_src.splitlines()
        self.names = names  # the head file's names (_file_names)
        b_up, h_up = _parents(self.b), _parents(self.h)
        self.places: tuple[_Place, _Place] = (lambda n: _place(n, b_up), lambda n: _place(n, h_up))

    def same(self) -> bool:
        """The same body up to a consistent rename of locals, docstrings and comparison direction aside."""
        return _dump(_canonical(self.b_orig, rename=True)[0]) == _dump(_canonical(self.h_orig, rename=True)[0])

    def facts(self) -> list[BodyFact]:
        if self.same():
            return []
        conditions, changed_tests = self._conditions()
        return [
            *conditions,
            *self._removed_guards(changed_tests, self._kept_tries()),
            *self._defaults(),
            *self._handlers(),
            *self._returns(),
            *self._unset(),
            *self._loops(),
            *self._mutations(),
            *self._renames(),
        ]

    def _fact(self, kind: str, line: int, what: str, base_line: int | None = None) -> BodyFact:
        return BodyFact(self.path, line, self.qual, kind, what, RISK[kind], base_line)

    def _head_line(self, base_line: int) -> int:
        """The head line where a base line's code would be: same offset from the def, at the next head statement."""
        want = self.h_orig.lineno + (base_line - self.b_orig.lineno)
        starts = sorted({_ln(n) for n in _own(self.h_orig) if isinstance(n, ast.stmt)})
        return next((s for s in starts if s >= want), min(want, _end(self.h_orig)))

    def _orig(self, side: str, node: _N) -> _N:
        return cast("_N", (self.b_back if side == "b" else self.h_back).get(id(node), node))

    def _conditions(self) -> tuple[list[BodyFact], set[str]]:
        """Tests whose statement survives with another test (a changed condition; a while test is a loop bound),
        and the dumps of the base tests so paired."""
        b_only = _unmatched(_tests(self.b), _tests(self.h))
        h_only = _unmatched(_tests(self.h), _tests(self.b))
        out, changed = [], set()
        for bt, ht in _paired_tests(b_only, h_only, self.places):
            changed.add(bt[1])
            b_node, h_node = self._orig("b", bt[2]), self._orig("h", ht[2])
            if _text(b_node) != _text(h_node) and not _renamed_in_file(b_node, h_node, self.names):
                kind = "loop_bounds_changed" if bt[0] == "while" else "condition_changed"
                out.append(self._fact(kind, h_node.lineno, f"{bt[0]} test `{_text(b_node)}` -> `{_text(h_node)}`", b_node.lineno))
        return out, changed

    def _removed_guards(self, changed_tests: set[str], kept_tries: set[int]) -> list[BodyFact]:
        """Base guards the head lacks, the outermost of any removed together (a changed condition is not one, nor a
        try the head still has with another first statement)."""
        unmatched = _unmatched(_guards(self.b), _guards(self.h))
        gone = [self._orig("b", g[2]) for g in unmatched if g[1] not in changed_tests and id(g[2]) not in kept_tries]
        spans = [(_ln(g), _end(g)) for g in gone]
        out = []
        for g, (a, z) in zip(gone, spans, strict=True):
            if not any(a2 <= a and z <= z2 and (a2, z2) != (a, z) for a2, z2 in spans):
                out.append(self._fact("guard_removed", self._head_line(a), f"base guard `{_text(g, 100)}` is gone", a))
        return out

    def _defaults(self) -> list[BodyFact]:
        b, h = _defaults(self.b_orig.args), _defaults(self.h_orig.args)
        out = []
        for name in sorted(set(b) & set(h)):
            if b[name] is not None and _dump(b[name]) != _dump(h[name]):  # a default added: every caller passed it
                old, new = _text(b[name]) or "(no default)", _text(h[name]) or "(no default)"
                what = f"parameter `{name}` default `{old}` -> `{new}`"
                out.append(self._fact("default_changed", self.h_orig.lineno, what, self.b_orig.lineno))
        return out

    def _tries(self) -> tuple[list[ast.Try], list[ast.Try]]:
        return [n for n in _own(self.b) if isinstance(n, ast.Try)], [n for n in _own(self.h) if isinstance(n, ast.Try)]

    def _kept_tries(self) -> set[int]:
        """The base tries the head still has (:func:`_try_pairs`), whatever their first statement now is."""
        return {id(bt) for bt, _ in _try_pairs(*self._tries(), self.places) if bt is not None}

    def _handlers(self) -> list[BodyFact]:
        out = []
        for bt, bh, hh in _handler_pairs(*self._tries(), self.places):
            ob, oh = (self._orig("b", bh) if bh is not None else None), self._orig("h", hh)
            out += [self._fact(k, line, what, base) for k, line, what, base in _handler_facts(bt, ob, oh, quiet=_quiet)]
        return out

    def _returns(self) -> list[BodyFact]:
        b_shapes = Counter(_shape(r.value) for r in _own(self.b) if isinstance(r, ast.Return))
        out = []
        for shape, r in _new_shapes(self.h, b_shapes):
            o = self._orig("h", r)
            what = f"a return now gives {shape} (`{_text(o)}`); the base returned {', '.join(sorted(b_shapes))}"
            out.append(self._fact("return_changed", _ln(o), what))
        if _falls_off(self.b_orig, self.h_orig, b_shapes):
            what = "the function can now fall off its end and return None; every base path returned a value"
            out.append(self._fact("return_changed", _end(self.h_orig.body[-1]), what))
        return out

    def _unset(self) -> list[BodyFact]:
        out = []
        for name in sorted(_top_assigned(self.b_orig) - _top_assigned(self.h_orig)):
            found = _set_in_a_block_then_read(self.h_orig, name)
            if found is not None:
                holder, read = found
                what = f"`{name}` is set only inside a branch (line {holder}) and read here; the base set it on every path"
                out.append(self._fact("read_before_set", read, what))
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
        params, globs = _params(self.h_orig), _declared_globals(self.h_orig)
        skip = {k for k, _ in _mutates(self.b_orig, params, globs)}  # mutated at the base already
        out = []
        for key, node in _mutates(self.h_orig, params, globs):
            if key not in skip:
                skip.add(key)
                out.append(self._fact("state_mutated", _ln(node), f"now mutates `{key}`: `{_text(node)}` (the base did not)"))
        return out

    def _renames(self) -> list[BodyFact]:
        b, h = _names_used(self.b_orig), _names_used(self.h_orig)
        rest = _outside(self.head_lines, self.h_orig)
        out = []
        for old, new in _renamed(set(b) - set(h), set(h) - set(b), rest):
            what = f"{old[0]} `{old[1]}` -> `{new[1]}` here, while `{old[1]}` is still used elsewhere in the file"
            out.append(self._fact("name_renamed_one_side", _ln(h[new]), what, _ln(b[old])))
        return out


# -- new code (head only) ----------------------------------------------------------------------------------------------
def _added(path: str, qual: str, fn: Fn, tree: ast.Module) -> list[BodyFact]:
    """Head-only kinds for a function the base does not have."""

    def fact(kind: str, line: int, what: str) -> BodyFact:
        return BodyFact(path, line, qual, kind, what, RISK[kind])

    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    out = [fact("unguarded_optional", line, what) for line, what in _unguarded(fn)]
    out += [
        fact("except_swallowed", _ln(h), f"a new handler `{_except(h)}` ends silently: `{_text(h.body[0])}`") for h in _silent_handlers(fn)
    ]
    out += [fact("read_before_set", line, what) for line, what in _unset_head(fn, params)]
    out += [fact("state_mutated", line, what) for line, what in _foreign_mutations(fn, params, tree)]
    return out


def _silent_handlers(fn: ast.AST) -> list[ast.ExceptHandler]:
    return [h for t in _own(fn) if isinstance(t, ast.Try) for h in t.handlers if _silent(h)]


def _params(fn: Fn) -> set[str]:
    return {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}


def _declared_globals(fn: ast.AST) -> set[str]:
    return {n for g in _own(fn) if isinstance(g, ast.Global) for n in g.names}


def _foreign_mutations(fn: Fn, params: set[str], tree: ast.Module) -> list[tuple[int, str]]:
    """Mutations of a parameter (never self or cls) or a module global, first one of each."""
    globs = {n for g in _own(fn) if isinstance(g, ast.Global) for n in g.names} | _module_names(tree)
    out, seen = [], set()
    for key, node in _mutates(fn, params, globs & _globals_written(fn)):
        if key in seen:
            continue
        seen.add(key)
        out.append((_ln(node), f"mutates `{key}`, which it does not own: `{_text(node)}`"))
    return out


# -- the module body -------------------------------------------------------------------------------------------------
def _module(path: str, base: ast.Module, head: ast.Module, head_src: str) -> list[BodyFact]:
    """The module body (statements outside any def or class) as one unit, ``<module>``."""

    def fact(kind: str, line: int, what: str, base_line: int | None = None) -> BodyFact:
        return BodyFact(path, line, MODULE, kind, what, RISK[kind], base_line)

    out = [fact(*f) for f in _constant_facts(path, base, head, head_src)]
    b_tries = [t for t in base.body if isinstance(t, ast.Try)]
    h_tries = [t for t in head.body if isinstance(t, ast.Try)]
    for bt, bh, hh in _handler_pairs(b_tries, h_tries):
        out += [fact(*f) for f in _handler_facts(bt, bh, hh, quiet=_silent, added_handlers=True)]
    out += [fact("unguarded_optional", line, what) for line, what in _unguarded(_new_statements(base, head))]
    return out + list(_module_statements(path, base, head))


_Raw = tuple[str, int, str, int | None]  # (kind, line, what, base line)


# -- module statements: what runs, is bound or is imported at import time ---------------------------------------------
def _module_statements(path: str, base: ast.Module, head: ast.Module) -> Iterator[BodyFact]:
    """A module-level statement that now runs at import, a module or class value changed beyond what
    ``constant_changed`` reads, a new computed constant, and an import that binds a name from another module."""
    if _docs_conf(path) or path.rsplit("/", 1)[-1] == "setup.py":  # Sphinx settings; packaging, never imported
        return
    b_values, h_values = _scoped_values(base), _scoped_values(head)
    yield from _effects(path, base, head)
    yield from _values(path, b_values, h_values, set(_constants(base)) & set(_constants(head)))
    yield from _added_constants(path, {k for s, k in b_values if s == MODULE}, head)
    yield from _retargets(path, _bindings(base), _bindings(head))


def _flat(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """*body*'s statements through if / try / with blocks, never into a def or class, and not into an
    ``if __name__ == "__main__":`` block, which an import never runs."""
    for s in body:
        if isinstance(s, ast.If) and _main_guard(s):
            continue
        if isinstance(s, (ast.If, ast.Try, ast.With, ast.AsyncWith, *_TRY_STAR)):
            yield from _flat(_inner(s))
        else:
            yield s


def _inner(s: ast.stmt) -> list[ast.stmt]:
    handlers = [x for h in getattr(s, "handlers", []) for x in h.body]
    return [*getattr(s, "body", []), *getattr(s, "orelse", []), *handlers, *getattr(s, "finalbody", [])]


def _main_guard(s: ast.If) -> bool:
    t = s.test
    return isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == "__name__"


def _effects(path: str, base: ast.Module, head: ast.Module) -> Iterator[BodyFact]:
    """Module-level expression statements (a call, or any expression but a docstring) the base did not run."""
    b_effects, h_effects = [s for s in _flat(base.body) if _effect(s)], [s for s in _flat(head.body) if _effect(s)]
    by_callee = {_callee(s): s for s in _left_over(b_effects, h_effects)}  # a base effect the head still runs is no "was"
    for s in _left_over(h_effects, b_effects):
        was = by_callee.get(_callee(s))
        what = f"runs at import: `{_text(s)}`" + (f"; the base ran `{_text(was)}`" if was is not None else ", new")
        yield BodyFact(path, s.lineno, MODULE, "import_time_effect", what, RISK["import_time_effect"], was.lineno if was else None)


def _left_over(xs: list[ast.stmt], ys: list[ast.stmt]) -> list[ast.stmt]:
    """The statements of *xs* with no same statement left in *ys* (one that moved is the same), in order."""
    left, out = Counter(_dump(y) for y in ys), []
    for x in xs:
        if left[_dump(x)] > 0:
            left[_dump(x)] -= 1
        else:
            out.append(x)
    return out


def _effect(s: ast.stmt) -> bool:
    return isinstance(s, ast.Expr) and not isinstance(s.value, ast.Constant)


def _callee(s: ast.stmt) -> str:
    v = getattr(s, "value", None)
    return _text(v.func) if isinstance(v, ast.Call) else _dump(s)


_Values = dict[tuple[str, str], list[tuple[str, ast.stmt]]]  # (scope, name or item) -> [(value dump, statement)]


def _scoped_values(tree: ast.Module) -> _Values:
    """Every value bound at import: names and ``X["k"]`` items at module level and in class bodies (any depth),
    through if / try / with, keyed by scope (``<module>`` or the class's qualified name)."""
    out: _Values = defaultdict(list)

    def visit(body: list[ast.stmt], scope: str) -> None:
        for s in _flat(body):
            if isinstance(s, ast.ClassDef):
                visit(s.body, s.name if scope == MODULE else f"{scope}.{s.name}")
            elif (key := _value_key(s)) is not None:
                out[(scope, key)].append((_dump(cast("ast.expr", getattr(s, "value", None))), s))

    visit(tree.body, MODULE)
    return out


def _value_key(s: ast.stmt) -> str | None:
    """``NAME`` or ``NAME['key']`` for an assignment (annotated or not, with a value) to one name or one constant item."""
    t = _single_target(s)
    if isinstance(t, ast.Name):
        return None if t.id.startswith("__") and t.id.endswith("__") else t.id
    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and isinstance(t.slice, ast.Constant):
        return f"{t.value.id}[{t.slice.value!r}]"
    return None


def _single_target(s: ast.stmt) -> ast.expr | None:
    """The one target of an assignment that has a value (annotated or not); None otherwise."""
    if isinstance(s, ast.Assign) and len(s.targets) == 1:
        return s.targets[0]
    return s.target if isinstance(s, ast.AnnAssign) and s.value is not None else None


def _values(path: str, b: _Values, h: _Values, plain: set[str]) -> Iterator[BodyFact]:
    """Each module or class value whose head assignment matches none of the base's, where ``constant_changed`` (a
    top-level literal ``NAME = ...`` on both sides, *plain*) does not already state it: one fact per name."""
    for (scope, key), h_vals in h.items():
        b_vals = b.get((scope, key))
        pair = _changed_value(b_vals, h_vals) if b_vals and not (scope == MODULE and key in plain) else None
        if pair is not None:
            was, new = pair
            what = f"`{key}` = `{_text(getattr(was, 'value', None))}` -> `{_text(getattr(new, 'value', None))}`"
            name = key.split("[", 1)[0] if scope == MODULE else scope.split(".", 1)[0]
            yield BodyFact(path, new.lineno, scope, "module_value_changed", what, RISK["module_value_changed"], was.lineno, name)


def _changed_value(b_vals: list[tuple[str, ast.stmt]], h_vals: list[tuple[str, ast.stmt]]) -> tuple[ast.stmt, ast.stmt] | None:
    """(the base assignment, the first head one whose value the base never had), unless the two are only two
    spellings of a type or a typing helper (:func:`_same_kind_of_type`)."""
    old = {d for d, _ in b_vals}
    new = next((s for d, s in h_vals if d not in old), None)
    was = b_vals[0][1]
    if new is None or _same_kind_of_type(getattr(was, "value", None), getattr(new, "value", None)):
        return None
    return was, new


def _added_constants(path: str, b_names: set[str], head: ast.Module) -> Iterator[BodyFact]:
    """New UPPER_CASE module-level names whose value is computed at import (not a literal, a typing helper or a logger)."""
    for s in _flat(head.body):
        key, value = _value_key(s), getattr(s, "value", None)
        if key and key.isupper() and "[" not in key and key not in b_names and _computed(value):
            what = f"new `{key}` = `{_text(value)}`, computed once at import"
            yield BodyFact(path, s.lineno, MODULE, "constant_added", what, RISK["constant_added"], None, key)


def _computed(value: ast.expr | None) -> bool:
    """A value computed at import: not a literal, a typing helper or a logger."""
    return value is not None and not _literal(value) and not _quiet_maker(value)


def _same_kind_of_type(b: ast.expr | None, h: ast.expr | None) -> bool:
    """Both values are type expressions (``Tuple[int, int]`` -> ``tuple[int, int]``, ``Union[A, B]`` -> ``A | B``) or
    both are quiet makers (``te.ParamSpec("P")`` -> ``t.ParamSpec("P")``): a spelling, not a value."""
    if b is None or h is None:
        return False
    return (_type_expr(b) and _type_expr(h)) or (_quiet_maker(b) and _quiet_maker(h))


def _type_expr(v: ast.expr) -> bool:
    """A type written as a subscript or a ``|`` union of types: ``Tuple[int, int]``, ``A | None``,
    ``Callable[[int], None]``. Not ``environ["X"]``, ``CONFIG["k"]``, ``re.I | re.M`` or ``Perm.READ | Perm.WRITE``."""
    return isinstance(v, (ast.Subscript, ast.BinOp)) and _type_like(v, in_slice=False)


def _type_like(v: ast.expr, *, in_slice: bool) -> bool:
    if isinstance(v, ast.Subscript):
        return _type_subscript(v)
    if isinstance(v, ast.BinOp):
        return isinstance(v.op, ast.BitOr) and all(_type_like(x, in_slice=in_slice) for x in (v.left, v.right))
    if isinstance(v, (ast.Tuple, ast.List)):
        return in_slice and all(_type_like(e, in_slice=True) for e in v.elts)
    if isinstance(v, ast.Constant):
        return _type_constant(v, in_slice=in_slice)
    return _type_name(v, in_slice=in_slice)


def _type_subscript(v: ast.Subscript) -> bool:
    """A generic over a type name; anything under ``Literal[...]`` is part of the type."""
    if not _type_name(v.value, in_slice=False):
        return False
    return _text(v.value).rsplit(".", 1)[-1] == "Literal" or _type_like(v.slice, in_slice=True)


def _type_constant(v: ast.Constant, *, in_slice: bool) -> bool:
    """None and ``...``; inside a subscript also a forward reference, a CamelCase name in quotes (``'Layout'``), never
    a key such as ``Color['RED']``."""
    if v.value is None or v.value is Ellipsis:
        return True
    tail = v.value.rsplit(".", 1)[-1] if isinstance(v.value, str) else ""
    return in_slice and tail.isidentifier() and tail[:1].isupper() and not tail.isupper()


def _type_name(v: ast.expr, *, in_slice: bool) -> bool:
    """A name of a type: CamelCase (``Mapping``, ``JsonDict``), a builtin type, or (inside a subscript) a one-letter
    type variable (``T``); ``CONFIG``, ``READ``, ``environ`` or ``I`` are values."""
    name = v.id if isinstance(v, ast.Name) else v.attr if isinstance(v, ast.Attribute) else ""
    camel = name[:1].isupper() and not name.isupper()
    return camel or name in _BUILTIN_TYPES or (in_slice and len(name) == 1 and name.isupper())


def _quiet_maker(v: ast.expr) -> bool:
    return isinstance(v, ast.Call) and _text(v.func).rsplit(".", 1)[-1] in _QUIET_MAKERS


def _bindings(tree: ast.Module) -> dict[str, dict[str, ast.stmt]]:
    """Each name a module-level import binds -> {its source (``pkg.mod.attr``, dots kept for relative): the import}."""
    out: dict[str, dict[str, ast.stmt]] = defaultdict(dict)
    for s in _flat(tree.body):
        for name, source in _bound(s):
            out[name][source] = s
    return out


def _bound(s: ast.stmt) -> Iterator[tuple[str, str]]:
    """(name, source) for each name an import binds: `import a as x` binds x, `import a` binds a (a dotted
    `import a.b` binds a package and is left out); `from m import y as z` binds z from ``m.y``."""
    if isinstance(s, ast.ImportFrom):
        yield from _bound_from(s)
    elif isinstance(s, ast.Import):
        yield from ((a.asname or a.name, a.name) for a in s.names if a.asname or "." not in a.name)


def _bound_from(s: ast.ImportFrom) -> Iterator[tuple[str, str]]:
    mod, sep = "." * s.level + (s.module or ""), "." if s.module else ""
    return ((a.asname or a.name, f"{mod}{sep}{a.name}") for a in s.names if a.name != "*")


def _retargets(path: str, b: dict[str, dict[str, ast.stmt]], h: dict[str, dict[str, ast.stmt]]) -> Iterator[BodyFact]:
    """A name the head imports from a source the base never used for it (the same dotted tail is the same source)."""
    for name, sources in h.items():
        old = b.get(name)
        if not old:
            continue
        for src, s in sources.items():
            if not any(_same_tail(src, o) for o in old):
                was = next(iter(old.items()))
                what = f"`{name}` now comes from `{src}`; the base imported it from `{was[0]}`"
                yield BodyFact(path, s.lineno, MODULE, "import_retargeted", what, RISK["import_retargeted"], was[1].lineno)
                break


def _same_tail(a: str, b: str) -> bool:
    """The same source: equal, one the other's dotted tail (relative vs absolute), or one typing name moved between
    its homes (``typing.Callable`` -> ``collections.abc.Callable``)."""
    a, b = a.lstrip("."), b.lstrip(".")
    (am, _, an), (bm, _, bn) = a.rpartition("."), b.rpartition(".")
    return a == b or a.endswith(f".{b}") or b.endswith(f".{a}") or (an == bn and {am, bm} <= _TYPING_HOMES)


def _constant_facts(path: str, base: ast.Module, head: ast.Module, head_src: str) -> Iterator[_Raw]:
    b_consts = _constants(base)
    for name, h_node in _constants(head).items():
        b_node = b_consts.get(name)
        if b_node is None or _dump(b_node.value) == _dump(h_node.value):
            continue
        if name == "__all__":
            lost = _strings(b_node.value) - _strings(h_node.value)
            if lost:
                yield "export_changed", h_node.lineno, f"`__all__` no longer lists {', '.join(sorted(lost))}", b_node.lineno
        elif not ((name.startswith("__") and name.endswith("__")) or _docs_conf(path)):  # `__version__`, Sphinx settings
            yield from _constant_change(name, b_node, h_node, head_src)


def _constant_change(name: str, b_node: ast.Assign, h_node: ast.Assign, head_src: str) -> Iterator[_Raw]:
    renamed = _key_renames(b_node.value, h_node.value, _outside(head_src.splitlines(), h_node))
    for old, new in renamed:
        what = f"`{name}` key `{old}` -> `{new}`, while `{old}` is still read in this file"
        yield "name_renamed_one_side", h_node.lineno, what, b_node.lineno
    if not renamed:
        yield "constant_changed", h_node.lineno, f"`{name}` = `{_text(b_node.value)}` -> `{_text(h_node.value)}`", b_node.lineno


def _new_statements(base: ast.Module, head: ast.Module) -> ast.Module:
    """The head's module-level statements the base does not have (definitions and imports aside), as a module."""
    old = {_dump(b) for b in base.body}
    skip = (*_FUNCS, ast.ClassDef, ast.Import, ast.ImportFrom)
    return ast.Module(body=[s for s in head.body if not isinstance(s, skip) and _dump(s) not in old], type_ignores=[])


# -- handlers ------------------------------------------------------------------------------------------------------------
def _handler_pairs(
    b_tries: list[ast.Try], h_tries: list[ast.Try], places: tuple[_Place, _Place] | None = None
) -> Iterator[tuple[ast.Try | None, ast.ExceptHandler | None, ast.ExceptHandler]]:
    """Each head handler with its base try (:func:`_try_pairs`) and its base handler, by position."""
    for bt, ht in _try_pairs(b_tries, h_tries, places):
        for i, hh in enumerate(ht.handlers):
            yield bt, (bt.handlers[i] if bt is not None and i < len(bt.handlers) else None), hh


def _try_pairs(
    b_tries: list[ast.Try], h_tries: list[ast.Try], places: tuple[_Place, _Place] | None = None
) -> list[tuple[ast.Try | None, ast.Try]]:
    """Each head try with its base try: the one with the same first statement, else, inside a function (*places*), one
    left over in the same place starting with the same type of statement (:func:`_in_order`), so a try whose first
    statement changed keeps its handlers' history and a removed try never meets an unrelated new one."""
    found = _same_first_statement(b_tries, h_tries)
    if places is not None:
        found.update(_leftover_tries(b_tries, h_tries, found, places))
    return [(found[id(h)], h) for h in h_tries]


def _leftover_tries(
    b_tries: list[ast.Try], h_tries: list[ast.Try], found: dict[int, ast.Try | None], places: tuple[_Place, _Place]
) -> dict[int, ast.Try | None]:
    """The head tries (by id) the first statement left unpaired, each with its base try by :func:`_in_order`."""
    taken = {id(b) for b in found.values() if b is not None}
    rest_b, rest_h = [b for b in b_tries if id(b) not in taken], [h for h in h_tries if found[id(h)] is None]
    keys = (_try_key(places[0]), _try_key(places[1]))
    return {id(h): b for b, h in _in_order(rest_b, rest_h, keys=keys, line=_ln)}


def _try_key(place: _Place) -> Callable[[ast.Try], str]:
    return lambda t: f"{place(t)} {type(t.body[0]).__name__ if t.body else ''}"


def _same_first_statement(b_tries: list[ast.Try], h_tries: list[ast.Try]) -> dict[int, ast.Try | None]:
    """Each head try (by id) with the base try that starts with the same statement, or None."""
    b_by = {_first_statement(t): t for t in b_tries}
    return {id(h): b_by.get(_first_statement(h)) for h in h_tries}


def _first_statement(t: ast.Try) -> str:
    return _dump(t.body[0]) if t.body else ""


_T = TypeVar("_T")


def _in_order(
    xs: list[_T], ys: list[_T], *, keys: tuple[Callable[[_T], str], Callable[[_T], str]], line: Callable[[_T], int]
) -> list[tuple[_T, _T]]:
    """Leftovers of both sides matched one key at a time in line order, where both have as many with that key (a kind,
    where it sits, what it starts with): the only pairing of what changed beyond recognition that is not a guess."""

    def by_kind(items: list[_T], key: Callable[[_T], str]) -> dict[str, list[_T]]:
        out: dict[str, list[_T]] = defaultdict(list)
        for item in sorted(items, key=line):
            out[key(item)].append(item)
        return out

    bx, by = by_kind(xs, keys[0]), by_kind(ys, keys[1])
    return [pair for k, xk in bx.items() if len(xk) == len(by.get(k, [])) for pair in zip(xk, by[k], strict=True)]


def _paired_tests(b_only: list[_Test], h_only: list[_Test], places: tuple[_Place, _Place]) -> list[tuple[_Test, _Test]]:
    """Each base test with the head test that replaced it: the same kind guarding the same first statement, else one
    left over of that kind, in the same place, guarding the same type of statement (:func:`_in_order`): a test changed
    together with what it guards, never a removed guard and an unrelated new one."""
    pairs: list[tuple[_Test, _Test]] = []
    taken: set[int] = set()
    rest: list[_Test] = []
    for bt in b_only:
        ht = next((h for h in h_only if h[0] == bt[0] and h[3] == bt[3] and id(h[2]) not in taken), None)
        if ht is None:
            rest.append(bt)
            continue
        taken.add(id(ht[2]))
        pairs.append((bt, ht))
    left = [h for h in h_only if id(h[2]) not in taken]
    keys = (_test_key(places[0]), _test_key(places[1]))
    return pairs + _in_order(rest, left, keys=keys, line=lambda t: _ln(t[2]))


def _test_key(place: _Place) -> Callable[[_Test], str]:
    """A test's kind, where it sits and the type of the first statement it guards."""
    return lambda t: f"{t[0]} {place(t[2])} {t[3].split('(', 1)[0]}"


def _parents(fn: ast.AST) -> dict[int, ast.AST]:
    return {id(c): n for n in ast.walk(fn) for c in ast.iter_child_nodes(n)}


def _place(node: ast.AST, up: dict[int, ast.AST]) -> str:
    """The kinds of the statements holding *node* inside its function, innermost first: where it sits."""
    kinds, cur = [], up.get(id(node))
    while cur is not None and not isinstance(cur, _FUNCS):
        if isinstance(cur, ast.stmt):
            kinds.append(type(cur).__name__)
        cur = up.get(id(cur))
    return "/".join(kinds)


def _handler_facts(
    bt: ast.Try | None,
    bh: ast.ExceptHandler | None,
    hh: ast.ExceptHandler,
    *,
    quiet: Callable[[ast.ExceptHandler], bool],
    added_handlers: bool = False,
) -> Iterator[_Raw]:
    """A handler widened, or one that now ends *quiet* where it did not: a new try's handler and, with
    *added_handlers*, a handler added to a try the base had (it swallows what used to propagate)."""
    if bh is not None and _narrower(bh.type, hh.type):
        yield "except_widened", hh.lineno, f"`{_except(bh)}` -> `{_except(hh)}`", bh.lineno
    if quiet(hh) and (not quiet(bh) if bh is not None else (bt is None or added_handlers)):
        yield "except_swallowed", hh.lineno, f"{_was(bt, bh)} now ends quietly: `{_text(hh.body[0])}`", bh.lineno if bh else None


def _was(bt: ast.Try | None, bh: ast.ExceptHandler | None) -> str:
    if bh is not None:
        return f"the handler that used to `{_text(bh.body[0])}`"
    return "a new try whose handler" if bt is None else "a handler added to a try the base had"


def _except(h: ast.ExceptHandler) -> str:
    return f"except {_text(h.type)}" if h.type is not None else "except"


def _names(t: ast.expr | None) -> set[str]:
    if t is None:
        return {""}
    elts = t.elts if isinstance(t, ast.Tuple) else [t]
    return {e.id if isinstance(e, ast.Name) else e.attr if isinstance(e, ast.Attribute) else _dump(e) for e in elts}


def _narrower(base: ast.expr | None, head: ast.expr | None) -> bool:
    """The head handler catches a broader class than the base one: bare, Exception or BaseException where it was not."""
    b, h = _names(base), _names(head)
    return (_broad(h) and not _broad(b)) or ("" in h and "" not in b)


def _broad(names: set[str]) -> bool:
    return "" in names or bool(names & _BROAD)


def _quiet(handler: ast.ExceptHandler) -> bool:
    """A handler that ends without raising: only pass / continue / break / a constant return / a log call."""
    return all(_quiet_statement(s) for s in handler.body)


def _quiet_statement(s: ast.stmt) -> bool:
    if _silent_statement(s):
        return True
    if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)):
        return False
    f = s.value.func
    return (f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else "") in _QUIET_CALLS


def _silent(handler: ast.ExceptHandler) -> bool:
    """Only pass / continue / break / a constant return: no raise, and no logging of the exception."""
    return all(_silent_statement(s) for s in handler.body)


def _silent_statement(s: ast.stmt) -> bool:
    if isinstance(s, (ast.Pass, ast.Continue, ast.Break)):
        return True
    if isinstance(s, ast.Return):
        return s.value is None or isinstance(s.value, ast.Constant)
    return isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)


# -- tests and guards ------------------------------------------------------------------------------------------------
def _tests(fn: ast.AST) -> list[_Test]:
    """Every if / while / ternary / assert test, with what its statement does first."""
    out = []
    for n in _own(fn):
        if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            body = getattr(n, "body", None)
            then = _dump(body[0]) if isinstance(body, list) and body else _dump(body) if isinstance(body, ast.AST) else ""
            out.append((_TEST_KIND[type(n)], _dump(n.test), n.test, then))
    return out


def _guards(fn: ast.AST) -> list[_Guard]:
    """Every early exit, assert and try (a try by its first statement: a handler change is except_widened)."""
    out: list[_Guard] = []
    for n in _own(fn):
        if isinstance(n, ast.If) and n.body and isinstance(n.body[-1], _EXITS):
            out.append(("if", _dump(n.test), n))
        elif isinstance(n, ast.Assert):
            out.append(("assert", _dump(n.test), n))
        elif isinstance(n, ast.Try) and n.handlers:
            out.append(("try", _dump(n.body[0]) if n.body else "", n))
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


# -- returns ---------------------------------------------------------------------------------------------------------
def _shape(v: ast.expr | None) -> str:
    if v is None or (isinstance(v, ast.Constant) and v.value is None):
        return "None"
    if isinstance(v, ast.Tuple):
        return f"a {len(v.elts)}-tuple"
    if isinstance(v, ast.Constant):
        return f"a {type(v.value).__name__} literal"
    if isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not):
        return "a bool"
    return next((name for types, name in _SHAPES if isinstance(v, types)), "a value")


def _new_shapes(fn: ast.AST, b_shapes: Counter[str]) -> Iterator[tuple[str, ast.Return]]:
    """The first head return of each shape the base never returned (and that tells: :func:`_shape_change`)."""
    seen: set[str] = set()
    for r in (r for r in _own(fn) if isinstance(r, ast.Return)):
        shape = _shape(r.value)
        if b_shapes and shape not in b_shapes and shape not in seen and _shape_change(shape, b_shapes):
            seen.add(shape)
            yield shape, r


def _shape_change(new: str, base: Counter[str]) -> bool:
    """*new* is a different shape from every base return: None and tuple arity always tell; against a base that
    returned an unknown value ("a value"), a literal of some type tells nothing."""
    if new == "None" or (new.endswith("-tuple") and any(b.endswith("-tuple") for b in base)):
        return True
    return "a value" not in base


def _falls_off(base: Fn, head: Fn, b_shapes: Counter[str]) -> bool:
    """Every base path returned a value, and the head can reach its end."""
    return _ends_in_exit(base.body) and not _ends_in_exit(head.body) and bool(b_shapes) and "None" not in b_shapes


def _ends_in_exit(body: list[ast.stmt]) -> bool:
    last = body[-1] if body else None
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return _ends_in_exit(last.body) and _ends_in_exit(last.orelse)
    if isinstance(last, ast.Try):
        return _ends_in_exit(last.body) and all(_ends_in_exit(h.body) for h in last.handlers)
    return False


# -- names set and read ------------------------------------------------------------------------------------------------
def _top_assigned(fn: Fn) -> set[str]:
    """Names the function's own top-level statements assign."""
    out = set()
    for s in fn.body:
        for t in _assign_targets(s):
            out |= {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}
    return out


def _assign_targets(s: ast.stmt) -> list[ast.expr]:
    if isinstance(s, ast.Assign):
        return list(s.targets)
    if isinstance(s, ast.AugAssign) or (isinstance(s, ast.AnnAssign) and s.value is not None):
        return [s.target]
    return []


def _set_in_a_block_then_read(fn: Fn, name: str, *, skip_loop_variable: bool = False) -> tuple[int, int] | None:
    """(block line, read line) when *name* is set inside a top-level block of *fn* that does not set it on every path,
    and read after that block ends; None otherwise. *skip_loop_variable*: a for loop's own target does not count (new
    code reads it after the loop by idiom; changed code whose base set it on every path does not get that pass)."""
    holder = next((s for s in fn.body if isinstance(s, _BLOCKS) and _stores(s, name)), None)
    if holder is None or _always_assigns(holder, name) or (skip_loop_variable and _loop_variable(holder, name)):
        return None
    read = _read_after(fn, _end(holder), name)
    return (holder.lineno, read) if read else None


def _loop_variable(block: ast.stmt, name: str) -> bool:
    return isinstance(block, (ast.For, ast.AsyncFor)) and isinstance(block.target, ast.Name) and block.target.id == name


def _read_after(fn: Fn, after: int, name: str) -> int:
    """The line of the first read of *name* in a top-level statement after line *after*; 0 when there is none."""
    later = (m for s in fn.body if _ln(s) > after for m in [s, *_own(s)])
    return next((_ln(m) for m in later if _reads(m, name)), 0)


def _stores(s: ast.stmt, name: str) -> bool:
    return any(isinstance(m, ast.Name) and m.id == name and isinstance(m.ctx, ast.Store) for m in _own(s))


def _reads(m: ast.AST, name: str) -> bool:
    return isinstance(m, ast.Name) and m.id == name and isinstance(m.ctx, ast.Load)


def _unset_head(fn: Fn, params: set[str]) -> list[tuple[int, str]]:
    """New code: a local set only inside a block that does not set it on every path, then read after the block."""
    stored = {n.id for n in _own(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    out = []
    for name in sorted(stored - _top_assigned(fn) - params):
        found = _set_in_a_block_then_read(fn, name, skip_loop_variable=True)
        if found is not None:
            out.append((found[1], f"`{name}` is set only inside the block at line {found[0]} and read here"))
    return out


def _always_assigns(block: ast.stmt, name: str) -> bool:
    """Every path through *block* assigns *name* or leaves (return / raise / continue / break)."""
    return _all_paths_assign([block], name)


def _all_paths_assign(body: list[ast.stmt], name: str) -> bool:
    return any(_path_assigns(s, name) for s in body)


def _path_assigns(s: ast.stmt, name: str) -> bool:
    if _assigns_here(s, name) or isinstance(s, _EXITS):
        return True
    if isinstance(s, ast.If):
        return _all_paths_assign(s.body, name) and _all_paths_assign(s.orelse, name)
    if isinstance(s, ast.Try):
        handled = _all_paths_assign(s.body, name) and all(_all_paths_assign(h.body, name) for h in s.handlers)
        return handled or _all_paths_assign(s.finalbody, name)
    if isinstance(s, (ast.With, ast.AsyncWith)):
        return _all_paths_assign(s.body, name)
    return False


def _assigns_here(s: ast.stmt, name: str) -> bool:
    """*s* itself binds *name* (not a statement nested in it): an assignment, a ``with .. as``, an import."""
    if isinstance(s, (ast.Import, ast.ImportFrom)):
        return any((a.asname or a.name.split(".")[0]) == name for a in s.names)
    targets: list[ast.AST] = list(_assign_targets(s))
    if isinstance(s, (ast.With, ast.AsyncWith)):
        targets = [i.optional_vars for i in s.items if i.optional_vars is not None]
    return any(isinstance(m, ast.Name) and m.id == name for t in targets for m in ast.walk(t))


# -- mutation ----------------------------------------------------------------------------------------------------------
def _root(node: ast.expr) -> ast.expr:
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node


def _key(target: ast.expr, params: set[str], globs: set[str]) -> str | None:
    """``x`` for a parameter or global *x* being mutated; else None. ``self`` and ``cls`` never count: keeping its own
    object's state is what a method is for."""
    root = _root(target)
    if isinstance(root, ast.Name) and root.id not in _RECEIVERS and (root.id in params or root.id in globs):
        return root.id
    return None


def _mutates(fn: ast.AST, params: set[str], globs: set[str]) -> Iterator[tuple[str, ast.AST]]:
    for n in _own(fn):
        for t in _mutation_targets(n):
            key = _key(t, params, globs)
            if key is not None:
                yield key, n


def _mutation_targets(n: ast.AST) -> list[ast.expr]:
    """What *n* mutates in place: an attribute or item it stores or deletes, or the object a mutator method is called
    on. An annotation without a value stores nothing."""
    if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        stores = _assign_targets(n)
    elif isinstance(n, ast.Delete):
        stores = list(n.targets)
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUTATORS:
        return [n.func.value]
    else:
        return []
    return [t for t in stores if isinstance(t, (ast.Attribute, ast.Subscript))]


def _module_names(tree: ast.Module) -> set[str]:
    return {n.id for s in tree.body for t in _assign_targets(s) for n in [t] if isinstance(n, ast.Name)}


def _globals_written(fn: ast.AST) -> set[str]:
    """Module names *fn* mutates in place (no ``global`` needed for ``X.append`` or ``X[k] = v``) or declares global."""
    roots = [_root(t) for n in _own(fn) for t in _mutation_targets(n)]
    return {n for g in _own(fn) if isinstance(g, ast.Global) for n in g.names} | {r.id for r in roots if isinstance(r, ast.Name)}


# -- maybe-None values -------------------------------------------------------------------------------------------------
def _call_name(f: ast.expr) -> str:
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _is_none(e: ast.expr) -> bool:
    return isinstance(e, ast.Constant) and e.value is None


def _optional_source(v: ast.expr | None) -> bool:
    """A value that can be None: ``x.get(k)`` (no non-None default), ``re.match(..)``, ``os.getenv(..)``, ``next(it, None)``."""
    if not isinstance(v, ast.Call):
        return False
    name = _call_name(v.func)
    if name == "next":
        return len(v.args) == 2 and _is_none(v.args[1])
    if name in ("get", "getenv"):
        return len(v.args) < 2 or _is_none(v.args[1])
    return name in _OPTIONAL_CALLS


def _maybe_none(scope: ast.AST) -> dict[str, int]:
    """Names bound to a maybe-None value, with the line: a parameter defaulting to None, or ``x = <optional source>``."""
    maybe: dict[str, int] = {}
    args = getattr(scope, "args", None)
    if isinstance(args, ast.arguments):
        maybe.update({name: _ln(scope) for name, d in _defaults(args).items() if d is not None and _is_none(d)})
    for n in _own(scope):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and _optional_source(n.value):
            maybe.setdefault(n.targets[0].id, n.lineno)
    return maybe


def _tested(scope: ast.AST) -> dict[str, int]:
    """The first line each name appears in a test (if / while / ternary / assert / and-or)."""
    out: dict[str, int] = {}
    for n in _own(scope):
        test = n.test if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)) else n if isinstance(n, ast.BoolOp) else None
        for m in ast.walk(test) if test is not None else ():
            if isinstance(m, ast.Name):
                out.setdefault(m.id, _ln(n))
    return out


def _unguarded(scope: ast.AST) -> list[tuple[int, str]]:
    """Maybe-None names used as ``x.attr`` / ``x[..]`` / ``x(..)`` with no test of that name before the use. An
    annotation is a type, not a use (:func:`_in_annotations`)."""
    maybe, tested = _maybe_none(scope), _tested(scope)
    out, seen = [], set()
    for n, name in _value_uses(scope):
        if name not in maybe or name in seen:
            continue
        line = _ln(n)
        if line >= maybe[name] and tested.get(name, 10**9) > line:
            seen.add(name)
            out.append((line, f"`{name}` can be None (set line {maybe[name]}) and is used unchecked: `{_text(n)}`"))
    return out


def _value_uses(scope: ast.AST) -> Iterator[tuple[ast.AST, str]]:
    """Each ``x.attr`` / ``x[..]`` / ``x(..)`` in *scope*, outside its annotations, with the name ``x``."""
    types = _in_annotations(scope)
    for n in _own(scope):
        base = n.value if isinstance(n, (ast.Attribute, ast.Subscript)) else n.func if isinstance(n, ast.Call) else None
        if isinstance(base, ast.Name) and id(n) not in types:
            yield n, base.id


def _in_annotations(scope: ast.AST) -> set[int]:
    """The ids of every node inside *scope*'s annotations (its parameters', its return's and its annotated
    assignments'): they are evaluated in the enclosing scope, or never, so a parameter named there is not used."""
    roots = [n.annotation for n in _own(scope) if isinstance(n, (ast.arg, ast.AnnAssign)) and n.annotation is not None]
    if isinstance(scope, _FUNCS) and scope.returns is not None:
        roots.append(scope.returns)
    return {id(m) for r in roots for m in ast.walk(r)}


# -- keys and attributes renamed ---------------------------------------------------------------------------------------
def _names_used(fn: ast.AST) -> dict[tuple[str, str], ast.expr]:
    """String keys (subscripts and dict literals) and attribute names in *fn*'s own body, first use of each."""
    out: dict[tuple[str, str], ast.expr] = {}
    for n in _own(fn):
        for key in _keys_of(n):
            out.setdefault(("key", cast("str", key.value)), key)
        if isinstance(n, ast.Attribute):
            out.setdefault(("attribute", n.attr), n)
    return out


def _keys_of(n: ast.AST) -> list[ast.Constant]:
    candidates = [n.slice] if isinstance(n, ast.Subscript) else list(n.keys) if isinstance(n, ast.Dict) else []
    return [k for k in candidates if isinstance(k, ast.Constant) and isinstance(k.value, str)]


def _renamed(gone: set[tuple[str, str]], new: set[tuple[str, str]], rest: str) -> Iterator[tuple[tuple[str, str], tuple[str, str]]]:
    """Each old name paired 1:1 with the new one most like it, when the old one is still used in *rest*."""
    taken: set[str] = set()
    for old in sorted(gone):
        close = _closest(old[1], [n[1] for n in new if n[0] == old[0] and n[1] not in taken])
        if close and _still_used(old, rest):
            taken.add(close[0])
            yield old, (old[0], close[0])


def _closest(name: str, candidates: list[str]) -> list[str]:
    """The candidate most like *name* (``user_id`` ~ ``userId``), as a one-item list, or []."""
    norm = lambda x: x.lower().replace("_", "")  # noqa: E731
    by_norm = {norm(c): c for c in candidates}
    hit = difflib.get_close_matches(norm(name), list(by_norm), n=1, cutoff=_RENAME_CUTOFF)
    return [by_norm[hit[0]]] if hit else []


def _still_used(old: tuple[str, str], text: str) -> bool:
    """The old key (quoted) or attribute (a whole word after a dot) still appears in *text*."""
    kind, name = old
    if kind == "key":
        return f"'{name}'" in text or f'"{name}"' in text
    return re.search(rf"\.{re.escape(name)}\b", text) is not None


def _outside(lines: list[str], node: ast.AST) -> str:
    """The file's text outside *node*'s lines."""
    first, last = _ln(node), _end(node)
    return "\n".join(line for i, line in enumerate(lines, 1) if not first <= i <= last)


def _shares_a_name(a: ast.expr, b: ast.expr) -> bool:
    names = lambda e: {n.id for n in ast.walk(e) if isinstance(n, ast.Name)}  # noqa: E731
    return bool(names(a) & names(b))


# -- module constants ----------------------------------------------------------------------------------------------------
def _constants(tree: ast.Module) -> dict[str, ast.Assign]:
    """Module-level ``NAME = <literal>`` (a constant, or a dict / list / tuple / set of literals), by name."""
    out = {}
    for s in tree.body:
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) and _literal(s.value):
            out[s.targets[0].id] = s
    return out


def _literal(v: ast.expr) -> bool:
    try:
        ast.literal_eval(v)
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return False
    return True


def _strings(v: ast.expr) -> set[str]:
    return {e.value for e in ast.walk(v) if isinstance(e, ast.Constant) and isinstance(e.value, str)}


def _key_renames(b: ast.expr, h: ast.expr, rest: str) -> list[tuple[str, str]]:
    """Dict keys renamed between *b* and *h*, 1:1, whose old name is still read in *rest*."""
    if not (isinstance(b, ast.Dict) and isinstance(h, ast.Dict)):
        return []
    keys = lambda d: {str(k.value) for k in _keys_of(d)}  # noqa: E731
    gone, new = {("key", k) for k in keys(b) - keys(h)}, {("key", k) for k in keys(h) - keys(b)}
    return [(old[1], n[1]) for old, n in _renamed(gone, new, rest)]


def _docs_conf(path: str) -> bool:
    parts = path.split("/")
    return parts[-1] == "conf.py" and any(p.startswith("doc") for p in parts[:-1])
