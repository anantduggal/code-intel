"""Unit review: a change cut into units a model reviews one at a time.

A model that reviews a whole pull request at once reads every changed function, its callers and callees, and the
graph's findings together, and acts on few of them. :func:`review_units` cuts the change into units instead, each
with what a reviewer needs to judge it alone, in one token budget.

**Boundaries come from the diff and the syntax trees of the two sides, never from the graph,** so the units are the
same with or without one. A unit is:

- a changed function or method (``function`` / ``method``); a def nested in it folds into it, and so does an
  ``@overload`` signature of it (a stub with no implementation in its scope stays its own unit). When a file holds
  several defs of one name, a base def is paired with the head def the diff aligns it with, so adding or removing
  one of them never makes another read as removed;
- a removed one (``removed``, at its base lines); one removed from a file and added under the same name in another is
  one unit, at its new place, with the old lines in its diff. One whose name its file still defines at the head (an
  alternate, a redefinition) is ``…@b<base line>`` and has no graph items: its callers reach the def still there;
- the changed lines of a class body outside its methods (``class``): its header and its field lines;
- per file, the changed lines outside every class and function (``module``).

Not units, and listed in ``skipped`` with the reason: a change of comments, blank lines, docstrings or whitespace
only; tests (they are ``test`` items of the units they reach); non-Python files; generated files.

Each unit shows its **diff** (its own lines, both sides: a removed line as ``b12 -  code``, an added one as
``  14 +  code``, so a base number is never read as a head line) and its **body** (numbered; a body over
``BODY_TOKENS`` keeps its signature, the head of its docstring, the changed lines with ``CHANGE_CONTEXT`` lines around
them, and its return and raise lines, with "… N lines …" between). With the graph, items follow in this order while
they fit: **linked** (the other units one CALLS edge away, ``calls`` or ``called_by``), **callers** (outside the change
first: the call line in its function and the lines after it, how the result is used), **callees** (the call line and
the callee's def line), **tests** (by id), and with ``peers`` the unit's peers (:mod:`code_intel.review.peers`), for
its own changed lines: **callee_contracts** (the repository's functions they call), **fields** (the other code that
reads or writes the names they read or write), **siblings** (other calls of those functions). What the budget or a
cap leaves out is named in ``cut`` and counted as
"(N more)". No model is called here: :meth:`ReviewUnit.fields` is the text the unit prompt formats (a graph field is
None when no graph is attached, "" when one found nothing), :meth:`ReviewUnit.spans` the lines a unit shows.

These are not :func:`code_intel.review.engine.units` (``report.units``), which groups changed symbols into connected
components.
"""

from __future__ import annotations

import ast
import difflib
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review.checks import Context, Index, entry_point, is_test_path, qual_of, span
from code_intel.review.linemap import Diff, FileDiff, git_diff
from code_intel.review.model import Report
from code_intel.review.package_contracts import Packages, called
from code_intel.review.snapshot import git

if TYPE_CHECKING:
    from code_intel.review.peers import Peers

UNIT_TOKENS = 6_000
BODY_TOKENS = 3_000
CHANGE_CONTEXT = 20  # lines kept around each changed line when a body is capped
MAX_CALLERS, MAX_CALLEES, MAX_TESTS = 8, 8, 5
MAX_ROUTES = 3  # routes shown as an entry point's callers; more would crowd its code callers out of MAX_CALLERS
MAX_CONTRACTS, MAX_FIELDS, MAX_SIBLINGS = 3, 6, 4
CALL_AFTER = 3  # lines shown after a caller's call line: how it uses the result
_CONSTRUCTOR_INIT = "constructor_init"  # the graph's tier for a constructed class's edge to the __init__ it runs
_LINE_CHARS = 240
FIELDS = ("unit", "diff", "body", "callers", "callees", "tests", "linked", "callee_contracts", "fields", "siblings", "contracts")
GRAPH_FIELDS = ("callers", "callees", "tests", "linked")  # None without a graph
PEER_FIELDS = ("callee_contracts", "fields", "siblings")  # None without a graph or without peers
_ITEM_FIELD = {
    "linked": "linked",
    "caller": "callers",
    "callee": "callees",
    "test": "tests",
    "contract": "callee_contracts",
    "data": "fields",
    "sibling": "siblings",
}
_NODE_KIND = {"function": NodeKind.FUNCTION, "method": NodeKind.METHOD, "class": NodeKind.CLASS}
_GENERATED = ("generated by", "do not edit", "autogenerated", "auto-generated")
RENAMED = 0.6  # how alike a removed and an added def's bodies must be to be one renamed def
Reader = Callable[[str], list[str]]


@dataclass
class ReviewUnit:
    """One unit and the code shown with it. A ``removed`` unit's body and its ``-`` lines are base lines."""

    id: str  # the graph's id format: ``path:qual:Function|Method|Class``; ``path:<module>`` for a module unit
    symbol: str
    path: str
    kind: str  # "function" | "method" | "class" | "module" | "removed"
    start: int
    end: int
    diff: str = ""
    body: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)  # review_context's item shape
    linked: list[str] = field(default_factory=list)  # ids of the linked units
    cut: list[str] = field(default_factory=list)
    tokens: int = 0
    shown: list[tuple[str, int, int, str]] = field(default_factory=list)  # the diff's and the body's spans
    graph: bool = False  # items were attached from a graph
    old_body: str = ""  # the base body, numbered, for a changed def (the prompt does not show it; the diff has its lines)
    more: dict[str, int] = field(default_factory=dict)  # field -> items left out (cap or budget)
    contracts: str | None = None  # the installed package functions its added lines call; None when not asked for
    peers: bool = False  # its peers were looked for (review_units with the graph and peers)

    @property
    def qual(self) -> str:
        return self.symbol

    @property
    def span(self) -> tuple[int, int]:
        return self.start, self.end

    def fields(self) -> dict[str, str | None]:
        """The text a unit prompt formats, exactly :data:`FIELDS`. Each graph field is one string, one item per entry;
        None when no graph was attached (nothing outside the unit is shown), "" when one was and found nothing; a peer
        field is None also when the peers were not looked for. ``contracts`` needs no graph: None when not asked for or
        no site-packages was found, "" when none matched."""
        out: dict[str, str | None] = {"unit": f"{self.symbol} ({self.path}:{self.start}-{self.end})", "diff": self.diff, "body": self.body}
        for name in (*GRAPH_FIELDS, *PEER_FIELDS):
            if not self.graph or (name in PEER_FIELDS and not self.peers):
                out[name] = None
                continue
            rows = [i["code"] for i in self.items if _ITEM_FIELD[i["kind"]] == name]
            more = self.more.get(name, 0)
            out[name] = "\n".join(rows + ([f"({more} more)"] if more else []))
        out["contracts"] = self.contracts
        return out

    def spans(self) -> list[tuple[str, int, int, str]]:
        """(path, first line, last line, part) per run of lines the unit shows; part: diff, body, caller, callee,
        linked, each prefixed ``base-`` when its lines are base lines (a removed line, everything a removed unit
        shows). A test is shown by id only, so it has no span."""
        items = [
            (i["path"], i["line"], i["end_line"], ("base-" if i["side"] == "base" else "") + i["kind"]) for i in self.items if i["line"]
        ]
        return self.shown + items


