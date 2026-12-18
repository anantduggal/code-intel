"""Other code that reads or writes the data a change reads or writes, found by name.

The call graph links code by its calls. Data links it too, and the graph cannot see that: a background job that fills
a record's field and a request handler that now reads it never call each other. This module finds such places by
name, at the head, without running anything.

**The change's names.** On each changed line of a Python file that is not a test (a head line added, a base line
removed), every:

- attribute read or written and not called (``job.status``, ``self.total += n``; ``x.save()`` is a call, which the
  graph already follows);
- string key: a subscript (``row["video_id"]``), ``.get`` / ``.pop`` / ``.setdefault("key")``, ``getattr`` /
  ``hasattr`` / ``setattr`` / ``delattr(obj, "name")``, a dict display's key (``{"video_id": v}``, a write);
- keyword of a call that stores a record (a class call ``Video(status=...)``, ``dict``, ``.create``, ``.update``,
  ``.values``, ``.get_or_create``, ``.update_or_create``: a write) or selects one (``.filter``, ``.filter_by``,
  ``.exclude``, ``.get``: a read);
- field a class body declares (``status: str = "new"``, ``status = Column(...)``).

An attribute of a module imported from outside the repository (``np.float32``, ``logging.INFO``) is not the
repository's data and is left out, as are dunder names.

**Their other sites.** Every other place in the head's Python files that reads, writes or declares one of those names
in one of those forms, outside the change's own lines (``git grep`` finds the files, their syntax trees the uses). A
name with more than ``COMMON`` sites says little about any one of them: it is named, not listed. The rest are ranked:
first the names whose other sites go the other way in another file of code, not a test (the change reads what others
write, or writes what others read), the rarest first; within a name, those sites first (for a name the change reads,
its writers elsewhere: the link the graph misses), then its declarations, then the other way elsewhere, then the same
way; code before tests, other files before the change's own. A unit shows no test's site (its tests are listed
apart). Every list is capped, and the search reads at most ``MAX_FILES`` files, in a fixed order, whatever the clock
says (a hard safety guard, ``GUARD_SECONDS``, logs when it stops it).

It is the ``fields`` part of the peers block (:mod:`code_intel.review.peers`): in a whole-change prompt, and as each
unit's ``fields`` rows (:mod:`code_intel.review.unit_review`).
"""

from __future__ import annotations

import ast
import logging
import re
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.advanced.budget import estimate_tokens
from code_intel.review.checks import is_test_path
from code_intel.review.snapshot import WORKTREE, git

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.sources import Snapshot

COMMON = 40  # a name with more other sites than this is named, not listed
MAX_QUERY = 60  # the change's names searched for, in diff order
MAX_NAMES = 6  # names the fields part lists
SITES_PER_NAME = 4
MAX_TOKENS = 1_200  # the fields part's cap: the peers block shares the reach context's budget with the code
MAX_FILES = 400  # files whose syntax trees are read for sites, in a fixed order: the only cap on what is read
GUARD_SECONDS = 300.0  # a hard safety only, never a budget: past it no new file is read, and that is logged
GIT_TIMEOUT = 20.0
LINE_CHARS = 160
_KEY = re.compile(r"[A-Za-z_][\w.\-]{1,63}")
_KEY_CALLS = {"get": "read", "pop": "read", "setdefault": "write"}
_ATTR_CALLS = {"getattr": "read", "hasattr": "read", "setattr": "write", "delattr": "write"}
_STORE_CALLS = frozenset({"dict", "create", "update", "values", "get_or_create", "update_or_create"})
_SELECT_CALLS = frozenset({"filter", "filter_by", "exclude", "get"})
VERBS = {"read": "reads", "write": "writes", "declare": "declares"}
_SHOWN = {"attribute": ".{}", "key": '["{}"]', "keyword": "{}=", "field": "{}"}
_GIT_ERRORS = (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError)


@dataclass(frozen=True)
class Use:
    """One place a name is read, written or declared."""

    name: str
    form: str  # attribute | key | keyword | field
    role: str  # read | write | declare
    path: str
    line: int
    scope: str  # the enclosing classes and defs, dotted; "" at module level


