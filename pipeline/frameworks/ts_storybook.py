"""Storybook: the exports Storybook itself loads, from the project's own settings.

``.storybook/main.*`` lists the story files under ``stories``: globs, or ``{ directory, files }``, relative to the
settings folder (Storybook's docs, "main configuration: stories"). Every export of a story file is a story or its
settings. Storybook also loads the settings files' own exports.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from pipeline.frameworks import tsast
from pipeline.frameworks.base import BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index

_SETTINGS_FOLDER = ".storybook"
# What Storybook takes for `files` when a `stories` entry names only a folder (the same docs page).
_DEFAULT_FILES = "**/*.@(mdx|stories.@(js|jsx|mjs|ts|tsx))"


class StorybookPlugin(BaseFrameworkPlugin):
    id = "storybook"
    display_name = "Storybook"
    languages = frozenset({LANG})

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        idx = ts_index(ctx)
        roots: dict[str, str] = {}
        settings = [f for f in ctx.files(LANG) if PurePosixPath(f).parent.name == _SETTINGS_FOLDER]
        for file in settings:
            _keep_exports(idx, file, "settings", roots)
            if PurePosixPath(file).stem != "main":
                continue
            stories = [Glob(glob) for glob in _story_globs(idx, file)]
            for path in ctx.files(LANG):
                if any(story.matches(path) for story in stories):
                    _keep_exports(idx, path, "story", roots)
        return roots


def _keep_exports(idx: TsIndex, file: str, what: str, roots: dict[str, str]) -> None:
    module = idx.module(file)
    for local in {*module.named_exports.values(), module.default_export} - {None}:
        symbol = idx.symbol(file, local)
        if symbol is not None:
            roots.setdefault(symbol.id, f"alive_framework: storybook: {what}")


def _story_globs(idx: TsIndex, main: str) -> list[str]:
    """The globs of ``stories``, from the repository's root. Settings that are computed fall back to the default files
    of the whole package, so that a story is never called unused because the settings could not be read."""
    module = idx.module(main)
    config = idx.values(main).get(module.default_export or "") or tsast.unwrap(module.default_node)
    call = tsast.as_call(config)
    if call is not None and call.args:  # defineMain({ ... })
        config = tsast.unwrap(call.args[0])
    found = idx.value(main, tsast.object_value(config, "stories") or _exported_value(idx, main, "stories"))
    entries = [e for e in found[1].named_children if e.type != "comment"] if found and found[1].type == "array" else [None]
    folder = posixpath.dirname(main)
    globs = [_entry_glob(idx, main, entry) or f"../{_DEFAULT_FILES}" for entry in entries]
    return [posixpath.normpath(posixpath.join(folder, glob)) for glob in globs]


def _exported_value(idx: TsIndex, file: str, name: str) -> Any | None:
    """The value of ``export const name = ...``."""
    return idx.values(file).get(idx.module(file).named_exports.get(name, ""))


def _entry_glob(idx: TsIndex, main: str, entry: Any) -> str | None:
    text = idx.string(main, entry)
    if text is not None:
        return text
    directory = idx.string(main, tsast.object_value(entry, "directory"))
    if directory is None:
        return None
    files = tsast.object_value(entry, "files")
    pattern = idx.string(main, files) if files is not None else _DEFAULT_FILES
    return posixpath.join(directory, pattern) if pattern is not None else None


class Glob:
    """A glob as Storybook reads it: ``*``, ``**``, ``?``, ``[ab]``, ``{a,b}`` and ``@(a|b)`` with its relatives.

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


def _one_of(body: str) -> Callable[[str], bool]:
    """``[a-c_]`` or ``[!a-c_]``, without the brackets."""
    negated = body[0] in "!^"
    ranges = re.findall(r"(.)-(.)|(.)", body[negated:], re.DOTALL)
    return lambda char: char != "/" and negated != any(low <= char <= high if low else char == one for low, high, one in ranges)
