"""MkDocs: the functions of the hook files that a site's settings name.

``hooks:`` is "a list of paths to Python scripts (relative to mkdocs.yml) that are loaded and used as plugin instances"
(https://www.mkdocs.org/user-guide/configuration/#hooks). MkDocs calls each ``on_...`` of such a file at the event of that name
(https://www.mkdocs.org/dev-guide/plugins/#events); it stops with an error at an ``on_...`` that is no event, so the prefix says it all.

Settings are told by what they hold, since ``mkdocs build -f`` takes a file of any name: ``site_name`` is the one setting that MkDocs
requires, and it may come from the file that ``INHERIT`` names.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

from pipeline import repo_files
from pipeline.frameworks.base import BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import py_index

_EVENT = "on_"
_USUAL = ("mkdocs.yml", "mkdocs.yaml")  # what MkDocs looks for without ``-f``


class MkDocsPlugin(BaseFrameworkPlugin):
    id = "mkdocs"
    display_name = "MkDocs"

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        idx = py_index(ctx)
        events: dict[str, set[str]] = {}
        for node in ctx.symbols_in(self.languages):
            if (name := local_name(node)).startswith(_EVENT) and "." not in name:
                events.setdefault(node.file_path, set()).add(name)
        # a YAML file of any other name is opened only where some function could be an event: a project may hold thousands
        for settings, hook in _hook_files(ctx, (".yml", ".yaml") if events else _USUAL):
            taken = {name for name in idx.imports(hook) if name.startswith(_EVENT)}
            for name in sorted(events.get(hook, set()) | taken):
                if (node := idx.resolve(hook, name)) is not None:
                    roots.setdefault(node.id, f"alive_framework: mkdocs: {name} of a hook file that {settings} names")
        return roots


def _hook_files(ctx: FrameworkCtx, endings: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """(settings file, hook file) as graph paths, from the files with one of these endings."""
    for mount, root in ctx.roots:
        for path in repo_files.ending_with(root, *endings):
            settings = path.relative_to(root).as_posix()
            found = _settings(root, settings)
            hooks = found.get("hooks")
            if "site_name" in found and isinstance(hooks, list):
                for hook in hooks:
                    if isinstance(hook, str):
                        yield mount + settings, mount + _beside(settings, hook)


def _settings(root: Path, path: str, below: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The settings of a file with those that it inherits; {} for a file that has no say about hooks."""
    file = repo_files.settings(root, root / path)
    found = file.ask(_said_of_hooks, bool(below)) if file is not None else {}
    parent = found.get("INHERIT")
    if not isinstance(parent, str) or path in below:
        return found
    return {**_settings(root, _beside(path, parent), below | {path}), **found}


@repo_files.asks
def _said_of_hooks(text: str, inherited: bool) -> dict[str, Any]:
    """What counts of the settings here, and of a file that they inherit; {} where nothing is said about hooks, or the file is broken."""
    if not inherited and "hooks" not in text and "INHERIT" not in text:
        return {}
    try:
        found = yaml.load(text, _Loader)
    except (yaml.YAMLError, ValueError, RecursionError):  # ValueError: a date that is none
        return {}
    if not isinstance(found, dict):
        return {}
    said = {key: found[key] for key in ("hooks", "INHERIT") if key in found}
    return said | ({"site_name": True} if "site_name" in found else {})


def _beside(settings: str, path: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(settings), path))


class _Loader(yaml.SafeLoader):
    """YAML with the tags of MkDocs and its plug-ins (``!ENV``, ``!!python/name:...``): each stands for the value that it is on."""


def _untagged(loader: _Loader, tag: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else node.value


_Loader.add_multi_constructor("", _untagged)
