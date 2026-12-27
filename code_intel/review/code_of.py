"""The code of what a reviewer names: the answers of ``context`` and ``callers`` (:mod:`code_intel.review.graph_tools`).

A model that reads a pull request without the repository says "I cannot tell" when the function that decides is not in front of it, though
that stands one or two steps away in the graph. It can name what it lacks; one call then has to give it. So ``context`` answers with the whole
code of the name, and with a line for each thing that it uses and that uses it, nearest first, and ``callers`` with the text of each use, a
call or another. A name that is no symbol (a field, a key, a column) gets the lines where it stands. What did not fit is said by name."""

from __future__ import annotations

import math
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from functools import cache
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import DEFINITION_KINDS, RUNS, EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.models import Node
from code_intel.review.checks import Index, is_named, is_test_path, own_span, qual_of, span
from code_intel.review.cited import RUN
from code_intel.review.drift import words
from code_intel.review.graph_tools import MAX_PLACE_LINES, ROOM_TOKENS, beside, capped, linked, resolve, where
from code_intel.review.reach import Reached, walk
from code_intel.review.word_search import files_meant, lines_with, places_matching

if TYPE_CHECKING:
    from code_intel.review.checks import Context

OWN_TOKENS = 4_000  # of the code of the symbol itself, which is shown whole where it is no longer than that
MOST_AROUND = 30  # lines
#: How a link uses its target, in words. A component is rendered and a function handed on: who uses it does not call it.
USES = {
    "CALLS": "calls it",
    "RENDERS": "renders it",
    "USES_HOOK": "uses it",
    "REFERENCES": "hands it on or reads it",
    "ROUTES_TO": "routes to it",
    "CALLS_ENDPOINT": "calls its address",
    "EXTENDS": "extends it",
    "IMPLEMENTS": "implements it",
    "USES_TYPE": "names it as a type",
    "READS": "reads it",
    "WRITES": "sets it",
}
_AROUND = tuple(map(EdgeType, USES))
_RUNS = {USES[str(kind)] for kind in RUNS}  # who does one of these is a caller, as for the rest of the review


def no_symbol(ix: Index, symbol: str, side: str, apart: Collection[tuple[str, int]] = (), room: int = 0) -> str:
    """What *symbol* is, if no function, class or constant of the graph: a model also asks for fields, columns and keys. The lines where the
    name stands, each with the function around it, but for those *apart*, which are told already; and for ``Owner.member`` with a known owner, where
    the owner is. A path that names no file is none of these: the lines that have its ending say nothing of it. *room*: so many characters for these lines, in place
    of sixty of them, for who asks who uses it."""
    if (place := _PLACE.fullmatch(symbol.strip())) and _is_path(ix, place[1]):
        called = [path for path in ix.snap.files if PurePosixPath(path).name == PurePosixPath(place[1]).name]
        others = f" Files called so: {', '.join(called[:8])}{f' and {len(called) - 8} more' if called[8:] else ''}." if called else ""
        return f"There is no file `{place[1]}` in the project {'after' if side == 'head' else 'before'} the change.{others}"
    name = _last_of(symbol)
    owner = symbol.strip()[: symbol.strip().rfind(name)].rstrip(".:") if name else ""
    ids = ix.names.find(owner)[0] if owner and ix.names.file(owner) is None else []
    held = f" `{owner}` is {where(ix, ids[0])}, and it defines no symbol named `{name}`." if len(ids) == 1 else ""
    others = ix.names.defined(name) if name != symbol.strip() else []
    if others:  # never one of them in silence: `json.loads` is not the project's own `loads`
        shown = ", ".join(where(ix, i) for i in others[:8]) + (f" and {len(others) - 8} more" if others[8:] else "")
        held += f" `{name}` is defined as {shown}: if that is what you mean, ask by its id."
    new = " A symbol new in this change has no history before it." if side == "base" else ""
    head = f"No symbol named `{symbol}` in the change's {side}.{held}{new}"
    found = [row for row in _lines_with(ix, name) if row[:2] not in apart]
    if not found:
        return f"{head} The name stands in no {'other ' if apart else ''}line of the project."
    given = ((path, line) for path, line, text in found if re.search(_DEFINES.format(name=re.escape(name)), text))
    defined = [(path, line) for path, line in given if line <= len(ix.snap.lines(path))][:3]  # none of a file that this side does not hold
    head += "".join(f"\n{_statement(ix, path, line)}" for path, line in defined) + ("\n" if defined else " ")
    said = f"`{name}` stands in {len(found)} {'more ' if apart else ''}lines (a field, key, column, setting or text)"
    narrow = "search(the name, a file) shows them"
    if room:
        return head + "\n".join(_as_far_as(ix, found, said, name, room, narrow))
    begins = {(path, line): _word_at(text, name) for path, line, text in found}
    return head + "\n".join(_spread(ix, found, said, begins.get, most=60, chars=8_000, narrow=narrow))


#: A line that gives a name its value: ``export const X = z.object({``, ``LIMIT: int = 5``, ``static X: &str = ..``.
_DEFINES = r"^\s*(?:(?:export|default|pub|public|private|const|let|var|static|final|type|val)\s+)*{name}\s*(?::[^=]*)?=(?!=)"
_MOST_OF_A_VALUE = 80  # lines