class Units(list):
    """The units of a change, ordered by (path, start), with ``skipped``: {path, span, reason} for each change that
    made no unit (span: [first line, last line], or None for a whole file)."""

    skipped: list[dict[str, Any]]

    def __init__(self, units: Iterable[ReviewUnit] = (), skipped: Iterable[dict[str, Any]] = ()) -> None:
        super().__init__(units)
        self.skipped = list(skipped)


def render(unit: ReviewUnit) -> str:
    """The unit as one text: its fields in :data:`FIELDS` order under headings, empty ones left out."""
    parts = [f"## {name}\n{text}" for name, text in unit.fields().items() if text]  # None and "" both left out
    return "\n\n".join(parts) + ("\n\n(not shown: " + "; ".join(unit.cut) + ")" if unit.cut else "")


def review_units(
    report: Report,
    *,
    graph: bool = True,
    max_tokens: int = UNIT_TOKENS,
    repo: Path | None = None,
    packages: Packages | None = None,
    peers: bool = False,
) -> Units:
    """The units of *report*'s change. With its context (a graph review), the diff and both sides come from it, and
    ``graph`` attaches items. Without one (``review(..., graphs=False)``), they are read from git in *repo*, and the
    units have no items. With *packages* (:func:`code_intel.review.package_contracts.for_review`), each unit shows the
    contracts of the installed package functions its added lines call; without, its ``contracts`` is None. With
    ``peers`` (and the graph), each unit also gets its own peers."""
    ctx = report.context
    if ctx is not None:
        new: Reader = ctx.head.lines
        units = cut_units(ctx.diff, ctx.base.lines, new)
    elif repo is not None:
        new = _git_reader(repo, report.head_sha)
        units = cut_units(git_diff(repo, report.base_sha, report.head_sha), _git_reader(repo, report.base_sha), new)
    else:
        return Units()
    ids = {u.id for u in units}
    found = _peers(ctx, graph and peers)
    for unit in units:
        if graph and ctx is not None and unit.kind != "module":
            _attach(ctx, unit, ids, max_tokens, found)
        if packages is not None:
            unit.contracts = _contracts(unit, packages, new)
        unit.tokens = estimate_tokens(render(unit))
    return units


def _contracts(unit: ReviewUnit, packages: Packages, new: Reader) -> str:
    """The contracts of the installed package functions the unit's added lines call; "" for a removed unit (it has
    no added line) or when none is installed."""
    if unit.kind == "removed":
        return ""
    added = {n for path, a, b, part in unit.shown if part == "diff" and path == unit.path for n in range(a, b + 1)}
    return packages.text((name, f"{unit.path}:{line}") for name, line in called(new(unit.path), added, packages.local))


def _git_reader(repo: Path, sha: str) -> Reader:
    """A side's file lines read from git, as :meth:`Snapshot.lines` splits them."""
    memo: dict[str, list[str]] = {}

    def read(path: str) -> list[str]:
        if path not in memo:
            memo[path] = str(git(repo, "show", f"{sha}:{path}", check=False)).splitlines()
        return memo[path]

    return read


# --- the boundaries: the diff and the syntax trees --------------------------------------------------------------------


@dataclass(frozen=True)
class _Owner:
    """A definition that owns lines: a function or method (with every def nested in it), or a class body."""

    qual: str
    kind: str  # "function" | "method" | "class"
    start: int  # decorators included
    end: int
    sig_end: int  # the last line before the body
    doc: tuple[int, int] | None = None
    members: tuple[tuple[int, int], ...] = ()  # a class: its own functions and classes
    exits: tuple[int, ...] = ()  # a function: its own return and raise lines
    nth: int = 0  # which definition of this name in its file (a property setter, an overload, if/else alternates)
    last: bool = True  # the last definition of this name in its file: the one the graph names
    stub: bool = False  # an ``@overload`` signature: it folds into its implementation, if its scope has one


@dataclass
class _Share:
    """One owner's share of a file's change: its added head lines and removed base lines, and the owners."""

    key: tuple[str, str, int]  # (qual or "<module>", kind, head nth); a base def with no head def: -1 - its base nth
    head: _Owner | None = None
    base: _Owner | None = None
    added: dict[int, str] = field(default_factory=dict)
    removed: dict[int, str] = field(default_factory=dict)
    old_path: str | None = None
    head_stubs: list[tuple[int, int]] = field(default_factory=list)  # the head's folded @overload stubs, when one changed
    base_stubs: list[tuple[int, int]] = field(default_factory=list)  # the base's
    shadowed: bool = False  # a removed def whose name and kind the head still defines in its file


def cut_units(diff: Diff, old: Reader, new: Reader) -> Units:
    """The units of *diff* (without graph items), from its hunks and the two sides' syntax trees."""
    units: list[ReviewUnit] = []
    skipped: list[dict[str, Any]] = []
    shares: list[tuple[str, _Share]] = []
    for fd in diff.files:
        why = _not_reviewed(fd, new)
        if why:
            path = fd.new_path or fd.old_path or ""
            skipped.append({"path": path, "span": None, "side": None, "reason": why})
            continue
        sides_of = old(fd.old_path) if fd.old_path else [], new(fd.new_path) if fd.new_path else []
        shares += [(fd.new_path or fd.old_path or "", s) for s in _shares(fd, *sides_of)]
    sides = (_Side(old), _Side(new))  # each file tokenized and parsed once, however many shares it holds
    for path, share in _join_renames(list(_join_moves(shares)), old, new):
        why = _skip_reason(share, path, sides[0], sides[1])
        if why:
            lines = sorted(share.added) or sorted(share.removed)
            side = "head" if share.added else "base"
            skipped.append({"path": path, "span": [lines[0], lines[-1]], "side": side, "reason": why})
        else:
            units.append(_unit(path, share, old, new))
    return Units(sorted(units, key=lambda u: (u.path, u.start, u.id)), skipped)


