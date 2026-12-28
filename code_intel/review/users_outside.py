"""Who uses what a change touched, in the files that the change does not touch, with their code: where a review looks for what the change breaks.

A use is a lead and no finding. Nobody is shown this list: whoever looks for the problems around a change begins with it. The checks keep the
kinds they walk (:data:`code_intel.review.checks.SYMBOL_KINDS`); here a constant, a variable of a module and a field count too, by who reads
and who sets them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.constants import ASIDE_KINDS, MEMBER_DEPENDENCY, MEMBER_INSTALLATIONS, EdgeType, NodeKind
from code_intel.graph import CONFIDENT, places_of
from code_intel.review.checks import _touches, by_name_alone, changed_ids, lines_outside, own_span, qual_of, span
from code_intel.review.reach import _LINE_CHARS

if TYPE_CHECKING:
    from code_intel.models import Edge, Node
    from code_intel.review.checks import Context, Index

_WHOLE = 40  # lines of a user that are shown as they are
_AROUND = 4  # lines before and after a use in a longer one
_VALUES = frozenset({NodeKind.CONSTANT, *ASIDE_KINDS})
#: What a link says of its source, in the order in which one user's words are written. An import is none: who only imports a name does nothing
#: with it, and who does more has a link for that.
_DOES = {
    EdgeType.CALLS: "calls",
    EdgeType.RENDERS: "renders",
    EdgeType.USES_HOOK: "uses",
    EdgeType.READS: "reads",
    EdgeType.WRITES: "sets",
    EdgeType.EXTENDS: "extends",
    EdgeType.IMPLEMENTS: "implements",
    EdgeType.REFERENCES: "uses",
    EdgeType.USES_TYPE: "uses",
}


@dataclass
class User:
    """One function, method, class or file outside the change that uses a changed symbol."""

    name: str
    path: str
    lines: list[int]
    does: list[str]  # calls, renders, uses, reads, sets, extends, implements
    may: bool  # nothing in the code settles that it is this symbol
    test: bool
    code: str  # its text with the numbers of its lines: whole, or around each use where it is long
    enclosing: str = ""  # where an installed member was written, when that is a named symbol


@dataclass
class UsedOutside:
    """A changed symbol, and who uses it outside the change. One that is gone has the users who find no other of its name now."""

    id: str
    name: str
    kind: str
    path: str
    line: int | None
    change: str  # modified | added | removed | moved | renamed
    users: list[User]  # those in tests last; the sure ones first, then the nearest


def _outside_changes(ctx: Context) -> dict[str, str]:
    changed = dict(changed_ids(ctx)) | dict(_changed_values(ctx))
    changed |= {ctx.moved.get(sid) or ctx.renamed[sid]: change for sid, change in changed.items() if change in ("moved", "renamed")}
    for owner in _changed_in_their_fields(ctx, changed):
        del changed[owner]
    return changed


def head_used_outside(ctx: Context, targets: Collection[str]) -> set[str]:
    """Which head definitions have a user outside the change, without reading user source."""
    eligible = set(_outside_changes(ctx)) & ctx.hix.nodes.keys() & set(targets)
    touched = ctx.diff.changed_paths()
    return {
        sid for sid, edges in _links(ctx.hix, eligible).items() if any(ctx.hix.file_of(edge.source_id) not in touched for edge in edges)
    }


def users_outside(ctx: Context) -> list[UsedOutside]:
    """Each changed symbol that something outside the change uses, the most used first, then by path."""
    changed = _outside_changes(ctx)
    now = _links(ctx.hix, {sid for sid in changed if sid in ctx.hix.nodes})
    gone = {sid for sid in changed if sid not in ctx.hix.nodes}
    before = _links(ctx.bix, gone)
    found_again = _named_at(ctx.hix, {e.source_id for edges in before.values() for e in edges})
    out = []
    for sid, change in changed.items():
        ix = ctx.bix if sid in gone else ctx.hix
        found = _users(ctx, ix, ix.nodes[sid], before[sid], found_again) if sid in gone else _users(ctx, ix, ix.nodes[sid], now[sid])
        if not found:
            continue
        n = ix.nodes[sid]
        near = sorted(found, key=lambda u: (u.test, u.may, _steps(n.file_path, u.path), u.path, u.lines))
        out.append(UsedOutside(sid, qual_of(sid), str(n.kind), n.file_path, n.start_line, change, near))
    return sorted(out, key=lambda one: (-sum(not u.test for u in one.users), -len(one.users), one.path, one.line or 0, one.id))


def users_inside(ctx: Context) -> dict[str, list[User]]:
    """Of each definition that is gone from where it was, who used it in the files that the change touches, on the lines that it left as they were:
    somebody who changes a file has not read all of it. What stands on a new line is read in the change."""
    gone = {sid for sid, _ in (*changed_ids(ctx), *_changed_values(ctx)) if sid not in ctx.hix.nodes}
    links = _links(ctx.bix, gone)
    files, touched = ctx.diff.by_old(), {f.new_path for f in ctx.diff.files}
    again = _named_at(ctx.hix, {n.id for n in ctx.hix.in_files(path for path in touched if path)}) if links else set()
    has_another = {(ctx.hix.file_of(source), line, name) for source, line, name in again}
    out: dict[str, list[User]] = {}
    for sid, edges in links.items():
        name, users = ctx.bix.nodes[sid].name, list[User]()
        for user in _users(ctx, ctx.bix, ctx.bix.nodes[sid], edges, inside=True):
            file = files.get(user.path)
            path = file.new_path if file is not None else None
            now = [file.map_line(line) for line in user.lines] if file is not None else []
            if path is not None and (lines := [line for line in now if line is not None and (path, line, name) not in has_another]):
                users.append(replace(user, path=path, lines=lines))
        if users:
            out[sid] = users
    return out


def _changed_values(ctx: Context) -> Iterator[tuple[str, str]]:
    """The constants, module variables and fields that the change touched, as :func:`code_intel.review.checks.changed_ids` has the symbols."""
    was, now = _values(ctx.bix, ctx.removed_by_file), _values(ctx.hix, ctx.added_by_file)
    by_old, by_new = ctx.diff.by_old(), ctx.diff.by_new()
    for sid in sorted(now.keys() - ctx.bix.nodes.keys()):
        path = now[sid].file_path
        if (by_new[path].old_path if path in by_new else path) not in ctx.parsed.unread_base:
            yield sid, "added"
    for sid in sorted(was.keys() - ctx.hix.nodes.keys()):
        path = was[sid].file_path
        if (by_old[path].new_path if path in by_old else path) not in ctx.parsed.unread_head:
            yield sid, "removed"
    for sid in sorted((was.keys() | now.keys()) & ctx.bix.nodes.keys() & ctx.hix.nodes.keys()):
        if (sid in was and _touches(was[sid], ctx.removed_by_file[was[sid].file_path], ctx.base)) or (
            sid in now and _touches(now[sid], ctx.added_by_file[now[sid].file_path], ctx.head)
        ):
            yield sid, "modified"


def _changed_in_their_fields(ctx: Context, changed: dict[str, str]) -> set[str]:
    """The classes and types of which nothing changed but fields that they had: those fields are in *changed*, with who uses them. A new field
    is a change of its class, for whoever makes one."""
    fields: dict[str, set[str]] = defaultdict(set)
    for sid, change in changed.items():
        n = ctx.hix.nodes.get(sid) or ctx.bix.nodes[sid]
        if n.kind in ASIDE_KINDS and change != "added":
            fields[(n.metadata or {}).get("owner", "")].add(sid)

    def more(ix: Index, lines: set[int], owner: str) -> bool:
        spans = [span(ix.nodes[f]) for f in fields[owner] if f in ix.nodes]
        members = [
            span(m) for m in ix.by_file.get(ix.nodes[owner].file_path, []) if m.id != owner and span(m)[0] > span(ix.nodes[owner])[0]
        ]
        left = lines_outside(lines, [own_span(ix.nodes[owner], ix.snap)], [*spans, *members])
        return any(ix.snap.line(ix.nodes[owner].file_path, line).strip() for line in left)

    return {
        owner
        for owner in fields
        if changed.get(owner) == "modified"
        and not more(ctx.hix, ctx.added_by_file.get(ctx.hix.nodes[owner].file_path, set()), owner)
        and not more(ctx.bix, ctx.removed_by_file.get(ctx.bix.nodes[owner].file_path, set()), owner)
    }


def _values(ix: Index, files: Collection[str]) -> dict[str, Node]:
    return {n.id: n for n in ix.in_files(files) if n.kind in _VALUES}


def _links(ix: Index, targets: Collection[str]) -> dict[str, list[Edge]]:
    """The links to each of *targets*, from the graph itself: :class:`Index` keeps those that the checks walk."""
    into: dict[str, list[Edge]] = defaultdict(list)
    if targets:
        for e in ix.links_into(*targets):
            if e.type in _DOES and e.source_id != e.target_id and e.source_id in ix.nodes and not (e.metadata or {}).get(MEMBER_DEPENDENCY):
                into[e.target_id].append(e)
    return into


def _named_at(ix: Index, sources: Collection[str]) -> set[tuple[str, int, str]]:
    """Where each of *sources* uses a symbol for certain: itself, the line and the symbol's name."""
    if not sources:
        return set()
    links = (e for e in ix.links_out_of(*sources) if e.type in _DOES and e.target_id in ix.nodes and _is_sure(e))
    return {(e.source_id, line, ix.nodes[e.target_id].name) for e in links for line in _lines(e)}


