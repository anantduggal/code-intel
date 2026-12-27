"""What is other now for whoever relies on the change, and everybody in the project who may.

The model says the first: a route that answers in another way, a setting without its default, a field that means something else. No graph knows
that. code-intel finds the second: each line of the project that has the words by which somebody relies on it, in any spelling, in every file that git
has, a template or a settings file, too. What the graph has a link for the reader gets by ``callers``; here stand the others, that no tool would name: a route in a
template, a table in a query, a name in a list. Each comes with the code around it. Together they are leads, and a lead has to be answered."""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.review.checks import is_test_path, span
from code_intel.review.code_of import _IMPORT, _inside, _numbered, _piece, _uses
from code_intel.review.graph_tools import MAX_PLACE_LINES
from code_intel.review.start import Lead
from code_intel.review.ways.links import one_line
from code_intel.review.ways.meant import COMMENT
from code_intel.review.ways.relying import NO_SETTINGS
from code_intel.review.word_search import lines_matching, lines_spelled, spelled

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index

_WORDS = 6  # that lead to one of them
_PLACES = 40  # of one, that are shown and answered for; how many more there are is said
_LEAST = (
    300  # characters for a place: its line and a few around it. A line alone was waved through where the one below it says that it breaks
)
_NUMBER = 9  # characters before each line of code
ROOM = 24_000  # characters for the places of all of them, however often the model hands in; what one does not need another one gets
_SHORTEST = 3  # characters of a word: a shorter one stands everywhere


class _Said(NamedTuple):
    path: str
    line: int
    text: str
    word: str  # the rarest one in this line
    far: bool  # it stands in a comment, in what is no code, or where something is brought in: it comes last, and as this line alone


def _is_name(word: str) -> bool:
    return word.replace("_", "").replace("-", "").isalnum() and bool(spelled(word))


def _lines(ctx: Context, word: str) -> list[tuple[str, int, str]]:
    """Each line that has this word: a name in whatever way it is joined and in capitals or not, any other text letter by letter, capitals apart."""
    folder, head = ctx.hix.snap.where_git_looks
    return lines_spelled(folder, head, [word]) if _is_name(word) else lines_matching(folder, head, ["-i", "-F", "-e", word])


class _Found(NamedTuple):
    places: list[_Said]  # what nothing links to it
    linked: int = 0  # lines of the others: uses that the graph knows
    tests: int = 0


def _linked(ix: Index, word: str, found: list[tuple[str, int, str]]) -> set[tuple[str, int]]:
    """Those of the lines with a name where the graph knows who is meant: it is defined there, used, or brought in."""
    out = set[tuple[str, int]]()
    if not _is_name(word):
        return out
    same, by_file, names = spelled(word), defaultdict[str, list[int]](list), set[str]()
    for path, line, text in found:
        by_file[path].append(line)
        names |= {name for name in re.findall(r"\w+", text) if spelled(name) == same}
    for node in [node for name in names for node in ix.by_name.get(name, ())]:
        out |= {(node.file_path, line) for line in [line for line in by_file[node.file_path] if line >= (node.start_line or 1)][:1]}
        uses, may, imports = _uses(ix, node.id, found)
        out |= {(ix.file_of(who), line) for by in (uses, may) for who, lines in by.items() for line in lines} | imports
    return out


def places(ctx: Context, words: Sequence[str]) -> _Found:
    """Who has one of the *words*, outside of the lines that the change writes and of tests, and has no link in the graph. A comment and what is no code after
    the others; then by the rarest word, for that one says most; and of each file one line before the second of any, so that no file with eighty of them hides
    the others."""
    found = {word: _lines(ctx, word) for word in dict.fromkeys(words)}
    rare = {word: n for n, word in enumerate(sorted(found, key=lambda word: len(found[word])))}
    at: dict[tuple[str, int], _Said] = {}
    known, tests = set[tuple[str, int]](), set[tuple[str, int]]()
    for word in rare:  # the rarest first: it names the line
        linked = _linked(ctx.hix, word, found[word])
        for path, line, text in found[word]:
            if line in ctx.added_by_file.get(path, ()):
                continue
            if is_test_path(path):
                tests.add((path, line))
            elif (path, line) in linked:
                known.add((path, line))
            else:
                far = bool(NO_SETTINGS.search(path) or _IMPORT.match(text)) or not COMMENT.sub("", text).strip()
                at.setdefault((path, line), _Said(path, line, text, word, far))
    nth = Counter[tuple[str, str]]()
    ranked = []
    for one in sorted(at.values(), key=lambda one: (rare[one.word], one.path, one.line)):
        nth[one.word, one.path] += 1
        ranked.append(((one.far, rare[one.word], nth[one.word, one.path], one.path, one.line), one))
    return _Found([one for _, one in sorted(ranked)], len(known - at.keys()), len(tests))