def _not_reviewed(fd: FileDiff, new: Reader) -> str:
    path = fd.new_path or fd.old_path or ""
    if not path.endswith(".py"):
        return "not a Python file"
    if is_test_path(path):
        return "a test file: its tests are items of the units they reach"
    head = "\n".join(new(fd.new_path)[:5]).lower() if fd.new_path else ""
    return "a generated file" if any(m in head for m in _GENERATED) else ""


def owners(lines: list[str]) -> list[_Owner] | None:
    """The functions, methods and class bodies of a module that own lines; None if it does not parse."""
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None
    out: list[_Owner] = []
    _walk(tree.body, "", False, out)
    count = Counter((o.qual, o.kind) for o in out)
    seen: Counter[tuple[str, str]] = Counter()
    numbered = []
    for o in out:
        numbered.append(replace(o, nth=seen[o.qual, o.kind], last=seen[o.qual, o.kind] == count[o.qual, o.kind] - 1))
        seen[o.qual, o.kind] += 1
    return numbered


def _walk(body: list[ast.stmt], prefix: str, in_class: bool, out: list[_Owner]) -> None:
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            out.append(_owner(node, prefix, "method" if in_class else "function"))
        elif isinstance(node, ast.ClassDef):
            out.append(_owner(node, prefix, "class"))
            _walk(node.body, f"{prefix}{node.name}.", True, out)
        elif isinstance(node, ast.If | ast.Try | ast.With | ast.AsyncWith) and not in_class:
            inner = [*node.body, *getattr(node, "orelse", []), *getattr(node, "finalbody", [])]
            _walk(inner + [s for h in getattr(node, "handlers", []) for s in h.body], prefix, False, out)


def _owner(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, prefix: str, kind: str) -> _Owner:
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    end = node.end_lineno or node.lineno
    first = node.body[0]
    doc = (first.lineno, first.end_lineno or first.lineno) if _is_doc(first) else None
    sig_end = max(node.lineno, first.lineno - 1)
    if kind == "class":
        members = tuple(_span_of(n) for n in node.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef))
        return _Owner(prefix + node.name, kind, start, end, sig_end, doc, members=members)
    exits = tuple(sorted({n.lineno for n in _own(node) if isinstance(n, ast.Return | ast.Raise)}))
    return _Owner(prefix + node.name, kind, start, end, sig_end, doc, exits=exits, stub=any(map(_is_overload, node.decorator_list)))


def _is_overload(decorator: ast.expr) -> bool:
    """``@overload``, ``@typing.overload``, ``@typing_extensions.overload`` (or any module alias of them)."""
    return (isinstance(decorator, ast.Name) and decorator.id == "overload") or (
        isinstance(decorator, ast.Attribute) and decorator.attr == "overload"
    )