def _users(
    ctx: Context, ix: Index, target: Node, edges: list[Edge], found_again: Collection[tuple[str, int, str]] = (), *, inside: bool = False
) -> list[User]:
    """Who has one of *edges* to *target*, in the files that the change does not touch, or *inside*, in those that it does. *found_again*: of a target
    that is gone, where the new side has another of its name: it moved, and who uses it there has lost nothing."""
    changed = ctx.diff.changed_paths()
    by_source: dict[str, list[Edge]] = defaultdict(list)
    for e in edges:
        if (ix.file_of(e.source_id) in changed) == inside:
            by_source[e.source_id].append(e)
    out = []
    for source, links in by_source.items():
        node = ix.nodes[source]
        sure = [e for e in links if _is_sure(e)]
        told = sure or links  # what only may be is not said beside what is
        at = {line for e in told for line in _lines(e)} or {node.start_line or 1}
        if lines := sorted(line for line in at if (source, line, target.name) not in found_again):
            does = {_does(e, target) for e in told}
            name = "" if node.kind == NodeKind.FILE else qual_of(source)
            meta = node.metadata or {}
            holder = ix.nodes.get(meta.get("nested_in", "")) if meta.get(MEMBER_INSTALLATIONS) else None
            enclosing = qual_of(holder.id) if holder is not None and holder.kind != NodeKind.FILE else ""
            out.append(
                User(
                    name,
                    ix.file_of(source),
                    lines,
                    [word for word in dict.fromkeys(_DOES.values()) if word in does],
                    not sure,
                    ix.is_test(node),
                    _code(ix, node, lines),
                    enclosing,
                )
            )
    return out


