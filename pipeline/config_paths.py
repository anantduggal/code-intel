"""Files of a project that a configuration names: ``"globalSetup": "./config/setup.ts"``, ``migrate --folder src/migrations``.

Whoever reads the configuration loads them, and no code of the project says so. A value of a JSON or YAML file that means source files of the
project hands them over, and so does a word of a script in package.json; what is said of them then is the matter of pipeline/handed_over.py. Whether
the tool loads a file or only reads it, as a linter does, nothing says: so they may be in use, and no more. Nothing is handed over by

- a key: ``{"src/cart.ts": {..}}`` is a list of what a tool has seen;
- what is looked at or left out: a tsconfig, and what stands under a key ``files`` or ``include``, or one that says ``exclude`` or ``ignore``;
- a file that node, bun, deno, tsx or ts-node runs in a script (``node scripts/seed.mjs``): to run a module uses none of its exports;
- what npm itself reads of a package.json (npm documentation, "package.json"), and the lists that package managers write.
"""

from __future__ import annotations

import contextlib
import json
import posixpath
import re
import shlex
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import yaml

from pipeline import repo_files
from pipeline.globs import fixed_start
from pipeline.handed_over import Handed, _compiled, _each_matching
from pipeline.test_paths import is_test_path
from pipeline.ts_modules import ModuleResolver
from pipeline.tsconfig import strip_jsonc

_ENDINGS = (".json", ".jsonc", ".yml", ".yaml", "rc")  # .mocharc, .babelrc: JSON or YAML by their own documentation
_MOST_BYTES = 512 * 1024
_WRITTEN = re.compile(r"(?:^|[-._])lock(?:[-._]|$)|^npm-shrinkwrap\.json$")
_LOOKED_AT = re.compile(r"exclude|ignore|^(?:files|includes?)$", re.IGNORECASE)
_RUNS = frozenset({"node", "bun", "deno", "tsx", "ts-node"})  # what runs a module of JavaScript or TypeScript
_SOURCE = re.compile(r"\.[cm]?[jt]sx?$")
_OPERATOR = re.compile(r"^(?:&&?|\|\|?|;)$")
_PATH = re.compile(r"[^\s:|<>\"']{1,200}")
_ROOT = re.compile(
    r"^(?:<rootDir>|\$\{workspaceFolder\}|\$\{configDir\})/?"
)  # Jest, VS Code, TypeScript: the folder of the file or the project
# npm documentation, "package.json", and Node's and TypeScript's own fields there
_OF_NPM = frozenset(
    """
    name version description keywords homepage bugs license author contributors maintainers funding files exports main browser bin man directories
    repository config dependencies devDependencies devEngines peerDependencies peerDependenciesMeta bundleDependencies bundledDependencies
    optionalDependencies overrides resolutions engines os cpu libc private publishConfig workspaces type module types typings typesVersions
    imports packageManager sideEffects pnpm
    """.split()
)


def config_paths(roots: Sequence[tuple[str, Path]], files: Iterable[str]) -> list[Handed]:
    """What the configurations under *roots* hand over: (what the graph puts before the paths of a repository, its folder). *files* are
    the source files as the graph names them."""
    known = [file for file in files if file.endswith((".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"))]
    handed: list[Handed] = []
    for mount, root in sorted(roots, reverse=True):  # "" is the start of every path: it takes what the others leave
        own = [file.removeprefix(mount) for file in known if file.startswith(mount)]
        known = [file for file in known if not file.startswith(mount)]
        if not own:
            continue
        resolver, sources = ModuleResolver(root, own), _Sources(own)
        for path, text in repo_files.texts_ending_with(root, *_ENDINGS, most=_MOST_BYTES):
            if not is_test_path(path) and not _WRITTEN.search(posixpath.basename(path)):
                handed += _of_file(path, text, resolver, sources, mount)
    return handed


class _Sources:
    """The project's source files, to tell at once that a text means none of them: a configuration holds thousands of versions, links and
    names, and what a path means is a question to every file."""

    def __init__(self, files: list[str]) -> None:
        self._files = sorted(files)
        self._globs: dict[str, bool] = {}  # each package of a project may have the same ones
        self._folders = {""}
        self._stems: set[str] = set()  # src/cart.entity for src/cart.entity.ts
        for file in files:
            self._stems.add(posixpath.splitext(file)[0])
            folder = posixpath.dirname(file)
            while folder not in self._folders:
                self._folders.add(folder)
                folder = posixpath.dirname(folder)

    def may_be(self, folder: str, text: str) -> bool:
        """Whether *text*, a path or a glob from *folder*, can mean one of them."""
        path = posixpath.normpath(posixpath.join(folder, text))
        start = fixed_start(path)
        if start != path:
            if path not in self._globs:
                self._globs[path] = posixpath.dirname(start) in self._folders and any(_each_matching(_compiled(path), self._under(start)))
            return self._globs[path]
        return path in self._folders or self.is_file(path)

    def _under(self, start: str) -> list[str]:
        """The files whose paths begin so."""
        first = bisect_left(self._files, start)
        return self._files[first : bisect_right(self._files, start, lo=first, key=lambda file: file[: len(start)])]

    def is_file(self, path: str) -> bool:
        return path not in self._folders and (path in self._stems or posixpath.splitext(path)[0] in self._stems)