def _span_of(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> tuple[int, int]:
    return min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.end_lineno or node.lineno


def _is_doc(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)


def _own(fn: ast.AST) -> Iterator[ast.AST]:
    """*fn*'s nodes, not those of the functions, lambdas and classes nested in it."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            todo.extend(ast.iter_child_nodes(node))


def _innermost(found: list[_Owner], line: int) -> _Owner | None:
    """The smallest owner holding *line*; a class holds only the lines outside its members."""
    holding = [o for o in found if o.start <= line <= o.end and not (o.kind == "class" and any(a <= line <= b for a, b in o.members))]
    return min(holding, key=lambda o: o.end - o.start, default=None)


def _shares(fd: FileDiff, old_lines: list[str], new_lines: list[str]) -> list[_Share]:
    """The file's change, split by owner: each changed line goes to the smallest owner holding it on its side."""
    parsed_old, parsed_new = owners(old_lines), owners(new_lines)
    # a side that does not parse has no definitions to own lines: then neither side's do, and the file's change is one
    # module unit (a def still there must not read as removed because its new side cannot be parsed)
    old_owners = parsed_old if parsed_old is not None and parsed_new is not None else []
    new_owners = parsed_new if parsed_old is not None and parsed_new is not None else []
    old_into, new_into = _folds(old_owners), _folds(new_owners)
    pair = _pairs(fd, [o for o in old_owners if o not in old_into], [o for o in new_owners if o not in new_into])
    by_key: dict[tuple[str, str, int], _Share] = {}
    stubbed: set[tuple[str, str, int]] = set()  # shares a changed line of a folded stub went to

    def share_of(owner: _Owner | None, into: dict[_Owner, _Owner], paired: dict[_Owner, _Owner] | None) -> _Share:
        key = _key(owner, into, paired)
        if owner is not None and owner in into:
            stubbed.add(key)
        return by_key.setdefault(key, _Share(key, old_path=fd.old_path))

    for h in fd.hunks:
        for n, text in h.added.items():
            share_of(_innermost(new_owners, n), new_into, None).added[n] = text
        for n, text in h.removed.items():
            share_of(_innermost(old_owners, n), old_into, pair).removed[n] = text
    heads = {_key(o, new_into, None): o for o in new_owners if o not in new_into}
    names = {(o.qual, o.kind) for o in new_owners}
    bases = {_key(o, old_into, pair): o for o in old_owners if o not in old_into}
    for s in by_key.values():
        s.head = heads.get(s.key) if fd.new_path else None
        s.base = bases.get(s.key) if fd.old_path else None
        s.shadowed = s.head is None and s.base is not None and (s.base.qual, s.base.kind) in names
        if s.key in stubbed:  # a signature changed: the body shows every stub of each side with its implementation
            s.head_stubs = [(o.start, o.end) for o, impl in new_into.items() if impl is s.head]
            s.base_stubs = [(o.start, o.end) for o, impl in old_into.items() if impl is s.base]
    return list(by_key.values())


def _key(owner: _Owner | None, into: dict[_Owner, _Owner], paired: dict[_Owner, _Owner] | None) -> tuple[str, str, int]:
    """The key of the share a changed line goes to. Outside every def it is the module's. A folded stub's line goes to
    its implementation (*into*). On the head side (*paired* None) it is the def's ``(qual, kind, nth)``. On the base
    side, it is the head def the base def is paired with; a base def with none gets ``-1 - nth``, which no head key
    has."""
    if owner is None:
        return ("<module>", "module", 0)
    owner = into.get(owner, owner)
    if paired is not None and owner not in paired:
        return (owner.qual, owner.kind, -1 - owner.nth)
    o = owner if paired is None else paired[owner]
    return (o.qual, o.kind, o.nth)


def _folds(found: list[_Owner]) -> dict[_Owner, _Owner]:
    """Each ``@overload`` stub and the implementation it folds into: the last def of its name in its scope that is not
    a stub. A stub with none (a Protocol, a stub-only module) folds into nothing and stays its own owner."""
    impl = {(o.qual, o.kind): o for o in found if not o.stub}
    return {o: impl[o.qual, o.kind] for o in found if o.stub and (o.qual, o.kind) in impl}


def _pairs(fd: FileDiff, old: list[_Owner], new: list[_Owner]) -> dict[_Owner, _Owner]:
    """Each base def and the head def it became. One def of a name on each side is the same def. Several (overloads with
    no implementation, if/else alternates, property accessors): the diff's own alignment pairs a base def with the head
    def its unchanged lines map into; defs the change rewrote whole pair from the end, the last with the last (the one
    the graph names). Never by count from the start: a def added or removed before others would shift every pair."""
    by_name: dict[tuple[str, str], tuple[list[_Owner], list[_Owner]]] = {}
    for side, found in ((0, old), (1, new)):
        for o in found:
            by_name.setdefault((o.qual, o.kind), ([], []))[side].append(o)
    out: dict[_Owner, _Owner] = {}
    for bs, hs in by_name.values():
        if len(bs) == 1 and len(hs) == 1:
            out[bs[0]] = hs[0]
            continue
        score: Counter[tuple[int, int]] = Counter()
        for i, b in enumerate(bs):
            for line in range(b.start, b.end + 1):
                at = fd.map_line(line)
                score.update((i, j) for j, h in enumerate(hs) if at is not None and h.start <= at <= h.end)
        free_b, free_h = set(range(len(bs))), set(range(len(hs)))
        for (i, j), _ in score.most_common():
            if i in free_b and j in free_h:
                out[bs[i]] = hs[j]
                free_b.discard(i)
                free_h.discard(j)
        for i, j in zip(sorted(free_b, reverse=True), sorted(free_h, reverse=True), strict=False):
            out[bs[i]] = hs[j]
    return out


def _join_moves(shares: list[tuple[str, _Share]]) -> Iterator[tuple[str, _Share]]:
    """A def only removed in one file and only added under the same name in another is one share, at its new place."""
    # by name and kind: a def's position among same-name defs differs between its two files
    gone = {(s.key[:2], p): s for p, s in shares if s.head is None and s.base is not None and s.key[1] != "class"}
    births = Counter(s.key[:2] for _, s in shares if s.base is None and s.head is not None and s.key[1] != "class")
    born = {s.key[:2]: (p, s) for p, s in shares if s.base is None and s.head is not None and births[s.key[:2]] == 1}
    moved = {(k, p): born[k] for k, p in gone if k in born and born[k][0] != p and sum(1 for kk, _ in gone if kk == k) == 1}
    for (_, _), (_, s) in moved.items():
        old = gone[next(gp for gp in moved if moved[gp][1] is s)]
        s.removed, s.base, s.old_path = old.removed, old.base, old.old_path
    dropped = {id(gone[g]) for g in moved}
    yield from ((p, s) for p, s in shares if id(s) not in dropped)


def _join_renames(shares: list[tuple[str, _Share]], old: Reader, new: Reader) -> Iterator[tuple[str, _Share]]:
    """A def only removed and a def only added in one file, of one kind, whose bodies are alike (``RENAMED``), are one
    share: a renamed def, at its new name, with its old lines (and old name) in its diff."""
    gone = [(p, s) for p, s in shares if s.head is None and s.base is not None and s.key[1] in ("function", "method")]
    born = [(p, s) for p, s in shares if s.base is None and s.head is not None and s.key[1] in ("function", "method")]
    pairs = {id(g): [b for bp, b in born if bp == gp and b.key[1] == g.key[1] and _alike(g, b, old, new, bp)] for gp, g in gone}
    taken = Counter(id(b) for found in pairs.values() for b in found)
    dropped: set[int] = set()
    for _, g in gone:
        found = pairs[id(g)]
        if len(found) == 1 and taken[id(found[0])] == 1:
            found[0].removed, found[0].base = g.removed, g.base
            dropped.add(id(g))
    yield from ((p, s) for p, s in shares if id(s) not in dropped)


def _alike(gone: _Share, born: _Share, old: Reader, new: Reader, path: str) -> bool:
    """The two defs' whole bodies, past their signatures, are at least ``RENAMED`` alike."""
    a, b = _past_signature(gone.base, old(gone.old_path or path)), _past_signature(born.head, new(path))
    return bool(a and b) and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= RENAMED


def _past_signature(owner: _Owner | None, lines: list[str]) -> str:
    return "\n".join(t.strip() for t in lines[owner.sig_end : owner.end]) if owner else ""


TRIVIAL = "comments, blank lines, docstrings or whitespace only"
MOVED = "moved within the file, code unchanged"


class _Side:
    """One side of a change: its files, and each file's code tokens and syntax tree, each computed once per cut (one
    change can make many shares in one large file)."""

    def __init__(self, read: Reader) -> None:
        self.read = read
        self._tokens: dict[str, list[tuple[int, int, int, str]] | None] = {}
        self._trees: dict[str, ast.Module | None] = {}
        self._placements: dict[tuple[str, str], _Placement | None] = {}

    def tokens(self, path: str) -> list[tuple[int, int, int, str]] | None:
        """The file's code tokens as (line, block depth, type, text); None when it does not tokenize."""
        if path not in self._tokens:
            self._tokens[path] = _code_tokens(self.read(path))
        return self._tokens[path]

    def tree(self, path: str) -> ast.Module | None:
        """The file's syntax tree; None when it does not parse."""
        if path not in self._trees:
            try:
                self._trees[path] = ast.parse("\n".join(self.read(path)))
            except (SyntaxError, ValueError):
                self._trees[path] = None
        return self._trees[path]

    def placement(self, path: str, scope: str) -> _Placement | None:
        """The order of one scope of the file (:func:`_placement`); None when the file does not parse."""
        if (path, scope) not in self._placements:
            tree = self.tree(path)
            self._placements[path, scope] = None if tree is None else _placement(tree, scope)
        return self._placements[path, scope]


def _skip_reason(share: _Share, path: str, old: _Side, new: _Side) -> str | None:
    """Why the share makes no unit, or None when it is a change of code. Its owner's code is compared as Python tokens
    on both sides: comments, blank lines, the owner's docstring and whitespace inside a line drop out, while the order
    of statements, their indentation (block structure) and every string stay. A def moved to another file is never
    trivial: its place changed. Nor is a def or statement moved across the other in its scope, or a def moved below code
    that reads it when it runs (:func:`_placed_alike`): a def moved below the module line that uses it at import time
    breaks the import. A side that does not tokenize is a change."""
    if share.old_path and share.old_path != path and share.removed and share.added:
        return None
    old_path = share.old_path or path
    base = _tokens(old, old_path, share.base, share.base_stubs, share.key[1] == "module")
    head = _tokens(new, path, share.head, share.head_stubs, share.key[1] == "module")
    if base is None or base != head:
        return None
    added = Counter(t.rstrip() for t in share.added.values() if _code(t))
    removed = Counter(t.rstrip() for t in share.removed.values() if _code(t))
    if not added and not removed:  # only comments and blank lines: nothing moved that runs
        return TRIVIAL
    if not all(_placed_alike(old.placement(old_path, s), new.placement(path, s)) for s in _scopes(share)):
        return None
    return MOVED if added and added == removed else TRIVIAL


def _scopes(share: _Share) -> list[str]:
    """The scopes whose order of defs and statements a share's place depends on, as dotted class quals ("" is the
    module): a module share's is the module; a def's, the scope it sits in; a class body's, its scope and its own."""
    qual, kind, _nth = share.key
    if kind == "module":
        return [""]
    parent = qual.rpartition(".")[0]
    return [parent, qual] if kind == "class" else [parent]


@dataclass(frozen=True)
class _Placement:
    """The order of one scope's defs and statements: for each statement (its syntax tree, without positions, comments
    or whitespace, and which copy of it it is) the names of the scope's defs and classes above it; all of their names;
    and, per name, how many of the scope's defs and statements read it when they run before any def of that name above
    them (:func:`_reads_when_run`)."""

    above: dict[tuple[str, int], frozenset[str]]
    names: frozenset[str]
    early: Counter[str]


def _placed_alike(base: _Placement | None, head: _Placement | None) -> bool:
    """Whether a scope's defs and statements sit alike on both sides. Only defs and statements that both sides have
    count. Every statement must have the same defs above it: defs moved past each other are alike, a def or a statement
    moved across the other is not. And the same defs must be read, when the scope runs, before they are defined: so a
    def moved below a statement that uses it is a change even when the change also edits that statement, and so is a
    decorator or a base class moved below its user. Early reads are counted per name, so a second reader moved above
    the def (its name read early already, as an import's) is a change too. A side that does not parse is not alike."""
    if base is None or head is None:
        return False
    names = base.names & head.names
    if {n: k for n, k in base.early.items() if n in names} != {n: k for n, k in head.early.items() if n in names}:
        return False
    return all(base.above[s] & names == head.above[s] & names for s in base.above.keys() & head.above.keys())


def _placement(tree: ast.Module, scope: str) -> _Placement:
    """The :class:`_Placement` of *scope* (a dotted class qual; "" is the module) in *tree*."""
    body = tree.body
    for name in filter(None, scope.split(".")):
        body = next((n.body for n in body if isinstance(n, ast.ClassDef) and n.name == name), [])
    lazy = _defers_annotations(tree)
    seen: set[str] = set()
    above: dict[tuple[str, int], frozenset[str]] = {}
    copies: Counter[str] = Counter()
    early: Counter[str] = Counter()
    for node in body:
        early.update(_reads_when_run(node, lazy) - seen)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            seen.add(node.name)
            continue
        key = ast.dump(node)
        above[key, copies[key]] = frozenset(seen)  # each copy of a repeated statement in its own place
        copies[key] += 1
    return _Placement(above, frozenset(seen), early)


def _reads_when_run(node: ast.AST, lazy: bool) -> set[str]:
    """The names *node* reads when it runs: a statement's, a def's decorators and defaults, a class's bases and body.
    Never a function's or a lambda's body, which runs at a call; nor an annotation when *lazy* (the module defers
    them)."""
    out: set[str] = set()
    todo = [node]
    while todo:
        n = todo.pop()
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            out.add(n.id)
        todo.extend(_run_parts(n, lazy))
    return out


def _run_parts(n: ast.AST, lazy: bool) -> list[ast.AST]:
    """The parts of *n* that run when *n* runs (:func:`_reads_when_run`)."""
    if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        a = n.args
        notes = [] if lazy or isinstance(n, ast.Lambda) else _annotations(n)
        return [*getattr(n, "decorator_list", []), *a.defaults, *filter(None, a.kw_defaults), *notes]
    if isinstance(n, ast.AnnAssign) and lazy:
        return [n.target, *filter(None, [n.value])]
    return list(ast.iter_child_nodes(n))


def _annotations(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    """A def's parameter and return annotations."""
    a = fn.args
    params = [*a.posonlyargs, *a.args, *filter(None, [a.vararg]), *a.kwonlyargs, *filter(None, [a.kwarg])]
    return [x for x in (*(p.annotation for p in params), fn.returns) if x is not None]


def _defers_annotations(tree: ast.Module) -> bool:
    """Whether the module has ``from __future__ import annotations``: its annotations are then never run."""
    return any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names) for n in tree.body
    )


