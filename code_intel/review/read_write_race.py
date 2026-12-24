"""Check-then-write races in a changed Python function.

The function reads a row, decides on one of its columns (or computes the new value from it), then writes the row with
a statement whose WHERE / filter does not test that column and whose row count it ignores. Another request can change
the column between the read and the write, and the write overwrites it unnoticed. The finding points at the write and
names the read and the decision, so a reviewer sees all three lines together.

Two shapes:
- SQL / bulk ORM: a ``SELECT`` text (or an ORM lookup bound to a name) and a later ``UPDATE`` text, ORM bulk
  ``.update()`` after a filter or SQLAlchemy ``update(...).where(...)`` whose WHERE omits a column the function decided
  on or computed the new value from.
- Guard then write (the ORM-instance form): state of a row (a parameter, or a name an ORM lookup or ``get_object*``
  binds, and anything derived from it in the function) is tested by an early-exit guard (``if <state>: return``, or a
  ``for ... else: return`` over it), and later the row is written: ``row.save()`` after the function sets one of its
  fields, or a save through an object built from the row or its data (``serializer.save()``, ``perform_update(s)``).
  An instance save writes WHERE pk only, so the guard's state is never re-checked.
A row lock anywhere in the function (``FOR UPDATE``, ``select_for_update``, ``with_for_update``, an advisory lock) or a
version column in the WHERE makes it safe; so does reading the write's row count.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from code_intel.review.contract_changes import own_nodes
from code_intel.review.model import Evidence, Finding
from code_intel.review.python_sites import Function, Sources
from pipeline.languages.of_file import is_python

if TYPE_CHECKING:
    from code_intel.review.checks import Context

RULE = "read-then-unconditional-write"
_READ_CALLS = frozenset(
    {
        "get",
        "first",
        "one",
        "one_or_none",
        "scalar",
        "scalar_one",
        "scalar_one_or_none",
        "fetchone",
        "fetchrow",
        "find_one",
        "get_object_or_404",
        "get_or_404",
        "last",
        "latest",
    }
)
_ORM_MARKS = frozenset({"objects", "query", "filter", "filter_by", "where", "select", "session", "exclude"})
_FILTERS = frozenset({"filter", "filter_by", "where", "exclude", "get"})
_LOCKS = frozenset({"select_for_update", "with_for_update", "with_lockmode"})
_COMMITS = frozenset({"commit", "flush"})
_COUNTS = frozenset({"rowcount", "matched_count", "modified_count"})
_LOCK_TEXT = re.compile(r"\bfor\s+(?:no\s+key\s+)?update\b|advisory", re.I)
_WRITE_CALLS = frozenset({"save", "perform_update", "perform_create", "save_model"})
_NOT_ROWS = frozenset({"self", "cls", "request", "args", "kwargs", "info", "context", "data"})
_VERSION = re.compile(r"(?:^|_)(?:version|revision|etag|lock_version)$", re.I)
_SELECT = re.compile(r"\bselect\s+(?P<cols>.+?)\s+from\s+(?P<table>[\w.\"`\[\]]+)", re.I | re.S)
_UPDATE = re.compile(
    r"\bupdate\s+(?P<table>[\w.\"`\[\]]+)\s+set\s+(?P<set>.+?)(?:\s+where\s+(?P<where>.+?))?"
    r"\s*(?:\breturning\b.*)?;?\s*$",
    re.I | re.S,
)
_COLUMN_OP = re.compile(r"([A-Za-z_][\w.\"`]*)\s*(?:=|<>|!=|<=|>=|<|>|\bin\b|\bis\b|\blike\b)", re.I)


@dataclass
class _Read:
    line: int
    var: str | None  # the name the row is bound to
    columns: list[str]  # the columns a SELECT names, in order ("*": all); [] for an ORM lookup
    table: str | None  # SQL table or ORM model name, lower case
    locked: bool


@dataclass
class _Write:
    line: int
    what: str  # how the finding names the write
    where: set[str]  # columns the WHERE / filter tests ({"id"} for an instance write)
    sets: set[str]  # columns written ("*": every field)
    table: str | None
    var: str | None  # the row instance written (save / attribute + commit)
    value_lines: list[ast.expr] = field(default_factory=list)  # expressions the written values come from
    extra: list[tuple[int, str]] = field(default_factory=list)  # more lines to show (the commit)


def _column(name: str) -> str:
    return name.strip('"`[]').rsplit(".", 1)[-1].lower()


def _text(node: ast.AST | None, consts: dict[str, str]) -> str | None:
    """A string a call passes as SQL: a literal, an f-string (values as ?), a + of those, or a name bound to one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "?" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left, consts), _text(node.right, consts)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _chain(node: ast.AST) -> Iterator[ast.AST]:
    """The calls and attributes of a receiver chain, outermost first (``a.b(x).c(y)`` → c(y), .c, b(x), .b, a)."""
    while True:
        yield node
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        else:
            return


