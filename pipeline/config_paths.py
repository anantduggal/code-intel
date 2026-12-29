"""Files of a project that a configuration names: ``"globalSetup": "./config/setup.ts"``, ``migrate --folder src/migrations``.

Whoever reads the configuration loads them, and no code of the project says so. A value of a JSON or YAML file that means source files of the
project hands them over, and so does a word of a command: a script in package.json, ``run:`` of a workflow, ``command:`` of a container. What is
said of them then is the matter of pipeline/handed_over.py. Whether the tool loads a file or only reads it, as a linter does, nothing says: so
they may be in use, and no more. Nothing is handed over by

- a key: ``{"src/cart.ts": {..}}`` is a list of what a tool has seen;
- what is looked at or left out: a tsconfig, and what stands under a key ``files`` or ``include``, or one that says ``exclude`` or ``ignore``;
- a sentence, which has none of the signs of a command, and what a shell only says, ``echo src/cart.ts``;
- a file that node, bun, deno, tsx or ts-node runs (``node scripts/seed.mjs``): to run a module uses none of its exports;
- what npm itself reads of a package.json (npm documentation, "package.json"), and the lists that package managers write.
"""

from __future__ import annotations

import contextlib
import functools
import json
import posixpath
import re
import shlex
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import cached_property
from itertools import chain
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from pipeline import repo_files
from pipeline.globs import Paths, fixed_start
from pipeline.handed_over import Handed, _compiled
from pipeline.languages.of_file import suffix
from pipeline.test_paths import is_test_path
from pipeline.ts_modules import ModuleResolver
from pipeline.tsconfig import strip_jsonc

_ENDINGS = (".json", ".jsonc", ".yml", ".yaml", "rc")  # .mocharc, .babelrc: JSON or YAML by their own documentation
_YAML: Any = getattr(yaml, "CBaseLoader", yaml.BaseLoader)  # reads the same, many times as fast, where PyYAML was built with libyaml
_MOST_BYTES = 512 * 1024
_WRITTEN = re.compile(r"(?:^|[-._])lock(?:[-._]|$)|^npm-shrinkwrap\.json$")
_LOOKED_AT = re.compile(r"exclude|ignore|^(?:files|includes?)$", re.IGNORECASE)
_RUNS = frozenset({"node", "bun", "deno", "tsx", "ts-node"})  # what runs a module of JavaScript or TypeScript
_SOURCE = re.compile(r"\.[cm]?[jt]sx?$")
_SAYS = frozenset({"echo", "printf"})  # of a shell: they say a path and use none
_SIGNS = ";&|()\n"  # between two commands of a shell
_BLANKS = " \t\r"  # between two words of a shell; a no-break space is part of a word
_SPACE = re.compile(rf"[{_BLANKS}\n]")
_PATH = re.compile(r"[^\s:|<>\"']{1,200}")
_COMMAND = re.compile(r"(?:^|\s)--?[A-Za-z]|&&|\|\||(?:^|\n)\s*\(?cd\s")  # an option, two commands, a folder to go to: no sentence has that
_PIECE = re.compile(r"[^\s:|<>\"';&()=,]+")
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
    the modules of JavaScript and TypeScript as the graph names them, each one of git's list."""
    known = list(files)
    handed: list[Handed] = []
    for mount, root in sorted(roots, reverse=True):  # "" is the start of every path: it takes what the others leave
        own = [file.removeprefix(mount) for file in known if file.startswith(mount)]
        known = [file for file in known if not file.startswith(mount)]
        if not own:
            continue
        resolver = ModuleResolver(root, own)
        sources, output = _Sources(own), _Output(root, resolver)
        for path, file in repo_files.settings_ending_with(root, *_ENDINGS, most=_MOST_BYTES):
            if not is_test_path(path) and not _WRITTEN.search(posixpath.basename(path)):
                handed += _of_file(path, file, output, sources, mount)
    return handed


