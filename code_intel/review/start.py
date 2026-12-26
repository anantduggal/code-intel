"""Where a change lives, as the code graph knows it: what stands below a pull request when a model reads it.

First what is altered and what is new, a few lines for each thing. Then the code of the places that this touches (:mod:`code_intel.review.ways`), by
file, each line once and each place with its question, as much as there is room for. Nothing of it is a finding."""

from __future__ import annotations

import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

from code_intel.advanced.budget import Budget, estimate_tokens
from code_intel.constants import RUNS, NodeKind
from code_intel.review import unread
from code_intel.review.blast import _entry
from code_intel.review.checks import is_test_path, own_span, qual_of, span
from code_intel.review.code_view import View, ranges
from code_intel.review.context_sections import cochange
from code_intel.review.contract_changes import contract_of
from code_intel.review.ways import Place, breaking, following, handing, moved_settings, needing, order, relying, settings, web_requests
from code_intel.review.ways.links import (
    CONSTRUCTORS,
    DOES,
    VALUES,
    Around,
    EdgeType,
    Thing,
    before_it,
    on_changed_lines,
    said_by_a_program,
)
from pipeline.frameworks.context import language_for_path

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index

#: The files that know a way from a change to a place. Each gives its places by itself.
WAYS = (breaking, handing, relying, needing, following, settings, moved_settings, order, web_requests)
TOKENS = 20_000
_FACTS = 8_000  # tokens for what is said of the things, however much room there is
_HEADINGS = 700  # tokens for the headings and for the names of what has no room
_STEPS_UP = 6
_CHAINS = 2
MOST_LEADS = 100  # that the question names, the worst first, as far as there is room: each wants an answer
_SHORT = 40  # lines from a place to the end of its function that are shown with it
PLACES = 150  # of one lead, that are named one by one: a name that all the project uses has thousands
_NAMED = 8  # places with one question that have their code shown, and that are named where a thing is told


@dataclass
class Lead:
    """What the program noticed, and where: the reader answers it for each of the places."""

    what: str
    places: list[tuple[str, int]]
    at: str = ""  # where the change does it, for what a check of the graph found
    of: str = ""  # the id of what is altered; "" where only a name or a text leads there
    asks: str = ""  # the question under which the places stand in the code
    last: int = 0  # of a stretch of lines that the reader opened itself, the last one; its place is the first


@dataclass
class Start:
    text: str
    places: list[Place]  # also those that had no room
    unknown: dict[str, str]  # a name of which nobody can say here who uses it -> half a sentence that says so
    failed: list[str] = field(default_factory=list)  # half a sentence for each search that ended with an error
    leads: list[Lead] = field(
        default_factory=list
    )  # by their number: what a check found, then what else the program noticed, the worst first


@dataclass
class Front:
    """What the graph knows of a change, looked up once: for what is read of a large one, and for the question."""

    links: Around
    places: list[Place]
    failed: list[str]


def front(ctx: Context) -> Front:
    links, failed, places = Around(ctx), list[str](), list[Place]()
    for way in WAYS:
        places += tried(failed, lambda way=way: [place for place in way.places(ctx, links) if place.lines or place.relies], [])
    return Front(links, places, failed)


