"""Where names stand in a project's text: one search of git for all of them.

git tries every pattern on every line. With a pattern for each name, 80 names in a project of 6,000 Python files took minutes, so
all names go into as few patterns as they fit in. Every search for more than one name goes through here.
"""

from __future__ import annotations

import os
import posixpath
import re
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import cache
from itertools import groupby
from pathlib import Path

from code_intel.review.snapshot import GitTooSlow, git, hidden_files
from code_intel.review.sources import WORKTREE

#: The most characters of one pattern. PCRE2 compiles at most 64K units for one ("pcre2limits"), and a name takes a few more than it
#: has characters.
_PATTERN_CHARS = 16_000
#: A word is made of ASCII letters, digits and the underscore, as for ``git grep -w``, whatever the user's language is.
_ASCII_WORDS = {"LC_ALL": "C"}


#: The files whose name has no dot, as a pattern of git's (gitglossary, "pathspec"): it knows no "or" with an ending.
WITHOUT_AN_ENDING = ":(exclude,glob)**/*.*"


def lines_with(folder: Path, head: str | None, names: Iterable[str], *paths: str) -> list[tuple[str, int, str]]:
    """(path, line number, text) of each line that has one of *names* as a word, as ``git grep -w`` takes one: at the commit *head*, in
    the working tree (``WORKTREE``: with the new files that git does not ignore, and without what the user hides from git), or in a
    *folder* that is no repository (None). In
    *paths* (git's patterns), or everywhere."""
    wanted = sorted(set(names))
    return lines_matching(folder, head, _perl(wanted) if _knows_perl() else _extended(wanted), *paths) if wanted else []


def lines_matching(folder: Path, head: str | None, patterns: Iterable[str], *paths: str) -> list[tuple[str, int, str]]:
    """The same for git's own arguments that say what to look for."""
    at = ["--no-index"] if head is None else ["--untracked"] if head == WORKTREE else []
    rev = [head] if head is not None and head != WORKTREE else []
    args = ("grep", "-z", "-n", "-I", *patterns)
    found = grep_rows(folder, *args, *at, *rev, "--", *paths)
    hidden = {os.fsencode(name) for name in hidden_files(folder)} if head == WORKTREE else set[bytes]()
    if hidden:  # of these, what git holds
        found = [row for row in found if row[0] not in hidden]
        found += [row for row in grep_rows(folder, *args, "--cached", "--", *paths) if row[0] in hidden]
    before = f"{head}:" if rev else ""
    return [(path.decode(errors="replace").removeprefix(before), line, text) for path, line, text in found]


def places_matching(
    folder: Path, head: str | None, pattern: str, wanted: Callable[[str], bool], *, most: int
) -> tuple[dict[str, int], list[tuple[str, int, int, str]]]:
    """For a regular expression (Perl's, where git knows those): how many lines match in each of the files that are *wanted*, and each of them with
    its path, its number, the character at which the match begins and its text; none of them where there are more than *most*, which would fill the
    memory for nobody. git alone reads the pattern: in another program it could mean another thing, and run without an end. A path with wildcards
    is not given to git, whose own mean something else: it gets the names of the files."""
    at = ["--no-index"] if head is None else ["--untracked"] if head == WORKTREE else []
    rev = [head] if head is not None and head != WORKTREE else []
    look = ("-I", "-P" if _knows_perl() else "-E", "-e", pattern)
    hidden = {os.fsencode(name) for name in hidden_files(folder)} if head == WORKTREE else set[bytes]()

    def rows(row: bytes, how: tuple[str, ...], paths: Iterable[str] = ()) -> list[tuple[bytes, ...]]:
        said = git(folder, "grep", "-z", *how, *look, *at, *rev, "--", *paths, ok=(0, 1), env=_LETTERS, binary=True)
        held = git(folder, "grep", "-z", *how, *look, "--cached", "--", *paths, ok=(0, 1), env=_LETTERS, binary=True) if hidden else b""
        assert isinstance(said, bytes) and isinstance(held, bytes)
        found = [m for m in re.findall(row, said) if m[0] not in hidden]
        return found + [m for m in re.findall(row, held) if m[0] in hidden]  # of what the user hides, what git holds

    before = f"{head}:".encode() if rev else b""
    every = {path.removeprefix(before): int(many) for path, many in rows(rb"([^\0]+)\0(\d+)\n?", ("-c",))}
    counts = {path: many for path, many in every.items() if wanted(path.decode(errors="replace"))}
    named = {path.decode(errors="replace"): many for path, many in counts.items()}
    if sum(counts.values()) > most:
        return named, []
    # where all that matches is not too much it is read in one go, else the wanted files by their names
    groups = [[]] if sum(every.values()) <= most else _fitting(f":(literal){os.fsdecode(path)}" for path in counts)
    found = []
    for paths in groups:
        for path, line, column, text in rows(
            rb"([^\0]+)\0(\d+)\0(\d+)\0([^\n]*)\n?", ("-n", "--column"), paths
        ):  # a line can have a zero byte
            if (name := path.removeprefix(before)) in counts:
                first = len(text[: int(column) - 1].decode(errors="replace"))
                found.append((name.decode(errors="replace"), int(line), first, text.decode(errors="replace").removesuffix("\r")))
    return named, found


_WILD = re.compile(r"[*?\[{]")
_MOST_WILD = 12  # signs of a path that stand for something else


