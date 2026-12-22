"""What a build looked for besides source files: packaging metadata, launch scripts, AGENTS.md, project files.

Such a file decides links or roots without being parsed into the graph, so an update has to notice when one changes,
appears or goes. Every stage therefore asks for it here. What is noted is the *name* looked for, found or not: a
``setup.py`` added later in any folder is then seen, and nothing is stored for the folders that have none.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import ParamSpec, TypeVar

from pipeline.file_state import FileState, file_state

P = ParamSpec("P")
R = TypeVar("R")


@dataclass
class LookedFor:
    """File names (``setup.py``) and endings (``.sh``) looked for in any folder, and the paths without an extension
    (``pkg/_speedups``) at which a file or folder was looked for."""

    names: set[str] = field(default_factory=set)
    endings: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)

    def reads(self, path: str) -> bool:
        """Whether the text of ``path`` was, or would be, read."""
        return path.rsplit("/", 1)[-1] in self.names or path.endswith(tuple(self.endings))

    def asks_whether_exists(self, path: str) -> bool:
        """Whether ``path`` appearing or going changes an answer."""
        if self.reads(path):
            return True
        parts = path.split("/") if self.modules else []
        return any("/".join([*parts[:i], part.split(".", 1)[0]]) in self.modules for i, part in enumerate(parts))

    def merge(self, other: LookedFor) -> LookedFor:
        return LookedFor(self.names | other.names, self.endings | other.endings, self.modules | other.modules)

    def to_json(self) -> dict[str, list[str]]:
        return {"names": sorted(self.names), "endings": sorted(self.endings), "modules": sorted(self.modules)}

    @classmethod
    def from_json(cls, stored: Mapping[str, Iterable[str]]) -> LookedFor:
        return cls(*(set(stored.get(kind, ())) for kind in ("names", "endings", "modules")))


@dataclass
class RepoReads:
    """One build's notes. ``links``: asked by a stage that an update runs for the changed files only, so a change needs
    a full build. ``whole_graph``: asked only by stages that every update runs over the whole graph."""

    links: LookedFor = field(default_factory=LookedFor)
    whole_graph: LookedFor = field(default_factory=LookedFor)
    states: dict[Path, FileState | None] = field(default_factory=dict)  # taken before the file was read

    def includes(self, path: str) -> bool:
        return self.links.asks_whether_exists(path) or self.whole_graph.asks_whether_exists(path)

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
    notes.names.update(names)
    notes.endings.update(endings)


def look_for_module(path: str) -> None:
    """Note that a stage asks whether ``path`` exists as a folder or with any extension."""
    _notes().modules.add(path)


def _note(path: Path) -> None:
    _notes().names.add(path.name)
    states = noted().states
    if path not in states:
        states[path] = file_state(path)


def is_file(path: Path) -> bool:
    _note(path)
    return path.is_file()


def read_bytes(path: Path) -> bytes:
    _note(path)
    return path.read_bytes()


def read_text(path: Path, errors: str = "strict") -> str:
    _note(path)
    return path.read_text(encoding="utf-8", errors=errors)