def is_taken_away(ctx: Context, symbol: str) -> bool:
    """Whether a function, class or constant of this name was in the graph of before and is not in the one of now, also when it moved to another file: another thing that
    has the name is found in its place, and no link of the graph of now leads to who used it."""
    name = _last_of(symbol)
    return not set(ctx.bix.names.defined(name)) <= set(ctx.hix.names.defined(name))


def _statement(ix: Index, path: str, line: int) -> str:
    """What begins at this *line* and goes on, by its indentation, until something else does; a text of several lines, to its end."""
    lines = ix.snap.lines(path)

    def deep(text: str) -> int:
        return len(text) - len(text.lstrip())

    base, end = deep(lines[line - 1]), line
    quote = next((q for q in ('"""', "'''", "`") if lines[line - 1].count(q) % 2), "")
    for n, text in enumerate(lines[line:], line + 1):
        if quote:
            end, quote = n, "" if quote in text else quote
            continue
        if text.strip() and deep(text) <= base and text.strip()[0] not in ")]}":
            break
        end = n if text.strip() else end
    last = min(end, line + _MOST_OF_A_VALUE - 1)
    more = f'\n      … {end - last} more lines: ask context("{path}:{last + 1}-{end}")' if last < end else ""
    return f"It is given its value at {path}:{line}-{last}\n" + "\n".join(_numbered(ix, path, line, last)) + more


_LONGEST_LINE = 1_000  # characters
_OF_ONE_LINE = 20_000  # of one that is asked for from a character on


def _numbered(ix: Index, path: str, first: int, last: int, b: str = "", *, exact: bool = False) -> list[str]:
    """These lines of a file, each with its number. What is left out of a long one, minified code or data, is said, and how to get it. *b*: "b" for the file as it was. *exact*: with
    the spaces at their ends."""
    return [
        f"{n:>5} | {_from(line if exact else line.rstrip(), 1, _LONGEST_LINE, f'{path}:{b}{n}')}"
        for n, line in enumerate(ix.snap.lines(path)[first - 1 : last], first)
    ]


def _from(line: str, begin: int, most: int, at: str) -> str:
    """At *most* so many characters of a *line* from its character *begin* on, and what gives the next ones."""
    rest = len(line) - (after := begin - 1 + most)
    return line[begin - 1 : after] + (f' … {rest} more characters of this line: context("{at}:{after + 1}")' if rest > 0 else "")


def _inside(ix: Index, path: str, line: int) -> str:
    around = [n for n in ix.by_file.get(path, []) if span(n)[0] <= line <= span(n)[1]]
    return f"   [in {min(around, key=lambda n: span(n)[1] - span(n)[0]).name}]" if around else ""


#: ``shop/cart.py``, ``shop/cart.py:12``, ``shop/cart.py:12-40``, ``shop/cart.py:12:5`` with a column
_PLACE = re.compile(r"([^:]+?)(?::(\d+)(?:-(\d+)|:(\d+))?)?")


#: ``shop/cart.py:b12-40``: the same lines before the change, in the form in which an issue names them
_OLD_PLACE = re.compile(r"([^:]+):b(\d+)(?:-b?(\d+)|:(\d+))?")


def _read_place(ix: Index, name: str, form: re.Pattern[str] = _PLACE) -> tuple[str, re.Match[str]] | None:
    """The path that a *name* gives, in this *form*, and what stands behind it. A file of the project can have a colon in its own name."""
    name = name.strip()
    for file in ix.names.with_colon:
        if (plain := posixpath.normpath(name)).startswith(file) and (place := form.fullmatch(f"-{plain.removeprefix(file)}")):
            return file, place
    return (place[1], place) if (place := form.fullmatch(name)) else None


def file_request(name: str) -> tuple[str, bool] | None:
    """The path part of a file or line request, and whether its line is from before the change."""
    name = name.strip()
    if old := _OLD_PLACE.fullmatch(name):
        return old[1], True
    return (place[1], False) if (place := _PLACE.fullmatch(name)) else None


def _is_path(ix: Index, said: str) -> bool:
    """Whether it is written as a file: with an ending that files of the project have, or with a folder. What is defined by the word behind the last point, as
    ``Rate`` in ``shop/cart.Rate``, is asked for by that name: then only a folder and an ending of the project make it a file."""
    ending = PurePosixPath(said).suffix
    if ending == "":
        return False
    is_known, is_name = any(path.endswith(ending) for path in ix.snap.files), bool(ix.names.defined(ending[1:]))
    return (is_known or not is_name) if "/" in said else (is_known and not is_name)


def named_place(ix: Index, name: str, *, is_old: bool = False) -> tuple[str, int, int] | None:
    """An exact file and line request, with an unambiguous path and a forward range. *is_old*: one for lines as they were before the change, whose index *ix* is."""
    if (said := _read_place(ix, name, _OLD_PLACE if is_old else _PLACE)) and (place := said[1])[2] and (path := ix.names.file(said[0])):
        try:
            first, last = int(place[2]), int(place[3] or place[2])
        except ValueError:  # Python limits integer conversion of unusually long strings of digits
            return None
        if 0 < first <= last:
            return path, first, last
    return None