def _code(text: str) -> bool:
    t = text.strip()
    return bool(t) and not t.startswith("#")


#: tokens that carry no code: compared away
_NOT_CODE = {tokenize.COMMENT, tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER}


def _code_tokens(lines: list[str]) -> list[tuple[int, int, int, str]] | None:
    """A file's code tokens as (line, block depth, type, text), without comments, blank lines and INDENT and DEDENT
    tokens: depth stands for them, since an indent's width is style and a dedent before a def belongs to the block it
    closes, while how deep a line sits is the code's structure. None when the file does not tokenize."""
    try:
        found = list(tokenize.generate_tokens(iter([t + "\n" for t in lines]).__next__))
    except (tokenize.TokenError, SyntaxError):
        return None
    out: list[tuple[int, int, int, str]] = []
    depth = 0
    for t in found:
        depth += (t.type == tokenize.INDENT) - (t.type == tokenize.DEDENT)
        if t.type not in _NOT_CODE | {tokenize.INDENT, tokenize.DEDENT}:
            out.append((t.start[0], depth, t.type, "" if t.type == tokenize.NEWLINE else t.string))
    return out


def _tokens(side: _Side, path: str, owner: _Owner | None, stubs: list[tuple[int, int]], module: bool) -> list[tuple[int, int, str]] | None:
    """The code tokens of one side of a share: those starting on its region's lines (:func:`_region`), without the
    owner's docstring, each with its block depth relative to the region's first token. None when the file does not
    tokenize."""
    found = side.tokens(path)
    if found is None:
        return None
    region = _region(side.read(path), owner, stubs, module)
    doc = owner.doc if owner is not None and owner.doc else (0, -1)
    mine = [(depth, kind, text) for line, depth, kind, text in found if line in region and not doc[0] <= line <= doc[1]]
    first = mine[0][0] if mine else 0
    return [(depth - first, kind, text) for depth, kind, text in mine]


