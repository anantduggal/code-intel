"""Definitions that a settings file names by their path: whatever reads the settings loads and calls them.

No tool is named here, since the path says it all. Two forms are read, and a path counts only where it leads to a definition:

- ``shop.cli:main`` or ``./src/agent.py:graph``, a module or a file and a name in it: Python's entry points
  (https://packaging.python.org/en/latest/specifications/entry-points/), servers and task runners. It may stand in a command.
- ``src/orders.create`` or ``shop.log.Formatter``, with a dot: the handlers of serverless functions, classes in logging or
  packaging settings. Only as a whole value, since a dot joins many other things.

A path starts at the folder of its settings file, at the repository, or at a folder that the same file names (``CodeUri: orders/``). One to
a compiled file (``dist/orders.create``) stands for its source, as an import of one does (pipeline/ts_modules.py). A word that has the
form of a path and leads to a definition by chance keeps it, too: to call a function dead that is in use is the worse mistake.
"""

from __future__ import annotations

import functools
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from typing import NamedTuple

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline import launchers, repo_files
from pipeline.dead_code import is_test_path
from pipeline.frameworks.base import BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx, language_for_path, local_name
from pipeline.frameworks.pyindex import py_index
from pipeline.frameworks.tsindex import ts_index
from pipeline.package_names import ProjectFolders
from pipeline.ts_modules import ModuleResolver

_HASH, _HASH_OR_SEMICOLON, _C_STYLE = r"(?:^|(?<=\s))#.*", r"(?:^|(?<=\s))[#;].*", r"//.*|/\*[\s\S]*?\*/"
# The ending or name of each kind of settings file -> how a comment looks in it, by the format's own definition
_COMMENTS = {
    **dict.fromkeys((".json", ".jsonc"), _C_STYLE),
    ".tf": f"{_HASH}|{_C_STYLE}",
    **dict.fromkeys((".ini", ".cfg", ".flake8", ".conf", ".service"), _HASH_OR_SEMICOLON),  # configparser, supervisor, systemd
    **dict.fromkeys((".toml", ".env", ".flaskenv", "setup.py", *launchers._SUFFIXES, *sorted(launchers._NAMES)), _HASH),
}
_MOST_BYTES = 256 * 1024
_NAME = r"[A-Za-z_$][\w$]*"
_FOLDER_WORD = re.compile(r"[\w-]+")
_WHERE = r"(?:\.{0,2}/)?[\w./-]+"
_WITH_COLON = re.compile(rf"(?<![\w./@-])(?P<where>{_WHERE}?):(?P<name>{_NAME}(?:\.{_NAME})*)(?![\w/:-])")
# a quoted value (a key has a colon behind it), or one that ends its line
_WITH_DOT = re.compile(
    rf"""(?P<q>["'])(?P<quoted>{_WHERE})\.(?P<member>{_NAME})(?P=q)(?!\s*:)"""
    rf"""|(?:=[ \t]*|(?::|^[ \t]*-)[ \t]+)(?P<bare>{_WHERE})\.(?P<last>{_NAME})[ \t]*(?:$|[ \t](?:[#;]|//))""",
    re.MULTILINE,
)
# What each match of one of the two has in it, by a sign that can be looked for at once: most settings files have neither
_COLON_IN_IT = re.compile(r":(?<=[\w./-]:)[A-Za-z_$]")
_DOT_IN_IT = re.compile(rf"""\.{_NAME}(?:["']|[ \t]*(?:$|[ \t](?:[#;]|//)))""", re.MULTILINE)
_PARTS = (("where", "name"), ("quoted", "member"), ("bare", "last"))  # of the forms above: with a colon, quoted, not quoted
# a string first, so that no sign in it begins a comment
_COMMENT_IN = {end: re.compile(rf"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')|{sign}""", re.MULTILINE) for end, sign in _COMMENTS.items()}


