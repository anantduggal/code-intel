"""Go: who hands a value over as an interface that its type does not satisfy any more, for the type has lost a method or the interface asks for one more. Such a
place says neither the method nor the type (``return order``), so no word and no link to what went leads there: the graph says it of the place itself
(``lacks``, :mod:`pipeline.languages.go_handover`)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING, NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import each_call, places_of
from code_intel.review import unread
from code_intel.review.ways import Place

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index
    from code_intel.review.ways.links import Around

_NAMED = 4


class Lack(NamedTuple):
    user: str
    given: str  # the type, with the last part of its package
    wanted: str  # the interface
    method: str


def places(ctx: Context, links: Around) -> Iterator[Place]:
    """What did not fit before the change either is not told."""
    before = {lack for lack, _path, _line in _lacking(ctx.bix)}
    found: defaultdict[tuple[str, int], list[Lack]] = defaultdict(list)
    for lack, path, line in _lacking(ctx.hix):
        if lack not in before and (path, line) not in links.broken:
            found[path, line].append(lack)
    links.broken.update(found)
    for (path, line), lacks in sorted(found.items()):
        asked: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
        for lack in dict.fromkeys(lacks):
            asked[lack.given, lack.wanted].append(lack.method)
        claim = "; ".join(
            f"`{given}` is handed over as `{wanted}`, and has no {_named(names)} as that asks for now"
            for (given, wanted), names in asked.items()
        )
        yield Place(path, (line,), f"{claim}. Does it break here?", 1, _altered(ctx, links, lacks[0]), unread.BREAKS, claims=claim)


def _lacking(ix: Index) -> Iterator[tuple[Lack, str, int]]:
    for link in ix.snap.graph.iter_edges():
        if link.type != EdgeType.USES_TYPE or "via_interface" not in link.metadata or link.source_id not in ix.nodes:
            continue
        for call in each_call(link):
            said = call.metadata
            if "lacks" in said:
                method = said.get("asks_for") or link.target_id.rsplit(":", 1)[0].rpartition(".")[2]
                given = f"{said['lacks_of'].rpartition('/')[2]}.{said['lacks']}"
                lack = Lack(link.source_id, given, said["via_interface"].rpartition("/")[2], method)
                yield from ((lack, ix.file_of(link.source_id), place[0]) for place in places_of(said))


def _named(methods: list[str]) -> str:
    first = ", ".join(f"`{name}`" for name in sorted(methods)[:_NAMED])
    return f"{first} and {len(methods) - _NAMED} more" if methods[_NAMED:] else first


def _altered(ctx: Context, links: Around, lack: Lack) -> str:
    """The id of what the change did: the method that the type had, else the interface; "" where that is one which this one embeds."""
    for had, _line, _how in sorted(links.before.made.get(lack.user, ())):
        if had not in ctx.hix.nodes and ctx.bix.nodes[had].kind == NodeKind.METHOD and ctx.bix.nodes[had].name == lack.method:
            return had
    wanted = lack.wanted.rpartition(".")[2]
    return next((t.node.id for t in links.things if t.node.kind == NodeKind.INTERFACE and t.node.name == wanted), "")
