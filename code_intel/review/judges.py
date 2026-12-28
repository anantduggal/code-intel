"""Who says, for one language, what its code loses with a definition that a change took away.

In Python and TypeScript the text of a file and its imports settle a name (:mod:`code_intel.review.removed_uses`). Where they do not, as in Go,
in which a name belongs to a folder and to some builds, the language has a judge of its own, which reads the files of both sides as it needs them.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeAlias

from code_intel.review.snapshot import tracked_at, working_files
from code_intel.review.sources import WORKTREE, as_lines, read_blob, read_listed

if TYPE_CHECKING:
    from code_intel.models import Node


@dataclass
class SideFiles:
    """One side of a change by its files alone, read as :class:`~code_intel.review.sources.Snapshot` reads them, where no graph of it is at hand."""

    repo: Path
    sha: str  # a commit, or WORKTREE

    @cached_property
    def files(self) -> Collection[str]:
        return working_files(self.repo) if self.sha == WORKTREE else tracked_at(self.repo, self.sha)

    @property
    def root(self) -> Path | None:
        """The folder that holds this side; a commit has none."""
        return self.repo if self.sha == WORKTREE else None

    def source(self, path: str) -> bytes:
        read = read_listed(self.repo, path, self.files) if self.sha == WORKTREE else read_blob(self.repo, self.sha, path)
        return read or b""

    def lines(self, path: str) -> list[str]:
        return as_lines(self.source(path).decode("utf-8", errors="replace"))


ValueName: TypeAlias = tuple[str, str, str]  # folder, package, declared name


class Judge(Protocol):
    """Made of the two sides of a change, and kept for all that it took away."""

    def settles(self, gone: Node) -> bool:
        """Whether it can say so of this definition. Of any other each line that has the name as code is told as unclear."""
        ...

    def values_gone(self, path: str, home: str) -> Iterator[tuple[ValueName, Node]]:
        """The constants and variables that a changed file declared and that nobody has under that name any more, in some build or in all: which of
        its lines the change touches is not looked at. ``path``: the file as it was; ``home``: the path that it has now.
        Each value comes with its package key so a search can tell it once across changed files."""
        ...

    def lines(self, gone: Node, home: str, path: str) -> dict[int, str | None]:
        """The lines of a file, as it is now, that lose something with the definition: each with the builds in which it does not work any more, in
        words (" on windows"; "" for all), or None where nobody can say whether it does. One that leads to something else now, or is no use of
        it, is not among them. ``home``: the path that the file of the definition has now."""
        ...
