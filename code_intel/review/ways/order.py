"""Who finds a field empty now: a function set it before it called them, and since the change it sets it after that, or not at all. No call and no
field is gone, so nothing else says it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from code_intel.constants import RUNS, EdgeType
from code_intel.review.checks import qual_of
from code_intel.review.ways import Place

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.ways.links import Around, Links

_DEEP = 3  # calls from the one that stands in the function down to who reads the field
_MANY = 200  # functions below one call that are looked at


def places(ctx: Context, links: Around) -> Iterator[Place]:
    ix, told = ctx.hix, set[tuple[str, str]]()
    for thing in links.things:
        own = thing.node.id
        if thing.side != "head" or own not in ctx.bix.nodes:
            continue
        calls, calls_before = _calls(links, own), _calls(links.before, own)
        lost = _set_at(links.before, own)
        late = {shared: line for shared, line in _set_at(links, own).items() if shared in lost}
        for called, line in sorted(calls.items(), key=lambda row: row[1]):
            if called not in calls_before:
                continue
            in_time = {shared for shared, at in lost.items() if at < calls_before[called] and late.get(shared, line + 1) > line}
            for reader, shared, at in _reads_below(links, called, in_time) if in_time else ():
                if (reader, shared) in told or ix.is_test(ix.nodes[reader]) or shared not in ix.nodes:
                    continue
                told.add((reader, shared))
                this = "this" if reader == called else qual_of(called)
                after = f"sets after {'it' if reader == called else 'that'} now" if shared in late else "does not set any more"
                question = f"reads {qual_of(shared)}, which {qual_of(own)} set before it called {this} and {after}: what does it find?"
                yield Place(ix.file_of(reader), tuple(sorted(at)), question, 1, own)


def _calls(links: Links, own: str) -> dict[str, int]:
    """What a function runs, and on which line first."""
    out: dict[str, int] = {}
    for used, line, how in links.made.get(own, ()):
        if how in RUNS and line:
            out[used] = min(line, out.get(used, line))
    return out


def _set_at(links: Links, own: str) -> dict[str, int]:
    """The fields that a function sets, itself or by a call, and on which of its lines first."""
    out: dict[str, int] = {}
    direct = [(used, line) for used, line, how in links.made.get(own, ()) if how == EdgeType.WRITES and line]
    by_calls = [
        (used, line) for called, line in _calls(links, own).items() for used, _, how in links.made.get(called, ()) if how == EdgeType.WRITES
    ]
    for shared, line in (*direct, *by_calls):
        out[shared] = min(line, out.get(shared, line))
    return out


def _reads_below(links: Links, called: str, shared: set[str]) -> Iterator[tuple[str, str, set[int]]]:
    """Which of these fields a function reads, or one that it calls, and where. Not behind one that sets it."""
    queue, seen = [(called, 0, frozenset(shared))], {called}
    while queue:
        who, deep, open_ = queue.pop(0)
        made = links.made.get(who, ())
        open_ -= {used for used, _, how in made if how == EdgeType.WRITES}
        for one in sorted(open_):
            if at := {line for used, line, how in made if used == one and how == EdgeType.READS and line}:
                yield who, one, at
        for used, _, how in sorted(made) if open_ and deep < _DEEP else ():
            if how in RUNS and used not in seen and len(seen) < _MANY:
                seen.add(used)
                queue.append((used, deep + 1, open_))