@dataclass
class Touch:
    """How the change uses one name: where (side, path, line, role, form), in diff order."""

    name: str
    at: list[tuple[str, str, int, str, str]] = field(default_factory=list)

    def roles(self, side: str) -> set[str]:
        return {role for s, _, _, role, _ in self.at if s == side}

    def reads(self) -> bool:
        return any(role == "read" for *_, role, _ in self.at)

    def writes(self) -> bool:
        return any(role != "read" for *_, role, _ in self.at)

    def shown(self) -> str:
        """The name as the change first spells it: ``.status``, ``["video_id"]``, ``status=``."""
        return _SHOWN[self.at[0][4]].format(self.name)

    def phrase(self) -> str:
        """What the change does with it: "reads", "reads and writes", "no longer writes"..."""
        now, gone = self.roles("head"), self.roles("base") - self.roles("head")
        parts = [_verbs(now)] if now else []
        return " and ".join([*parts, f"no longer {_verbs(gone)}"] if gone else parts)

    def first(self) -> str:
        side, path, line, *_ = self.at[0]
        return f"{path}:{line}" + (" (base)" if side == "base" else "")

    def opposite(self, use: Use) -> bool:
        """Whether *use* goes the other way: it writes or declares what the change reads, or reads what it writes."""
        return (self.reads() and use.role != "read") or (self.writes() and use.role == "read")


@dataclass
class Sites:
    """The change's names and their other sites at the head: ``listed`` (ranked names → ranked sites, uncapped),
    ``common`` (names with more than COMMON sites), how many files held a name and how many were read."""

    touched: dict[str, Touch] = field(default_factory=dict)
    listed: dict[str, list[Use]] = field(default_factory=dict)
    common: list[str] = field(default_factory=list)
    candidates: int = 0
    read: int = 0
    changed: frozenset[str] = frozenset()  # the change's files, both sides
    guarded: bool = False  # the safety guard stopped the reads (GUARD_SECONDS): the sites are not complete

    @property
    def complete(self) -> bool:
        return self.read >= self.candidates


def _verbs(roles: set[str]) -> str:
    return " and ".join(VERBS[r] for r in ("read", "write", "declare") if r in roles)


# --- uses: the names a syntax tree reads, writes or declares --------------------------------------------------------


