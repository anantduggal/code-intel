"""What the ways of this folder walk on: who uses what on either side of a change, by every kind of link, and what the change alters."""

from __future__ import annotations

import ast
import re
import textwrap
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Generic, TypeVar

from code_intel.constants import ASIDE_KINDS, EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.review.checks import own_span, span
from code_intel.review.contract_changes import _changes, contract_of
from code_intel.review.coverage import _languages
from code_intel.review.users_outside import UsedOutside, users_inside, users_outside
from pipeline.source import parse_python

if TYPE_CHECKING:
    from code_intel.models import Edge, Node
    from code_intel.review.checks import Context, Index

_T = TypeVar("_T")
_U = TypeVar("_U")
COMMON = 30  # who shares something with more others than that says little by it
VALUES = (NodeKind.CONSTANT, *ASIDE_KINDS)
CONSTRUCTORS = ("__init__", "__new__", "constructor", "__post_init__")

DOES = {
    EdgeType.CALLS: "calls it",
    EdgeType.RENDERS: "renders it",
    EdgeType.USES_HOOK: "uses it",
    EdgeType.REFERENCES: "hands it on or reads it",
    EdgeType.EXTENDS: "extends it",
    EdgeType.IMPLEMENTS: "implements it",
    EdgeType.USES_TYPE: "names it as a type",
    EdgeType.READS: "reads it",
    EdgeType.WRITES: "sets it",
}


@dataclass
class Thing:
    """Something that the change alters and others can rely on."""

    node: Node
    side: str  # "head", or "base" for what is gone
    lines: list[int] = field(default_factory=list)


def _lines(e: Edge) -> list[int]:
    return [place[0] for place in places_of(e.metadata)] or [0]


class _Asked(Generic[_T]):
    """What is found for one symbol, looked up when somebody asks for it: a change asks for few of the hundred thousands that a project has."""

    def __init__(self, find: Callable[[str], _T]) -> None:
        self._find, self._found = find, dict[str, _T]()

    def __getitem__(self, sid: str) -> _T:
        if sid not in self._found:
            self._found[sid] = self._find(sid)
        return self._found[sid]

    def get(self, sid: str, nothing: _U = None) -> _T | _U:
        return self[sid] or nothing


class Links:
    """Who uses what on one side, by every kind of edge that is a use, fields included."""

    def __init__(self, ix: Index) -> None:
        self.ix = ix
        self.to = _Asked(self._into)  # target -> user -> line -> roles in graph order
        self.made = _Asked(self._out_of)  # user -> what it uses, on which line, how

    def _is_use(self, e: Edge) -> bool:
        return e.type in DOES and e.source_id != e.target_id and e.source_id in self.ix.nodes and e.target_id in self.ix.nodes

    def _into(self, sid: str) -> dict[str, dict[int, tuple[str, ...]]]:
        found: defaultdict[str, dict[int, tuple[str, ...]]] = defaultdict(dict)
        for e in filter(self._is_use, self.ix.links_into(sid)):
            users, role = found[e.source_id], DOES[e.type]
            for line in _lines(e):
                roles = users.get(line, ())
                if role not in roles:
                    users[line] = (*roles, role)
        return found

    def _out_of(self, sid: str) -> set[tuple[str, int, EdgeType]]:
        return {(e.target_id, line, e.type) for e in filter(self._is_use, self.ix.links_out_of(sid)) for line in _lines(e)}

    def users(self, sid: str) -> dict[str, dict[int, tuple[str, ...]]]:
        """Who uses it, tests apart, and apart from the line of a file that only names it as a type."""
        return {
            who: at
            for who, at in self.to.get(sid, {}).items()
            if not self.ix.is_test(self.ix.nodes[who])
            and not (self.ix.nodes[who].kind == NodeKind.FILE and all(roles == (DOES[EdgeType.USES_TYPE],) for roles in at.values()))
        }