def _names(node: ast.AST) -> list[str]:
    return [n.attr if isinstance(n, ast.Attribute) else n.id for n in _chain(node) if isinstance(n, ast.Attribute | ast.Name)]


def _method(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _model(node: ast.AST) -> str | None:
    """The model a query names: ``Model.objects...``, ``session.query(Model)``, ``select(Model)``, ``get(Model, id)``."""
    for n in _chain(node):
        if isinstance(n, ast.Call) and _method(n) in ("query", "select", "get", "update", "get_object_or_404") and n.args:
            first = n.args[0]
            if isinstance(first, ast.Name) and first.id[:1].isupper():
                return first.id.lower()
        if isinstance(n, ast.Attribute) and n.attr == "objects" and isinstance(n.value, ast.Name):
            return n.value.id.lower()
    return None


def _filter_columns(node: ast.AST) -> set[str]:
    """Columns the filters of a chain test: keyword names (Django ``a__b`` → a) and compared attributes."""
    cols: set[str] = set()
    for n in _chain(node):
        if isinstance(n, ast.Call) and _method(n) in _FILTERS:
            cols |= {k.arg.split("__")[0].lower() for k in n.keywords if k.arg}
            for arg in n.args:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Compare):
                        cols |= {_column(s.attr) for s in [sub.left, *sub.comparators] if isinstance(s, ast.Attribute)}
    return {"id" if c == "pk" else c for c in cols}


def _keys(call: ast.Call) -> set[str]:
    """Columns an ``update`` / ``values`` call writes: keyword names, or the keys of a dict argument."""
    cols = {k.arg.lower() for k in call.keywords if k.arg}
    for arg in call.args:
        if isinstance(arg, ast.Dict):
            for key in arg.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    cols.add(key.value.lower())
                elif isinstance(key, ast.Attribute):
                    cols.add(_column(key.attr))
    return cols


