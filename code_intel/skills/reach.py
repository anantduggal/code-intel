"""In which lines of code the language lets a name be a symbol: what stands elsewhere is another one of the name.

A line is ruled out by where the symbol is defined, never by what seems to give the name another meaning near the line: a use that is hidden
costs more than a line that is read for nothing. A string is never ruled out: a table, another language and a debugger find a symbol by one."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from code_intel.skills.grammar import Home

if TYPE_CHECKING:
    from code_intel.skills.sites import Target
    from code_intel.skills.source import SourceView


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

    @property
    def asks_its_file(self) -> bool:
        """Whether the file that defines it says where it can be named: that of a function in another one, as the graph calls it."""
        return self.target.id.endswith(f".{self.target.name}:Function")

    def read_in(self, view: SourceView) -> Reach:
        """The same, with what the file says that defines it."""
        one = self.target
        if not self.asks_its_file or not one.start_line or not one.end_line:
            return self
        return replace(self, home=view.home(one.start_line, one.end_line, one.name))

    def holds(self, path: str, line: int) -> bool:
        """Whether a word in code there can be the symbol."""
        return self.home is None or (path == self.target.file_path and self.home.first <= line <= self.home.last)
