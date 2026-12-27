"""Which lines of the project stand with their code in a text that a model gets."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection

_ROW = re.compile(r"\s*(\d+) \| (?!.* … \d+ more characters of this line\b)")
_CUT = re.compile(r"\s*\d+ \| ")
#: ``(path:line)``, ``(path:first-last)`` or ``at path:first-last``, from each bracket on: a path can have brackets, too.
_AT = re.compile(r"(?=(?:\(|\bat )(?P<path>.+?):\d+(?:-\d+)?(?P<end>\)|$))")
_BESIDE = re.compile(r"\s*\((?P<path>.+?):(?P<line>\d+)\)  \S")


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