class _Sources:
    """The project's source files, to tell at once that a text means none of them: a configuration holds thousands of versions, links and
    names, and what a path means is a question to every file."""

    def __init__(self, files: list[str]) -> None:
        self._paths = Paths(files)
        self._programs = [f"/{file}" for file in files if not suffix(file)]  # bin/www, whose first line names node
        self._globs: dict[str, bool] = {}  # each package of a project may have the same ones
        self._folders = {""}
        self._stems: set[str] = set()  # src/cart.entity for src/cart.entity.ts
        for file in files:
            self._stems.add(posixpath.splitext(file)[0])
            folder = posixpath.dirname(file)
            while folder not in self._folders:
                self._folders.add(folder)
                folder = posixpath.dirname(folder)
        self._names = {posixpath.basename(path) for path in chain(self._stems, self._folders)}
        self._holders: dict[str, set[str]] = defaultdict(set)  # the name of a file or folder -> the folders that it stands in
        for path in chain(self._stems, self._folders - {""}):
            self._holders[posixpath.basename(path)].add(posixpath.dirname(path))

    def named_in(self, text: str) -> bool:
        """Whether a text of several words has one that may mean a file or a folder, from whatever folder: most are sentences."""
        return _has_piece(text, lambda name: name in self._names or posixpath.splitext(name)[0] in self._names)

    def holders(self, name: str) -> set[str]:
        """The folders with a file or folder of this name, which may have an ending."""
        return self._holders.get(name, set()) | self._holders.get(posixpath.splitext(name)[0], set())

    def is_module(self, word: str) -> bool:
        """Whether a word of a command is a module by its ending, or a program without one, from whatever folder."""
        path = "/" + re.sub(r"^(?:\.\.?/)+", "", posixpath.normpath(word))
        return _SOURCE.search(word) is not None or any(program.endswith(path) for program in self._programs)

    def is_folder(self, path: str) -> bool:
        return path in self._folders

    def may_be(self, folder: str, text: str) -> bool:
        """Whether *text*, a path or a glob from *folder*, can mean one of them."""
        path = posixpath.normpath(posixpath.join(folder, text))
        start = fixed_start(path)
        if start != path and not self.is_file(path):  # ``src/[id]/setup.ts`` is a file of that name
            if path not in self._globs:
                self._globs[path] = posixpath.dirname(start) in self._folders and any(self._paths.matching(_compiled(path)))
            return self._globs[path]
        return path in self._folders or self.is_file(path)

    def is_file(self, path: str) -> bool:
        return path not in self._folders and (path in self._stems or posixpath.splitext(path)[0] in self._stems)


class _Output:
    """The folders that the builds of the project write to. Which packages there are is known from the list of its files: to ask for one in
    each folder that a text may mean would note thousands of names, and every update looks at each of them again."""

    def __init__(self, root: Path, resolver: ModuleResolver) -> None:
        self._resolver = resolver
        self._packages = {"", *(posixpath.dirname(path.relative_to(root).as_posix()) for path in repo_files.named(root, "package.json"))}

    def around(self, place: str) -> list[str]:
        """Those of the package that *place* is in."""
        while place not in self._packages:
            place = posixpath.dirname(place)
        home = self._resolver.package_around(posixpath.join(place, "package.json"))
        return [posixpath.join(home, folder) for folder in self._resolver.output_folders(home)]

    def sources_of(self, path: str) -> list[str]:
        """What is built into *path*, which may be a glob."""
        is_built = any(path.startswith(f"{folder}/") for folder in self.around(posixpath.dirname(path)))
        return self._resolver.sources_of(path) if is_built else []


def _has_piece(text: str, is_name: Callable[[str], bool]) -> bool:
    pieces = (piece for piece in (_PIECE.findall(text) if "/" in text or "." in text else ()) if "/" in piece or "." in piece)
    return any(is_name(piece.rstrip("/").rpartition("/")[2]) or fixed_start(piece) != piece for piece in pieces)


class _Said(NamedTuple):
    """What a configuration says that can mean a file or folder of the project."""

    values: list[tuple[str, tuple[str, ...], str]]  # see `_values`: those of one word
    commands: list[list[str]]
    folders: list[str]  # what may name a folder that a command runs in


@repo_files.asks_with_names
def _said(text: str, names: frozenset[str], file: str) -> _Said | None:
    """Of a configuration with the name *file*; None for one that has no say. *names*: those of the project's files and folders, each up to
    its first dot, so that what is built from a file has its name: a version, a sentence or a command on no file is not told."""
    return _all_said(text, names, file)


