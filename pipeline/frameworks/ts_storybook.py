"""Storybook: the exports Storybook itself loads, from the project's own settings.

``.storybook/main.*`` lists the story files under ``stories``: globs, or ``{ directory, files }``, relative to the
settings folder (Storybook's docs, "main configuration: stories"). Every export of a story file is a story or its
settings. Storybook also loads the settings files' own exports.
"""

from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
from typing import Any

from pipeline.frameworks import tsast
from pipeline.frameworks.base import BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index
from pipeline.globs import Glob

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