class Around(Links):
    """The links of the new side; *before* are those of the old one, *things* what the change alters, *used* who uses that outside of it,
    *inside* who used what is gone in the files that it touches."""

    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx.hix)
        self.before = Links(ctx.bix)
        self.used: dict[str, UsedOutside] = {one.id: one for one in users_outside(ctx)}
        self.inside = users_inside(ctx)
        self.things = altered(ctx)
        self.broken: set[tuple[str, int]] = set()  # the lines that do not fit any more (breaking.py)
        self.fields = _Asked(self._fields)  # the id of a class or type -> its fields
        self.changed = {thing.node.id for thing in self.things}
        old = [
            node
            for sid in dict.fromkeys((*self.used, *self.inside))
            if sid not in self.changed and sid not in ctx.hix.nodes and (node := ctx.bix.nodes.get(sid)) is not None
        ]
        self.things += [Thing(node, "base") for node in old]  # moved or renamed, and somebody still looks for it where it was

    def _fields(self, sid: str) -> list[Node]:
        ix = self.ix
        return [
            n
            for n in ix.in_files([ix.nodes[sid].file_path])
            if n.kind in VALUES and (owner := owner_of(ix, n)) is not None and owner.id == sid
        ]


_COMMENT = re.compile(r"\s*(?:#(?!\[)|//|/\*|\*[\s/]|\*$|$)")  # `#[derive(..)]` is code


def has_parser(path: str) -> bool:
    """Whether the graph can have what is in this file: some languages have a name here and no parser."""
    return PurePosixPath(path).suffix.lower() in _languages()


def one_line(text: str, most: int = 160) -> str:
    """Text of the project inside of a sentence: on one line, and not at any length."""
    flat = " ".join(text.split())
    return flat if len(flat) <= most else f"{flat[:most]} …"


def runs_the_same(ctx: Context, old: Node, new: Node) -> bool:
    """Whether nothing that runs is another one: only comments, blank lines and, in Python, the docstring and the type hints. Nobody who uses it has
    to be asked anything."""
    was, now = (s.lines(n.file_path)[slice(own_span(n, s)[0] - 1, own_span(n, s)[1])] for s, n in ((ctx.base, old), (ctx.head, new)))
    if was == now:
        return False  # it is altered by something else: it moved, or what is in it did
    if ctx.head.is_python(new.file_path):
        return (before := _of_python(was)) is not None and before == _of_python(now)
    return [line.strip() for line in was if not _COMMENT.match(line)] == [line.strip() for line in now if not _COMMENT.match(line)]


def _of_python(lines: list[str]) -> str | None:
    try:
        tree = parse_python(textwrap.dedent("\n".join(lines)))
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.arg):
            node.annotation = None
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.returns = None
            node.body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    return ast.dump(tree)


def altered(ctx: Context) -> list[Thing]:
    """What is changed, added or gone outside tests: functions, classes and types, and the constants, fields and variables whose own lines are
    changed. Of a class and its method, the method."""
    ids = ctx.modified_ids | ctx.added_ids  # also what has another name or file now
    things = []
    paths = {*ctx.added_by_file, *(ctx.hix.nodes[sid].file_path for sid in ids if sid in ctx.hix.nodes)}
    for node in ctx.hix.in_files(paths):
        if node.kind in (NodeKind.FILE, NodeKind.EXTERNAL_MODULE) or not node.start_line or ctx.hix.is_test(node):
            continue
        changed = sorted(ctx.added_by_file.get(node.file_path, ()))
        first, last = span(node)
        lines = [n for n in changed if first <= n <= last]
        if node.id in ids or (lines and node.id not in ctx.hix.symbols and node.kind in (NodeKind.CONSTANT, *ASIDE_KINDS)):
            old = before_it(ctx, node.id)
            if old is None or not runs_the_same(ctx, old, node):
                things.append(Thing(node, "head", lines))
    within = defaultdict(set)  # file -> the changed lines that are in one of these
    for thing in things:
        within[thing.node.file_path].update(thing.lines)
    for path, changed in ctx.added_by_file.items():  # the top of a file runs when it is loaded, or is the whole program
        node = ctx.hix.nodes.get(f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}")
        rest = sorted(n for n in changed - within[path] if not _COMMENT.match(ctx.head.line(path, n)))
        if node is not None and not ctx.hix.is_test(node) and rest:
            things.append(Thing(node, "head", rest))
    gone = ctx.removed_ids - set(ctx.moved) - set(ctx.renamed)
    there = {
        n.id.rsplit(":", 1)[0] for n in ctx.hix.in_files(ctx.bix.nodes[sid].file_path for sid in gone if sid in ctx.bix.nodes)
    }  # by its name in its place, also as another kind of thing: a component is a function
    things += [
        Thing(node, "base")
        for sid in sorted(gone)
        if (node := ctx.bix.symbols.get(sid)) is not None and not ctx.bix.is_test(node) and sid.rsplit(":", 1)[0] not in there
    ]
    inner = {t.node.id for t in things}
    return [
        t for t in things if not (t.node.kind == NodeKind.CLASS and any(i.startswith(t.node.id.rsplit(":", 1)[0] + ".") for i in inner))
    ]