class _Uses(ast.NodeVisitor):
    """Every :class:`Use` in one file (see the module doc). *external*: local names bound to modules from outside the
    repository, whose attributes are not the repository's data."""

    def __init__(self, path: str, external: frozenset[str]) -> None:
        self.path, self.external = path, external
        self.scope: list[str] = []
        self.called: set[int] = set()
        self.out: list[Use] = []

    def add(self, name: str, form: str, role: str, line: int) -> None:
        if name.startswith("__") and name.endswith("__"):
            return
        self.out.append(Use(name, form, role, self.path, line, ".".join(self.scope)))

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        for target in _declared(node.body):
            self.add(target.id, "field", "declare", target.lineno)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        base = node.value
        if id(node) not in self.called and not (isinstance(base, ast.Name) and base.id in self.external):
            self.add(node.attr, "attribute", _role(node.ctx), node.end_lineno or node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        key = _key(node.slice)
        if key is not None:
            self.add(key, "key", _role(node.ctx), node.slice.lineno)
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        for k in node.keys:
            key = _key(k)
            if k is not None and key is not None:
                self.add(key, "key", "write", k.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self.called.add(id(node.func))
        name = _callee(node.func)
        self._named_arg(node, name)
        role = _keyword_role(name)
        for kw in node.keywords if role and not self._outside(node.func) else ():
            if kw.arg:
                self.add(kw.arg, "keyword", role, kw.lineno)
        self.generic_visit(node)

    def _named_arg(self, node: ast.Call, name: str) -> None:
        """A key named in ``.get / .pop / .setdefault("key")``, an attribute in ``getattr / setattr (obj, "name")``."""
        calls, form, pos = (_KEY_CALLS, "key", 0) if isinstance(node.func, ast.Attribute) else (_ATTR_CALLS, "attribute", 1)
        key = _key(node.args[pos]) if name in calls and len(node.args) > pos else None
        if key is not None:
            self.add(key, form, calls[name], node.args[pos].lineno)

    def _outside(self, func: ast.expr) -> bool:
        """A callee from a module outside the repository (``Column``, ``sa.Column``, ``Field``): its keywords are
        settings of a library call, not fields of the repository's records."""
        while isinstance(func, ast.Attribute):
            func = func.value
        return isinstance(func, ast.Name) and func.id in self.external


def _callee(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _keyword_role(name: str) -> str:
    """What a call's keywords do to the fields they name: "write" for a call that stores a record (a class, ``dict``,
    ``.create``, ``.update``...), "read" for one that selects (``.filter``...), "" for any other call."""
    if name in _STORE_CALLS or name[:1].isupper():
        return "write"
    return "read" if name in _SELECT_CALLS else ""


def _declared(body: list[ast.stmt]) -> Iterator[ast.Name]:
    """The names a class body assigns or annotates directly (its fields and class attributes)."""
    for stmt in body:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if isinstance(stmt, ast.AnnAssign) else []
        yield from (t for t in targets if isinstance(t, ast.Name))


def _role(ctx: ast.expr_context) -> str:
    return "write" if isinstance(ctx, ast.Store | ast.Del) else "read"


def _key(node: ast.AST | None) -> str | None:
    """A string constant that reads as a key or a name ("video_id", "Content-Type"), not prose."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and _KEY.fullmatch(node.value):
        return node.value
    return None


def _external(tree: ast.Module, internal: frozenset[str]) -> frozenset[str]:
    """The local names this file's imports bind to modules from outside the repository (*internal*: the top-level
    names the repository's own modules can start with)."""
    return frozenset(name for node in ast.walk(tree) for name in _bound_outside(node, internal))


def _bound_outside(node: ast.AST, internal: frozenset[str]) -> set[str]:
    if isinstance(node, ast.Import):
        return {_bound(a).split(".")[0] for a in node.names if a.name.split(".")[0] not in internal}
    if isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] not in internal:
        return {_bound(a) for a in node.names}
    return set()


def _bound(alias: ast.alias) -> str:
    """The local name an import binds."""
    return alias.asname or alias.name


def internal_names(files: Iterable[str]) -> frozenset[str]:
    """Every folder and module name along the repository's Python paths: an import whose first part is one of them may
    be the repository's own (a ``src/`` layout included)."""
    out: set[str] = set()
    for f in files:
        if f.endswith(".py"):
            p = PurePosixPath(f)
            out |= {*p.parts[:-1], p.stem}
    return frozenset(out)


def uses_in(snap: Snapshot, path: str, internal: frozenset[str]) -> list[Use]:
    """Every use in one Python file of *snap*, in line order; [] when it does not parse."""
    try:
        tree = ast.parse("\n".join(snap.lines(path)))
    except (SyntaxError, ValueError, RecursionError):
        return []
    visitor = _Uses(path, _external(tree, internal))
    visitor.visit(tree)
    return sorted(visitor.out, key=lambda u: (u.line, u.name))


# --- the change's names and their other sites ------------------------------------------------------------------------


def touched(ctx: Context, internal: frozenset[str]) -> dict[str, Touch]:
    """The names the change's own lines use, in diff order: the head's added lines, then the base's removed ones."""
    out: dict[str, Touch] = {}
    for side, snap, by_file in (("head", ctx.head, ctx.added_by_file), ("base", ctx.base, ctx.removed_by_file)):
        for path in sorted(by_file):
            lines = by_file[path]
            if not path.endswith(".py") or is_test_path(path) or not lines:
                continue
            for u in uses_in(snap, path, internal):
                if u.line in lines:
                    out.setdefault(u.name, Touch(u.name)).at.append((side, path, u.line, u.role, u.form))
    return out


def find(ctx: Context) -> Sites:
    """The change's names and, for each, its other sites at the head, ranked (see the module doc)."""
    internal = internal_names([*ctx.head.files, *ctx.base.files])
    names = touched(ctx, internal)
    sites = Sites(touched=names)
    query = list(names)[:MAX_QUERY]
    hits = _grep(ctx.head, query)
    if hits is None:
        hits = _scan(ctx.head, query)
    known = set(ctx.head.files)
    files = sorted((p for p in hits if not known or p in known), key=lambda p: (is_test_path(p), p))
    sites.candidates = len(files)
    found = _collect(ctx, files, set(query), internal, sites)
    _rank(ctx, sites, found)
    return sites


def _collect(ctx: Context, files: list[str], wanted: set[str], internal: frozenset[str], sites: Sites) -> dict[str, list[Use]]:
    """Each wanted name's uses in *files*, outside the change's own head lines: the first :data:`MAX_FILES` of them, in
    their (sorted) order, whatever the clock says, so the same change always lists the same sites. Only the safety
    guard (:data:`GUARD_SECONDS`) can stop the reads earlier; it says so in the log and in ``sites.guarded``."""
    started = time.monotonic()
    found: defaultdict[str, list[Use]] = defaultdict(list)
    for path in files[:MAX_FILES]:
        if time.monotonic() - started > GUARD_SECONDS:
            sites.guarded = True
            logging.getLogger(__name__).warning(
                "data sites: the safety guard stopped the reads after %.0f s, %d of %d files read", GUARD_SECONDS, sites.read, len(files)
            )
            break
        own = ctx.added_by_file.get(path, set())
        for u in uses_in(ctx.head, path, internal):
            if u.name in wanted and u.line not in own:
                found[u.name].append(u)
        sites.read += 1
    return found


def _rank(ctx: Context, sites: Sites, found: dict[str, list[Use]]) -> None:
    """Fill ``listed`` (ranked names, each with its ranked sites) and ``common``."""
    changed = sites.changed = frozenset(ctx.added_by_file) | frozenset(ctx.removed_by_file)
    ranked = []
    for name, uses in found.items():
        uses = list(dict.fromkeys(uses))  # the same use twice on one line (two equal keys) is one
        if len(uses) > COMMON:
            sites.common.append(name)
            continue
        t = sites.touched[name]
        other = [u for u in uses if t.opposite(u)]
        cross = any(u.path not in changed and not is_test_path(u.path) for u in other)
        key = (0 if cross else 1 if other else 2, len(uses), name)
        ranked.append((key, name, sorted(uses, key=lambda u, t=t: _site_key(t, u, changed))))
    sites.listed = {name: uses for _, name, uses in sorted(ranked)}
    sites.common.sort()


def _site_key(t: Touch, u: Use, changed: frozenset[str]) -> tuple[int, bool, bool, str, int]:
    return _way(t, u, changed), is_test_path(u.path), u.path in changed, u.path, u.line


def _way(t: Touch, u: Use, changed: frozenset[str]) -> int:
    """The other way in another file of code first, then declarations, then the other way elsewhere, then the same way."""
    if t.opposite(u) and u.role != "declare" and u.path not in changed and not is_test_path(u.path):
        return 0
    return 1 if u.role == "declare" else 2 if t.opposite(u) else 3


def _grep(snap: Snapshot, names: list[str]) -> dict[str, set[int]] | None:
    """The lines of each Python file of *snap* that hold one of *names* as a word, by path; None when git cannot
    search it (no repository)."""
    if snap.repo is None or not snap.sha or snap.sha.startswith("-"):
        return None
    if not names:
        return {}
    rev = [] if snap.sha == WORKTREE else [snap.sha]
    args = ["grep", "-n", "-I", "-w", "-F", "-z", *(a for n in names for a in ("-e", n)), *rev, "--", "*.py"]
    try:
        out = str(git(snap.repo, *args, check=False, timeout=GIT_TIMEOUT))
    except _GIT_ERRORS:
        return None
    return _hits(out, f"{snap.sha}:" if rev else "")


def _hits(out: str, prefix: str) -> dict[str, set[int]]:
    """``git grep -n -z`` rows (``[<rev>:]path NUL line NUL text``) as path -> line numbers."""
    hits: defaultdict[str, set[int]] = defaultdict(set)
    for row in out.splitlines():
        parts = row.split("\0", 2)
        if len(parts) == 3 and parts[1].isdigit():
            hits[parts[0].removeprefix(prefix)].add(int(parts[1]))
    return hits


def _scan(snap: Snapshot, names: list[str]) -> dict[str, set[int]]:
    """:func:`_grep` without git: the snapshot's own Python files, read line by line."""
    if not names:
        return {}
    word = re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, names)) + r")(?![\w])")
    hits: defaultdict[str, set[int]] = defaultdict(set)
    for path in snap.files:
        if path.endswith(".py"):
            hits[path] |= {n for n, text in enumerate(snap.lines(path), 1) if word.search(text)}
    return {p: lines for p, lines in hits.items() if lines}