def _of_file(path: str, text: str, resolver: ModuleResolver, sources: _Sources, mount: str) -> Iterator[Handed]:
    folder, name = posixpath.split(path)
    data = _read(name, text)
    if (
        not isinstance(data, dict | list)
        or (isinstance(data, dict) and "compilerOptions" in data)
        or name.startswith(("tsconfig", "jsconfig"))
    ):
        return
    lines = text.splitlines()
    said: list[tuple[str, str, tuple[str, ...], str]] = []
    if name == "package.json" and isinstance(data, dict):
        scripts = data.pop("scripts", None)
        for command in scripts.values() if isinstance(scripts, dict) else ():
            said += [(word, str(command), (), "") for word in _words(str(command))]
        data = {key: value for key, value in data.items() if key not in _OF_NPM}
    said += [(value, value, names, top) for value, names, top in _values(data)]
    for value, written, names, top in said:
        if not ("/" in value or "." in value):
            continue
        found = _ROOT.sub("", value)
        if not _PATH.fullmatch(found) or not ("/" in found or "." in found) or "://" in found:
            continue
        bases = tuple(dict.fromkeys((posixpath.normpath(posixpath.join(folder, top)) if top else folder, folder, "")))
        paths = {posixpath.normpath(posixpath.join(base, found)): None for base in bases}
        compiled = [source for one in paths if not one.startswith(("..", "/")) for source in resolver.sources_of(one)]
        meant = [(found, those)] if (those := [base for base in bases if sources.may_be(base, found)]) else []
        meant += [(one, [""]) for one in compiled if sources.may_be("", one)]  # `dist/migrations/*.js` of a build means its sources
        if meant:
            line = next((n for n, one in enumerate(lines, 1) if written in one or json.dumps(written)[1:-1] in one), 1)
            alias = () if any(map(sources.is_file, paths)) else names  # an alias of one file is a use of it
            for one, where in meant:
                bases = tuple(mount + base for base in where)
                yield Handed(one, bases, f"is named in {mount}{path}:{line}", mount + path, alias, is_setting=True)


def _read(name: str, text: str) -> Any:
    """What a file holds, every value of a YAML file as the text that it is; None for one that is broken."""
    text = text.removeprefix("\ufeff")
    try:
        if not name.endswith((".yml", ".yaml")):
            with contextlib.suppress(ValueError):  # most have no comment, and to look for one goes through every character
                return json.loads(text)
            plain = strip_jsonc(text)
            if name.endswith((".json", ".jsonc")) or plain.lstrip().startswith(("{", "[")):
                return json.loads(plain)
        return list(yaml.load_all(text, Loader=yaml.BaseLoader))
    except (ValueError, yaml.YAMLError, RecursionError):
        return None


def _words(command: str) -> Iterator[str]:
    try:
        words = shlex.split(command, comments=False)
    except ValueError:
        words = command.split()
    runs = of_option = False  # the next source file is the one that is run, unless an option before it takes it
    for word in words:
        if _OPERATOR.match(word):
            runs = False
        elif word in _RUNS:
            runs = True
        elif runs and not of_option and _SOURCE.search(word) and not word.startswith("-"):
            runs = False
        else:
            yield from word.rpartition("=")[2].split(",")  # `--require=a,b`, `NODE_OPTIONS=--import=./a.mjs`
        of_option = word.startswith("-") and "=" not in word


def _values(data: Any) -> Iterator[tuple[str, tuple[str, ...], str]]:
    """(text, the key above it with the other one of a pair, the ``rootDir`` beside or above it) of each value. What stands in several
    places of a YAML file by an anchor is looked at once."""
    todo: list[tuple[Any, tuple[str, ...], str]] = [(data, (), "")]
    seen: set[int] = set()
    while todo:
        value, names, top = todo.pop()
        if isinstance(value, str):
            yield value, names, top
        elif isinstance(value, dict | list) and id(value) not in seen:
            seen.add(id(value))
            if isinstance(value, dict):
                own = value.get("rootDir")  # Jest: its paths begin there
                top = own if isinstance(own, str) else top
                todo += [(each, (str(key),), top) for key, each in reversed(value.items()) if not _LOOKED_AT.search(str(key))]
            elif len(value) == 2 and all(isinstance(each, str) for each in value):  # ["@", "./src"]
                todo += [(value[1], (*names[:1], value[0]), top), (value[0], (*names[:1], value[1]), top)]
            else:
                todo += [(each, names[:1], top) for each in reversed(value)]