def files_meant(path: str, files: Collection[str]) -> Callable[[str], bool]:
    """Which files a path means, as people and other searches write one: a file or a folder with all that is in it; ``*`` inside of a name, ``**``
    over folders, ``{ts,tsx}`` and ``[ab]``; without a folder in it, a name at any depth. What a file of the project is really called comes first:
    a folder ``[id]`` or ``{{slug}}`` is that folder."""
    path = posixpath.normpath(path) if path else "."
    if path == ".":
        return lambda file: True
    if any(file == path or file.startswith(f"{path}/") for file in files):
        return lambda file: file == path or file.startswith(f"{path}/")
    if len(_WILD.findall(path)) > _MOST_WILD:
        raise ValueError(f"{path!r} has more than {_MOST_WILD} wildcards")
    anywhere = "" if "/" in path else "(?:.*/)?"
    meant = re.compile(f"{anywhere}{_as_regex(path, files)}(?:/.*)?", re.DOTALL)
    return lambda file: meant.fullmatch(file) is not None


def _as_regex(path: str, files: Collection[str]) -> str:
    out, n = "", 0
    while n < len(path):
        sign, rest = path[n], path[n:]
        if rest.startswith("**/"):
            out, n = out + "(?:[^/]+/)*", n + 3
        elif rest.startswith("**"):
            out, n = out + ".*", n + 2
        elif sign in "*?":
            out, n = out + ("[^/]*" if sign == "*" else "[^/]"), n + 1
        elif sign == "[" and (end := path.find("]", n + 2)) > 0 and not any(path[n : end + 1] in file for file in files):
            inside = path[n + 1 : end]
            no = inside[0] in "!^"
            out, n = out + f"[{'^/' if no else ''}{re.escape(inside[no:]).replace(chr(92) + '-', '-')}]", end + 1
        elif sign == "{" and (parts := _alternatives(path, n)) is not None:
            end, choices = parts
            out, n = out + f"(?:{'|'.join(_as_regex(choice.strip(), files) for choice in choices)})", end
        else:
            out, n = out + re.escape(sign), n + 1
    return out


def _alternatives(path: str, first: int) -> tuple[int, list[str]] | None:
    """Of ``{a,b}`` where it ends and what stands in it; None for braces without a comma, which are a part of a name."""
    depth, begins, choices = 0, first + 1, []
    for n in range(first, len(path)):
        depth += (path[n] == "{") - (path[n] == "}")
        if (path[n] == "," and depth == 1) or depth == 0:
            choices.append(path[begins:n])
            begins = n + 1
        if depth == 0:
            return (n + 1, choices) if len(choices) > 1 else None
    return None


#: In a pattern of a reader a letter is a letter, also one with an accent. git goes by the language of its environment.
_LETTERS = {"LC_ALL": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"}


def grep_rows(folder: Path, *args: str, env: Mapping[str, str] | None = _ASCII_WORDS, timeout: float = 120) -> list[tuple[bytes, int, str]]:
    """What ``git grep -z -n`` says. A name can hold a line break, so a row is read by its zero bytes: path, line, text up to its end."""
    said = git(folder, *args, ok=(0, 1), env=env, binary=True, timeout=timeout)  # 1: nothing matches
    rows = re.findall(rb"([^\0]+)\0(\d+)\0([^\n]*)\n?", said if isinstance(said, bytes) else said.encode())
    return [(path, int(line), text.decode(errors="replace").removesuffix("\r")) for path, line, text in rows]


def lines_naming(folder: Path, head: str | None, names: list[str], *paths: str) -> dict[str, dict[str, dict[int, str]]]:
    """:func:`lines_with`, by name: name -> path -> line number -> text. For names of Python and JavaScript: in a name, ``$`` is a letter."""
    out: defaultdict[str, defaultdict[str, dict[int, str]]] = defaultdict(lambda: defaultdict(dict))
    known = set(names)
    for path, line, text in lines_with(folder, head, names, *paths):
        for name in known.intersection(re.findall(r"[\w$]+", text)):
            out[name][path][line] = text
    return {name: dict(by_path) for name, by_path in out.items()}


@cache
def _knows_perl() -> bool:
    """Whether git was built with Perl's patterns (its ``USE_LIBPCRE``): it says so when it searches an empty folder by one."""
    with tempfile.TemporaryDirectory() as empty:
        try:
            git(Path(empty), "grep", "--no-index", "-P", "-e", "a", ok=(1,))
        except GitTooSlow:
            raise  # it did not say
        except RuntimeError:
            return False
    return True


def _perl(names: list[str]) -> Iterator[str]:
    for group in _fitting(map(re.escape, names)):
        yield from ("-P", "-e", rf"(?<!\w)(?:{'|'.join(group)})(?!\w)")


def _extended(names: list[str]) -> Iterator[str]:
    """The same lines, by the patterns that every git has, in about ten times the time. Such a pattern takes the longest name that
    fits: ``Cart.add`` would hide ``Cart`` in ``Cart.add_all``. The longer one has more characters that are of no word, so names with
    as many of them go together."""
    yield from ("-w", "-E")
    for _, alike in groupby(sorted(names, key=_marks), key=_marks):
        for group in _fitting(re.sub(r"([][().*+?{}|^$\\])", r"\\\1", name) for name in alike):
            yield from ("-e", "|".join(group))


def _marks(name: str) -> int:
    return len(re.findall(r"\W", name, re.ASCII))


def _fitting(names: Iterable[str]) -> Iterator[list[str]]:
    """*names* in groups, each as long as one pattern may be."""
    group: list[str] = []
    room = _PATTERN_CHARS
    for name in names:
        if group and len(name) + 1 > room:
            yield group
            group, room = [], _PATTERN_CHARS
        group.append(name)
        room -= len(name) + 1
    if group:
        yield group