class _Body:
    """One changed function's reads, decisions and writes."""

    def __init__(self, fn: Function, parent: dict[ast.AST, ast.AST]):
        self.fn, self.parent = fn, parent
        self.nodes = sorted(own_nodes(fn), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
        self.consts = {
            t.id: v.value
            for n in self.nodes
            if isinstance(n, ast.Assign)
            for t in n.targets
            if isinstance(t, ast.Name)
            for v in [n.value]
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        }

    def _bound(self, call: ast.Call) -> str | None:
        node: ast.AST = call
        while node in self.parent and not isinstance(node, ast.stmt):
            node = self.parent[node]
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            return node.targets[0].id
        return None

    def _fetched(self, line: int) -> str | None:
        """The name the next fetch after a SELECT at *line* binds (``row = cur.fetchone()``)."""
        for n in self.nodes:
            if isinstance(n, ast.Call) and n.lineno > line and _method(n) in ("fetchone", "fetchrow", "first", "one"):
                return self._bound(n)
        return None

    def reads(self) -> Iterator[_Read]:
        for n in self.nodes:
            if not isinstance(n, ast.Call):
                continue
            sql = _text(n.args[0], self.consts) if n.args else None
            m = _SELECT.search(sql or "")
            if m and not _UPDATE.search(sql or ""):
                cols = [_column(c.split()[-1]) for c in m["cols"].split(",")]
                yield _Read(
                    n.lineno,
                    self._bound(n) or self._fetched(n.lineno),
                    cols,
                    _column(m["table"]),
                    bool(re.search(r"\bfor\s+(?:no\s+key\s+)?update\b", sql or "", re.I)),
                )
            elif _method(n) in _READ_CALLS and self._orm(n) and self._bound(n):
                yield _Read(n.lineno, self._bound(n), [], _model(n), bool(_LOCKS & set(_names(n))))

    @staticmethod
    def _orm(call: ast.Call) -> bool:
        names = set(_names(call))
        return bool(names & _ORM_MARKS) or _method(call) in ("get_object_or_404", "get_or_404")

    def _used(self, call: ast.Call) -> bool:
        """Whether the function looks at the write's outcome: its value, or a row count read after it."""
        node: ast.AST = call
        while node in self.parent and isinstance(self.parent[node], ast.Await | ast.Call) and node is not self.fn:
            node = self.parent[node]
        holder = self.parent.get(node)
        if holder is not None and not isinstance(holder, ast.Expr | ast.Assign):
            return True
        later = [n for n in self.nodes if getattr(n, "lineno", 0) > call.lineno]
        if any(isinstance(n, ast.Attribute) and n.attr in _COUNTS for n in later):
            return True
        bound = self._bound(call)
        return bound is not None and any(isinstance(n, ast.Name) and n.id == bound for n in later)

    def writes(self, read_vars: set[str]) -> Iterator[_Write]:
        commits = [n.lineno for n in self.nodes if isinstance(n, ast.Call) and _method(n) in _COMMITS]
        attr_sets: dict[str, _Write] = {}
        for n in self.nodes:
            if isinstance(n, ast.Call):
                yield from self._call_write(n, read_vars)
            elif isinstance(n, ast.Assign) and commits:
                for t in n.targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in read_vars:
                        done = [c for c in commits if c > n.lineno]
                        w = attr_sets.setdefault(
                            t.value.id,
                            _Write(
                                n.lineno,
                                f"{t.value.id}.{t.attr} = ... then a commit",
                                {"id"},
                                set(),
                                None,
                                t.value.id,
                                extra=[(done[0], "commit")] if done else [],
                            ),
                        )
                        w.sets.add(_column(t.attr))
                        w.value_lines.append(n.value)
        yield from (w for w in attr_sets.values() if w.extra)

    def _call_write(self, n: ast.Call, read_vars: set[str]) -> Iterator[_Write]:
        method = _method(n)
        sql = _text(n.args[0], self.consts) if n.args else None
        m = _UPDATE.search(sql or "")
        if m and not self._used(n):
            where = {_column(c) for c in _COLUMN_OP.findall(m["where"] or "")}
            sets = {_column(c) for c in _COLUMN_OP.findall(m["set"])}
            yield _Write(n.lineno, f"UPDATE {_column(m['table'])}", where, sets, _column(m["table"]), None, n.args[1:])
        elif method == "save" and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in read_vars:
            fields = next((k.value for k in n.keywords if k.arg == "update_fields"), None)
            names = [e.value for e in getattr(fields, "elts", []) if isinstance(e, ast.Constant)]
            sets = {_column(v) for v in names if isinstance(v, str)} or {"*"}
            yield _Write(n.lineno, f"{n.func.value.id}.save()", {"id"}, sets, None, n.func.value.id)
        elif method in ("update", "values") and not self._used(self._outer(n)):
            chain = set(_names(n))
            if method == "update" and not (chain & (_FILTERS | {"objects", "query"})):
                return  # dict.update, set.update
            if method == "values" and "update" not in chain:
                return
            if self._outer(n) is not n:
                return  # an inner link of a longer chain: the outermost call is the write
            yield _Write(
                n.lineno, f".{method}(...)", _filter_columns(n), _keys(n), _model(n), None, [*n.args, *[k.value for k in n.keywords]]
            )

    def _outer(self, call: ast.Call) -> ast.Call:
        node: ast.AST = call
        while isinstance(self.parent.get(node), ast.Attribute) and isinstance(self.parent.get(self.parent[node]), ast.Call):
            node = self.parent[self.parent[node]]
        return node if isinstance(node, ast.Call) else call

    def decisions(self, read: _Read, before: int) -> dict[str, int]:
        """Columns of the read row a condition between the read and *before* tests, with the line it does so."""
        aliases = _aliases(read)
        out: dict[str, int] = {}
        for n in self.nodes:
            line = getattr(n, "lineno", 0)
            if not read.line <= line < before:
                continue
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                col = self._ref(n.value, read, aliases)
                if col:
                    aliases[n.targets[0].id] = col
            test = n.test if isinstance(n, ast.If | ast.While | ast.Assert | ast.IfExp) else None
            for sub in ast.walk(test) if test is not None else ():
                col = self._ref(sub, read, aliases)
                if col and col not in out:
                    out[col] = line
        return out

    @staticmethod
    def _ref(node: ast.AST, read: _Read, aliases: dict[str, str | None]) -> str | None:
        """The column *node* names: ``row.col``, ``row["col"]``, ``row[i]`` (a SELECT's i-th column), or an alias."""
        if isinstance(node, ast.Name) and aliases.get(node.id):
            return aliases[node.id]
        base = node.value if isinstance(node, ast.Attribute | ast.Subscript) else None
        if not (isinstance(base, ast.Name) and base.id in aliases and aliases[base.id] is None):
            return None
        if isinstance(node, ast.Attribute):
            return _column(node.attr)
        if not isinstance(node, ast.Subscript):
            return None
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return _column(key.value)
        if isinstance(key, ast.Constant) and isinstance(key.value, int) and 0 <= key.value < len(read.columns):
            return read.columns[key.value] if read.columns[key.value] != "*" else None
        return None


def _aliases(read: _Read) -> dict[str, str | None]:
    """Names that hold the read row (value None) or one of its columns (the column), to start with the row alone."""
    return {read.var: None} if read.var else {}


@dataclass(frozen=True)
class _Race:
    read: _Read
    write: _Write
    column: str
    decided_at: int  # the condition's line, or the write itself for a read-modify-write


def _same_row(read: _Read, write: _Write) -> bool:
    if write.var is not None:
        return write.var == read.var
    return read.table is None or write.table is None or read.table == write.table


def _races(body: _Body) -> Iterator[_Race]:
    reads = [r for r in body.reads() if not r.locked]
    for write in body.writes({r.var for r in reads if r.var}):
        if any(_VERSION.search(c) for c in write.where):
            continue
        for read in reads:
            if read.line >= write.line or not _same_row(read, write):
                continue
            decided = body.decisions(read, write.line)
            for value in write.value_lines:  # read-modify-write: the new value comes from the read
                for sub in ast.walk(value):
                    col = body._ref(sub, read, _aliases(read))
                    if col and col in write.sets | {"*"} and col not in decided:
                        decided[col] = write.line
            if read.var is None and read.columns and "*" not in read.columns:
                decided.update({c: write.line for c in read.columns if c in write.sets and c not in decided})
            missing = [c for c in decided if c not in write.where]
            if missing:
                yield _Race(read, write, missing[0], decided[missing[0]])
                break


def _root(node: ast.AST) -> str | None:
    for n in _chain(node.value if isinstance(node, ast.Subscript) else node):
        if isinstance(n, ast.Subscript):
            return _root(n)
        if isinstance(n, ast.Name):
            return n.id
    return None


def _mentions(node: ast.AST, names: dict[str, int]) -> list[str]:
    return [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in names]


def _exits(body: list[ast.stmt]) -> bool:
    """Every path through *body* returns or raises."""
    if not body:
        return False
    last = body[-1]
    if isinstance(last, ast.Return | ast.Raise):
        return True
    return isinstance(last, ast.If) and _exits(last.body) and _exits(last.orelse)


def _locked(body: _Body) -> bool:
    """A row lock or an advisory lock anywhere in the function."""
    for n in body.nodes:
        if isinstance(n, ast.Call) and (_method(n) in _LOCKS or "lock" in _method(n).lower()):
            return True
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _LOCK_TEXT.search(n.value):
            return True
    return False


@dataclass(frozen=True)
class _Guarded:
    guard: int  # the early-exit guard on the row's state
    reads: tuple[int, ...]  # where the state the guard tests was bound (row first), outside the def line
    write: int
    what: str
    change: int | None  # the field set on the row between the guard and the write, if any


class _Taint:
    """Rows of a function and every name derived from them, in line order, with the line each was bound."""

    def __init__(self, body: _Body):
        fn = body.fn
        params = [a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs] if a.arg not in _NOT_ROWS]
        self.bound: dict[str, int] = dict.fromkeys(params, fn.lineno)
        self.origin: dict[str, str] = {p: p for p in params}
        self.rows: set[str] = set(params)
        loops: dict[str, str | None] = {}
        for st in (n for n in body.nodes if isinstance(n, ast.stmt)):
            if isinstance(st, ast.Assign):
                self._assign(st, body, loops)
            elif isinstance(st, ast.For) and isinstance(st.target, ast.Name):
                loops[st.target.id] = _root(st.iter)
                self._taint([st.target.id], st.iter, st.lineno)

    def _taint(self, names: list[str], value: ast.AST, line: int) -> None:
        sources = _mentions(value, self.bound)
        for name in names:
            if sources and name not in self.bound:
                self.bound[name], self.origin[name] = line, self.origin[sources[0]]

    def _assign(self, st: ast.Assign, body: _Body, loops: dict[str, str | None]) -> None:
        names = [t.id for t in st.targets if isinstance(t, ast.Name)]
        value = st.value
        lookup = isinstance(value, ast.Call) and (
            (_method(value) in _READ_CALLS and body._orm(value)) or _method(value).startswith("get_object")
        )
        if lookup:
            for name in names:
                self.bound[name], self.origin[name] = st.lineno, name
                self.rows.add(name)
            return
        self._taint(names, value, st.lineno)
        for t in st.targets:  # a[k] = derived / a.k = derived: a holds derived data, and so does what a loops over
            base = _root(t) if isinstance(t, ast.Subscript | ast.Attribute) else None
            if base and _mentions(value, self.bound):
                self._taint([base], value, st.lineno)
                if loops.get(base):
                    self._taint([loops[base]], value, st.lineno)  # type: ignore[list-item]


