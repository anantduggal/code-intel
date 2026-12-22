"""What a C or C++ repository's build files say about its code's users outside it (dead code's roots, cfamily_roots.py).

Two facts, read from the build files beside the sources and in the directories above them (make, CMake, meson):
- **installed headers**: a library installs its public headers for other programs to include, so what they declare
  is the library's API. hiredis's Makefile runs `$(INSTALL) hiredis.h async.h read.h sds.h ...`; its CMake file has
  `install(FILES hiredis.h ...)`; lua's runs `$(INSTALL_DATA) $(TO_INC) $(INSTALL_INC)` with
  `TO_INC= lua.h luaconf.h lualib.h lauxlib.h`. Variables are expanded from the same file's assignments;
- **shared objects**: a directory whose build links one (`-shared`, `add_library(x SHARED|MODULE ..)`,
  `shared_library(..)`) is loaded by a host that looks its functions up by name (redis's example modules export
  `RedisModule_OnLoad`). That holds only where no source of the directory has a `main`: redis's `src/Makefile` links
  its TLS module with `-shared` beside the server's own `main`.
A build file is plain text here: nothing is run or configured.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from pipeline import repo_files

BUILD_FILES = ("GNUmakefile", "makefile", "Makefile", "Makefile.in", "Makefile.am", "CMakeLists.txt", "meson.build")
_INSTALL = re.compile(r"(?i)\binstall\w*")
_ASSIGN = re.compile(r"(?m)^[ \t]*(\w+)[ \t]*[:+?]?=[ \t]*((?:[^\n\\]|\\\n|\\.)*)")
_VAR = re.compile(r"\$[({](\w+)[)}]")
_HEADER = re.compile(r"[\w./*+-]+\.(?:h|hh|hpp|hxx|inc)\b")
_SHARED = re.compile(r"(?<![\w-])-shared\b|add_library\s*\([^)]*\b(?:SHARED|MODULE)\b|shared_(?:library|module)\s*\(")
_LOGICAL_LINE = re.compile(r"(?:[^\n\\]|\\\n|\\.)*")  # a make line and its continuations
_DEPTH = 4


class Repo(Protocol):
    """The repository's files by their path from its root (the plug-in's `_Sources`)."""

    root: Path

    def read_rel(self, rel: str) -> bytes: ...

    def read_source(self, rel: str) -> bytes: ...

    def names_in(self, rel_dir: str) -> list[str]: ...


def _parents(directory: str) -> list[str]:
    """The directory and each one above it, up to the repository root ("")."""
    out = [directory]
    while directory:
        directory = posixpath.dirname(directory)
        out.append(directory)
    return out


class _BuildFile:
    """One directory's build files, as text: the headers they install, and whether they link a shared object."""

    def __init__(self, rel: str, text: str) -> None:
        self.rel = rel
        self.shared = bool(_SHARED.search(text))
        variables = {m.group(1): m.group(2).replace("\\\n", " ") for m in _ASSIGN.finditer(text)}
        self.installs = {h for chunk in _install_chunks(text) for h in _HEADER.findall(_expand(chunk, variables, 0))}

    def install(self, header: str) -> bool:
        """Whether this build installs ``header`` (its path from the build file's directory)."""
        name = posixpath.basename(header)
        return any(fnmatch.fnmatch(header, h) if "*" in h else posixpath.basename(h) == name for h in self.installs)


def _install_chunks(text: str) -> Iterable[str]:
    """Each install command: a make line with its continuations, or a CMake/meson `install(...)` call."""
    for m in _INSTALL.finditer(text):
        rest = text[m.end() :]
        if rest.lstrip(" \t").startswith("("):
            depth, end = 0, len(rest)
            for i, ch in enumerate(rest):
                depth += {"(": 1, ")": -1}.get(ch, 0)
                if ch == ")" and depth == 0:
                    end = i
                    break
            yield rest[:end]
        else:
            line = _LOGICAL_LINE.match(rest)
            yield line.group().replace("\\\n", " ") if line is not None else ""


def _expand(chunk: str, variables: dict[str, str], depth: int) -> str:
    """``$(VAR)`` and ``${VAR}`` replaced by their values in the same file; unknown ones by nothing."""
    if depth >= _DEPTH:
        return _VAR.sub("", chunk)
    return _VAR.sub(lambda m: _expand(variables.get(m.group(1), ""), variables, depth + 1), chunk)


class Builds:
    """The build files of the directories that hold the repository's C and C++ files, and of those above them."""

    def __init__(self, source_dirs: Iterable[str], repo: Repo) -> None:
        self.by_dir: dict[str, _BuildFile] = {}
        self._installers: dict[str, str | None] = {}
        for d in {p for s in source_dirs for p in _parents(s)}:
            names = set(repo.names_in(d))  # listed, not guessed: a case-insensitive disk opens `makefile` as `Makefile`
            rels = [posixpath.join(d, n) for n in BUILD_FILES if n in names]
            found = [(rel, repo.read_rel(rel).decode("utf-8", "replace")) for rel in rels]
            if found:
                self.by_dir[d] = _BuildFile(found[0][0], "\n".join(t for _, t in found))
        repo_files.look_for_listed(repo.root, *BUILD_FILES)

    def installer(self, header: str) -> str | None:
        """The build file that installs a header (its path from the repository root), if one does."""
        if header not in self._installers:
            builds = (self.by_dir.get(d) for d in _parents(posixpath.dirname(header)))
            found = (
                b
                for b, d in zip(builds, _parents(posixpath.dirname(header)), strict=True)
                if b is not None and b.install(posixpath.relpath(header, d or "."))
            )
            self._installers[header] = next((b.rel for b in found), None)
        return self._installers[header]

    def nearest(self, path: str) -> str | None:
        """The directory of the build file nearest above a source file."""
        return next((d for d in _parents(posixpath.dirname(path)) if d in self.by_dir), None)

    def shared(self, directory: str) -> str | None:
        """The build file of a directory, if it links a shared object."""
        build = self.by_dir.get(directory)
        return build.rel if build is not None and build.shared else None