def _in_brackets(parameters: str) -> str:
    said = one_line(parameters)
    return said if said.startswith("(") else f"({said})"


def before_it(ctx: Context, sid: str) -> Node | None:
    """What it was on the old side, also under another name, in another file or as another kind of thing."""
    was = next((old for old, new in {**ctx.moved, **ctx.renamed}.items() if new == sid), sid)
    if (node := ctx.bix.nodes.get(was)) is not None:
        return node
    place = was.rsplit(":", 1)[0]
    return next((n for n in ctx.bix.by_file.get(ctx.hix.file_of(sid), []) if n.id.rsplit(":", 1)[0] == place), None)


def _bare(parameters: str) -> str:
    return re.sub(r",(?=[)\]}]|$)", "", "".join(parameters.split()))


def said_by_a_program(ctx: Context, thing: Thing) -> list[str]:
    """What a program can say of the difference: a sentence that can be false elsewhere."""
    if thing.side == "base":
        return ["before: it was there; now: it is gone"]
    node, old = thing.node, before_it(ctx, thing.node.id)
    if old is None:
        return []
    said = []
    was, now = old.parameters or "", node.parameters or ""
    if _bare(was) != _bare(now):  # and not only laid out in another way
        said.append(f"before: it takes {_in_brackets(was)}; now: {_in_brackets(now)}")
    new, before = contract_of(ctx.python_head, node), contract_of(ctx.python_base, old)
    if new is not None and before is not None:
        said += [f"{change.what} (line {change.line})" for change in _changes(new, before)]
    if node.kind in (NodeKind.CONSTANT, *ASIDE_KINDS):
        a, b = (" ".join(s.lines(n.file_path)[(n.start_line or 1) - 1].split()) for s, n in ((ctx.base, old), (ctx.head, node)))
        said += [f"before: {a[:160]}; now: {b[:160]}"] if a != b else []
    return said


def on_changed_lines(ctx: Context, links: Around, thing: Thing) -> tuple[set[tuple[str, EdgeType]], set[tuple[str, EdgeType]]]:
    """What the changed lines of a function use now, and what its lines used that are gone and it uses no more."""
    if thing.side == "base":
        return set(), {(target, how) for target, _, how in links.before.made.get(thing.node.id, ())}
    head = links.made.get(thing.node.id, set())
    was = next((old for old, new in {**ctx.moved, **ctx.renamed}.items() if new == thing.node.id), thing.node.id)
    base = links.before.made.get(was, set())
    removed = ctx.removed_by_file.get(ctx.bix.file_of(was), set()) if was in ctx.bix.nodes else set()
    now = {(target, how) for target, line, how in head if line in thing.lines}
    still = {(target, how) for target, _, how in head}
    return now, {(target, how) for target, line, how in base if line in removed} - still


def owner_of(ix: Index, node: Node) -> Node | None:
    """The class, type or interface that it is a member of."""
    above = node.id.rsplit(":", 1)[0].rpartition(".")[0]
    kinds = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.ENUM)
    return next((n for kind in kinds if (n := ix.nodes.get(f"{above}:{kind}")) is not None), None)


def block(ix: Index, sid: str) -> tuple[int, int]:
    """The first and the last line of a definition with what stands above it, or of a file."""
    node = ix.nodes[sid]
    return own_span(node, ix.snap) if node.kind != NodeKind.FILE else (1, len(ix.snap.lines(node.file_path)))