def _guards(body: _Body, taint: _Taint) -> list[tuple[int, list[str]]]:
    """Early-exit guards on derived state: ``if <state>: return`` and ``for x in <state>: ... else: return``."""
    out = []
    for n in body.nodes:
        if isinstance(n, ast.If) and (_exits(n.body) or _exits(n.orelse)) and _mentions(n.test, taint.bound):
            out.append((n.lineno, _mentions(n.test, taint.bound)))
        elif isinstance(n, ast.For) and _exits(n.orelse) and _mentions(n.iter, taint.bound):
            out.append((n.lineno, _mentions(n.iter, taint.bound)))
    return out


def _guarded_writes(body: _Body) -> Iterator[_Guarded]:
    if _locked(body):
        return
    taint = _Taint(body)
    guards = _guards(body, taint)
    sets = [(n.lineno, _root(t)) for n in body.nodes if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Attribute)]
    for call in (n for n in body.nodes if isinstance(n, ast.Call) and _method(n) in _WRITE_CALLS):
        receiver = _root(call.func.value) if isinstance(call.func, ast.Attribute) else None
        derived = [r for r in [receiver] if r in taint.bound] + _mentions(ast.Tuple(elts=[*call.args], ctx=ast.Load()), taint.bound)
        if not derived:
            continue
        for line, names in guards:
            if line >= call.lineno:
                continue
            row_write = receiver in taint.rows or (receiver in taint.bound and taint.origin.get(receiver) == receiver)
            change = next((n for n, base in sets if base == receiver and line < n < call.lineno), None)
            if row_write and change is None:
                continue  # a row saved with no field set after the guard: nothing the guard protects changes
            state = max(names, key=lambda n: taint.bound[n])
            origin = taint.origin.get(state, state)
            reads = tuple(sorted({taint.bound[x] for x in (origin, state) if taint.bound[x] != body.fn.lineno}))
            what = f"{ast.unparse(call.func)}(...)"
            yield _Guarded(line, reads, call.lineno, what, change)
            break


