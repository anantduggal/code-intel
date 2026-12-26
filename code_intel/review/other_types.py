"""Who relied on what a type was: whoever uses a class of TypeScript as a value that is only a type now, and whoever sets a field of Rust to what it held before.

Both sides are read in the graphs of the review. What is not known, a type by another name, a value that takes its type from its place, is told by nobody.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.mcp.tools.impact import _TIER_USES_IT, _certainty
from code_intel.models import Node
from code_intel.pr.breaking import Broken
from code_intel.review.checks import qual_of
from pipeline.languages import rust, rust_calls
from pipeline.languages.engine import Grammar
from pipeline.languages.of_file import is_written_in

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index
    from code_intel.review.snapshot import Snapshot
    from code_intel.review.ways.links import Around

_RUNS = (NodeKind.FUNCTION, NodeKind.METHOD)
_ONLY_TYPES = (NodeKind.INTERFACE, NodeKind.TYPE_ALIAS)
_RUST = Grammar(rust.SPEC)
#: The types of std that are one type under this name
_OF_STD = rust_calls._OF_STD | rust_calls._DEREF
_ENDINGS = tuple(rust.SPEC.extensions)
_FUNCTIONS = frozenset({"function_item", "function_signature_item"})
_SETS = frozenset({"field_initializer", "assignment_expression", "call_expression"})
_LIST = "[]"
_TUPLE = "()"


def of_another_type(ctx: Context, links: Around) -> Iterator[Broken]:
    yield from _only_types(ctx, links)
    yield from _set_as_before(ctx, links)


def _changed_files(ctx: Context) -> dict[str, str]:
    """The files that both sides have: the new path, and the old one."""
    return {f.new_path: f.old_path for f in ctx.diff.files if f.new_path and f.old_path}


def _only_types(ctx: Context, links: Around) -> Iterator[Broken]:
    """``class Cart`` that is ``interface Cart`` or ``type Cart`` now: ``new Cart()`` finds no value of that name (TypeScript 2693)."""
    head, now_at = ctx.hix, {old: new for new, old in _changed_files(ctx).items()}
    for old, home in now_at.items():
        for was in ctx.bix.by_file.get(old, ()) if ctx.names.ts.reads(home) else ():
            now = next((n for kind in _ONLY_TYPES if (n := head.nodes.get(f"{home}:{qual_of(was.id)}:{kind}")) is not None), None)
            if was.kind != NodeKind.CLASS or now is None or not ctx.names.ts.is_only_a_type(home, was.name):
                continue
            before = {now_at.get(path := ctx.bix.file_of(who), path) for who in links.before.to.get(was.id, ())}
            for path in sorted({home, *map(head.file_of, _named_by(head, now.id)), *before} & ctx.names.ts.files):
                for line in sorted(ctx.names.ts.as_a_value(path, was.name, home)):
                    yield Broken(path, line, now.id, "it is only a type now, and this uses it as a value")


def _named_by(ix: Index, sid: str) -> set[str]:
    return {e.source_id for e in (*ix.incoming.get(sid, ()), *ix.other_in.get(sid, ())) if e.source_id in ix.nodes}


Shape = tuple[Any, ...]  # the name of a type, and the same of each type that it is given


@dataclass
class _Rust:
    """The files of one side as Rust reads them."""

    snap: Snapshot
    trees: dict[str, Any] = field(default_factory=dict)

    def tree(self, path: str) -> Any:
        if path not in self.trees:
            self.trees[path] = _RUST.parser.parse("\n".join(self.snap.lines(path)).encode()).root_node
        return self.trees[path]

    def on_line(self, path: str, line: int, kinds: frozenset[str]) -> Iterator[Any]:
        """What begins on that line, of these *kinds*."""
        return (node for node in self._around(path, line) if node.start_point[0] == line - 1 and node.type in kinds)

    def parameters(self, path: str, line: int) -> set[str]:
        """The names of the types that what stands around that line is given: ``T`` in ``impl<T> Cart<T>``."""
        given = (node.child_by_field_name("type_parameters") for node in self._around(path, line))
        return {_text(name) for part in given if part is not None for name in _within(part, "type_identifier")}

    def renamed(self, path: str) -> set[str]:
        """``Draft`` of ``use shop::Order as Draft``."""
        return {_text(use.child_by_field_name("alias")) for use in _within(self.tree(path), "use_as_clause")}

    def _around(self, path: str, line: int) -> Iterator[Any]:
        todo = [self.tree(path)]
        while todo:
            yield (node := todo.pop())
            todo += [part for part in node.named_children if part.start_point[0] < line <= part.end_point[0] + 1]


def _set_as_before(ctx: Context, links: Around) -> Iterator[Broken]:
    """A field of Rust has another type, and this sets it to a call that gives the one of before. A struct expression takes a value of the type of the
    field, and only references, boxes and closures are fitted to it (Rust Reference, "Coercion sites")."""
    before, after, old = _Rust(ctx.base), _Rust(ctx.head), _changed_files(ctx)
    for now in list(ctx.hix.nodes.values()):
        if now.kind != NodeKind.FIELD or now.file_path not in old or not is_written_in(now, "rust", _ENDINGS):
            continue
        was = ctx.bix.nodes.get(f"{old[now.file_path]}:{qual_of(now.id)}:{now.kind}")
        had, has = ((node.metadata or {}).get("type") if node is not None else None for node in (was, now))
        if was is None or not had or not has or had == has:
            continue
        old_type, new_type = _shape(had), _shape(has)
        if old_type is None or new_type is None or not _differ(old_type, new_type, _known(ctx, (before, was), (after, now))):
            continue
        for user in links.to.get(now.id, ()):
            for target, line, how in sorted(links.made[user]):
                if target != now.id or how != EdgeType.WRITES or not line:
                    continue
                path = ctx.hix.file_of(user)
                for call in _calls_set(after, path, line, now):
                    if said := _gives(ctx, after, user, call, old_type, is_new=line in ctx.added_by_file.get(path, ())):
                        what, is_sure = said
                        yield Broken(
                            path, line, now.id, f"{what} `{' '.join(had.split())}`, and that is `{' '.join(has.split())}` now", is_sure
                        )


def _shape(written: str) -> Shape | None:
    """A type that is written out, without its lifetimes. None where a value can be fitted to it, or where its name alone does not say what it is."""
    root = _RUST.parser.parse(f"type T = {written};".encode()).root_node
    alias = root.named_children[0] if root.named_child_count == 1 and not root.has_error else None
    return _shape_of(alias.child_by_field_name("type")) if alias is not None else None


def _shape_of(node: Any) -> Shape | None:
    given = list[Any]()
    if node.type in ("primitive_type", "type_identifier"):
        name = _text(node)
    elif node.type == "scoped_type_identifier":
        name = _text(node.child_by_field_name("name"))
    elif node.type == "generic_type":
        of = node.child_by_field_name("type")
        name = _text(of.child_by_field_name("name") or of)
        given = [part for part in node.child_by_field_name("type_arguments").named_children if part.type != "lifetime"]
    elif node.type in ("tuple_type", "unit_type"):
        name, given = _TUPLE, node.named_children
    elif node.type == "array_type" and node.child_by_field_name("length") is not None:
        name, given = _LIST, [node.child_by_field_name("element")]
    else:
        return None
    parts = [_shape_of(part) for part in given]
    return (name, *parts) if None not in parts else None


def _differ(one: Shape, other: Shape, is_known: Callable[[str], bool]) -> bool:
    """Whether these are two types for sure."""
    if one[0] != other[0]:
        return is_known(one[0]) and is_known(other[0])
    return len(one) == len(other) and any(_differ(a, b, is_known) for a, b in zip(one[1:], other[1:], strict=True))


def _known(ctx: Context, *fields: tuple[_Rust, Node]) -> Callable[[str], bool]:
    """Whether a name means one type and is no other word for one, where these fields stand: a type of the language or of std, a struct or an enum of
    the project. An alias of either side is none, nor is a parameter of the type that has the field."""
    own = {name for side, node in fields for name in side.renamed(node.file_path) | side.parameters(node.file_path, node.start_line or 1)}

    def is_known(name: str) -> bool:
        found = {n.kind for ix in (ctx.bix, ctx.hix) for n in ix.by_name.get(name, ()) if is_written_in(n, "rust", _ENDINGS)}
        if name in own or NodeKind.TYPE_ALIAS in found:
            return False
        return name in (_TUPLE, _LIST) or name in _OF_STD or not found.isdisjoint((NodeKind.CLASS, NodeKind.ENUM))

    return is_known


def _calls_set(side: _Rust, path: str, line: int, to: Node) -> Iterator[Any]:
    """The calls that a line sets the field to: ``Cart { total: sum() }``, ``cart.total = sum()``, and by its place ``Cart(sum())``. What ``+=`` adds is
    no value of the field."""
    owner = qual_of(to.id).split(".")[-2]
    for node in side.on_line(path, line, _SETS):
        value = None
        if node.type == "field_initializer" and _text(node.child_by_field_name("field")) == to.name:
            value = node.child_by_field_name("value")
        elif node.type == "assignment_expression" and _text(node.child_by_field_name("left").child_by_field_name("field")) == to.name:
            value = node.child_by_field_name("right")
        elif node.type == "call_expression" and to.name.isdigit() and _text(_called(node)) in (owner, "Self"):
            given = [part for part in node.child_by_field_name("arguments").named_children if "comment" not in part.type]
            value = given[int(to.name)] if int(to.name) < len(given) else None
        while value is not None and value.type == "parenthesized_expression":
            value = value.named_children[0]
        if value is not None and value.type == "call_expression":
            yield value


def _called(call: Any) -> Any | None:
    """The name of what is called. None for ``sum::<u16>()``, which says its type there, and for what has no name."""
    of = call.child_by_field_name("function")
    return (
        of
        if of.type == "identifier"
        else of.child_by_field_name({"scoped_identifier": "name", "field_expression": "field"}.get(of.type, ""))
    )


def _gives(ctx: Context, side: _Rust, user: str, call: Any, old: Shape, *, is_new: bool) -> tuple[str, bool] | None:
    """Whether the call gives the type *old*, in words, and whether that is sure. Without a sure link nobody knows which one it calls: the line did
    compile before, and every function of that name in the project gives this type."""
    if (at := _called(call)) is None:
        return None
    name, nodes = _text(at), ctx.hix.nodes
    calls = (e for e in ctx.hix.outgoing.get(user, ()) if e.type == EdgeType.CALLS and _certainty(e.confidence) == _TIER_USES_IT)
    linked = {e.target_id for e in calls if at.start_point[0] + 1 in {place[0] for place in places_of(e.metadata)}}
    asked = [nodes[to] for to in sorted(linked) if to in nodes and nodes[to].name == name]
    if not (is_sure := bool(asked)) and not is_new:
        asked = [n for n in ctx.hix.by_name.get(name, ()) if n.kind in _RUNS and is_written_in(n, "rust", _ENDINGS)]
    if not asked or any(_answer(side, n) != old for n in asked):
        return None
    return f"`{name}` gives" if is_sure else f"every `{name}` of this project gives", is_sure


def _answer(side: _Rust, function: Node) -> Shape | None:
    """The type that it says it gives. None for one that depends on who calls it."""
    for line in range(function.start_line or 1, (function.end_line or function.start_line or 1) + 1):
        for node in side.on_line(function.file_path, line, _FUNCTIONS):
            if _text(node.child_by_field_name("name")) != function.name:
                continue
            gives, given = node.child_by_field_name("return_type"), side.parameters(function.file_path, line)
            if gives is None or function.is_async or any(_text(part) in given for part in (gives, *_within(gives, "type_identifier"))):
                return None
            return _shape_of(gives)
    return None


def _within(node: Any, kind: str) -> Iterator[Any]:
    todo = [node]
    while todo:
        part = todo.pop()
        if part.type == kind:
            yield part
        todo += part.named_children


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node is not None else ""
