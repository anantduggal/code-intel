"""Who has to follow: the sister that does the same and stayed as it was. Who deals with a type that got something new, reads the same setting, calls the
same function, stands beside it in a list, says the same key, has the same shape, or lists by hand what there is."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from code_intel.constants import ASIDE_KINDS, RUNS, EdgeType, NodeKind
from code_intel.review import unread
from code_intel.review.checks import class_bases, is_test_path, qual_of
from code_intel.review.graph_tools import where
from code_intel.review.ways import Place
from code_intel.review.ways.links import DOES, VALUES, Around, Thing, on_changed_lines, owner_of
from code_intel.review.ways.relying import said_elsewhere
from code_intel.review.word_search import lines_with
from pipeline.frameworks.context import language_for_path

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context, Index

_CARRIERS = 12  # places for one new field
_RUN = (NodeKind.FUNCTION, NodeKind.METHOD)
_FEW = 6  # who does the same as so few others is a sister of theirs


def places(ctx: Context, links: Around) -> Iterator[Place]:
    ix = ctx.hix
    yield from _only_named(ctx, links)
    for thing in links.things:
        if thing.side == "head":
            yield from _carrying_its_siblings(ctx, links, thing)
            told = set()
            for who, lines, why, rank in (*_beside(ctx, links, thing), *_sisters(ctx, links, thing)):
                if who not in told:
                    told.add(who)
                    question = f"a sister of {qual_of(thing.node.id)}, not changed ({why}): does it have to follow?"
                    yield Place(ix.file_of(who), tuple(lines), question, rank, thing.node.id)
    words = said_elsewhere(ctx)
    for word, at in sorted(words.found.items()):
        for path, line, _ in at if word in words.new and len(at) <= _FEW else ():
            yield Place(path, (line,), f"says `{word}`, which {words.new[word]} says now, too: do both mean the same by it?", 3)
    for node, why in _same_shape(ctx)[:12]:
        yield Place(node.file_path, (node.start_line or 1,), f"{why}: is it met where that one is?", 4, "", unread.SHAPE)


def _carrying_its_siblings(ctx: Context, links: Around, thing: Thing) -> Iterator[Place]:
    """Who has to do with two or more of the other fields of a type and not with the new one: it copies them one by one, hands them on, prints them.
    That nobody reads the new name there is the fault, so no search for the name finds it. Who has the most of them first."""
    ix, node = ctx.hix, thing.node
    owner = owner_of(ix, node) if node.kind in VALUES and node.id not in ctx.bix.nodes else None
    if owner is None or owner.id not in ctx.bix.nodes:
        return
    known, others = set(links.to.get(node.id, {})), defaultdict[str, dict[str, set[int]]](dict)
    for one in links.fields[owner.id]:
        if one.id in ctx.bix.nodes:
            for who, lines in links.users(one.id).items():
                if who not in known and not who.startswith(f"{owner.id.rsplit(':', 1)[0]}.") and (at := {n for n in lines if n}):
                    others[who][one.name] = at
    carriers = sorted(((who, of) for who, of in others.items() if len(of) > 1), key=lambda row: (-len(row[1]), row[0]))
    for who, of in carriers[:_CARRIERS]:
        named = f"{', '.join(sorted(of)[:4])}{f' and {len(of) - 4} more' if len(of) > 4 else ''}"
        question = f"has to do with {named} of {owner.name}, and not with its new {node.name}: does it have to know that?"
        yield Place(ix.file_of(who), tuple(sorted({min(at) for at in of.values()})[:8]), question, 1, node.id)


def _only_named(ctx: Context, links: Around) -> Iterator[Place]:
    """Of an altered function that nobody uses by the graph, the lines that name it, and what they name beside it: a list or a macro of a language where
    the graph does not follow a function that is handed over. What runs before and after it stands there, and nowhere else."""
    ix = ctx.hix
    alone: dict[str, list[Node]] = {}
    for thing in links.things:
        node = thing.node
        if thing.side == "head" and node.id in ctx.bix.nodes and node.kind in _RUN and not links.to.get(node.id) and not ix.is_test(node):
            alone.setdefault(node.name, []).append(node)
    named = {name: nodes[0] for name, nodes in alone.items() if len(nodes) == 1 and len(ix.by_name.get(name, ())) == 1}
    folder, at = ctx.head.where_git_looks
    found = defaultdict[str, list[tuple[str, int, str]]](list)
    for path, line, text in lines_with(folder, at, named):
        if is_test_path(path) or language_for_path(path) is None:
            continue
        for name in set(re.findall(r"\w+", text[:2_000])) & named.keys():
            if path != named[name].file_path:
                found[name].append((path, line, text))
    for name, lines in found.items():
        node, told = named[name], set[str]()
        for path, line, text in lines if len(lines) <= _FEW else ():
            yield Place(
                path,
                (line,),
                f"names {name}, and the graph knows no caller of it: what runs it, and what runs before and after it?",
                1,
                node.id,
            )
            for word in re.findall(r"\w+", text[:2_000]):
                others = [one for one in ix.by_name.get(word, ()) if one.kind in _RUN and one.start_line and not ix.is_test(one)]
                if word != name and len(others) == 1 and word not in told and others[0].id not in links.changed:
                    told.add(word)
                    question = f"stands beside {name} at {path}:{line}: does it rely on what that one does or leaves, or do it when that one does not?"
                    yield Place(others[0].file_path, (others[0].start_line or 1,), question, 2, node.id)


def _beside(ctx: Context, links: Around, thing: Thing) -> Iterator[tuple[str, list[int], str, int]]:
    """What is handed over on the same line, before and after it: steps that run in order, handlers in one table. One can rely on what another
    leaves behind, and no edge leads from one to the other."""
    ix, seen = ctx.hix, {thing.node.id}
    for who, at in links.users(thing.node.id).items():
        lines = {n for n, how in at.items() if n and how == DOES[EdgeType.REFERENCES]}
        for other, line, how in sorted(links.made.get(who, ())):
            if (
                line in lines
                and how == EdgeType.REFERENCES
                and other not in seen
                and ix.nodes[other].start_line
                and other not in links.changed
            ):
                seen.add(other)
                yield other, [ix.nodes[other].start_line or 1], f"handed over beside it at {ix.file_of(who)}:{line}", 2


def _sisters(ctx: Context, links: Around, thing: Thing) -> Iterator[tuple[str, list[int], str, int]]:
    """Who does what the changed lines do, and stayed as it was: reads or sets the same field or setting, or calls the same function, where only a
    few do that. The less others share a thing, the more it says. No edge leads from one to the other."""
    ix, rows = ctx.hix, dict[str, tuple[int, list[int], str]]()
    now, gone = on_changed_lines(ctx, links, thing)
    for shared, how in sorted(now | gone):
        if shared not in ix.nodes or shared == thing.node.id or how not in (*RUNS, EdgeType.READS, EdgeType.WRITES):
            continue
        others = {w: at for w, at in links.users(shared).items() if w != thing.node.id and w not in links.changed}
        if len(others) <= _FEW:
            does = {EdgeType.READS: "reads", EdgeType.WRITES: "sets"}.get(how, "calls")
            for who, at in others.items():
                lines = sorted(n for n, word in at.items() if n and word == DOES[how])
                if lines and (who not in rows or rows[who][0] > len(others)):
                    rows[who] = (len(others), lines, f"{does} {qual_of(shared)}, too")
    for who, (_, lines, why) in sorted(rows.items(), key=lambda row: (row[1][0], row[0])):
        yield who, lines, why, 2


def _members(ix: Index) -> dict[str, set[str]]:
    """The id of each class -> the names of its fields and methods, those of the language apart."""
    out: defaultdict[str, set[str]] = defaultdict(set)
    for n in ix.nodes.values():
        if n.kind in (NodeKind.METHOD, *ASIDE_KINDS) and not n.name.startswith("__"):
            out[f"{n.id.rsplit(':', 1)[0].rpartition('.')[0]}:{NodeKind.CLASS}"].add(n.name)
    return out


def _same_shape(ctx: Context) -> list[tuple[Node, str]]:
    """A class that stands in for another one has to have what is new in that one. What makes two classes alike: a base in common, or half of
    their members by name. Such a pair has no edge between them, and whoever is handed one or the other finds out when it runs. Each
    with what it lacks, those first that have the most in common."""
    ix, new = ctx.hix, defaultdict(set)  # class -> names of its new members
    for n in ix.nodes.values():
        owner = f"{n.id.rsplit(':', 1)[0].rpartition('.')[0]}:{NodeKind.CLASS}"
        lines = ctx.added_by_file.get(n.file_path)
        if lines and n.start_line in lines and n.kind in (NodeKind.METHOD, *ASIDE_KINDS) and owner in ix.nodes and owner in ctx.bix.nodes:
            if n.id not in ctx.bix.nodes and not ix.is_test(n):
                new[owner].add(n.name)
    if not new:
        return []
    classes = [n for n in ix.symbols.values() if n.kind == NodeKind.CLASS and not ix.is_test(n)]
    of, of_old = _members(ix), _members(ctx.bix)
    rows = []
    for owner, names in sorted(new.items()):
        was = of_old.get(owner, set())
        bases = {b for b in class_bases(ix.nodes[owner]) if b not in _ANY_BASE}
        for other in classes:
            if other.id == owner or not (lacks := sorted(names - (has := of.get(other.id, set())))):
                continue
            common = was & has
            if bases & set(class_bases(other)) or (len(common) >= 4 and 2 * len(common) >= min(len(was), len(has))):
                rows.append(
                    (
                        -len(common),
                        other.id,
                        f"{where(ix, other.id)} has {len(common)} members of {where(ix, owner)} and lacks its new {', '.join(lacks[:6])}",
                    )
                )
    return [(ix.nodes[other], row) for _, other, row in sorted(rows)]


_ANY_BASE = frozenset({"object", "ABC", "Protocol", "Generic", "Exception", "BaseModel", "Enum", "NamedTuple", "TypedDict", "Component"})
