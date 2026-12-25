"""Go: whether two types are one, though they are written in other words, each as its own side of a change declares the names in it: `any` and
`interface{}`, `byte` and `uint8`, `os.FileMode` and `fs.FileMode` (Go spec, "Type identity", "Alias declarations")."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import cached_property
from pathlib import Path
from typing import Any

from code_intel.review.go_changed import Compared
from code_intel.review.linemap import Diff
from code_intel.review.snapshot import hidden_files, tracked_at
from code_intel.review.sources import WORKTREE, WorkingFiles, read_blob, read_listed
from pipeline.languages.go_build import head_of
from pipeline.languages.go_surface import Link, Package, Surface


class GoTypes:
    """Reads the packages that it is asked about, and those that these name, on the first question."""

    def __init__(self, repo: Path, diff: Diff) -> None:
        self._repo, self._diff = repo, diff

    @cached_property
    def _both(self) -> Compared:
        return Compared(self._side(self._diff.base), self._side(self._diff.head))

    @property
    def sides(self) -> tuple[Surface, Surface]:
        """The packages before and after, for who has more to ask of them."""
        return self._both.before, self._both.after

    def _side(self, sha: str) -> Surface:
        files = tracked_at(self._repo, sha)
        if sha != WORKTREE:
            return Surface(None, files, lambda path: read_blob(self._repo, sha, path) or b"")
        listed = WorkingFiles(files, hidden_files(self._repo))
        return Surface(self._repo, files, lambda path: read_listed(self._repo, path, listed) or b"")

    def same(self, before: str, after: str) -> Callable[..., bool]:
        """Asks it of a type in this file of the old side and one in that file of the new, by what the names in them lead to. Other words with an
        alias of the project in them are another type: what it stands for can change with it, with the build or by a type parameter of its name."""

        def is_one(was: Any, now: Any, *, is_taken: bool = False) -> bool:
            had, has = self._both.before.syntax(before).words(was), self._both.after.syntax(after).words(now)
            if had != has and (_has_an_alias(self._both.before, before, had) or _has_an_alias(self._both.after, after, has)):
                return False
            return self._both.same(
                self._both.before.written(_package(self._both.before, before), had),
                self._both.after.written(_package(self._both.after, after), has),
            )

        return is_one


def _package(side: Surface, path: str) -> Package:
    return side.seen_from(path.rpartition("/")[0], head_of(side.syntax(path).source.decode(errors="replace"))[1], path)


def _has_an_alias(side: Surface, path: str, words: Iterable[str | Link]) -> bool:
    package = _package(side, path)
    targets = [(side.target(package, word), word.name) for word in words if isinstance(word, Link)]
    return any(
        meaning.is_alias
        for target, name in targets
        if target is not None and target.at in side.folders
        for meaning in target.means.get(name, {}).values()
    )
