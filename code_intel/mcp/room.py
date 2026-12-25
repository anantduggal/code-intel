"""How much an answer holds: what has no room in it is named by file and line, and what has none there either is counted."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from code_intel.mcp.formatting import counted

#: Characters of an answer for what it shows, and for the rest of that by file and line alone. The clients of agents cut a longer
#: answer, and then nobody knows what is missing.
ROOM, ROOM_BY_LINE = 24_000, 12_000

Place = tuple[str, int]  # a file and a line


@dataclass
class Room:
    """What is left of an answer: for what it shows, and for places by file and line alone."""

    left: int = field(default_factory=lambda: ROOM)
    by_line: int = field(default_factory=lambda: ROOM_BY_LINE)
    is_out: bool = False  # something had no room with its code

    def show(self, blocks: Iterable[tuple[str, list[Place]]], command: str) -> list[str]:
        """The blocks for which there is room, and the places of the others by file and line; ``command`` has them, too."""
        shown: list[str] = []
        rest: list[list[Place]] = []
        for block, places in blocks:
            if rest or len(block) >= self.left:
                rest.append(places)
            else:
                self.left -= len(block) + 1
                shown.append(block)
        if rest:
            self.is_out = True
            shown.append(f"{len(rest)} more, by file and line: {self.by_file((place for places in rest for place in places), command)}")
        return shown

    def by_file(self, places: Iterable[Place], command: str) -> str:
        """The places without their code: ``use.py: 3, 18; page.tsx: 4``. What has no room is counted, with the command that has it."""
        files: dict[str, set[int]] = {}
        for path, line in places:
            files.setdefault(path, set()).add(line)
        shown = []
        while files:
            path = next(iter(files))
            one = f"{path}: {', '.join(map(str, sorted(files[path])))}"
            if len(one) + 2 > self.by_line:
                break
            self.by_line -= len(one) + 2
            shown.append(one)
            del files[path]
        if files:
            left = sum(map(len, files.values()))
            where = f"{counted(left, 'more line')} in {counted(len(files), 'file')}"
            shown.append(f"{'and ' if shown else ''}{where} (`code-intel {command} --json` has them all)")
        return "; ".join(shown)
