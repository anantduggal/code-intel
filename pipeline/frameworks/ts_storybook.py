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
        stories: list[tuple[Glob, str]] = []
        possible: list[tuple[Glob, str]] = []
        for file in settings:
            _keep_exports(idx, file, "loads its settings", roots)
            if PurePosixPath(file).stem != "main":
                continue
            for glob, line, exact in _story_globs(idx, file):
                pattern, source = Glob(glob), f"{file}:{line}"
                if exact:
                    stories.append((pattern, f"loads this story via {source}"))
                else:
                    possible.append((pattern, f"may load this story via the default pattern for {source}"))
        choices = [*stories, *possible]
        for path in ctx.files(LANG):
            for story, reason in choices:
                if story.matches(path):
                    _keep_exports(idx, path, reason, roots)
                    break
        return roots


def _keep_exports(idx: TsIndex, file: str, what: str, roots: dict[str, str]) -> None:
    module = idx.module(file)
    default = tsast.unwrap(module.default_node)
    anonymous = "default" if default is not None and default.type == "object" else None
    reason = f"alive_framework: storybook: {what}"
    for local in {*module.named_exports.values(), module.default_export, anonymous} - {None}:
        symbol = idx.symbol(file, local)
        if symbol is not None:
            roots.setdefault(symbol.id, reason)
        for member in idx.ctx.members_at(file, local):
            if (member.metadata or {}).get("object_export_line"):
                roots.setdefault(member.id, reason)


def _story_globs(idx: TsIndex, main: str) -> list[tuple[str, int, bool]]:
    """The globs of ``stories``, from the repository's root. Settings that are computed fall back to the default files
    of the whole package, so that a story is never called unused because the settings could not be read."""
    module = idx.module(main)
    config = idx.values(main).get(module.default_export or "") or tsast.unwrap(module.default_node)
    call = tsast.as_call(config)
    if call is not None and call.args:  # defineMain({ ... })
        config = tsast.unwrap(call.args[0])
    stories = tsast.object_value(config, "stories") or _exported_value(idx, main, "stories")
    found = idx.value(main, stories)
    entries = [e for e in found[1].named_children if e.type != "comment"] if found and found[1].type == "array" else [None]
    folder = posixpath.dirname(main)
    line = stories.start_point[0] + 1 if stories is not None else 1
    globs = [_entry_glob(idx, main, entry) for entry in entries]
    return [(posixpath.normpath(posixpath.join(folder, glob or f"../{_DEFAULT_FILES}")), line, glob is not None) for glob in globs]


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