class _Settings(NamedTuple):
    path: str
    file: repo_files.Settings
    mount: str
    projects: ProjectFolders
    modules: ModuleResolver


class SettingsPathsPlugin(BaseFrameworkPlugin):
    id = "settings"
    display_name = "Paths in settings files"
    languages = frozenset({"python", "typescript"})

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        definitions = _Definitions(ctx)
        for mount, root in ctx.roots:
            projects = ProjectFolders(root)
            modules = ModuleResolver(root, (f.removeprefix(mount) for f in ctx.files("typescript") if f.startswith(mount)))
            for name, file in repo_files.settings_ending_with(root, *_COMMENTS, most=_MOST_BYTES):
                if is_test_path(name):  # what only a test loads is in use by tests alone
                    continue
                settings = _Settings(mount + name, file, mount, projects, modules)
                for number, path in enumerate(file.ask(_paths)):
                    nodes = list(definitions.at(settings, path))
                    line = file.ask(_line_of, posixpath.basename(name), number) if nodes else 0
                    for node in nodes if line else ():
                        roots.setdefault(node.id, f"alive_framework: settings: its path is in {settings.path}:{line}")
        return roots


@repo_files.asks
def _paths(text: str) -> list[dict[str, str | None]]:
    """What has the form of a path, in either way, also in a comment."""
    return [found.groupdict() for found in _found(text)]


def _found(text: str) -> list[re.Match[str]]:
    forms = (form for form, in_it in ((_WITH_COLON, _COLON_IN_IT), (_WITH_DOT, _DOT_IN_IT)) if in_it.search(text) is not None)
    return [found for form in forms for found in form.finditer(text)]


@repo_files.asks
def _line_of(text: str, file: str, number: int) -> int:
    """The line of one of these paths in a settings file of that name; 0 where it stands in a comment."""
    return _lines(text, file)[number]


@functools.lru_cache(maxsize=1)
def _lines(text: str, file: str) -> list[int]:
    comments = _comments(file, text)
    places = [max(found.end(name) for _, name in _PARTS if name in found.groupdict()) - 1 for found in _found(text)]
    return [0 if any(start <= at < end for start, end in comments) else text.count("\n", 0, at) + 1 for at in places]


def _comments(file: str, text: str) -> list[tuple[int, int]]:
    pattern = next(pattern for end, pattern in _COMMENT_IN.items() if file.endswith(end))
    return [found.span() for found in pattern.finditer(text) if found[1] is None]


