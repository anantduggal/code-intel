"""Globs over the paths of a repository, as picomatch reads them: the matcher of Storybook, Vite and most tools of JavaScript."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator


def literal(text: str) -> str:
    """The glob that means just this text: a folder may be called ``(shop)`` or ``[id]``."""
    return re.sub(r"[*?\[({]", lambda found: f"[{found[0]}]", text)


def fixed_start(glob: str) -> str:
    """What every path that a glob means begins with."""
    return re.split(r"[*?\[({]|[@+!]\(", glob, maxsplit=1)[0]


class Glob:
    """A glob: ``*``, ``**``, ``?``, ``[ab]``, ``{a,b}`` and ``@(a|b)`` with its relatives.

    All ways to match go through a path together, so a glob costs the same per character whatever it repeats."""

    def __init__(self, glob: str) -> None:
        # A step is a test that takes one character, or the steps to go on with.
        self._steps: list[Callable[[str], bool] | list[int]] = []
        self._next: dict[tuple[frozenset[int], str], frozenset[int]] = {}
        groups: list[tuple[str, list[int], list[list[int]]]] = []  # kind, the choices at its start, the ends of the choices
        i = 0
        while i < len(glob):
            char = glob[i]
            opens = char in "@?*+!" and glob.startswith("(", i + 1)
            if glob.startswith("**/", i):
                start = self._choice()
                self._repeat(lambda c: True)
                self._steps.append("/".__eq__)
                start.append(len(self._steps))
                i += 3
            elif glob.startswith("**", i) and not glob.startswith("(", i + 2):
                self._repeat(lambda c: True)
                i += 2
            elif opens or char in "({":
                start = self._choice()
                groups.append((char if opens else "@", start, []))
                if opens and char == "!":  # it matches anything: too wide keeps a symbol, too narrow would call it unused
                    self._repeat(lambda c: True)
                    self._other_choice(groups[-1])
                i += 2 if opens else 1
            elif char in ")}" and groups:
                self._close(groups.pop())
                i += 1
            elif char in "|," and groups:
                self._other_choice(groups[-1])
                i += 1
            elif char == "[" and (end := glob.find("]", i + (3 if glob[i + 1 : i + 2] in ("!", "^") else 2))) > 0:
                self._steps.append(_one_of(glob[i + 1 : end]))
                i = end + 1
            else:
                if char == "*":
                    self._repeat("/".__ne__)
                else:
                    self._steps.append("/".__ne__ if char == "?" else char.__eq__)
                i += 1
        while groups:
            self._close(groups.pop())
        self._start = self._reach([0])

    def matches(self, path: str) -> bool:
        at = self._start
        for char in path:
            if (at, char) not in self._next:
                tests = ((i, self._steps[i]) for i in at if i < len(self._steps))
                self._next[at, char] = self._reach([i + 1 for i, test in tests if callable(test) and test(char)])
            at = self._next[at, char]
            if not at:
                return False
        return len(self._steps) in at

    def _choice(self) -> list[int]:
        """A step that goes on with the one after it, and with those added later."""
        choice = [len(self._steps) + 1]
        self._steps.append(choice)
        return choice

    def _repeat(self, test: Callable[[str], bool]) -> None:
        start = len(self._steps)
        self._choice().append(start + 3)
        self._steps += [test, [start]]

    def _other_choice(self, group: tuple[str, list[int], list[list[int]]]) -> None:
        _, start, ends = group
        ends.append([])
        self._steps.append(ends[-1])
        start.append(len(self._steps))

    def _close(self, group: tuple[str, list[int], list[list[int]]]) -> None:
        kind, start, ends = group
        for end in ends:
            end.append(len(self._steps))
        if kind in "*+":  # the first choice stands right after the start
            self._choice().append(start[0] - 1)
        if kind in "*?":
            start.append(len(self._steps))

    def _reach(self, steps: list[int]) -> frozenset[int]:
        """The steps that can come next, choices followed."""
        found: set[int] = set()
        while steps:
            i = steps.pop()
            if i not in found:
                found.add(i)
                step = self._steps[i] if i < len(self._steps) else None
                if isinstance(step, list):
                    steps += step
        return frozenset(found)


class Paths:
    """The paths of a project's files in order: what a text means is asked of those alone that begin as it does."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._ordered = sorted(paths)

    def beginning_with(self, start: str) -> list[str]:
        first = bisect_left(self._ordered, start)
        return self._ordered[first : bisect_right(self._ordered, start, lo=first, key=lambda path: path[: len(start)])]

    def matching(self, globs: Iterable[str]) -> Iterator[str]:
        """Those that the globs mean, one glob after the other."""
        for glob in globs:
            if near := self.beginning_with(fixed_start(glob)):
                test = Glob(glob)
                # Before the first group or character class a literal after a star is required
                # even when the prefix covers the whole tree, as in **/*.spec.{js,ts}.
                piece = re.match(r"[^{(\[]*\*([\w.-]+)", glob)
                required = piece[1] if piece else ""
                yield from (path for path in near if required in path and test.matches(path))


def _one_of(body: str) -> Callable[[str], bool]:
    """``[a-c_]`` or ``[!a-c_]``, without the brackets."""
    negated = body[0] in "!^"
    ranges = re.findall(r"(.)-(.)|(.)", body[negated:], re.DOTALL)
    return lambda char: char != "/" and negated != any(low <= char <= high if low else char == one for low, high, one in ranges)