def _is_sure(edge: Edge) -> bool:
    return edge.confidence >= CONFIDENT and not by_name_alone(edge)


def _lines(edge: Edge) -> set[int]:
    return {at[0] for at in places_of(edge.metadata)}


def _does(edge: Edge, target: Node) -> str:
    return "reads" if edge.type == EdgeType.REFERENCES and target.kind in _VALUES else _DOES[EdgeType(edge.type)]


def _steps(a: str, b: str) -> int:
    """How far apart two files are: the folders to go up from the one and down to the other."""
    one, other = PurePosixPath(a).parts[:-1], PurePosixPath(b).parts[:-1]
    shared = next((k for k, (x, y) in enumerate(zip(one, other, strict=False)) if x != y), min(len(one), len(other)))
    return len(one) + len(other) - 2 * shared


def _code(ix: Index, node: Node, uses: list[int]) -> str:
    """The text of a user: whole, or its first line and what stands around each use where it is long, as a file is."""
    text = ix.snap.lines(node.file_path)
    first, last = (1, len(text)) if node.kind == NodeKind.FILE else own_span(node, ix.snap)
    shown = set(range(first, last + 1))
    if len(shown) > _WHOLE:
        shown &= {near for line in uses for near in range(line - _AROUND, line + _AROUND + 1)} | {first}
    rows, before = [], first - 1
    for line in sorted(shown):
        if line <= len(text):
            rows += ["..."] if line > before + 1 else []
            rows.append(f"{line:>5} | {text[line - 1].rstrip()[:_LINE_CHARS]}")
            before = line
    return "\n".join(rows)