# --- what a prompt shows ---------------------------------------------------------------------------------------------


def site_text(snap: Snapshot, u: Use) -> str:
    """``path:line in scope writes .status:  video.status = "ready"`` (the code line stripped and capped)."""
    where = f" in {u.scope}" if u.scope else ""
    return f"{u.path}:{u.line}{where} {VERBS[u.role]} {_SHOWN[u.form].format(u.name)}:  {snap.line(u.path, u.line).strip()[:LINE_CHARS]}"


def part(ctx: Context, sites: Sites | None = None) -> tuple[str, set[str]]:
    """The peers block's fields part: per listed name (the best first, while it fits MAX_TOKENS), what the change does
    with it and its top sites; then the names too common to list. ("", set()) when there is nothing to show."""
    sites = sites if sites is not None else find(ctx)
    head = "Other code that reads or writes the same names as the change (attributes, keys, fields; found by name):\n"
    blocks, files, left = [], set(), []
    for name, uses in sites.listed.items():
        block, shown = _block(ctx, sites.touched[name], uses)
        if len(blocks) >= MAX_NAMES or estimate_tokens(head + "".join(blocks) + block) > MAX_TOKENS:
            left.append(name)
            continue
        blocks.append(block)
        files |= {u.path for u in shown}
    tail = _tail(sites, left)
    if not blocks and not sites.common:
        return "", set()
    return head + "".join(blocks) + tail, files


