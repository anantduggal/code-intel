"""Code of many places in little room: by file, each line once and with its number, what matters most first. What stands before the reader already,
in the text of the change, is not shown again; what had no room is kept, so that it can be named."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from code_intel.advanced.budget import estimate_tokens
from code_intel.review.checks import own_span, qual_of
from code_intel.review.cited import RUN
from code_intel.review.code_of import _numbered
from code_intel.review.linemap import named

if TYPE_CHECKING:
    from code_intel.review.checks import Index

_OFTEN = 3  # places with the same question: it is asked once, above them all
NOTE = "    > "  # begins a line that says why the code below it stands there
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


@dataclass
class View:
    ix: Index
    there: Mapping[str, set[int]]  # what the reader has already
    shown: defaultdict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    notes: dict[tuple[str, int], list[str]] = field(default_factory=dict)  # (path, line) -> what a place may take for granted
    marks: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # each question whose code is shown -> its places
    numbers: dict[str, int] = field(default_factory=dict)  # a question -> its number in the list that stands in front
    _wanted: list[tuple[tuple[int, ...], str, tuple[int, ...]]] = field(default_factory=list)

    def want(self, rank: tuple[int, ...], path: str, lines: Iterable[int]) -> None:
        """Ask for these lines of a file, the lower *rank* first."""
        there = len(self.ix.snap.lines(path))
        if wanted := tuple(sorted({n for n in lines if 0 < n <= there})):
            self._wanted.append((rank, path, wanted))

    def note(self, path: str, line: int, said: str) -> None:
        """One line above that line, if it is shown: why it is there, and what is to be asked of it."""
        said = " ".join(said.split())  # it can have a text of the project in it
        if said not in (there := self.notes.setdefault((path, line), [])) and len(there) < 3:
            there.append(said)

    def _said(self, path: str, line: int) -> list[str]:
        """What is to be asked of a line; of a lead, which stands in a list in front of everything, its number."""
        questions, said = self.questions, self.notes.get((path, line), ())
        numbers = sorted({self.numbers[one] for one in said if one in self.numbers})
        return [f"{NOTE}lead {', '.join(map(str, numbers))}"] * bool(numbers) + [
            f"{NOTE}{questions.get(one, one)}" for one in said if one not in self.numbers
        ]

    @property
    def questions(self) -> dict[str, str]:
        """What is asked at several of the shown places, and is no lead -> its number, which stands there for it."""
        several = (said for said, at in self.marks.items() if len(at) >= _OFTEN and said not in self.numbers)
        return {said: f"Q{n}" for n, said in enumerate(several, 1)}

    def _goes_on(self, path: str, lines: set[int]) -> dict[int, str]:
        """The last shown line of each function that is not here to its end -> what of it is: nobody is to take a part for the whole."""
        text, have, out = self.ix.snap.lines(path), lines | self.there.get(path, set()), dict[int, str]()
        for node in self.ix.by_file.get(path, []):
            first, last = own_span(node, self.ix.snap) if node.kind in RUN and node.start_line else (0, 0)
            if not (here := [n for n in lines if first <= n <= last]) or not first:
                continue
            if any(n not in have and text[n - 1].strip() for n in range(first, last + 1)):
                shown = ranges(sorted(n for n in have if first <= n <= last))
                out[max(here)] = f"... [{qual_of(node.id)}: lines {shown} of {first}-{last}]"
        return out

    def fill(self, tokens: int) -> None:
        """Take what was asked for as long as there is room; of what does not fit nothing is shown, and something smaller may fit. A question takes its
        room once, however many places it is asked at."""
        asked = set[str]()
        for _, path, lines in sorted(self._wanted):
            new = [n for n in lines if n not in self.shown.get(path, ()) and n not in self.there.get(path, ())]
            notes = [said for n in new for said in self.notes.get((path, n), ())]
            rows = [row for n in new for row in _numbered(self.ix, path, n, n)]
            first = [said for said in dict.fromkeys(notes) if said not in asked]
            cost = (
                estimate_tokens("\n".join([*rows, *first])) + 5 * len(notes) + (0 if path in self.shown else 24 + estimate_tokens(path))
            )  # and what stands where a function goes on
            if new and cost <= tokens:
                tokens -= cost
                self.shown[path].update(new)
                asked.update(notes)
        for _, path, lines in sorted(self._wanted):
            for n in (n for n in lines if n in self.shown.get(path, ())):
                for said in self.notes.get((path, n), ()):
                    if (path, n) not in (places := self.marks.setdefault(said, [])):
                        places.append((path, n))

    def text(self) -> str:
        """By file, in the order in which they came in; ``...`` where lines are left out, and where they stand in the change."""
        out = []
        for path, lines in self.shown.items():
            rows, before, goes_on = [f"### {path}"], None, self._goes_on(path, lines)
            for n in sorted(lines):
                rows += ["..."] if before is not None and n > before + 1 and before not in goes_on else []
                rows += [*self._said(path, n), *_numbered(self.ix, path, n, n), *([goes_on[n]] if n in goes_on else [])]
                before = n
            out.append("\n".join(rows))
        return "\n\n".join(out)


def ranges(lines: list[int]) -> str:
    out: list[list[int]] = []
    for n in lines:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(f"{a}-{b}" if b > a else str(a) for a, b in out[:12]) + (" ..." if out[12:] else "")