def _region(lines: list[str], owner: _Owner | None, stubs: list[tuple[int, int]], module: bool) -> set[int]:
    """A share's lines on one side: a module share's are the file's lines outside every def and class; a class's, its
    span without its members; a function's, its span (nested defs included) and its folded ``@overload`` stubs."""
    if module:
        inside = {n for o in owners(lines) or [] for n in range(o.start, o.end + 1)}
        return {n for n in range(1, len(lines) + 1) if n not in inside}
    if owner is None:
        return set()
    span = {n for n in range(owner.start, owner.end + 1) if not any(a <= n <= b for a, b in owner.members)}
    return span | {n for a, b in stubs for n in range(a, b + 1)}


# --- a unit's diff and body -------------------------------------------------------------------------------------------


def _unit(path: str, share: _Share, old: Reader, new: Reader) -> ReviewUnit:
    qual, kind, _nth = share.key
    owner = share.head or share.base
    removed = share.head is None and share.base is not None
    if kind == "module" or owner is None:
        lines = sorted(share.added) or sorted(share.removed)
        unit = ReviewUnit(f"{path}:<module>", "<module>", path, "module", lines[0], lines[-1])
    else:
        where = (share.old_path or path) if removed else path
        node_kind = _NODE_KIND[owner.kind]
        suffix = _suffix(owner, removed and share.shadowed)
        unit = ReviewUnit(f"{where}:{qual}:{node_kind}{suffix}", qual, where, "removed" if removed else kind, owner.start, owner.end)
    unit.diff, diff_spans = _diff(share, path)
    unit.body, body_spans = _body(unit, share, (old if _on_base(unit, share) else new)(unit.path))
    unit.shown = diff_spans + body_spans
    if share.base is not None and not removed:
        base_lines = old(share.old_path or path)
        unit.old_body = _gapped(base_lines, list(range(share.base.start, min(share.base.end, len(base_lines)) + 1)), "b")
    return unit


def _suffix(owner: _Owner, shadowed: bool) -> str:
    """The id's tail. The graph names the last def of a name, so an earlier one gets "@<line>". A removed def whose name
    the head still defines gets "@b<base line>": the graph's id is the def still there (its own unit, with the callers
    that now reach it), so the removed one takes no graph items, and its "b" line never collides with a head line."""
    if shadowed:
        return f"@b{owner.start}"
    return "" if owner.last else f"@{owner.start}"


def _diff(share: _Share, path: str) -> tuple[str, list[tuple[str, int, int, str]]]:
    """The share's removed lines, then its added lines, numbered; a moved def names both files."""
    rows: list[str] = []
    old_path = share.old_path or path
    if share.removed:
        rows += ([f"@@ {old_path}"] if old_path != path else []) + [
            f"{'b' + str(n):>6} -  {t[:_LINE_CHARS]}" for n, t in sorted(share.removed.items())
        ]
    if share.added:
        rows += ([f"@@ {path}"] if old_path != path and share.removed else []) + [
            f"{n:>6} +  {t[:_LINE_CHARS]}" for n, t in sorted(share.added.items())
        ]
    return "\n".join(rows), _runs(old_path, share.removed, "base-diff") + _runs(path, share.added, "diff")


def _runs(path: str, lines: Iterable[int], part: str) -> list[tuple[str, int, int, str]]:
    out: list[tuple[str, int, int, str]] = []
    for n in sorted(lines):
        if out and out[-1][2] == n - 1:
            out[-1] = (path, out[-1][1], n, part)
        else:
            out.append((path, n, n, part))
    return out


def _on_base(unit: ReviewUnit, share: _Share) -> bool:
    """Whether the unit's own lines are base lines: a removed def's, or a module share that only removed lines (its
    head has no line at those numbers; a deleted file has no head at all)."""
    return unit.kind == "removed" or (unit.kind == "module" and not share.added)


def _body(unit: ReviewUnit, share: _Share, lines: list[str]) -> tuple[str, list[tuple[str, int, int, str]]]:
    """The unit's numbered code: whole, or capped (:func:`_keep`) when over ``BODY_TOKENS``. Base lines are numbered
    ``b<n>`` under ``[base] <path>`` and their spans are ``base-body``."""
    on_base = _on_base(unit, share)
    owner = share.base if unit.kind == "removed" else share.head
    changed = set(share.removed if on_base else share.added)
    if unit.kind == "module":
        keep = {m for n in changed if _code((share.removed if on_base else share.added)[n]) for m in range(n - 2, n + 3)}
    elif unit.kind == "class" and owner is not None:
        keep = {n for n in range(owner.start, owner.end + 1) if not any(a <= n <= b for a, b in owner.members)}
    else:
        keep = set(range(unit.start, unit.end + 1))
        keep |= {n for a, b in (share.base_stubs if unit.kind == "removed" else share.head_stubs) for n in range(a, b + 1)}
    keep = {n for n in keep if 1 <= n <= len(lines)}
    if owner is not None and estimate_tokens("\n".join(lines[n - 1] for n in keep)) > BODY_TOKENS:
        whole = len(keep)
        keep = _keep(owner, changed) & keep
        unit.cut.append(f"body: {len(keep)} of {whole} lines shown")
    text = _gapped(lines, sorted(keep), "b" if on_base else "")
    mark = "[base] " if on_base else ""
    return (f"{mark}{unit.path}\n{text}" if text else ""), _runs(unit.path, keep, "base-body" if on_base else "body")


def _keep(owner: _Owner, changed: set[int]) -> set[int]:
    """A capped body: the signature, the docstring's head, each changed line with ``CHANGE_CONTEXT`` lines around it,
    and the return and raise lines."""
    keep = set(range(owner.start, owner.sig_end + 1)) | set(owner.exits)
    if owner.doc:
        keep |= set(range(owner.doc[0], min(owner.doc[1], owner.doc[0] + 2) + 1))
    for n in changed:
        keep |= set(range(n - CHANGE_CONTEXT, n + CHANGE_CONTEXT + 1))
    return keep


def _gapped(lines: list[str], keep: list[int], side: str = "") -> str:
    """*keep*'s lines numbered, with "… N lines …" where lines are left out. *side* "b" marks base numbers, so a base
    line is never read as a head line."""
    rows: list[str] = []
    for i, n in enumerate(keep):
        if i and n - keep[i - 1] > 1:
            rows.append(f"      … {n - keep[i - 1] - 1} lines …")
        rows.append(f"{side + str(n):>5} | {lines[n - 1].rstrip()[:_LINE_CHARS]}")
    return "\n".join(rows)