def column(ix: Index, name: str, *, is_old: bool = False) -> int:
    """From which character on a place asks for its line."""
    said = _read_place(ix, name, _OLD_PLACE if is_old else _PLACE)
    return int(said[1][4]) if said and said[1][4] and len(said[1][4]) < 10 else 1


def lines_given(ix: Index, path: str, first: int, last: int) -> tuple[int, int] | None:
    """Of the lines *first* to *last* of a file those that one answer gives: it ends after so many, and so does the file. None where it has none of them."""
    end = min(last, len(ix.snap.lines(path)), first + MAX_PLACE_LINES - 1)
    return (first, end) if first <= end else None


def place_lines(ix: Index, path: str, first: int, last: int, *, is_old: bool = False, begin: int = 1) -> str:
    """The requested lines themselves. Long lines use the same clipping as any other code excerpt; one that is asked for from its character *begin* on comes from there."""
    b, before = ("b", ", as they were before the change") if is_old else ("", "")
    length = len(ix.snap.lines(path))
    if (given := lines_given(ix, path, first, last)) is None:
        return f"{path} has {length} lines{before}."
    end, last = given[1], min(last, length)
    rows = _numbered(ix, path, first, end, b, exact=True)
    if begin > 1 and first == last and len(line := ix.snap.lines(path)[first - 1]) > _LONGEST_LINE:
        rows = [f"{first:>5} | {_from(line, begin, _OF_ONE_LINE, f'{path}:{b}{first}')}"]
    if end < last:
        rows.append(f'      … ask context("{path}:{b}{end + 1}-{last}")')
    return "\n".join([f"The lines at {path}:{b}{first}-{end}{before}", *rows])