def _finding(ctx: Context, path: str, symbol: str, race: _Race) -> Finding:
    w, r, col = race.write, race.read, race.column
    sites = [(w.line, f"write: {w.what}, WHERE does not test {col}, row count ignored", "write"), (r.line, f"read of {col}", "read")]
    if race.decided_at not in (w.line, r.line):
        sites.append((race.decided_at, f"decision on {col}", "decision"))
    sites += [(line, note, note) for line, note in w.extra]
    evidence = [
        Evidence(path, line, note, ctx.head.line(path, line).strip(), fact=kind, in_diff=ctx.in_diff(path, line))
        for line, note, kind in sites
    ]
    return Finding(
        rule=RULE,
        severity="warning",
        confidence=0.6,
        title=f"Check-then-write race on {col}: the write at line {w.line} does not re-check what line {r.line} read",
        message=(
            f"Line {r.line} reads {col} and line {race.decided_at} acts on it, then line {w.line} writes the row "
            f"({w.what}) with a WHERE that does not test {col} and ignores the row count. A concurrent change to "
            f"{col} between the read and the write is overwritten unnoticed."
        ),
        path=path,
        line=w.line,
        symbol=symbol,
        evidence=evidence,
        suggestion=(
            f"Make the write conditional (test {col} in its WHERE / filter and check the row count), or lock "
            "the row when reading it (SELECT ... FOR UPDATE, select_for_update)."
        ),
        tags=["race"],
    )