@functools.lru_cache(maxsize=1)
def _all_said(text: str, names: frozenset[str], file: str) -> _Said | None:
    data = _read(file, text)
    if (
        not isinstance(data, dict | list)
        or (isinstance(data, dict) and "compilerOptions" in data)
        or file.startswith(("tsconfig", "jsconfig"))
    ):
        return None
    commands: list[list[str]] = []
    if file == "package.json" and isinstance(data, dict):
        scripts = data.pop("scripts", None)
        commands += [[command] for command in scripts.values() if isinstance(command, str)] if isinstance(scripts, dict) else []
        data = {key: value for key, value in data.items() if key not in _OF_NPM}
    values: list[tuple[str, tuple[str, ...], str]] = []

    def is_name(name: str) -> bool:
        return repo_files.up_to_a_dot(name) in names  # that of "." and ".." is "", and they mean a folder

    known = names | {""}

    def ends_in_a_name(value: str) -> bool:
        return repo_files.up_to_a_dot(posixpath.basename(value.rstrip("/"))) in known

    for value, keys, top in _values(data):
        if isinstance(value, list) or _SPACE.search(value):
            command = value if isinstance(value, list) else [value]
            is_command = any("/" in one or "." in one for one in command) and any(map(_COMMAND.search, command))
            commands += [command] if is_command else []
        elif ("/" in value or "." in value) and (  # else it is no path: a file of translations has thousands
            ends_in_a_name(value) or _has_piece(value, lambda name: repo_files.up_to_a_dot(name) in known)
        ):
            values.append((value, keys, top))
    commands = [command for command in commands if any(_has_piece(one, is_name) for one in command)]
    folders = [value for value, _, _ in _values(data, folders=True) if isinstance(value, str) and ends_in_a_name(value)] if commands else []
    return _Said(values, commands, folders)


@repo_files.asks_with_names
def _line_of_value(text: str, names: frozenset[str], file: str, number: int) -> int:
    """The line of one of the values that :func:`_said` tells: by its number, for what is asked is kept beside the graph."""
    said = _all_said(text, names, file)
    return _line_of(said.values[number][0], text) if said is not None and number < len(said.values) else 0


@repo_files.asks_with_names
def _line_of_command(text: str, names: frozenset[str], file: str, number: int, part: int, start: int, end: int) -> int:
    """The line of one of the commands, or of a word of it where the command stands on none, as one of several lines."""
    said = _all_said(text, names, file)
    if said is None or number >= len(said.commands) or part >= len(said.commands[number]):
        return 0
    command = said.commands[number]
    return _line_of(command[0], text) or _line_of(command[part][start:end], text)


def _of_file(path: str, file: repo_files.Settings, output: _Output, sources: _Sources, mount: str) -> Iterator[Handed]:
    folder, name = posixpath.split(path)
    if (said := file.ask_with_names(_said, name)) is None:
        return

    def handed(value: str, line_of: Callable[[], int], names: tuple[str, ...], bases: Iterable[str]) -> Iterator[Handed]:
        if not ("/" in value or "." in value):
            return
        found = _ROOT.sub("", value)
        if not _PATH.fullmatch(found) or not ("/" in found or "." in found) or "://" in found:
            return
        paths = {posixpath.normpath(posixpath.join(base, found)): None for base in bases}
        compiled = [source for one in paths if not one.startswith(("..", "/")) for source in output.sources_of(one)]
        meant = [(found, those)] if (those := [base for base in bases if sources.may_be(base, found)]) else []
        meant += [(one, [""]) for one in compiled if sources.may_be("", one)]  # `dist/migrations/*.js` of a build means its sources
        if meant:
            line = line_of() or 1
            alias = () if any(map(sources.is_file, paths)) else names  # an alias of one file is a use of it
            for one, where in meant:
                by = tuple(mount + base for base in where)
                yield Handed(one, by, f"is named in {mount}{path}:{line}", mount + path, alias, is_setting=True)

    def line_of_value(number: int) -> int:
        return file.ask_with_names(_line_of_value, name, number)

    def line_of_word(word: str, number: int) -> int:
        pieces = ((part, piece.find(word)) for part, piece in enumerate(said.commands[number]))
        # a word with a quote inside it stands nowhere as it is
        place = next(((part, start, start + len(word)) for part, start in pieces if start >= 0), (0, 0, 0))
        return file.ask_with_names(_line_of_command, name, number, *place)

    for number, (value, names, top) in enumerate(said.values):
        bases = (posixpath.normpath(posixpath.join(folder, top)) if top else folder, folder, "")
        yield from handed(value, functools.partial(line_of_value, number), names, dict.fromkeys(bases))
    commands = [(number, command) for number, command in enumerate(said.commands) if any(map(sources.named_in, command))]
    # ``working-directory: packages/api``, ``build: ./api``: a command may run in any folder that its file names
    named = {posixpath.normpath(posixpath.join(base, value)) for value in (said.folders if commands else ()) for base in (folder, "")}
    places = _Places({place for place in named if place != "." and sources.is_folder(place)}, sources, output)
    asked = set[str]()
    for number, command in commands:
        for word, went in _words(command, sources.is_module):
            if not ("/" in word or "." in word) or posixpath.normpath(word) == ".":  # a command on the whole folder names nothing in it
                continue
            line_of = functools.partial(line_of_word, word, number)
            yield from handed(word, line_of, (), dict.fromkeys((folder, "")))
            beside = [posixpath.normpath(posixpath.join(base, place)) for place in went for base in (folder, "")]
            beside += places.of(word) if word not in asked else []
            asked.add(word)
            for place in dict.fromkeys(beside):  # not only the first of them where the path means a file
                yield from handed(word, line_of, (), (place,))


