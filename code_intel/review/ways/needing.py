"""What the changed lines need: of the function that they call and of the field or constant that they name what it is and can give; and who comes
without what they need now."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from code_intel.constants import RUNS, EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.review.checks import own_span, qual_of
from code_intel.review.ways import CALLED, Place
from code_intel.review.ways.links import COMMON, DOES, VALUES, Around, Thing, before_it, on_changed_lines, owner_of

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context, Index
    from code_intel.review.sources import Snapshot


def places(ctx: Context, links: Around) -> Iterator[Place]:
    told: set[tuple[str, tuple[int, ...]]] = set()  # what many changed functions use is shown and asked about once
    for thing in links.things:
        if thing.side == "head":
            now, _ = on_changed_lines(ctx, links, thing)
            yield from _made_without_it(ctx, links, thing, now)
            for place in (*_declared(ctx, links, thing, now), *_called(ctx, links, thing, now)):
                if (place.path, place.lines) not in told:
                    told.add((place.path, place.lines))
                    yield place


def _made_without_it(ctx: Context, links: Around, thing: Thing, now: set[tuple[str, EdgeType]]) -> Iterator[Place]:
    """Who makes an object of which the change reads a field that it did not read before, and does not set it there: found out when it runs."""
    ix, read_before = ctx.hix, {t for t, _, _ in links.before.made.get(thing.node.id, ())}
    for shared, how in sorted(now):
        owner = owner_of(ix, ix.nodes[shared]) if how == EdgeType.READS and shared in ix.nodes and shared not in read_before else None
        if owner is None:
            continue
        own, field = owner.id.rsplit(":", 1)[0], ix.nodes[shared].name
        sets = _field_writers(ix, shared)
        makers = {}
        for who, at in links.users(owner.id).items():
            lines = tuple(
                sorted(n for n, roles in at.items() if n and (DOES[EdgeType.CALLS] in roles or DOES[EdgeType.REFERENCES] in roles))
            )
            if lines and who not in sets and who != thing.node.id and not who.startswith(f"{own}."):
                makers[who] = lines
        for who, lines in makers.items() if len(makers) <= COMMON else ():
            question = f"makes a {owner.name} and does not set its {field}, which {qual_of(thing.node.id)} reads now: what does that find?"
            yield Place(ix.file_of(who), lines, question, 1, thing.node.id)


def _field_writers(ix: Index, field: str) -> set[str]:
    """Who sets the field at a place of its own. An increment reads and writes the same name."""
    reads: defaultdict[str, set[tuple[int, int | None]]] = defaultdict(set)
    writes: defaultdict[str, set[tuple[int, int | None]]] = defaultdict(set)
    for edge in ix.links_into(field):
        if edge.type not in (EdgeType.READS, EdgeType.WRITES):
            continue
        sites = reads if edge.type == EdgeType.READS else writes
        sites[edge.source_id].update((line, rest[0] if rest else None) for line, *rest in places_of(edge.metadata))
    return {who for who, sites in writes.items() if any((line, column) not in reads[who] or column is None for line, column in sites)}


def _declared(ctx: Context, links: Around, thing: Thing, now: set[tuple[str, EdgeType]]) -> Iterator[Place]:
    """The declaration of each field and constant that a changed line uses, and this function did not before."""
    ix = ctx.hix
    named = {t for t, _ in now if ix.nodes[t].kind in VALUES}
    for sid in sorted(named - links.changed):
        node = ix.nodes[sid]
        if node.start_line and node.kind != NodeKind.EXTERNAL_MODULE and not _uses_as_before(ctx, thing, node.name):
            first, _ = own_span(node, ix.snap)
            asks = "what is it when it is empty or not set, and how is it written out?"
            yield Place(
                node.file_path,
                (first,),
                f"{node.name}, on a changed line of {qual_of(thing.node.id)}: {asks}",
                3,
                thing.node.id,
            )


def _called(ctx: Context, links: Around, thing: Thing, now: set[tuple[str, EdgeType]]) -> Iterator[Place]:
    """What the changed lines call, what they called before in another way first; then what the function calls on its other lines."""
    ix, own = ctx.hix, f"{thing.node.id.rsplit(':', 1)[0]}."
    name, before = qual_of(thing.node.id), called_before(ctx, links, thing)
    called = {t for t, how in now if how in RUNS and not t.startswith(own) and ix.nodes[t].start_line}
    for sid in sorted(called, key=lambda t: (t not in before, len(links.users(t)), t)):
        node = ix.nodes[sid]
        if _uses_as_before(ctx, thing, node.name):
            continue
        first, last = own_span(node, ix.snap)
        again = sid in before and not ix.is_test(node)
        said = f"a changed line of {name} calls it{', and did so before in another way' if again else ''}: does it take that, and what can it give back?"
        yield Place(
            node.file_path,
            (first, last) if again else (first,),
            said,
            3,
            thing.node.id,
            CALLED if again else "",
        )
    if thing.node.kind == NodeKind.FILE:
        return
    rest = {t for t, _, how in links.made.get(thing.node.id, ()) if how in RUNS} - called
    few = [t for t in rest if not t.startswith(own) and ix.nodes[t].start_line and len(links.users(t)) == 1]  # a part of what it does
    for sid in sorted(few, key=lambda t: (len(links.users(t)), t)):
        node = ix.nodes[sid]
        first, _ = own_span(node, ix.snap)
        yield Place(
            node.file_path,
            (first,),
            f"called by {name}, on a line that is not changed: does it get what is new?",
            5,
            thing.node.id,
        )


def _uses_as_before(ctx: Context, thing: Thing, name: str) -> bool:
    """Whether the function says this name as often as before, each time with the same arguments: only something else in these lines is another."""
    old = before_it(ctx, thing.node.id)
    if old is None or thing.node.kind == NodeKind.FILE:
        return False
    said = _said_with(ctx.head, thing.node, name)
    return bool(said) and said == _said_with(ctx.base, old, name)


def _said_with(snap: Snapshot, node: Node, name: str) -> Counter[str]:
    """How often a name stands in the code of a function, by what stands in the brackets behind it."""
    first, last = own_span(node, snap)
    text, out = "\n".join(snap.lines(node.file_path)[first - 1 : last]), Counter[str]()
    for found in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text):
        depth, end = 0, found.end()
        for end in range(found.end(), len(text)):
            depth += (text[end] == "(") - (text[end] == ")")
            if depth <= 0:
                break
        out["".join(text[found.end() : end].split())] += 1
    return out


def called_before(ctx: Context, links: Around, thing: Thing) -> set[str]:
    """What the lines called that the change took out of it."""
    if thing.node.id not in ctx.bix.nodes:
        return set()
    removed = ctx.removed_by_file.get(ctx.bix.file_of(thing.node.id), set())
    return {target for target, line, how in links.before.made.get(thing.node.id, ()) if line in removed and how in RUNS}
