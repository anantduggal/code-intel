"""Where a Dockerfile puts files of the project that lie elsewhere: ``COPY docker/proxy.ts ./src`` (https://docs.docker.com/reference/dockerfile/#copy).

A framework finds a file by its place, and what is built is the image, not the repository. The project stands in the image where the
whole of it is copied to (``COPY . .``), else in the ``WORKDIR``.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import subprocess
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from fnmatch import fnmatchcase
from pathlib import Path

from pipeline import repo_files
from pipeline.scan import tracked_files

_DOCKERFILE = re.compile(r"(?:^|/)(?:(?:Dockerfile|Containerfile)(?:\.[^/]+)?|[^/]+\.(?:Dockerfile|dockerfile))$")
_INSTRUCTION = re.compile(r"^\s*(FROM|WORKDIR|ARG|ENV|COPY|ADD)\s+(\S.*?)\s*$", re.IGNORECASE)
_VARIABLE = re.compile(r"\$(?:\{(?P<name>\w+)(?::?(?P<sign>[-+])(?P<word>[^}]*))?\}|(?P<plain>\w+))")
_FLAG = re.compile(r"--\S+\s*")


def copied_places(repo_path: Path) -> dict[str, set[str]]:
    """A project's file -> the places, relative to the project, where a Dockerfile puts it besides its own."""
    try:
        files = tracked_files(repo_path)
    except (OSError, subprocess.CalledProcessError):
        return {}
    dockerfiles = list(filter(_DOCKERFILE.search, files))
    repo_files.look_for("Dockerfile", "Containerfile", endings=(".Dockerfile", ".dockerfile"))
    for folder in {"", *map(posixpath.dirname, dockerfiles)}:  # one that is added next to them: ``Dockerfile.web``
        repo_files.look_for_module(posixpath.join(folder, "Dockerfile"))
        repo_files.look_for_module(posixpath.join(folder, "Containerfile"))
    out: dict[str, set[str]] = defaultdict(set)
    project_files = _Files(files)
    for dockerfile in dockerfiles:
        file_of_it = repo_files.settings(repo_path, repo_path / dockerfile, most=None)
        for sources, image_path, is_folder, project in file_of_it.ask(_all_copies) if file_of_it is not None else ():
            place = posixpath.relpath(image_path, project)
            if place.startswith(".."):
                continue
            # the folder that is built is the project's, or the one of the Dockerfile
            for around in {"", posixpath.dirname(dockerfile)}:
                for file, to in _placed(
                    [posixpath.join(around, s) for s in sources], posixpath.join(around, place), is_folder, project_files
                ):
                    if to != file:
                        out[file].add(to)
    return out


class _Files:
    """A project's files, sorted: a large project has many Dockerfiles, so no ``COPY`` looks at every file."""

    def __init__(self, files: Iterable[str]) -> None:
        self._sorted = sorted(files)
        self._known = frozenset(self._sorted)

    def below(self, folder: str) -> Iterator[str]:
        for at in range(bisect_left(self._sorted, f"{folder}/"), len(self._sorted)):
            if not self._sorted[at].startswith(f"{folder}/"):
                return
            yield self._sorted[at]

    def copied(self, source: str) -> Iterator[tuple[str, str]]:
        """(file, its path below the source, "" for the source itself): of a folder the contents are copied, not the folder."""
        for path in self._matching(source) if "*" in source or "?" in source else (source,):
            if path in self._known:
                yield path, ""
            yield from ((file, file[len(path) + 1 :]) for file in self.below(path))

    def _matching(self, pattern: str) -> list[str]:
        """The files and folders that a pattern means; its ``*`` stays inside one folder."""
        found = [""]
        for part in pattern.split("/"):
            found = [
                f"{start}{name}"
                for start in (f"{path}/" if path else "" for path in found)
                for name in self._names(start)
                if fnmatchcase(name, part)
            ]
        return found

    def _names(self, start: str) -> Iterator[str]:
        """What lies in the folder ``start``, which ends with a slash or is empty."""
        at = bisect_left(self._sorted, start)
        while at < len(self._sorted) and self._sorted[at].startswith(start):
            name, slash, _ = self._sorted[at][len(start) :].partition("/")
            yield name
            at = bisect_left(self._sorted, f"{start}{name}{chr(ord('/') + 1)}", at) if slash else at + 1  # behind all of the folder