def _line_of(value: str, text: str) -> int:
    """The line of a file with a value as it is or as JSON writes it; 0 where it stands on none."""
    places = [at for way in dict.fromkeys((value, json.dumps(value)[1:-1])) if (at := text.find(way)) >= 0] if "\n" not in value else []
    return text.count("\n", 0, min(places)) + 1 if places else 0


class _Places:
    """The folders that a file names. It may name hundreds, with hundreds of commands: each word is tried where it can mean something."""

    def __init__(self, places: set[str], sources: _Sources, output: _Output) -> None:
        self._places, self._sources, self._output = places, sources, output

    def of(self, word: str) -> list[str]:
        first = posixpath.normpath(_ROOT.sub("", word)).partition("/")[0]
        if first == ".." or fixed_start(first) != first:  # a path that begins above the folder, or with a glob
            return sorted(self._places)
        return sorted(self._places & (self._sources.holders(first) | self._built.get(first, set())))

    @cached_property
    def _built(self) -> dict[str, set[str]]:
        """The first folder below a place on the way to what a build writes -> these places: ``dist``."""
        found: dict[str, set[str]] = defaultdict(set)
        for place in self._places:
            for folder in self._output.around(place):
                if folder.startswith(f"{place}/"):
                    found[folder[len(place) + 1 :].partition("/")[0]].add(place)
        return found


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
        return list(yaml.load_all(text, Loader=_YAML))
    except (ValueError, yaml.YAMLError, RecursionError):
        return None


def _words(command: Iterable[str], is_module: Callable[[str], bool], went: tuple[str, ...] = ()) -> Iterator[tuple[str, tuple[str, ...]]]:
    """(word, the folders that a ``cd`` before it goes to) of a command, which stands as one text or as a list of its words. What a command
    is given as one word may be a command itself: ``sh -c "npm run migrate && node -r ./src/tracing.ts"``."""
    runs = of_option = says = goes = False  # runs: the next source file is the one that is run, unless an option before it takes it
    is_first = True
    for word in command:
        if not word.strip(_SIGNS):
            runs = says = goes = False
        elif _SPACE.search(word):
            if not says:
                yield from _words(_split(word), is_module, went)
        elif goes:
            went, goes = (*went, word, *([posixpath.join(went[-1], word)] if went else [])), False
        elif is_first and word == "cd":
            goes = True
        elif is_first and word in _SAYS:
            says = True
        elif word in _RUNS:
            runs = True
        elif runs and not of_option and not word.startswith("-") and is_module(word):
            runs = False
        elif not says:
            for each in word.rpartition("=")[2].split(","):  # `--require=a,b`, `NODE_OPTIONS=--import=./a.mjs`
                yield each, went
        of_option = word.startswith("-") and "=" not in word
        is_first = not word.strip(_SIGNS)


def _split(command: str) -> list[str]:
    """The words of a command and the signs between two, as a shell parts them."""
    command = command.replace("\\\n", " ")
    parts = shlex.shlex(command, posix=True, punctuation_chars=_SIGNS)
    parts.whitespace, parts.whitespace_split, parts.commenters = _BLANKS, True, ""
    try:
        return list(parts)
    except ValueError:  # a quote that nothing closes
        return re.findall(r"\n|[^\s]+", command)


_VALUE_TYPES = (str, dict, list)


def _values(data: Any, *, folders: bool = False) -> Iterator[tuple[str | list[str], tuple[str, ...], str]]:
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
                # A plain string can name a working folder, but only a command needs those.
                todo += [
                    (each, (str(key),), top)
                    for key, each in reversed(value.items())
                    if type(each) in _VALUE_TYPES
                    and (folders or not isinstance(each, str) or "." in each or "/" in each)
                    and not _LOOKED_AT.search(str(key))
                ]
                continue
            if all(isinstance(each, str) for each in value) and any(each.startswith("-") or _SPACE.search(each) for each in value):
                # one command by its words, ``[node, -r, ./a.ts]``, or one on each line
                yield (value if any(each.startswith("-") for each in value) else ["\n".join(value)]), (), top
            if len(value) == 2 and all(isinstance(each, str) for each in value):  # ["@", "./src"]
                todo += [(value[1], (*names[:1], value[0]), top), (value[0], (*names[:1], value[1]), top)]
            else:
                todo += [(each, names[:1], top) for each in reversed(value) if type(each) in _VALUE_TYPES]