class _Definitions:
    """The definitions of a build by path."""

    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self._names = {node.name.rpartition(".")[2] for node in ctx.symbols()}
        self._at: dict[str, list[str]] = defaultdict(list)  # a file's path, with and without its ending -> the files
        self._called: dict[str, list[str]] = defaultdict(list)  # a file's name, with and without its ending -> such paths
        for file in (*ctx.files("python"), *ctx.files("typescript")):
            for path in (file, posixpath.splitext(file)[0]):
                self._at[path].append(file)
                self._called[posixpath.basename(path)].append(path)

    def at(self, settings: _Settings, path: Mapping[str, str | None]) -> Iterator[Node]:
        """The definitions that a path in *settings* leads to; with a method, its class."""
        where, name = next((path[a] or "", path[b] or "") for a, b in _PARTS if path.get(a))
        colon = path.get("where") is not None
        files = set(self._files_at(settings, where))
        if colon:  # before a colon stands a module, or a file with its ending
            files = {file for file in files if file.endswith(posixpath.basename(where)) and "." in posixpath.basename(where)}
        elif not files and name in self._names and language_for_path(f".{name}") is None:  # `dist/index.js` names the file itself
            files = set(self._sources_at(settings, where)) if posixpath.basename(where) in self._called else set()
        if "/" not in where:
            files.update(self._module(settings, where, sure=colon))
        for file in sorted(files):
            node = self._in_file(file, name)
            if node is not None:
                yield node
                owner = self.ctx.symbol(node.file_path, local_name(node).rpartition(".")[0], {NodeKind.CLASS})
                if owner is not None:
                    yield owner

    def _in_file(self, file: str, name: str) -> Node | None:
        if self.ctx.language_of(file) == "python":
            return py_index(self.ctx).resolve(file, name)
        home = ts_index(self.ctx).export(file, name)
        return self.ctx.symbol(*home) if home is not None else None

    def _module(self, settings: _Settings, dotted: str, *, sure: bool) -> list[str]:
        """The file of a Python module. A colon behind its name makes it sure that one is meant, wherever the project imports it
        from; a dot does not, so the module has to be one that can be imported by that name."""
        file = self.ctx.py_module_file(dotted, near=settings.path)
        if file is None:
            return []
        inner = dotted.replace(".", "/")
        folder = file.removesuffix(".py").removesuffix("/__init__").removesuffix(inner).rstrip("/")
        if sure or folder == posixpath.dirname(settings.path) or _names(settings, folder):
            return [file]
        return [file] if settings.projects.installs(folder.removeprefix(settings.mount), dotted.partition(".")[0]) else []

    def _files_at(self, settings: _Settings, where: str) -> list[str]:
        """The files that a path means: from the settings' folder or the repository, else from a folder that the settings name."""
        folder, inner = posixpath.dirname(settings.path), posixpath.normpath(where)
        for path in (posixpath.normpath(posixpath.join(folder, where)), posixpath.normpath(settings.mount + inner)):
            if path in self._at:
                return self._at[path]
        starts = {f"{folder}/" if folder else "", settings.mount}
        return [
            file
            for path in self._called.get(posixpath.basename(where), ())
            if path.endswith(f"/{inner}")
            and any(path.startswith(start) and _names(settings, path[len(start) : -len(inner) - 1]) for start in starts)
            for file in self._at[path]
        ]

    def _sources_at(self, settings: _Settings, where: str) -> Iterator[str]:
        """The sources of the compiled file that a path means, by the nearest folder above the settings that knows it: the path as it
        stands, or in an output folder that the settings name (``CodeUri: dist/``)."""
        folder = posixpath.dirname(settings.path.removeprefix(settings.mount))
        full, home = posixpath.normpath(posixpath.join(folder, where)), folder
        while True:
            inside = full.removeprefix(f"{home}/" if home else "")
            named = [f"{out}/{posixpath.normpath(where)}" for out in settings.modules.output_folders(home) if _names(settings, out)]
            compiled = [path for path in (inside, *named) if "/" in path]  # a compiled file lies in a folder of the build
            found = [source for path in compiled if (source := settings.modules.source_of(home, path)) is not None]
            if found or not home:
                yield from (settings.mount + source for source in found)
                return
            home = posixpath.dirname(home)


def _names(settings: _Settings, folder: str) -> bool:
    return bool(folder) and settings.file.ask(_has_folder, folder)


@repo_files.asks
def _has_folder(text: str, folder: str) -> bool:
    if not any(char.isalnum() for char in folder):
        return re.search(rf"(?<![\w-]){re.escape(folder)}(?![\w-])", text) is not None

    positions = _folder_positions(text)
    word = min(_FOLDER_WORD.finditer(folder), key=lambda part: len(positions.get(part[0], ())))
    for at in positions.get(word[0], ()):
        start = at - word.start()
        end = start + len(folder)
        if start >= 0 and text.startswith(folder, start):
            if (start == 0 or not _FOLDER_WORD.match(text, start - 1)) and (end == len(text) or not _FOLDER_WORD.match(text, end)):
                return True
    return False


@functools.lru_cache(maxsize=1)
def _folder_positions(text: str) -> dict[str, list[int]]:
    """Index one settings text at a time, as its questions arrive together."""
    positions: dict[str, list[int]] = defaultdict(list)
    for word in _FOLDER_WORD.finditer(text):
        positions[word[0]].append(word.start())
    return positions
