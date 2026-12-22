"""What a build looked for besides source files: packaging metadata, launch scripts, AGENTS.md, project files.

Such a file decides links or roots without being parsed into the graph, so an update has to notice when one changes,
appears or goes. Every stage therefore asks for it here. What is noted is the *name* looked for, found or not: a
``setup.py`` added later in any folder is then seen, and nothing is stored for the folders that have none.

A path that a link or a ".." takes out of the repository is answered as if no file were there, whatever its name, and
is not opened. The build names it (:func:`refused`).
"""

from __future__ import annotations

import errno
import functools
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import ParamSpec, TypeVar

from pipeline.file_state import UNREAD, FileState, file_state
from pipeline.scan import Scanner, leads_out

P = ParamSpec("P")
R = TypeVar("R")


def _folded(name: str) -> str:
    """The same for every spelling of a name by which a Mac finds one file."""
    return unicodedata.normalize("NFC", name).casefold()


@dataclass
class LookedFor:
    """File names (``setup.py``) and endings (``.sh``) looked for in any folder, the paths without an extension
    (``pkg/_speedups``) at which a file or folder was looked for, and the names of source files that a stage reads only
    when git holds them (``held``: ``shop.pyi``). Names are kept folded: a Mac finds ``rows.def`` by ``Rows.def`` too."""

    names: set[str] = field(default_factory=set)
    endings: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    held: set[str] = field(default_factory=set)

    def reads(self, path: str, in_git: bool = True) -> bool:
        """Whether the text of ``path`` was, or would be, read."""
        name = _folded(path.rsplit("/", 1)[-1])
        return name in self.names or path.endswith(tuple(self.endings)) or (in_git and name in self.held)

    def asks_whether_exists(self, path: str, in_git: bool = True) -> bool:
        """Whether ``path`` appearing or going changes an answer."""
        if self.reads(path, in_git):
            return True
        parts = path.split("/") if self.modules else []
        return any("/".join([*parts[:i], part.split(".", 1)[0]]) in self.modules for i, part in enumerate(parts))

    def merge(self, other: LookedFor) -> LookedFor:
        return LookedFor(self.names | other.names, self.endings | other.endings, self.modules | other.modules, self.held | other.held)

    def to_json(self) -> dict[str, list[str]]:
        return {"names": sorted(self.names), "endings": sorted(self.endings), "modules": sorted(self.modules), "held": sorted(self.held)}

    @classmethod
    def from_json(cls, stored: Mapping[str, Iterable[str]]) -> LookedFor:
        return cls(*(set(stored.get(kind, ())) for kind in ("names", "endings", "modules", "held")))


@dataclass
class RepoReads:
    """One build's notes. ``links``: asked by a stage that an update runs for the changed files only, so a change needs
    a full build. ``whole_graph``: asked only by stages that every update runs over the whole graph."""

    links: LookedFor = field(default_factory=LookedFor)
    whole_graph: LookedFor = field(default_factory=LookedFor)
    states: dict[Path, FileState | None] = field(default_factory=dict)  # taken before the file was read
    scanner: Scanner | None = None  # the build's scan, which knows where the links among its files lead

    def includes(self, path: str, in_git: bool = True) -> bool:
        return any(notes.asks_whether_exists(path, in_git) for notes in (self.links, self.whole_graph))

    def reads(self, path: str, in_git: bool = True) -> bool:
        return any(notes.reads(path, in_git) for notes in (self.links, self.whole_graph))

    def to_json(self) -> dict[str, dict[str, list[str]]]:
        return {"links": self.links.to_json(), "whole_graph": self.whole_graph.to_json()}

    @classmethod
    def from_json(cls, stored: Mapping[str, Mapping[str, Iterable[str]]]) -> RepoReads:
        return cls(LookedFor.from_json(stored.get("links", {})), LookedFor.from_json(stored.get("whole_graph", {})))

    def merge(self, other: RepoReads) -> RepoReads:
        return RepoReads(self.links.merge(other.links), self.whole_graph.merge(other.whole_graph), {**other.states, **self.states})


_build: ContextVar[RepoReads | None] = ContextVar("repo_reads", default=None)
_in_whole_graph_stage: ContextVar[bool] = ContextVar("in_whole_graph_stage", default=False)


def noting_reads(build: Callable[P, R]) -> Callable[P, R]:
    """Decorator: note what ``build`` looks for, until the outermost decorated call returns (:func:`noted`)."""

    @functools.wraps(build)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _build.set(_build.get() or RepoReads())
        try:
            return build(*args, **kwargs)
        finally:
            _build.reset(token)

    return wrapper


def whole_graph_stage(stage: Callable[P, R]) -> Callable[P, R]:
    """Decorator for a stage that an update runs again over the whole graph."""

    @functools.wraps(stage)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _in_whole_graph_stage.set(True)
        try:
            return stage(*args, **kwargs)
        finally:
            _in_whole_graph_stage.reset(token)

    return wrapper


def noted() -> RepoReads:
    """The running build's notes; empty ones outside a build."""
    return _build.get() or RepoReads()


def _notes() -> LookedFor:
    reads = noted()
    return reads.whole_graph if _in_whole_graph_stage.get() else reads.links


def look_for(*names: str, endings: Iterable[str] = ()) -> None:
    """Note names a stage finds by listing files; it then reads each one with the functions below."""
    notes = _notes()
    notes.names.update(map(_folded, names))
    notes.endings.update(endings)


def look_for_held(path: Path, there: bool) -> None:
    """Note a source file that a stage reads only when git holds it. ``there``: git does, and the stage reads it next."""
    _notes().held.add(_folded(path.name))
    if there:
        _take_state(path)


def _take_state(path: Path) -> None:
    states = noted().states
    if path not in states:
        states[path] = file_state(path)


def look_for_module(path: str) -> None:
    """Note that a stage asks whether ``path`` exists as a folder or with any extension."""
    _notes().modules.add(path)


def refused() -> list[Path]:
    """The files the running build asked for and did not read, because they are outside the repository."""
    return [path for path, state in noted().states.items() if state == UNREAD]


def is_file(root: Path, path: Path) -> bool:
    """Whether ``path`` is a file of the repository at ``root``."""
    _notes().names.add(_folded(path.name))
    there = path.is_file()
    outside = there and _leads_out(root, str(path.relative_to(root) if path.is_relative_to(root) else path))
    if outside:
        noted().states[path] = UNREAD
    else:
        _take_state(path)
    return there and not outside


def _leads_out(root: Path, name: str) -> bool:
    scanner = noted().scanner
    return scanner.leads_out(root, name) if scanner is not None else bool(leads_out(root, [name]))


def read_text(root: Path, path: Path, errors: str = "strict") -> str:
    """The text of a file of the repository at ``root``; FileNotFoundError for any other."""
    if not is_file(root, path):
        raise FileNotFoundError(errno.ENOENT, "no such file in the repository", str(path))
    return path.read_text(encoding="utf-8", errors=errors)