# --- graph items ------------------------------------------------------------------------------------------------------


def _attach(ctx: Context, unit: ReviewUnit, ids: set[str], max_tokens: int, found: Peers | None = None) -> None:
    """The unit's graph items, in budget order, while they fit after its diff and body; with *found* (the change's
    peers), the unit's own last."""
    ix = ctx.bix if unit.kind == "removed" else ctx.hix
    if unit.id not in ix.symbols:
        return
    unit.graph = True
    budget = [max_tokens - estimate_tokens(unit.diff + "\n" + unit.body)]  # tokens left for the items
    links = _links(ctx, unit.id, ids)
    unit.linked = [sid for sid, _ in links]
    _take(budget, unit, "linked", [_linked_item(ctx, sid, why) for sid, why in links], len(links))
    _take(budget, unit, "caller", _callers(ctx, ix, unit, ids), MAX_CALLERS)
    _take(budget, unit, "callee", _callees(ctx, ix, unit, ids), MAX_CALLEES)
    _take(budget, unit, "test", [_test_item(t) for t in ix.selected_tests(unit.id)], MAX_TESTS)
    if found is not None:
        _attach_peers(ctx, unit, budget, found)
    if unit.kind == "removed":  # its own callees were read from the base; its callers are shown at the head
        for item in unit.items:
            item["side"] = "base" if item["kind"] == "callee" else item["side"]


def _take(budget: list[int], unit: ReviewUnit, kind: str, found: list[dict[str, Any]], cap: int) -> None:
    """Add *found* up to *cap* while each fits what is left of *budget* (one counter, shared by the kinds); name
    what was left out."""
    kept = 0
    for item in found[:cap]:
        cost = estimate_tokens(_text(item) + "\n")
        if cost > budget[0]:
            break
        budget[0] -= cost
        unit.items.append(item)
        kept += 1
    if kept < len(found):
        unit.cut.append(f"{_ITEM_FIELD[kind]}: {kept} of {len(found)} shown")
        unit.more[_ITEM_FIELD[kind]] = len(found) - kept


def _links(ctx: Context, sid: str, ids: set[str]) -> list[tuple[str, str]]:
    """(unit id, how) per other unit one CALLS edge away, at the head or the base."""
    out: dict[str, str] = {}
    for ix in (ctx.hix, ctx.bix):
        for e in ix.outgoing.get(sid, []):
            if e.type == EdgeType.CALLS and e.target_id in ids and e.target_id != sid:
                out.setdefault(e.target_id, "calls")
        for e in ix.callers(sid):
            if e.source_id in ids:
                out.setdefault(e.source_id, "called_by")
    return sorted(out.items())


def _linked_item(ctx: Context, sid: str, why: str) -> dict[str, Any]:
    side = ctx.hix if sid in ctx.hix.symbols else ctx.bix
    node = side.symbols[sid]
    a = node.start_line or 1
    item = _item("linked", node.file_path, a, a, sid, True, why, f"{why} {qual_of(sid)} ({node.file_path}:{a})")
    return item | {"side": "head" if side is ctx.hix else "base"}


def _callers(ctx: Context, ix: Index, unit: ReviewUnit, ids: set[str]) -> list[dict[str, Any]]:
    """Callers that are not units, outside the change first, each at its call line once, shown at the head. A removed
    unit's callers come from the base graph (the head has no edge to it) and are shown where they still call it at the
    head: that is the breakage. One that is gone at the head is not shown."""
    seen: set[tuple[str, int]] = set()
    out: list[tuple[bool, str, int, dict[str, Any]]] = []
    for e, made in _caller_edges(ix, unit.id):
        site = _call_site(ix, e, ids, seen)
        at = _still_calling(ctx, *site) if site is not None and unit.kind == "removed" else site
        if at is not None:
            out.append(_caller_item(ctx, unit, *at, made=made, reads=(e.metadata or {}).get("call_type") == "property"))
    framework = [] if unit.kind == "removed" else _framework_callers(ctx, ix, unit)
    return framework + [i for *_, i in sorted(out, key=lambda t: t[:3])]


def _caller_edges(ix: Index, sid: str) -> Iterator[tuple[Any, str | None]]:
    """Each edge that calls *sid*, with None. The graph's edge from a constructed class to the ``__init__`` it runs has
    no call line of its own: in its place come the edges that construct the class, each with the class's name."""
    for e in ix.callers(sid):
        if (e.metadata or {}).get("resolution_tier") != _CONSTRUCTOR_INIT:
            yield e, None
            continue
        made = qual_of(e.source_id)
        yield from ((site, made) for site in ix.callers(e.source_id))


def _framework_callers(ctx: Context, ix: Index, unit: ReviewUnit) -> list[dict[str, Any]]:
    """For an entry point, the caller its graph callers leave out: each route that runs it, where it is declared, or
    else the kind of entry point a decorator makes it. Without these an entry point's callers read "none found"."""
    routes = sorted(ix.routes.get(unit.id, []), key=lambda n: (n.file_path, n.start_line or 0, n.id))
    if routes:
        more = len(routes) - MAX_ROUTES
        tail = [_item("caller", unit.path, None, None, unit.id, True, "routes to it", f"({more} more route{'s' * (more > 1)})")]
        return [_route_item(ctx, unit, r) for r in routes[:MAX_ROUTES]] + (tail if more > 0 else [])
    kind = entry_point(ix, unit.id)
    text = f"a {kind}: its framework calls `{unit.symbol}`, not code the graph sees"
    return [_item("caller", unit.path, unit.start, unit.start, unit.id, True, kind, text)] if kind else []


def _route_item(ctx: Context, unit: ReviewUnit, route: Node) -> dict[str, Any]:
    at = route.start_line or 1
    text = f"{route.file_path}:{at} route {route.name}: the framework calls `{unit.symbol}` for each request"
    return _item("caller", route.file_path, at, at, route.id, ctx.changed_file(route.file_path), "routes to it", text)


def _call_site(ix: Index, e: Any, ids: set[str], seen: set[tuple[str, int]]) -> tuple[Any, int] | None:
    """The caller and its call line, once each; None for an unknown symbol, a unit or a test."""
    src = ix.symbols.get(e.source_id)
    line = (e.metadata or {}).get("call_line") or (src.start_line if src else None) or 1
    if src is None or e.source_id in ids or ix.is_test(src) or (src.id, line) in seen:
        return None
    seen.add((src.id, line))
    return src, line