def _block(ctx: Context, t: Touch, uses: list[Use]) -> tuple[str, list[Use]]:
    shown = uses[:SITES_PER_NAME]
    rows = [f"- `{t.shown()}`, which the change {t.phrase()} (`{t.first()}`); elsewhere:\n"]
    rows += [f"  - {site_text(ctx.head, u)}\n" for u in shown]
    rest = Counter(VERBS[u.role] for u in uses[SITES_PER_NAME:])
    if rest:
        rows.append(f"  - ({sum(rest.values())} more: " + ", ".join(f"{n} {verb}" for verb, n in sorted(rest.items())) + ")\n")
    return "".join(rows), shown


def _tail(sites: Sites, left: list[str]) -> str:
    rows = []
    if left:
        rows.append(f"- ({len(left)} more names with other uses: " + ", ".join(f"`{n}`" for n in left[:MAX_NAMES]) + ")\n")
    if sites.common:
        rows.append(
            f"- Too common to list (over {COMMON} other places each): " + ", ".join(f"`{n}`" for n in sites.common[:MAX_NAMES]) + "\n"
        )
    if not sites.complete:
        rows.append(f"- (the search read {sites.read} of {sites.candidates} files that hold these names: its time or file cap)\n")
    return "".join(rows)


def for_lines(sites: Sites, spans: Iterable[tuple[str, int, int, str]], cap: int) -> list[tuple[Touch, Use]]:
    """For one unit: the names its own changed lines use (*spans*: (path, first, last, part), part ``diff`` for head
    lines and ``base-diff`` for base lines), each as this unit uses it, and their sites outside tests, at most *cap* in all and
    SITES_PER_NAME per name, taken in turns: every name's best site, then every name's second..., so one name's sites
    never crowd out another name's best."""
    side_of = {"diff": "head", "base-diff": "base"}
    own = [(side_of[part], path, a, b) for path, a, b, part in spans if part in side_of]
    per_name = [_unit_sites(sites, name, own) for name in sites.listed]
    return [pair for turn in zip_longest(*per_name) for pair in turn if pair is not None][:cap]


def _unit_sites(sites: Sites, name: str, own: list[tuple[str, str, int, int]]) -> list[tuple[Touch, Use]]:
    """One name's best sites outside tests, as the unit's own lines (*own*) use it; [] when they do not."""
    at = [x for x in sites.touched[name].at if any(x[0] == s and x[1] == p and a <= x[2] <= b for s, p, a, b in own)]
    if not at:
        return []
    mine = Touch(name, at)
    code = sorted((u for u in sites.listed[name] if not is_test_path(u.path)), key=lambda u: _way(mine, u, sites.changed))
    return [(mine, u) for u in code[:SITES_PER_NAME]]