def _placed(sources: list[str], place: str, is_folder: bool, files: _Files) -> Iterator[tuple[str, str]]:
    """(file, where it comes to stand) for one ``COPY``."""
    place = posixpath.normpath(place)
    is_folder = is_folder or len(sources) > 1 or place == "." or next(files.below(place), None) is not None
    for source in map(posixpath.normpath, sources):
        if source in (".", place):  # the whole project, or what is copied to its own place: nothing moves
            continue
        for file, below in files.copied(source):
            yield file, posixpath.normpath(posixpath.join(place, below or posixpath.basename(file)) if below or is_folder else place)


@repo_files.asks
def _all_copies(text: str) -> list[tuple[list[str], str, bool, str]]:
    return list(_copies(text))


def _copies(text: str) -> Iterator[tuple[list[str], str, bool, str]]:
    """(sources, path in the image, whether it is written as a folder, where the project stands in the image) for every ``COPY`` of files
    of the project."""
    stages: dict[str, tuple[str, str | None]] = {}  # name -> its working folder, and where it has the project
    stage, workdir, project = "", "/", None
    values: dict[str, str] = {}
    text = re.sub(r"\\[ \t]*\r?\n", "", re.sub(r"^\s*#.*$\n?", "", text, flags=re.MULTILINE))  # a comment may stand inside an instruction
    for line in text.splitlines():
        if (found := _INSTRUCTION.match(line)) is None:
            continue
        word, said = found[1].upper(), found[2]
        if word == "FROM":
            names = [part for part in _words(said, values) if not part.startswith("--")]
            workdir, project = stages.get(names[0].lower() if names else "", ("/", None))  # half-written: no image
            stage = names[2].lower() if len(names) > 2 else ""
        elif word == "WORKDIR":
            workdir = posixpath.normpath(posixpath.join(workdir, " ".join(_words(said, values))))
        elif word == "ENV" and "=" not in said.split()[0]:  # ``ENV WHERE src``, the older form for one variable
            name, *value = _words(said, values)
            values[name] = " ".join(value)
        elif word in ("ARG", "ENV"):
            values |= {name: value for name, eq, value in (part.partition("=") for part in _words(said, values)) if eq}
        else:
            parts = _arguments(said, values)
            if parts is None or len(parts) < 2 or any("$" in part for part in parts):
                continue
            *sources, target = parts
            image_path = posixpath.normpath(posixpath.join(workdir, target))
            if sources in (["."], ["./"]):
                project = image_path
            else:
                yield [s.lstrip("/") for s in sources], image_path, target.endswith("/"), project or workdir
        if stage:
            stages[stage] = workdir, project


def _words(said: str, values: Mapping[str, str]) -> list[str]:
    """The words of an instruction without their quotes, with the variables that the Dockerfile gives a value; the others stay as they are."""
    try:
        words = shlex.split(said)
    except ValueError:  # a quote that is not closed yet
        words = said.split()
    return [_filled(word, values) for word in words]


def _filled(text: str, values: Mapping[str, str]) -> str:
    def value(found: re.Match[str]) -> str:
        """``$NAME``, ``${NAME}``, ``${NAME:-otherwise}`` and ``${NAME:+instead}``"""
        held = values.get(found["name"] or found["plain"])
        if found["sign"] is None:
            return found[0] if held is None else held
        return (held or found["word"]) if found["sign"] == "-" else (found["word"] if held else "")

    return _VARIABLE.sub(value, text)


def _arguments(said: str, values: Mapping[str, str]) -> list[str] | None:
    """The sources and the target of a ``COPY``; None where they are not of the project (``--from``)."""
    while flag := _FLAG.match(said):
        if flag[0].startswith("--from"):
            return None
        said = said[flag.end() :]
    if not said.startswith("["):
        return _words(said, values)
    try:
        listed = json.loads(said)
    except ValueError:
        return None
    return [_filled(part, values) for part in listed] if all(isinstance(part, str) for part in listed) else None
