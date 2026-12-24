"""Which language a file is written in: by its ending, and for a file without one by the program that its first line names.

``#!/usr/bin/env python3`` is all that says what a command such as ``bin/deploy`` is written in. The line is read where files are
listed, and the answer is kept on the File node and on the symbols of the file (``metadata["language"]``): it belongs to one
revision, as the text does. Whoever has a node asks :func:`is_written_in`, and no one asks a path for its ending.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import stat
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from code_intel.models import Node
    from pipeline.languages.base import LanguagePlugin

LANGUAGE = "language"
_LONGEST = 256  # bytes that Linux reads of the line (BINPRM_BUF_SIZE, include/uapi/linux/binfmts.h)
_VERSION = re.compile(r"(?:\d[\d.]*[a-z]*)?(?:\.exe)?$")  # python3.12, pypy3, python3.13t and python3.6m (PEP 3149, 703)
_SPLIT = re.compile(r"(?:-[0iv]*S|--split-string(?:=|$))(.*)")
_TAKES_A_VALUE = ("-u", "--unset", "-C", "--chdir", "-P")
_SETTING = re.compile(r"\w+=")


def suffix(path: str) -> str:
    """``PurePath(path).suffix``, for a list of every file: without an object for each one."""
    name = path.rpartition("/")[2]
    dot = name.rfind(".")
    return name[dot:] if 0 < dot < len(name) - 1 else ""


def program(start: bytes) -> str | None:
    """The program that runs a file which begins so, without its folder and version: ``python`` for ``#!/usr/bin/env python3.12``."""
    if not start.startswith(b"#!"):
        return None
    line = start[2:].split(b"\n", 1)[0].decode("utf-8", errors="replace")
    try:
        words = shlex.split(line)
    except ValueError:  # a quote without its other half
        words = line.split()
    if words and words[0].rpartition("/")[2] == "env":
        words = _started_by_env(words[1:])
    name = _VERSION.sub("", words[0].rpartition("/")[2]) if words else None
    return _started_by_uv(words[1:]) if name == "uv" else name


def _started_by_env(words: list[str]) -> list[str]:
    """What ``env`` starts: the first word that is no option, no value of one and no setting (GNU coreutils and FreeBSD, "env")."""
    while words:
        if split := _SPLIT.match(words[0]):  # its text is split into words, which are read as if they stood here
            words = [*split[1].split(), *words[1:]]
        elif words[0].startswith("-"):
            words = words[2 if words[0] in _TAKES_A_VALUE else 1 :]
        elif _SETTING.match(words[0]):
            words = words[1:]
        else:
            break
    return words


def _started_by_uv(words: list[str]) -> str | None:
    """``uv run --script`` runs the file with Python, and ``uv run python`` starts it by name (docs.astral.sh/uv, "Running scripts"). The
    values of options stand among the words, so Python counts wherever it is named, and any other program as none."""
    at = words.index("run") if "run" in words else 0
    if (not at and words[:1] != ["run"]) or (at and _is_plain(words, at - 1)):
        return None  # ``uv tool run`` is another command
    rest = words[at + 1 :]
    short = "-s" in rest and all(word.startswith("-") for word in rest[: rest.index("-s")])
    named = any(_VERSION.sub("", word.rpartition("/")[2]) == "python" for word in rest)
    return "python" if "--script" in rest or short or named else None


def _is_plain(words: list[str], at: int) -> bool:
    """Whether a word is neither an option nor the value of one."""
    return not words[at].startswith("-") and not (at and words[at - 1].startswith("-") and "=" not in words[at - 1])


def language_of(root: Path, plugins: Iterable[LanguagePlugin]) -> Callable[[str], str | None]:
    """For the files of a repository without an ending: the id of the plug-in whose program the first line names. None for any other
    file, for one that cannot be read, and for a program that no plug-in states. A link to a file is no file of its own."""
    programs = {name: plugin.id for plugin in plugins for name in _programs(plugin)}

    def ask(rel_path: str) -> str | None:
        if suffix(rel_path):
            return None
        path = f"{root}/{rel_path}"
        try:
            there = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISREG(there.st_mode):  # a submodule's folder, too
            return None
        name = _program_of(path, there.st_mtime_ns, there.st_ctime_ns, there.st_size, there.st_ino)
        return programs.get(name) if name is not None else None

    return ask


@functools.lru_cache(maxsize=1 << 16)
def _program_of(path: str, *_stamp: int) -> str | None:
    """One build lists the files several times, and opens each of them once."""
    try:
        with open(path, "rb") as stream:
            return program(stream.read(_LONGEST))
    except OSError:
        return None


def _programs(plugin: LanguagePlugin) -> frozenset[str]:
    return getattr(plugin, "programs", frozenset())  # one from elsewhere may be older than this field


def is_written_in(node: Node, language: str, endings: tuple[str, ...]) -> bool:
    """Whether a file, or the file of a symbol, is of a language: by one of its ``endings``, or by its first line."""
    return node.file_path.endswith(endings) or (node.metadata is not None and node.metadata.get(LANGUAGE) == language)


def is_python(node: Node) -> bool:
    return is_written_in(node, "python", (".py",))


def language_of_text(path: str, text: str | bytes) -> str | None:
    """The language of a file without an ending where there is only its text: of a diff, or of a file on the disk."""
    from pipeline.languages import load_plugins  # the plug-ins are built on this module

    name = None if suffix(path) else program(text[:_LONGEST].encode() if isinstance(text, str) else text[:_LONGEST])
    return next((plugin.id for plugin in load_plugins() if name in _programs(plugin)), None) if name is not None else None


def is_program(path: str) -> bool:
    """Whether the first line of a file without an ending names a language now: for one that was written a moment ago, whose stamp may not
    tell it from what it was before."""
    try:
        return language_of_text(path, Path(path).read_bytes()) is not None
    except OSError:
        return False


def is_python_text(path: str, text: str | bytes) -> bool:
    return path.endswith(".py") or language_of_text(path, text) == "python"


def as_written(node: Node) -> str:
    """The path of a node's file as it would be with the ending of its language (``bin/ship.py``), for whoever goes by endings."""
    return with_ending(node.file_path, (node.metadata or {}).get(LANGUAGE))


def as_text_says(path: str, text: str | bytes) -> str:
    """The same where there is only the text of the file."""
    return with_ending(path, language_of_text(path, text))


def with_ending(path: str, language: str | None) -> str:
    """The same where the ``language`` that the first line names is known."""
    from pipeline.languages import get_plugin  # the plug-ins are built on this module

    plugin = get_plugin(language) if language and not suffix(path) else None
    return path + min(plugin.extensions) if plugin is not None else path