def start(
    ctx: Context,
    there: Mapping[str, set[int]] | None = None,
    tokens: int = TOKENS,
    of: Front | None = None,
    sure: Sequence[Lead] = (),
) -> Start:
    """*there*: the lines that stand in the text of the change already. *tokens*: for all of it; what has no room is named. *sure*: what the checks of the
    graph found."""
    of, there = of or front(ctx), there or {}
    links, failed, places = of.links, list(of.failed), of.places
    relied = defaultdict[str, list[Place]](list)
    for place in places:
        if place.relies in (unread.BREAKS, unread.RELIES, unread.OVERRIDES):
            relied[place.of].append(place)
    things = sorted(
        links.things,
        key=lambda t: (t.node.id in ctx.added_ids, -min(len(relied[t.node.id]), 9), t.node.id),
    )
    said = _said(ctx, links, things, relied, min(max(tokens * 2 // 5, 600), _FACTS))
    in_many = tried(failed, lambda: relying.said_too_often(ctx), {})
    if in_many:
        said += "\nGone, and said in too many places to show them; search shows where: " + "; ".join(list(in_many.values())[:20])
    if (together := cochange(ctx).text) and estimate_tokens(together) < tokens // 20:
        said = f"{said}\n\n{together}".strip()
    view = _view(ctx, there, places, {thing.node.id: n for n, thing in enumerate(things)}, sure)
    leads, more, takes = _numbered(sure, view, places, tokens // 2)  # first the list, then the code beside it
    view.fill(tokens - estimate_tokens(said) - min(_HEADINGS, tokens // 8) - takes)
    if questions := view.questions:
        said += "\n\nQuestions that stand for several places below, by their number there:\n" + "\n".join(
            f"{n}. {q}" for q, n in questions.items()
        )
    if code := view.text():
        said += f"\n\n## The code of these places, as it is now (... = left out, or in the diff above)\n{code}"
    seen = {path: view.shown.get(path, set()) | there.get(path, set()) for path in {*view.shown, *there}}
    if hidden := list(
        dict.fromkeys(
            f"{p.path}:{min(p.lines, default=1)}"
            for p in sorted(places, key=lambda p: p.rank)
            if not unread.seen_in(p, seen) and " ".join(p.question.split()) not in view.numbers  # those stand in the list, with their line
        )
    ):
        said += _no_room(hidden, tokens - estimate_tokens(said))
    unknown = _unknown(links) | in_many
    if more:
        without = f"{more} more thing{'s' if more > 1 else ''} that code-intel noticed had no room in the list that has to be answered"
        unknown[""] = "; ".join(filter(None, (unknown.get("", ""), without)))
    return Start(said.strip(), places, unknown, list(dict.fromkeys(failed)), leads)


def _numbered(sure: Sequence[Lead], view: View, places: Sequence[Place], tokens: int) -> tuple[list[Lead], int, int]:
    """One list of all that the program noticed, and its numbers for the notes in the code: what a check found, a name that is gone and still said, a call
    that does not fit, what relies on something that is other now. It has every line that was found, also one whose code had no room or stands in the change:
    nobody can answer for what is not named. A place that a check has found already is not named once more; what only shows where to look claims nothing and is
    no lead. How many had no room in it, *tokens*, stands beside the code; and what of the room it takes."""
    kinds = {" ".join(place.question.split()): place for place in reversed(places)}
    lines: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for place in sorted((place for place in places if place.claims), key=lambda place: is_test_path(place.path)):
        lines[" ".join(place.question.split())] += [(place.path, line) for line in place.lines or (_block(view.ix, place)[0],)]
    found, leads = {at for lead in sure for at in lead.places}, list(sure)

    def worst(asks: str) -> int:
        place = kinds[asks]
        if place.relies == unread.SAYS:
            return 3 if place.rank > 1 else 0
        return 0 if place.relies == unread.BREAKS else 1 if place.relies == unread.CALLED else 2

    known, more, takes = {lead.what for lead in sure}, 0, 0
    for asks in sorted((asks for asks in lines if asks not in known), key=worst):
        gone = f"`{qual_of(kinds[asks].of)}`" if kinds[asks].of else ""  # one name that is gone is one lead, however many ways lead there
        said = {one for lead in leads if gone and gone in lead.what for one in lead.places}
        at = [one for one in dict.fromkeys(lines[asks]) if one not in found and one not in said]
        cost = estimate_tokens(f"{kinds[asks].claims} {', '.join(f'{path}:{line}' for path, line in at[:PLACES])}")
        if at and (len(leads) >= MOST_LEADS or takes + cost > tokens):
            more += 1
        elif at:
            takes += cost
            leads.append(Lead(kinds[asks].claims, at, of=kinds[asks].of, asks=asks))
    view.numbers = {lead.asks or lead.what: n for n, lead in enumerate(leads, 1)}
    return leads, more, takes


def once_more(ctx: Context, leads: Sequence[Lead], tokens: int) -> Start:
    """The code for *leads* that got no answer: each place with the whole function that it stands in."""
    view = View(ctx.hix, {})
    for n, lead in enumerate(leads):
        for path, line in lead.places:
            first, last = _block(ctx.hix, Place(path, (line,), lead.what, 1))
            view.note(path, line, lead.what)
            view.want((1, n), path, _near((line,), 5, (first, last)))
            view.want((2, n), path, range(first, last + 1))
    view.fill(tokens)
    view.numbers = {lead.what: n for n, lead in enumerate(leads, 1)}
    return Start(view.text(), [], {}, [], list(leads))


_T = TypeVar("_T")


def tried(failed: list[str], ask: Callable[[], _T], nothing: _T) -> _T:
    """What one search or check gives. One that ends with an error takes no other with it, nor the review, which says that nobody has looked there."""
    try:
        return ask()
    except Exception as exc:  # noqa: BLE001 -- noted, and told with what was not looked at
        at = traceback.extract_tb(exc.__traceback__)[-1].name
        failed.append(f"a search of the program ended with an error ({type(exc).__name__}: {exc}, in {at})")
        return nothing


def _no_room(places: list[str], tokens: int) -> str:
    """The names of the places whose code had no room, those that decide first, as far as there is room for the names."""
    named, size = [], 40  # the sentence around them
    for place in places[:40]:
        size += estimate_tokens(place) + 1
        if size > tokens:
            break
        named.append(place)
    more = f"{len(places) - len(named)} more" if len(places) > len(named) else ""
    return f"\n\nNO ROOM for the code at {' and '.join(filter(None, (', '.join(named), more)))}: ask for what could decide something."


#: The languages of which the graph has the fields and constants without who reads them.
_NO_READERS_OF = {NodeKind.CONSTANT: frozenset({"java", "kotlin"}), NodeKind.FIELD: frozenset({"java", "kotlin"})}


def _unknown(links: Around) -> dict[str, str]:
    """What is altered and of which the graph cannot say who uses it."""
    found = {
        qual_of(thing.node.id)
        for thing in links.things
        if (language_for_path(thing.node.file_path) or "") in _NO_READERS_OF.get(NodeKind(thing.node.kind), ())
    }
    return {name: f"who uses `{name}` is not in the graph" for name in sorted(found)}


def _said(ctx: Context, links: Around, things: list[Thing], relied: Mapping[str, list[Place]], tokens: int) -> str:
    facts, left, fresh = Budget(tokens), [], []
    for thing in things:
        node = thing.node
        rows, new = _facts(ctx, links, thing, relied[node.id]), _one_end(ctx, links, thing)
        if not rows and not new.startswith("NEW, "):
            fresh += [f"{qual_of(node.id)} ({node.file_path}:{node.start_line or 1})"] if new else []
            continue
        lines = f", lines {ranges(thing.lines)}" if thing.lines else ""
        lines = f", {links.used[node.id].change if node.id in links.used else 'removed'}" if thing.side == "base" else lines
        name = qual_of(node.id) if node.kind != NodeKind.FILE else "the top of the file"
        if not facts.add("\n".join([f"- {name} ({node.file_path}:{node.start_line or 1}){lines}{f': {new}' if new else ''}", *rows])):
            left.append(name)
    rest = [("Also new, and used inside of the change", fresh), ("Also altered, no room to say more", left)]
    more = [f"{what}: {', '.join(names[:40])}{f' and {len(names) - 40} more' if names[40:] else ''}" for what, names in rest if names]
    return "\n".join(filter(None, (facts.text(), *more)))


def _facts(ctx: Context, links: Around, thing: Thing, relied: list[Place]) -> list[str]:
    """A few lines for one thing: what a program can say of it, who relies on it, and where it starts, each only where there is something."""
    ix = ctx.hix
    rows = [f"  {said}" for said in said_by_a_program(ctx, thing)[:4]]
    if relied:
        at = list(dict.fromkeys(f"{p.path}:{min(p.lines, default=1)}" for p in relied))
        rows.append(f"  relied on at {', '.join(at[:_NAMED])}{f' and {len(at) - _NAMED} more: callers(name)' if at[_NAMED:] else ''}")
    now, gone = on_changed_lines(ctx, links, thing)
    notes = []
    for sid in sorted({t for t, how in now if how in RUNS and ix.nodes[t].start_line}):
        what = contract_of(ctx.python_head, ix.nodes[sid])
        can = [f"raises {', '.join(sorted(what.raises))}"] if what is not None and what.raises else []
        can += ["can give None"] if what is not None and what.may_return_none else []
        notes += [f"{qual_of(sid)} {' and '.join(can)}"] if can else []
    rows += [f"  it calls: {'; '.join(notes[:_NAMED])}"] if notes else []
    lost = sorted({t for t, how in gone if how in RUNS and t in ctx.bix.nodes})
    rows += (
        [f"  no longer calls {', '.join(qual_of(t) + ('' if t in ix.nodes else ' (gone, too)') for t in lost[:_NAMED])}"] if lost else []
    )
    return rows + [f"  reached from{way}" for way in _up(ctx, thing)]


def _up(ctx: Context, thing: Thing) -> Iterator[str]:
    """The ways from where something starts, a route, a command, a job, down to the change."""
    ix = ctx.hix if thing.side == "head" else ctx.bix
    ways: list[tuple[str, ...]] = []
    queue: list[tuple[str, ...]] = [(thing.node.id,)]
    seen = {thing.node.id}
    while queue and len(ways) < _CHAINS:
        way = queue.pop(0)
        if _entry(ix, way[-1]):
            ways.append(way)
            continue
        if len(way) > _STEPS_UP:
            continue
        for who in sorted({e.source_id for e in ix.used_by(way[-1]) if e.type in RUNS} - seen):
            node = ix.nodes.get(who)
            if node is not None and not ix.is_test(node):
                seen.add(who)
                queue.append((*way, who))
    for way in ways:
        routes = ", ".join(n.name for n in ix.routes.get(way[-1], [])[:2])
        steps = " -> ".join(f"{qual_of(sid)} ({ix.file_of(sid)}:{ix.nodes[sid].start_line})" for sid in reversed(way))
        yield f"  {f'[{routes}] ' if routes else ''}{steps}"


def _one_end(ctx: Context, links: Around, thing: Thing) -> str:
    """Of something new, the end that is missing: nobody calls it, or it is set and never read, as far as the graph knows."""
    node, ix = thing.node, ctx.hix
    if thing.side == "base" or before_it(ctx, node.id) is not None or node.kind == NodeKind.FILE or node.name.startswith("__"):
        return ""
    at = links.users(node.id)
    if node.kind in VALUES:
        if language_for_path(node.file_path) in _NO_READERS_OF.get(NodeKind(node.kind), ()):
            return ""
        reads = any(set(lines.values()) - {DOES[EdgeType.WRITES]} for lines in at.values())
        sets = {who for who, lines in at.items() if DOES[EdgeType.WRITES] in lines.values()}
        if not reads:
            return "NEW, and no reader of it in the graph"
        first = sets and all(ix.nodes[who].name in CONSTRUCTORS for who in sets)
        return (
            "NEW, read, and given a value only where it is made (what is in it can change)"
            if node.kind == NodeKind.FIELD and first
            else "NEW"
        )
    if at or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK) or _entry(ix, node.id):
        return "NEW"
    return "NEW, and no caller of it in the graph"


# -- the code of the places ------------------------------------------------------------------------------------------------


def _view(
    ctx: Context,
    there: Mapping[str, set[int]],
    places: list[Place],
    number: Mapping[str, int],
    sure: Sequence[Lead] = (),
) -> View:
    """Everything that is asked for: first each place with the lines that decide, the first of each thing before the second of any; then more around
    them, and the whole functions last. So no place goes without a line while another one is shown at length."""
    ix, view, nth, alike = ctx.hix, View(ctx.hix, there), Counter[tuple[int, str]](), Counter[str]()
    for n, lead in enumerate(sure):
        for m, (path, line) in enumerate(lead.places[:_NAMED]):
            view.note(path, line, lead.what)
            view.want((0, m, n), path, _near((line,), 1, _block(ix, Place(path, (line,), lead.what, 1))))
    for place in places:
        order = nth[place.rank, place.of], number.get(place.of, len(number))
        nth[place.rank, place.of] += 1
        alike[place.question] += 1
        if alike[place.question] > _NAMED:
            continue  # the same question at so many places: the rest is named, and the tools show it
        first, last = _block(ix, place)
        at, rank = place.lines or (first,), place.rank
        for line in at if place.claims else (min(at),):
            view.note(place.path, line, place.question)
        view.want((rank, *order), place.path, _near(at, 1, (first, last)) | set(range(min(at), min(last, min(at) + place.long - 1) + 1)))
        ends = set(range(min(at), last + 1)) if last - min(at) <= _SHORT else set[int]()  # what follows can decide, too
        view.want((10 + rank, *order), place.path, _near(at, 5, (first, last)) | ends)
        view.want(((20 if last - first < 60 else 30) + rank, *order), place.path, range(first, min(last, first + 200) + 1))
    for n, thing in enumerate(number):  # the changed functions themselves
        node = ix.nodes.get(thing)
        if node is not None and node.start_line and node.kind != NodeKind.FILE:
            first, last = own_span(node, ix.snap)
            view.want((14, 0, n), node.file_path, range(first, min(last, first + 200) + 1))
    return view


def _block(ix: Index, place: Place) -> tuple[int, int]:
    """The lines of the smallest definition around it; at the top of a file, of what stands near."""
    line = min(place.lines, default=1)
    around = [
        n
        for n in ix.by_file.get(place.path, [])
        if n.kind != NodeKind.FILE and n.start_line and own_span(n, ix.snap)[0] <= line <= span(n)[1]
    ]
    if not around:
        return max(1, line - 5), max(place.lines, default=1) + 5
    return min((own_span(n, ix.snap) for n in around), key=lambda at: (at[1] - at[0], at))


def _near(lines: Iterable[int], far: int, within: tuple[int, int]) -> set[int]:
    """The *lines* with so many on each side, and the first one *within*, which says what it is that they are in."""
    return {n for line in lines for n in range(line - far, line + far + 1) if within[0] <= n <= within[1]} | {within[0]}