def place_context(ix: Index, path: str, first: int, last: int, of: int, *, is_old: bool = False) -> str:
    """After the exact lines, the rest of the function, as far as these leave room for it, and the definitions that the displayed lines use. *of*: so many names
    share the room of one answer."""
    if (given := lines_given(ix, path, first, last)) is None:
        return ""
    end, length = given[1], len(ix.snap.lines(path))
    last = min(last, length)
    out: list[str] = []
    _, through, node = _continuing(ix, path, last) if end == last else (0, 0, None)
    through = min(through, length)
    if node is not None and end < through:
        b, before = ("b", ", as they were before the change") if is_old else ("", "")
        start = end + 1
        rows = _as_far(_numbered(ix, path, first, through, b), _room(of))[start - first :]
        end += len(rows)
        more = [f'      … ask context("{path}:{b}{end + 1}-{through}")'] if end < through else []
        shown = f"The lines at {path}:{b}{start}-{end}{before}, the rest of {qual_of(node.id)}" if rows else f"More of {qual_of(node.id)}:"
        out.append("\n".join([shown, *rows, *more]))
    if used := _definitions(ix, path, first, end, MOST_AROUND if of == 1 else MOST_AROUND // 3):
        out.append(used)
    return "\n\n".join(out)


_WENT = 20_000  # characters for the uses of what is gone: a lead sends its reader here for those that it only counts


def _of_what_went(
    ix: Index,
    gone: Mapping[str, Sequence[tuple[str, int]]],
    shown: Collection[tuple[str, int]],
    of: int,
    had: Collection[tuple[str, str, int]],
    constants: Collection[str],
) -> str:
    """The places found by the review that use what the change took away, or may, but for those that are *shown*. *gone*: its id -> its places.
    *had*: those of which it is only known that they used it, by id; they are told apart. Of *constants* the imports come last, where their file has a use:
    among the lines without a link they are left out, and a list that shows one line of each file would have nothing else."""
    parts: list[tuple[str, str, list[tuple[str, int, str]]]] = []  # name, what its lines are, these
    imports: list[tuple[str, str, list[tuple[str, int, str]]]] = []
    for sid, places in gone.items():
        name, file = qual_of(sid), sid.rsplit(":", 2)[0]
        last = name.rpartition(".")[2]
        rows = [(path, line, ix.snap.lines(path)[line - 1]) for path, line in dict.fromkeys(places) if (path, line) not in shown]
        if sid in constants:
            in_use = {path for path, _, text in rows if not _IMPORT.match(text) and _word(last).search(text)}
            brings = [row for row in rows if row[0] in in_use and _IMPORT.match(row[2])]
            rows = [row for row in rows if not (row[0] in in_use and _IMPORT.match(row[2]))]
            imports += [(last, f"{len(brings)} lines import `{name}` from {file}, in files that are named above", brings)] if brings else []
        used = [row for row in rows if (sid, *row[:2]) in had]
        use = [row for row in rows if (sid, *row[:2]) not in had]
        heads = (
            (use, f"The review found {len(use)} places that still use `{name}`, gone from {file}, or may"),
            (
                used,
                f"{len(used)} places that used `{name}` before the change, or may have. It is gone from {file}: see what the name means now",
            ),
        )
        parts += [(last, head, which) for which, head in heads if which]
    narrow, left = "search(the name, a file or a folder) shows them", _room_of_what_went(of)
    rooms: dict[int, int] = {}
    sizes = [_size_of(rows) for _, _, rows in parts]
    for n, i in enumerate(sorted(range(len(parts)), key=sizes.__getitem__)):  # what one does not need goes to those that need more
        rooms[i] = left // (len(parts) - n)
        left -= min(rooms[i], sizes[i])
    out = [line for i, (last, head, rows) in enumerate(parts) for line in _as_far_as(ix, rows, head, last, rooms[i], narrow)]
    for last, head, rows in imports:
        fits = _size_of(rows) <= left
        out += _as_far_as(ix, rows, head, last, left, narrow) if fits else [head]
        left -= _size_of(rows) if fits else 0
    return "\n".join(out)


def _room_of_what_went(of: int) -> int:
    return max(8_000, _WENT // of)


def _size_of(rows: list[tuple[str, int, str]]) -> int:
    """About how many characters these lines take, each with its place and the function around it."""
    return sum(len(path) + min(len(text.strip()), _PIECE) + 40 for path, _, text in rows)


def _as_far_as(ix: Index, rows: list[tuple[str, int, str]], head: str, name: str, room: int, narrow: str) -> list[str]:
    """The *rows* as far as the *room* goes: as many of each file while there is some left, and the names of the files, as :func:`_spread` has them."""
    size = _size_of(rows)
    begins = {(path, line): _word_at(text, name) for path, line, text in rows}
    most = len(rows) if size <= room else max(1, len(rows) * room // size)  # then as many of each file
    return _spread(ix, rows, head, begins.get, most=most, chars=room, narrow=narrow, name_all=True)


def callers(
    ix: Index,
    symbol: str,
    *,
    of: int = 1,
    told: Mapping[str, Mapping[str, Sequence[tuple[str, int]]]] = MappingProxyType({}),
    had: Collection[tuple[str, str, int]] = frozenset(),
    constants: Collection[str] = frozenset(),
    is_gone: bool = False,
) -> str:
    """Who uses *symbol*, each with its file and the text of each place: who calls it, then every other kind of use, and says which; those that
    only may call it; and the lines that have its name and no link in the graph. *of*: so many names share the room of one answer.
    *told*: by the name of what the change took away, the places that the review has: no graph has a link to it.
    *had*: those of them that used it, and nobody knows whether they still do.
    Where it has none, the lines that have a name which is no symbol get as much room, for they are all there is; and those beside a symbol of that name
    if a thing that has it *is_gone* (:func:`is_taken_away`). Where it has some, the other lines get the small room, but not beside *constants* alone:
    no link leads from some of the uses of one, as from those of what an awaited import gives, and these lines are where they are found."""
    asked = symbol.strip().rstrip("()")
    gone = told.get(_last_of(symbol), {}) if not ix.names.files(asked) else {}
    gone = {sid: at for sid, at in gone.items() if sid == asked or sid.startswith(f"{asked}:") or is_named(sid, asked)} or gone
    room = 0 if gone.keys() - constants else _room_of_what_went(of)
    sid, why = resolve(ix, symbol, apart={at for places in gone.values() for at in places}, room=room)
    if sid is None:
        if "." in asked and (
            fields := {
                key: at
                for key, at in gone.items()
                if key.endswith(f":{NodeKind.FIELD}") and (key == asked or key.startswith(f"{asked}:") or is_named(key, asked))
            }
        ):
            return _of_what_went(ix, fields, (), of, had, constants)
        return "\n\n".join(filter(None, [_of_what_went(ix, gone, (), of, had, constants), why]))
    node = ix.nodes[sid]
    named = _lines_with(ix, node.name)
    uses, may, imports = _uses(ix, sid, named)
    calls = {who for who, at in uses.items() if any(how & _RUNS for how in at.values())}
    rows: list[tuple[str, list[str]]] = []  # who, and what is shown of it
    for who in sorted(uses, key=lambda n: (n not in calls, ix.is_test(ix.nodes.get(n)), ix.file_of(n), n)):
        how = sorted(set().union(*uses[who].values()))
        lines = [row for line in sorted(uses[who]) if line for row in _numbered(ix, ix.file_of(who), line, line)]
        rows.append((who, [where(ix, who) + (f"  {', '.join(how)}" if how != ["calls it"] else ""), *lines]))
    for who in sorted(may, key=lambda n: (ix.file_of(n), n)):
        lines = [row for line in sorted(may[who]) for row in _numbered(ix, ix.file_of(who), line, line)]
        rows.append((who, [f"{where(ix, who)} may call it: nothing says what its value is", *lines]))
    others = len(uses) - len(calls)
    head = (
        f"{where(ix, sid)}: {len(calls)} callers"
        + (f", {others} that use it otherwise" if others else "")
        + (f", {len(may)} that may call it" if may else "")
    )
    first, last = span(node)
    shown = {(ix.file_of(who), line) for found in (uses, may) for who, at in found.items() for line in at} | imports
    more = _of_what_went(ix, gone, shown, of, had, constants)
    shown |= {at for places in gone.values() for at in places}
    unlinked = [
        (p, n, s) for p, n, s in named if (p, n) not in shown and not (p == node.file_path and first <= n <= last) and not _IMPORT.match(s)
    ]
    return "\n".join(
        [head, *_as_many(ix, rows, of), *filter(None, [more]), *_without_a_link(ix, unlinked, node.name, room if is_gone else 0)]
    ) + beside(why)


_KIND = re.compile(rf"(?<=:)([^:]+):(?:{'|'.join(NodeKind)})$")  # at the end of an id


def _last_of(symbol: str) -> str:
    """``total`` of ``cart.total()``, ``shop/cart.py:total``, ``shop/cart.py:total:Function``, ``Cart::total``; ``users$`` is a name of its own."""
    asked = _KIND.sub(r"\1", symbol.strip())
    return re.sub(r"[^\w$]+$", "", re.split(r"::|[.:#/]", asked.rstrip("()"))[-1])


def _uses(
    ix: Index, sid: str, named: list[tuple[str, int, str]]
) -> tuple[Mapping[str, Mapping[int, set[str]]], Mapping[str, set[int]], set[tuple[str, int]]]:
    """Who uses it -> line -> how; who only may call it -> lines; and the lines that import it. An edge without a place, to a base class or
    a type, is at the lines of its user that have the name (*named*: all such lines)."""
    uses: defaultdict[str, defaultdict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    imports: set[tuple[str, int]] = set()
    nowhere: list[tuple[str, str]] = []
    for link in ix.used_by(sid):
        at, how = [place[0] for place in places_of(link.metadata)], USES.get(str(link.type))
        if link.type == EdgeType.IMPORTS:
            imports.update((ix.file_of(link.source_id), line) for line in at)
        elif how and link.source_id != sid:
            for line in at:
                uses[link.source_id][line].add(how)
            if not at:
                nowhere.append((link.source_id, how))
    for who, how in nowhere:
        user = ix.nodes[who]
        first, last = span(user)
        at = [n for path, n, _ in named if path == user.file_path and first <= n <= last and n not in uses[who]]
        for line in at[:1] if how in (USES["EXTENDS"], USES["IMPLEMENTS"]) else at or [0]:
            uses[who][line].add(how)
        if not uses[who]:
            uses[who][first].add(how)
    may: defaultdict[str, set[int]] = defaultdict(set)
    for link in ix.may_call.get(sid, ()):
        at = {place[0] for place in places_of(link.metadata)} - set(uses.get(link.source_id, ()))
        if link.source_id != sid and (at or link.source_id not in uses):
            may[link.source_id] |= at
    return uses, may, imports


_MOST_USERS, _MOST_CHARS = 80, 12_000
_MOST_NAMED = 20  # lines that have a name and no link


def _as_many(ix: Index, rows: list[tuple[str, list[str]]], of: int) -> list[str]:
    """The *rows* that fit; of the rest, how many there are in which file."""
    out: list[str] = []
    for n, (_, lines) in enumerate(rows):
        if n >= _MOST_USERS // of or sum(map(len, out)) + sum(map(len, lines)) > _MOST_CHARS // of:
            left = Counter(ix.file_of(who) for who, _ in rows[n:]).most_common()
            files = ", ".join(f"{path} ({k})" for path, k in left[:20]) + (f" and {len(left) - 20} more files" if left[20:] else "")
            return [*out, f"... {len(rows) - n} more, by file: {files}. search(the name, that file) gives their lines"]
        out += lines
    return out


def _without_a_link(ix: Index, found: list[tuple[str, int, str]], name: str, room: int = 0) -> list[str]:
    """The lines that have the name and are of no edge. *room*: as for :func:`no_symbol`, where another thing of that name is gone."""
    head = f"Its name stands in {len(found)} more lines that the graph has no link for (another thing of that name, or a text)"
    narrow = "search(the name, a file) shows them"
    if room and found:
        return _as_far_as(ix, found, head, name, room, narrow)
    begins = {(path, line): _word_at(text, name) for path, line, text in found}
    return _spread(ix, found, head, begins.get, most=_MOST_NAMED, chars=4_000, narrow=narrow) if found else []


#: A line that brings a name in, or passes it on, and does nothing else with it.
_IMPORT = re.compile(r"\s*(?:(?:from|import|use|pub use)\b|export\s+(?:type\s+)?[{*])")


def _lines_with(ix: Index, name: str) -> list[tuple[str, int, str]]:
    """Each line of this side that has the *name* as a word; tests last."""
    folder, at = ix.snap.where_git_looks
    found = lines_with(folder, at, [name]) if re.fullmatch(r"[\w$-]+", name) else []
    return sorted(found, key=lambda row: (is_test_path(row[0]), row[0], row[1]))


_MOST_MATCHES = 20_000  # lines: of more only the files are told


def search(ix: Index, pattern: str, path: str = "") -> str:
    """Each line of the project that matches a regular expression, with the function around it; code before tests."""
    if not pattern:
        return "Give a pattern: something that stands in the line."
    if path.startswith((":", "/")) or ".." in path.split("/"):
        return f"{path!r} is no folder and no pattern in here."
    try:
        meant = files_meant(path, ix.snap.files)
    except ValueError as exc:
        return str(exc)
    if not meant:
        return f"No file of the project is at {path!r}."
    try:
        named = meant if len(meant) < len(ix.snap.files) else ()
        counts, found = places_matching(*ix.snap.where_git_looks, pattern, named, most=_MOST_MATCHES)
    except (RuntimeError, ValueError) as exc:
        return f"git cannot look for that: {exc}"
    besides = f"\n{_elsewhere(ix, pattern, named)}" if named else ""
    if not counts:
        return f"Nothing matches in {path}.{besides}" if path else "Nothing matches."
    if not found:
        files = [f"{name} ({many})" for name, many in sorted(counts.items(), key=lambda row: (is_test_path(row[0]), -row[1], row[0]))]
        return f"{sum(counts.values())} lines match, in {len(files)} files: too many to show, narrow the pattern: {', '.join(files[:40])}{' ...' if files[40:] else ''}{besides}"
    begins = {(name, line): first for name, line, first, _ in found}
    rows = [(name, line, text) for name, line, _, text in found]
    head = f"{len(rows)} lines match"
    said = _spread(ix, rows, head, begins.get, most=60, chars=8_000, narrow="name a folder, or narrow the pattern")
    return "\n".join(said) + besides


_FEW_FILES = 25  # each is named with its lines; of more the full folders are only counted
_LONELY = 15  # and so many names stand there


def _elsewhere(ix: Index, pattern: str, meant: Collection[str]) -> str:
    """Where in the project a pattern stands besides the files that were *meant*. Whoever looks for a name guesses the folder, and the one place that nobody thinks of
    is in another one."""
    where, known = ix.snap.where_git_looks, set(meant)
    try:
        counts = {name: many for name, many in places_matching(*where, pattern, (), most=0)[0].items() if name not in known}
        found = places_matching(*where, pattern, counts, most=_MOST_MATCHES)[1] if 0 < len(counts) <= _FEW_FILES else []
    except (RuntimeError, ValueError):
        return "In the rest of the project a file has a line that is too much for git: nobody has looked there."
    if not counts:
        return "Nowhere else in the project."
    if not found:
        folders = defaultdict[str, list[str]](list)
        for name in sorted(counts):
            folders[posixpath.dirname(name)].append(name)
        named = [
            one
            for folder, names in sorted(folders.items(), key=lambda row: len(row[1]))
            for one in (names if len(names) < 4 else [f"{folder}/ ({len(names)})"])
        ]
        return f"Also in {len(counts)} files outside of it, the loneliest first: {', '.join(named[:_LONELY])}{' ...' if named[_LONELY:] else ''}"
    lines = defaultdict[str, list[int]](list)
    for name, line, _, _ in found:
        lines[name].append(line)
    rows = sorted(lines.items(), key=lambda row: (is_test_path(row[0]), len(row[1]), row[0]))
    return "Also outside of it: " + ", ".join(
        f"{name}:{','.join(map(str, at[:4]))}{f' and {len(at) - 4} more' if at[4:] else ''}" for name, at in rows
    )


def _spread(
    ix: Index,
    found: list[tuple[str, int, str]],
    head: str,
    begins: Callable[[tuple[str, int]], int | None],
    *,
    most: int,
    chars: int,
    narrow: str,
    name_all: bool = False,
) -> list[str]:
    """Which files the lines stand in and how many in each (the first 40; or, with *name_all*, each by its folder: nobody can ask for a file that
    is not named), then lines of as many files as there is room for, as many of each: of a
    pattern that one file has eighty times a reader needs the other files. Code before tests. *head*: what the lines have in common. *begins*: at
    which character of a line that is, to show it where the line is cut."""
    is_test = {path: is_test_path(path) for path in {row[0] for row in found}}
    by_file: defaultdict[str, list[tuple[int, str]]] = defaultdict(list)
    for path, line, text in sorted(found, key=lambda row: (is_test[row[0]], row[0], row[1])):
        by_file[path].append((line, text))
    counts = [f"{path} ({len(rows)})" for path, rows in by_file.items()]
    named = _by_folder(by_file) if name_all and counts[40:] else f"{', '.join(counts[:40])}{' ...' if counts[40:] else ''}"
    out = [f"{head}, in {len(by_file)} files: {named}"]
    each = most if len(found) <= most else max(1, most // len(by_file))
    size = count = 0
    for path, rows in by_file.items():
        for n, (line, text) in enumerate(rows):
            if n >= each or count >= most or size > chars:
                break
            piece = _piece(text, begins((path, line)) or 0)
            out.append(f"  ({path}:{line})  {piece}{_inside(ix, path, line)}")  # looked up for a line that is shown alone
            size, count = size + len(out[-1]), count + 1
    return [*out, f"... {len(found) - count} more lines in these files: {narrow}"] if count < len(found) else out


_NAMES = 8_000  # characters for the names of files


def _by_folder(by_file: Mapping[str, Sequence[object]]) -> str:
    """Each file with the number of its lines, a folder said once: ``shop/: cart.py (3), pay.py (1); tests/: ...``. Those that have no room are
    counted by the first folder of their path: a search can be asked for that."""
    folders: defaultdict[str, list[str]] = defaultdict(list)
    rest: Counter[str] = Counter()
    size = 0
    for path, rows in by_file.items():
        folder, slash, name = path.rpartition("/")
        said = f"{name} ({len(rows)})"
        size += len(said) + 2 + (0 if folder + slash in folders else len(folder) + 5)
        if size > _NAMES:
            rest[f"{path.partition('/')[0]}/" if slash else "./"] += 1
        else:
            folders[folder + slash].append(said)
    named = [f"{folder or './'}: {', '.join(names)}" for folder, names in folders.items()]
    return "; ".join([*named, *(f"{many} more files in {top}" for top, many in rest.items())])


_PIECE = 240  # characters of a line


def _word_at(line: str, name: str) -> int:
    """Where a name begins in a line, and not where a longer one has it inside."""
    found = _word(name).search(line)
    return found.start() if found else 0


def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")


def _piece(line: str, at: int) -> str:
    """A line without its indentation; of a long one, minified code or data, the part around character *at*, and how much is left out on either side."""
    bare = line.strip()
    if len(bare) <= _PIECE:
        return bare
    first = max(0, min(at - (len(line) - len(line.lstrip())) - _PIECE // 4, len(bare) - _PIECE))
    after = len(bare) - first - _PIECE
    before = f"({first} more characters) … " if first else ""
    return before + bare[first : first + _PIECE] + (f" … ({after} more characters)" if after else "")


def context(ix: Index, symbol: str, include: list[str] | None = None, *, of: int = 1) -> str:
    """The whole code of *symbol*; then a line for each thing around it, nearest first: what it uses (two steps) with how that begins, and who
    uses it (one) with the text of the use; its tests, parents and subclasses. What a reader needs of these it asks for by name: with their code
    in front an answer is four times as long and gives no piece sooner. A file, a place (``path:first-last``) and a name that is no symbol have
    an answer, too. *include* is accepted for the server's signature; everything is shown. *of*: so many names share
    the room of one answer."""
    del include
    asked = symbol.strip()
    called, place = _read_place(ix, asked) or ("", None)
    if place and len(paths := ix.names.files(called)) > 1:
        return capped(paths, f"{len(paths)} files are called {called}; ask again with one of them:", most=40)
    if place and (path := ix.names.file(called)):
        return _place(ix, path, int(place[2] or 0), int(place[3] or place[2] or 0), of)
    if len(asked.split()) > 1 and ix.names.find(asked) == ([], ""):
        return _by_words(ix, asked, of)
    sid, why = resolve(ix, asked)
    return why if sid is None else _of(ix, sid, of) + beside(why)


def _room(of: int) -> int:
    """The tokens for the code of one name of so many."""
    return min(OWN_TOKENS, ROOM_TOKENS // of)


def _of(ix: Index, sid: str, of: int) -> str:
    node = ix.nodes[sid]
    first, last = own_span(node, ix.snap)
    own = _as_far(_numbered(ix, node.file_path, first, last), _room(of))
    end = first + len(own) - 1
    out = [f"{where(ix, sid)}, the code at {node.file_path}:{first}-{end}", *own]
    out += [f'      … {last - end} more lines: ask context("{node.file_path}:{end + 1}-{last}")'] if own and end < last else []
    near = [one for one in walk(ix, {sid}, edges=_AROUND, kinds=DEFINITION_KINDS) if not _is_inside(ix, one.sid, node)]
    around = sorted(near, key=lambda r: (r.hop, r.direction == "caller", _size(ix, r.sid), r.sid))
    most = MOST_AROUND if of == 1 else MOST_AROUND // 3
    if around:
        out += ["", f"AROUND IT, nearest first ({len(around)}); context(name) gives the code of each, callers(name) who uses it:"]
        out += [_line_of(ix, one) for one in around[:most]]
        out += (
            [f'  ... {len(around) - most} more; callers("{node.file_path}:{qual_of(sid)}") has those that use it'] if around[most:] else []
        )
    for label, direction, types in (
        ("subclasses", "in", ("EXTENDS", "IMPLEMENTS")),
        ("parents", "out", ("EXTENDS",)),
        ("tests that call it", "in", ("CALLS",)),
    ):
        ends = [n for n, _ in linked(ix, sid, direction, types) if ix.is_test(ix.nodes.get(n)) == (label == "tests that call it")]
        if ends:
            out += [f"{label} ({len(ends)}):", *(f"  {where(ix, n)}" for n in ends[:5])] + (
                [f"  ... {len(ends) - 5} more"] if ends[5:] else []
            )
    return "\n".join(out)


def _size(ix: Index, sid: str) -> int:
    first, last = span(ix.nodes[sid])
    return last - first


def _is_inside(ix: Index, sid: str, around: Node) -> bool:
    node = ix.nodes[sid]
    return node.file_path == around.file_path and span(around)[0] <= span(node)[0] <= span(around)[1]


def _line_of(ix: Index, one: Reached) -> str:
    """One thing around the symbol, with the line that says most: how a user uses it, how something used begins."""
    node, far = ix.nodes[one.sid], f", through `{qual_of(one.via)}`" if one.hop > 1 else ""
    links = [e for e in ix.used_by(one.via) if e.source_id == one.sid and str(e.type) in USES]
    at = [place[0] for e in links for place in places_of(e.metadata)][:2] if one.direction == "caller" else []
    at = at or [node.start_line or 0]  # a base class and a type have no place: how the user begins names them
    said = "  //  ".join(
        filter(None, (ix.snap.lines(node.file_path)[n - 1].strip()[:140] for n in at if 0 < n <= len(ix.snap.lines(node.file_path))))
    )
    kind = "used by" if one.direction == "caller" else "uses"
    others = f", {n} others use it" if one.direction == "callee" and (n := len(users(ix, one.sid) - {one.via})) else ""
    return f"  {kind} {where(ix, one.sid)}{far}{others}: {said}"


def users(ix: Index, sid: str) -> set[str]:
    """Who uses it, tests apart."""
    found = {e.source_id for e in ix.used_by(sid) if str(e.type) in USES} - {sid}
    return {n for n in found if not ix.is_test(ix.nodes.get(n))}


def _by_words(ix: Index, said: str, of: int) -> str:
    """The functions and classes whose name and file have most of the words, the rare words first, and the code of the first."""
    asked = [word for word in words(said) if len(word) > 2]

    @cache
    def like(other: str) -> frozenset[str]:
        return frozenset(word for word in asked if _is_like(word, other))

    @cache  # the symbols of one file share its path, and a project says the same words again and again
    def asked_in(text: str) -> frozenset[str]:
        return frozenset().union(*map(like, words(text)))

    has = {n.id: (asked_in(qual_of(n.id)), asked_in(n.file_path)) for n in ix.symbols.values() if not ix.is_test(n)}
    common = Counter(word for name, path in has.values() for word in asked if word in name or word in path)
    score = {
        sid: sum((2 if word in name else 1) * math.log(1 + len(has) / common[word]) for word in asked if word in name or word in path)
        for sid, (name, path) in has.items()
        if name or path
    }
    best = sorted(score, key=lambda sid: (-score[sid], sid))[:8]
    if not best:
        return f"No function or class has a word of `{said}` in its name or path."
    named = "\n".join(f"  {where(ix, sid)}" for sid in best)
    return f"The names nearest to `{said}`; ask context for another one by its id:\n{named}\n\nThe first of them:\n{_of(ix, best[0], of)}"


def _is_like(word: str, other: str) -> bool:
    """``event`` is like ``events``: one begins with the other, four letters at least."""
    return word == other or (min(len(word), len(other)) >= 4 and (word.startswith(other) or other.startswith(word)))


def _place(ix: Index, path: str, first: int, last: int, of: int) -> str:
    """The lines of a file, with where that is defined which they use; or without any what is in it."""
    if not first:
        rows = [
            f"  {n.name} ({n.kind})  ({path}:{n.start_line}-{n.end_line})"
            for n in sorted(ix.by_file.get(path, []), key=lambda n: n.start_line or 0)
        ]
        return capped(rows, f"{path}, {len(ix.snap.lines(path))} lines, holds:", most=120, chars=8_000)
    begins, ends, node = _continuing(ix, path, last)
    rows = _as_far(_numbered(ix, path, first, max(last, ends)), _room(of))  # to its end, where there is room: what decides can stand there
    if not rows:
        return f"{path} has {len(ix.snap.lines(path))} lines."
    end = first + len(rows) - 1
    whole = f", of {qual_of(node.id)}, lines {begins}-{ends} in all" if node is not None else ""
    last = min(max(last, ends), len(ix.snap.lines(path)))
    more = f'\n      … ask context("{path}:{end + 1}-{last}")' if end < last else ""
    out = "\n".join([f"The lines at {path}:{first}-{end}{whole}", *rows]) + more
    most = MOST_AROUND if of == 1 else MOST_AROUND // 3
    used = _definitions(ix, path, first, end, most)
    return f"{out}\n\n{used}" if used else out


def _continuing(ix: Index, path: str, last: int) -> tuple[int, int, Node | None]:
    """The innermost function that goes on past the last requested line."""
    last = min(last, len(ix.snap.lines(path)))
    spans = ((*own_span(node, ix.snap), node) for node in ix.by_file.get(path, ()) if node.kind in RUN and node.start_line)
    return min((one for one in spans if one[0] <= last < one[1]), key=lambda one: one[1] - one[0], default=(0, 0, None))


def _definitions(ix: Index, path: str, first: int, last: int, most: int) -> str:
    used = _used_on(ix, path, first, last)
    return capped(used, "WHERE WHAT THEY USE IS DEFINED, by the graph:", most=most) if used else ""


def _used_on(ix: Index, path: str, first: int, last: int) -> list[str]:
    """What of the project these lines use that is defined elsewhere: by file, its name with the line that defines it and the first one here that uses it."""
    at: dict[str, int] = {}
    for node in ix.by_file.get(path, ()):
        for link in ix.outgoing.get(node.id, ()) if span(node)[0] <= last and first <= span(node)[1] else ():
            there = ix.nodes.get(link.target_id)
            if str(link.type) not in USES or there is None or not there.start_line:
                continue
            if there.file_path == path and first <= there.start_line <= last:
                continue
            for line in (place[0] for place in places_of(link.metadata) if first <= place[0] <= last):
                at[there.id] = min(line, at.get(there.id, line))
    files: defaultdict[str, list[str]] = defaultdict(list)
    for sid, line in sorted(at.items(), key=lambda row: (row[1], row[0])):
        files[ix.nodes[sid].file_path].append(f"{qual_of(sid)} :{ix.nodes[sid].start_line} (line {line})")
    return [f"  {name}  {', '.join(rows)}" for name, rows in files.items()]


def _as_far(rows: list[str], tokens: int) -> list[str]:
    """As many of the first *rows* as fit; all of them, where the rest is short."""
    used, fit = 0, 0
    for n, row in enumerate(rows):
        used += estimate_tokens(row + "\n")
        fit = n if n and used > tokens and not fit else fit
        if fit and used > tokens * 5 // 4:
            return rows[:fit]
    return rows