def _around(ix: Index, one: _Said, chars: int, had: set[tuple[str, int]]) -> str:
    """The lines around it, as many to either side as *chars* has room for, of the function that it stands in, or of the file; none that stands there already."""
    lines = ix.snap.lines(one.path)
    spans = [span(n) for n in ix.by_file.get(one.path, []) if span(n)[0] <= one.line <= span(n)[1]]
    low, high = min(spans, key=lambda s: s[1] - s[0], default=(1, len(lines)))
    low, high = max(low, one.line - MAX_PLACE_LINES // 2), min(high, len(lines), one.line + MAX_PLACE_LINES // 2)
    first = last = one.line
    left = chars - (len(lines[one.line - 1]) if one.line <= len(lines) else chars)
    for line in sorted(range(low, high + 1), key=lambda line: (abs(line - one.line), line)):  # outwards, to both sides by turns
        if line == first - 1 or line == last + 1:
            left -= len(lines[line - 1]) + _NUMBER
            if left < 0 or (one.path, line) in had:
                break
            first, last = min(first, line), max(last, line)
    had |= {(one.path, line) for line in range(first, last + 1)}
    return "\n".join(_numbered(ix, one.path, first, last)) if last > first else ""


def _shown(ctx: Context, found: Sequence[_Said], chars: int) -> tuple[list[_Said], list[str], int]:
    """As many of them as fit, each with its line, the function around it and some of its code; and how many characters that takes. What one does not need the
    next ones get."""
    here = list(found[: max(min(chars // _LEAST, _PLACES), 1)])
    rows = [
        f"  {n}. ({one.path}:{one.line})  {_piece(one.text, max(one.text.lower().find(one.word.lower()), 0))}{_inside(ctx.hix, one.path, one.line)}"
        for n, one in enumerate(here, 1)
    ]
    size, had = sum(len(row) + 1 for row in rows), set[tuple[str, int]]()
    near = [k for k, one in enumerate(here) if not one.far]
    for n, k in enumerate(near):
        one = here[k]
        if (one.path, one.line) not in had and (around := _around(ctx.hix, one, (chars - size) // (len(near) - n), had)):
            rows[k] += f"\n{around}"
            size += len(around) + 1
    return here, rows, size


def take(ctx: Context, said: object, first: int, room: int = ROOM) -> tuple[str, list[Lead]]:
    """What the model handed in, as an answer with every place that may rely on it, and as leads. *first*: the number of the first one. *room*: the characters
    that are left for places."""
    rows = [row for row in said if isinstance(row, dict) and row.get("now")] if isinstance(said, list) else []
    if not rows:
        return 'Nothing was handed in: each thing needs "now" and "words".', []
    out, leads, asked = list[str](), list[Lead](), []
    for row in rows:
        given = row.get("words")
        given = given if isinstance(given, list) else [given or "", *str(given or "").split(",")]  # one text can have all of them
        words = [word for one in given if len(word := str(one).strip()) >= _SHORTEST][:_WORDS]
        now, found = one_line(str(row["now"]), 240), places(ctx, words)
        if found.places:
            asked.append((row, now, words, found))
            continue
        why = f"Nobody else in the project says {_named(words)}. Is it said in another way somewhere? Then hand it in with those words."
        if found.linked or found.tests:
            why = f"Nobody says {_named(words)} without a link.{_others(found)}"
        out.append(
            f"- {now}\n  {why if words else 'No words, so nobody was looked for: hand it in with those that stand where somebody relies on it.'}"
        )
    left = room
    for n, (row, now, words, found) in enumerate(
        sorted(asked, key=lambda one: len(one[3].places))
    ):  # the short ones leave their room to the long
        here, lines, size = _shown(ctx, found.places, left // (len(asked) - n))
        left -= size
        before = one_line(str(row.get("before") or "it was not there"), 240)
        what = f"BEFORE: {before} NOW: {now}"
        leads.append(Lead(what, [(one.path, one.line) for one in here], asks=what, each=True, more=len(found.places) - len(here)))
        more = f"\n  ... and {leads[-1].more} more: search(..) shows them, or narrower words" if leads[-1].more else ""
        head = f"LEAD {first + n}. {now}\n  {len(found.places)} lines say {_named(words)} and have no link in the graph.{_others(found)}\n"
        out.append(head + "\n".join(lines) + more)
    if leads:
        numbers = f"{first}" if len(leads) == 1 else f"{first} to {first + len(leads) - 1}"
        out.append(
            f'Answer {numbers} in "leads", each for ALL of its places, by their numbers: "breaks" has those that do not hold any more, "fine" the others, in '
            "groups with one reason each: what the code there does with it. Each was right before the change: read it as its author would, and open more of the code "
            "where these lines do not settle it."
        )
    return "\n\n".join(out), leads


def _others(found: _Found) -> str:
    known = f" {found.linked} more lines are uses that the graph knows: callers(name) gives them." if found.linked else ""
    return known + (f" {found.tests} are in tests." if found.tests else "")


def _named(words: Sequence[str]) -> str:
    return ", ".join(f"`{word}`" for word in words)


def verdicts(row: dict[str, Any], lead: Lead) -> dict[tuple[str, int], bool]:
    """What an answer says of each place of such a *lead*: whether it breaks. One that it does not name is not there and stays open, and without a reason it
    says nothing. A line that the lead does not have was shown to nobody under it: what breaks there is an issue of its own."""
    said = dict[tuple[str, int], bool]()
    for group in row["fine"] if isinstance(row.get("fine"), list) else []:
        if isinstance(group, dict) and str(group.get("why") or "").strip():
            said |= dict.fromkeys(_meant(group.get("places"), lead), False)
    return said | dict.fromkeys(_meant(row.get("breaks"), lead) if str(row.get("why") or "").strip() else [], True)


def _meant(said: object, lead: Lead) -> list[tuple[str, int]]:
    """The places that an answer names by their numbers (``3``, ``"4-9"``, ``"1, 2"``) or as ``file:line``."""
    here = list[tuple[str, int]]()
    for one in said if isinstance(said, list) else [said]:
        for part in str(one if one is not None else "").split(","):
            if span := re.fullmatch(r"\s*(\d{1,4})(?:\s*-\s*(\d{1,4}))?\s*", part):
                here += lead.places[max(int(span[1]), 1) - 1 : int(span[2] or span[1])]
            elif at := re.fullmatch(r"[\s`(]*(.+?):(\d{1,9})(?!\d).*", part, re.DOTALL):
                here += [place for place in [(posixpath.normpath(at[1]), int(at[2]))] if place in lead.places]
    return here