def _guard_finding(ctx: Context, path: str, symbol: str, g: _Guarded) -> Finding:
    sites = [
        (g.write, f"write: {g.what}, no lock and no re-check of the guarded state", "write"),
        *[(line, "read of the state the guard tests", "read") for line in g.reads],
        (g.guard, "early-exit guard on that state", "decision"),
    ]
    if g.change is not None:
        sites.append((g.change, "field set on the row before the write", "set"))
    evidence = [
        Evidence(path, line, note, ctx.head.line(path, line).strip(), fact=kind, in_diff=ctx.in_diff(path, line))
        for line, note, kind in sites
    ]
    read = f"line {g.reads[-1]} reads it" if g.reads else "the row is passed in"
    return Finding(
        rule=RULE,
        severity="warning",
        confidence=0.5,
        title=f"Check-then-write race: the write at line {g.write} does not re-check what the guard at line {g.guard} tested",
        message=(
            f"{read.capitalize()}, the guard at line {g.guard} decides on it, then line {g.write} writes ({g.what}) "
            "with no row lock and no re-check, so the write is unconditional. A concurrent request can change the "
            "row between the guard and the write, and this write overwrites (or duplicates) its change."
        ),
        path=path,
        line=g.write,
        symbol=symbol,
        evidence=evidence,
        suggestion=(
            "Re-read the row under a lock (select_for_update / SELECT ... FOR UPDATE) and re-check the guard "
            "there, or make the write conditional on the state it depends on and check the row count."
        ),
        tags=["race"],
    )


def check_read_write_race(ctx: Context) -> list[Finding]:
    """Changed Python functions (not tests) with a read, a decision on it and a write that does not re-check it, where
    at least one of the three lines is in the diff."""
    sources = Sources(ctx.head)
    out: list[Finding] = []
    for sid in sorted(ctx.modified_ids | ctx.added_ids):
        node = ctx.hix.symbols.get(sid)
        if not node or not is_python(node) or ctx.hix.is_test(node):
            continue
        src = sources.get(node.file_path)
        fn = src.function(node) if src else None
        if src is None or fn is None:
            continue
        body = _Body(fn, src.parent)
        races = list(_races(body))
        for race in races:
            lines = (race.read.line, race.decided_at, race.write.line)
            if any(ctx.in_diff(node.file_path, line) for line in lines):
                out.append(_finding(ctx, node.file_path, sid, race))
        written = {r.write.line for r in races}
        for g in _guarded_writes(body):
            if g.write not in written and any(ctx.in_diff(node.file_path, line) for line in (*g.reads, g.guard, g.write)):
                out.append(_guard_finding(ctx, node.file_path, sid, g))
    return out