def _still_calling(ctx: Context, src: Any, line: int) -> tuple[Any, int] | None:
    """A base caller of a removed unit at the head: the same symbol (in its file's new path, if the change renamed the
    file) and its call line mapped through the diff, which places it exactly even past a comment or docstring the
    change added above it. A call line the change rewrote without making a unit (a comment or whitespace edit) has no
    mapped line: it moves by as much as its def moved. None when the caller is gone at the head."""
    path, at = ctx.diff.map_line(src.file_path, line)
    sid = src.id if path in (None, src.file_path) else path + src.id[len(src.file_path) :]
    head = ctx.hix.symbols.get(sid)
    if head is None:
        return None
    return head, at if at is not None else line + (head.start_line or 0) - (src.start_line or 0)


def _caller_item(
    ctx: Context, unit: ReviewUnit, src: Any, line: int, made: str | None = None, reads: bool = False
) -> tuple[bool, str, int, dict[str, Any]]:
    """A caller at its head call line, with the lines after it that show how the result is used, behind its sort key
    (whether its file is in the change, its path, its line). *made* names the class a constructor's caller constructs
    there; *reads* marks a property read there (no parentheses, but the getter runs)."""
    b = min(span(src)[1], line + CALL_AFTER)
    in_pr = ctx.changed_file(src.file_path)
    lines = ctx.head.lines(src.file_path)
    how = f" (constructs {made})" if made else ""
    text = f"{src.file_path}:{line} in {qual_of(src.id)}{how}:  {_at(lines, line).strip()}"
    text += "".join(f"\n    {_at(lines, n).rstrip()[:_LINE_CHARS]}" for n in range(line + 1, b + 1))
    why = f"constructs `{made}`, which runs `{unit.symbol}`" if made else f"{'reads' if reads else 'calls'} `{unit.symbol}`"
    return in_pr, src.file_path, line, _item("caller", src.file_path, line, b, src.id, in_pr, why, text)


def _callees(ctx: Context, ix: Index, unit: ReviewUnit, ids: set[str]) -> list[dict[str, Any]]:
    """What the unit calls, each callee once with its call line, outside the change first. The getters of properties
    it reads come after every call, so under ``MAX_CALLEES`` a read only takes a slot no call needs."""
    snap = ctx.base if unit.kind == "removed" else ctx.head
    out: dict[str, dict[str, Any]] = {}
    reads: set[str] = set()
    for e in ix.outgoing.get(unit.id, []):
        dst = ix.symbols.get(e.target_id)
        if e.type != EdgeType.CALLS or dst is None or e.target_id in ids or ix.is_test(dst) or dst.id in out:
            continue
        if dst.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
            continue
        d = dst.start_line or span(dst)[0]
        line = (e.metadata or {}).get("call_line")
        own = snap.lines(unit.path)
        call = f"{unit.path}:{line}:  {_at(own, line).strip()}  ->  " if line else ""
        text = f"{call}{dst.file_path}:{d}:  {_at(snap.lines(dst.file_path), d).strip()}"
        if (e.metadata or {}).get("call_type") == "property":
            reads.add(dst.id)
        how = "reads" if dst.id in reads else "calls"
        out[dst.id] = _item("callee", dst.file_path, d, d, dst.id, ctx.changed_file(dst.file_path), f"`{unit.symbol}` {how} it", text)
    return sorted(out.values(), key=lambda i: (i["symbol"] in reads, i["in_pr"], i["path"], i["line"]))


def _test_item(test: Any) -> dict[str, Any]:
    """A test by id only: no code shown, so no lines."""
    return _item("test", test.node.file_path, None, None, test.node.id, False, f"a test that reaches it ({test.reason})", test.node_id)


def _peers(ctx: Context | None, wanted: bool) -> Peers | None:
    """The change's peers, once for all its units; None when not wanted or without a graph."""
    if not wanted or ctx is None:
        return None
    from code_intel.review.peers import find

    return find(ctx)


def _attach_peers(ctx: Context, unit: ReviewUnit, budget: list[int], found: Peers) -> None:
    """The unit's peers for its own changed lines: the contracts of the functions they call, the other readers and
    writers of the names they use, and other calls of those functions, in that order while they fit."""
    from code_intel.review.peers import contract_text, for_unit, sibling_text

    unit.peers = True
    callees, siblings = for_unit(found, unit.shown)
    contracts = [
        _item("contract", c.path, c.line, c.line, c.sid, ctx.changed_file(c.path), "a function it calls", contract_text(c)) for c in callees
    ]
    _take(budget, unit, "contract", contracts, MAX_CONTRACTS)
    _take(budget, unit, "data", _field_items(ctx, unit, found), MAX_FIELDS)
    rows = [
        _item("sibling", p, n, n, src, ctx.changed_file(p), f"also calls `{c.name}`", sibling_text(ctx, c, src, p, n))
        for c, (src, p, n) in siblings
    ]
    _take(budget, unit, "sibling", rows, MAX_SIBLINGS)


def _field_items(ctx: Context, unit: ReviewUnit, found: Peers) -> list[dict[str, Any]]:
    """The other code that reads or writes the names the unit's own changed lines read or write, at the head, best
    first (:func:`code_intel.review.data_sites.for_lines`)."""
    from code_intel.review.data_sites import VERBS, for_lines, site_text

    out = []
    for touch, use in for_lines(found.sites, unit.shown, MAX_FIELDS):
        why = f"{VERBS[use.role]} `{touch.shown()}`, which `{unit.symbol}` {touch.phrase()}"
        sid = _symbol_at(ctx.hix, use.path, use.line)
        out.append(_item("data", use.path, use.line, use.line, sid, ctx.changed_file(use.path), why, site_text(ctx.head, use)))
    return out


def _symbol_at(ix: Index, path: str, line: int) -> str:
    """The innermost symbol of *path* whose lines hold *line*; ``path:<module>`` outside every one."""
    around = [n for n in ix.by_file.get(path, []) if n.id in ix.symbols and span(n)[0] <= line <= span(n)[1]]
    return min(around, key=lambda n: span(n)[1] - span(n)[0]).id if around else f"{path}:<module>"


def _item(kind: str, path: str, line: int | None, end: int | None, sid: str, in_pr: bool, why: str, code: str) -> dict[str, Any]:
    """review_context's item shape."""
    return {
        "kind": kind,
        "path": path,
        "line": line,
        "end_line": end,
        "symbol": sid,
        "in_pr": in_pr,
        "why": why,
        "code": code,
        "side": "head",
    }


def _text(item: dict[str, Any]) -> str:
    """An item's text, as the unit prompt shows it."""
    return item["code"]


def _at(lines: list[str], n: int | None) -> str:
    return lines[n - 1] if n and 1 <= n <= len(lines) else ""
