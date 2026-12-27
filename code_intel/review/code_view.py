"""Which lines of the files stand in the text of a change, and how a set of lines is said in few words."""

from __future__ import annotations

import re
from collections import defaultdict

from code_intel.review.linemap import named

_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(?P<first>\d+)(?:,(?P<many>\d+))? @@")
_SIDES = re.compile(r"@@ -(?P<old>\d+)(?:,\d+)? \+(?P<new>\d+)(?:,\d+)? @@")


def in_the_change(text: str) -> defaultdict[str, set[int]]:
    """The lines of the new files that stand in the *text* of a change, those around the changed ones, too."""
    lines: defaultdict[str, set[int]] = defaultdict(set)
    path, at, left = "", 0, 0
    for row in text.split("\n"):
        if left > 0:  # in a hunk: what is removed is no line of the new file
            if row[:1] in ("+", " ", ""):
                lines[path].add(at)
                at, left = at + 1, left - 1
        elif row.startswith("diff --git "):
            path = named(row.removeprefix("diff --git "))[1] or ""
        elif hunk := _HUNK.match(row):
            at, left = int(hunk["first"]), int(hunk["many"] or 1)
    return lines


def changed_in(text: str) -> tuple[set[int], set[int]]:
    """The lines that the *text* of one file's change adds, as the new file counts them, and those that it takes away, as the old one does."""
    added, removed, old, new = set[int](), set[int](), 0, 0
    for row in text.split("\n"):
        if said := _SIDES.match(row):
            old, new = int(said["old"]), int(said["new"])
        elif old or new:
            if row[:1] == "+":
                added.add(new)
            elif row[:1] == "-":
                removed.add(old)
            old, new = old + (row[:1] in ("-", " ")), new + (row[:1] in ("+", " "))
    return added, removed


def ranges(lines: list[int]) -> str:
    out: list[list[int]] = []
    for n in lines:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(f"{a}-{b}" if b > a else str(a) for a, b in out[:12]) + (" ..." if out[12:] else "")
