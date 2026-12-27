"""Where the second half of a review has not looked. That nothing breaks outside of a pull request can be said only when this is nowhere: each place
that relies on what the change alters stood before the model with its code, in the question or in an answer. The program counts that; the model is not
asked."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from code_intel.review.ways import Place

BREAKS = "not fitting what is changed"
RELIES = "relying on what is changed"
READS = "reading what the changed lines set"
OVERRIDES = "overriding what is changed"
CALLED = "called in another way now"
SAYS = "saying a name or a text that the change takes away"
SHAPE = "of the same shape as a class that got something new"
FOUND = "found by a search of the model"

#: A line of code with its number, but none that is cut (code_of._numbered): what decides can stand in what is left out.
_ROW = re.compile(r"\s*(\d+) \| (?!.* … \d+ more characters of this line\b)")
_CUT = re.compile(r"\s*\d+ \| ")
#: ``(path:line)``, ``(path:first-last)`` or ``at path:first-last``, from each bracket on: a path can have brackets, too.
_AT = re.compile(r"(?=(?:\(|\bat )(?P<path>.+?):\d+(?:-\d+)?(?P<end>\)|$))")
_BESIDE = re.compile(r"\s*\((?P<path>.+?):(?P<line>\d+)\)  \S")


def seen_in(place: Place, seen: Mapping[str, set[int]]) -> bool:
    """Whether each of its lines was seen; where it has none, any line of the file will do."""
    there = seen.get(place.path, set())
    return set(place.lines) <= there if place.lines else bool(there)


def opened(text: str, files: Collection[str], seen: defaultdict[str, set[int]] | None = None) -> defaultdict[str, set[int]]:
    """The lines whose code stands in *text*, by file, added to *seen*: with their number, below the place that they belong to or beside it. A
    place that is only named is not among them."""
    seen, path = defaultdict(set) if seen is None else seen, ""
    for line in text.split("\n"):
        if row := _ROW.match(line):
            if path:
                seen[path].add(int(row[1]))
            continue
        if _CUT.match(line):
            continue
        if line.startswith("    > "):  # why the line below stands there (code_view.NOTE)
            continue
        if (
            (alone := _BESIDE.match(line)) and alone["path"] in files and "more characters)" not in line
        ):  # what decides can stand in what is cut
            seen[alone["path"]].add(int(alone["line"]))
        at = [m for m in _AT.finditer(line) if m["path"] in files]
        if at:
            path = at[-1]["path"]
            if row := _ROW.match(line[at[-1].end("end") :]):
                seen[path].add(int(row[1]))
        elif line.startswith("### ") and line[4:] in files:
            path = line[4:]
        elif line.strip() and not line.startswith("..."):  # what is left out of a function
            path = ""
    return seen


def not_opened(places: Iterable[Place], seen: Mapping[str, set[int]]) -> list[str]:
    """Half a sentence for each kind of place that relies on the change and was not seen."""
    left: defaultdict[str, set[str]] = defaultdict(set)
    for place in places:
        if place.relies and not seen_in(place, seen):
            left[place.relies].add(f"{place.path}:{min(place.lines)}" if place.lines else place.path)
    return [
        f"{len(at)} place{'s' if len(at) > 1 else ''} {why} {'were' if len(at) > 1 else 'was'} not opened"
        f"{', such as ' if len(at) > 3 else ': '}{', '.join(sorted(at)[:3])}"
        for why, at in left.items()
    ]
