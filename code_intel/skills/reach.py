"""In which lines of code the language lets a name be a symbol: what stands elsewhere is another one of the name.

A line is ruled out by where the symbol is defined, never by what seems to give the name another meaning near the line: a use that is hidden
costs more than a line that is read for nothing. A string is never ruled out: a table, another language and a debugger find a symbol by one."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from code_intel.skills.grammar import Home, home_of

if TYPE_CHECKING:
    from code_intel.skills.sites import Target


@dataclass(frozen=True)
class Reach:
    """Of one symbol: everywhere, or only here."""

    target: Target
    home: Home | None = None  # the function in which it is defined and only called, once its file was read

    @property
    def is_no_module(self) -> bool:
        """So no path of an import names it."""
        kind, path = self.target.kind, self.target.file_path
        return kind in ("Function", "Method", "Component") or (kind == "Class" and not path.endswith(".rs"))

    def read_in(self, source: bytes) -> Reach:
        """The same, with what the file says that defines it."""
        one = self.target
        if not one.id.endswith(f".{one.name}:Function") or not one.start_line or not one.end_line:  # as the graph calls one in another
            return self
        return replace(self, home=home_of(source, os.path.splitext(one.file_path)[1], one.start_line, one.end_line, one.name))

    def holds(self, path: str, line: int) -> bool:
        """Whether a word in code there can be the symbol."""
        return self.home is None or (path == self.target.file_path and self.home.first <= line <= self.home.last)
