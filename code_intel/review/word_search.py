"""Where names stand in a project's text: one search of git for all of them.

git tries every pattern on every line. With a pattern for each name, 80 names in a project of 6,000 Python files took minutes, so
all names go into as few patterns as they fit in. Every search for more than one name goes through here.
"""

from __future__ import annotations

import glob
import os
import posixpath
import re
import sys
import tempfile
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from fnmatch import fnmatchcase
from functools import cache, lru_cache
from itertools import groupby
from pathlib import Path

from code_intel.review.snapshot import GitTooSlow, git, hidden_files
from code_intel.review.sources import WORKTREE

#: The most characters of one pattern. PCRE2 compiles at most 64K units for one ("pcre2limits"), and a name takes a few more than it
#: has characters.
_PATTERN_CHARS = 16_000
#: How deep the choices of one pattern stand in each other. PCRE2 takes 250 ("pcre2limits"), and deeper than this no search was quicker.
_DEEPEST = 4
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


@lru_cache(1 << 17)
def spelled(name: str) -> tuple[str, ...]:
    """The words of a name: ``--no-capture``, ``no_capture``, ``noCapture`` and ``NO_CAPTURE`` have the same."""
    return tuple(word.lower() for word in _WORDS.findall(name))


#: A word of a name: capitals that no small letter follows (``HTTP`` of ``HTTPProxy``), a capital and small letters, small ones, digits.
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def spelled_groups(folder: Path, head: str | None, names: Iterable[str], *paths: str) -> Iterator[tuple[str, Iterator[tuple[int, bytes]]]]:
    """Grouped raw rows for names with any casing or word separators."""
    wanted = sorted({"[-_]?".join(words) for name in names if (words := spelled(name))})
    if not wanted:
        return
    kind, before, after = ("-P", r"(?<!\w)", r"(?!\w)") if _knows_perl() else ("-E", "(^|[^[:alnum:]_])", "($|[^[:alnum:]_])")
    patterns = (arg for group in _fitting(wanted) for arg in ("-e", f"{before}({'|'.join(group)}){after}"))
    yield from matching_groups(folder, head, ["-i", kind, *patterns], *paths)


def groups_with(folder: Path, head: str | None, names: Iterable[str], *paths: str) -> Iterator[tuple[str, Iterator[tuple[int, bytes]]]]:
    """:func:`lines_with` with the rows grouped by file and their text left as bytes."""
    wanted = sorted(set(names))
    if wanted:
        yield from matching_groups(folder, head, _perl(wanted) if _knows_perl() else _extended(wanted), *paths)


_GROUP_LINE = re.compile(rb"(\d+)\0([^\n]*)\n")


def _group_lines(data: bytes, start: int, end: int) -> Iterator[tuple[int, bytes]]:
    for row in _GROUP_LINE.finditer(data, start, end):
        yield int(row[1]), row[2].removesuffix(b"\r")


def _grep_groups(folder: Path, *args: str) -> Iterator[tuple[bytes, Iterator[tuple[int, bytes]]]]:
    """One path per file. Read the first row's NUL before splitting its header so LF in a path still belongs to the path."""
    data = git(folder, *args, ok=(0, 1), env=_ASCII_WORDS, binary=True, timeout=120)
    assert isinstance(data, bytes)
    start = 0
    while start < len(data):
        zero = data.index(b"\0", start)
        name_end = data.rindex(b"\n", start, zero)
        separator = data.find(b"\n\n", zero)
        end = len(data) if separator == -1 else separator + 1
        yield data[start:name_end], _group_lines(data, name_end + 1, end)
        start = end + 1


def matching_groups(
    folder: Path, head: str | None, patterns: Iterable[str], *paths: str
) -> Iterator[tuple[str, Iterator[tuple[int, bytes]]]]:
    """Read a Git match by file. Callers can skip a file or consume its rows without decoding text."""
    at = ["--no-index"] if head is None else ["--untracked"] if head == WORKTREE else []
    rev = [head] if head is not None and head != WORKTREE else []
    args = ("grep", "-z", "-n", "-I", "--heading", "--break", *patterns)
    hidden = {os.fsencode(name) for name in hidden_files(folder)} if head == WORKTREE else set[bytes]()
    before = f"{head}:".encode() if rev else b""
    for path, rows in _grep_groups(folder, *args, *at, *rev, "--", *paths):
        if path not in hidden:
            yield path.removeprefix(before).decode(errors="replace"), rows
    if hidden:
        for path, rows in _grep_groups(folder, *args, "--cached", "--", *paths):
            if path in hidden:
                yield path.decode(errors="replace"), rows


def locations_with(folder: Path, head: str | None, names: Iterable[str], *paths: str) -> dict[str, list[tuple[str, int]]]:
    """One project search for the per-name locations of the requested names."""
    wanted = sorted(set(names))
    out: defaultdict[str, list[tuple[str, int]]] = defaultdict(list)
    if not wanted:
        return out
    if all(re.fullmatch(r"[A-Za-z0-9_]+", name) for name in wanted):
        patterns = _perl(wanted) if _knows_perl() else _extended(wanted)
        for path, rows in matching_groups(folder, head, ("-o", *patterns), *paths):
            seen: dict[str, int] = {}
            for line, text in rows:
                name = text.decode("ascii")
                if seen.get(name) != line:
                    seen[name] = line
                    out[name].append((path, line))
        return out
    patterns_by_name = {name: re.compile(rb"(?<!\w)" + re.escape(os.fsencode(name)) + rb"(?!\w)") for name in wanted}
    for path, rows in groups_with(folder, head, wanted, *paths):
        for line, text in rows:
            for name, pattern in patterns_by_name.items():
                if pattern.search(text):
                    out[name].append((path, line))
    return out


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
    folder: Path, head: str | None, pattern: str, files: Collection[str], *, most: int
) -> tuple[dict[str, int], list[tuple[str, int, int, str]]]:
    """For a regular expression (Perl's, where git knows those): how many lines match in each of these *files* (of all, where none is named), and
    each of them with its path, its number, the character at which the match begins and its text; none of them where there are more than *most*,
    which would fill the memory for nobody. git alone reads the pattern: in another program it could mean another thing, and run without an end. It
    reads these files alone: one line that is too much for it ends the whole search."""
    at = ["--no-index"] if head is None else ["--untracked"] if head == WORKTREE else []
    rev = [head] if head is not None and head != WORKTREE else []
    look = ("-I", "-P" if _knows_perl() else "-E", "-e", pattern)
    hidden = {os.fsencode(name) for name in hidden_files(folder)} if head == WORKTREE else set[bytes]()
    before = f"{head}:".encode() if rev else b""

    def rows(row: bytes, files: Collection[str], *how: str) -> Iterator[tuple[str, list[bytes]]]:
        for group in _fitting(files) if files else [[]]:
            paths, meant = [_for_git(file) for file in group], set(group)
            said = git(folder, "grep", "-z", *how, *look, *at, *rev, "--", *paths, ok=(0, 1), env=_LETTERS, binary=True)
            held = git(folder, "grep", "-z", *how, *look, "--cached", "--", *paths, ok=(0, 1), env=_LETTERS, binary=True) if hidden else b""
            assert isinstance(said, bytes) and isinstance(held, bytes)
            found = [m for m in re.findall(row, said) if m[0] not in hidden]
            for path, *rest in found + [m for m in re.findall(row, held) if m[0] in hidden]:  # of what the user hides, what git holds
                name = path.removeprefix(before).decode(errors="replace")
                if not meant or name in meant:
                    yield name, rest

    counts = {name: int(many) for name, (many,) in rows(rb"([^\0]+)\0(\d+)\n?", files, "-c")}
    if sum(counts.values()) > most:
        return counts, []
    found = []
    line_of = rb"([^\0]+)\0(\d+)\0(\d+)\0([^\n]*)\n?"  # it can have a zero byte
    for name, (line, column, text) in rows(line_of, counts if files else (), "-n", "--column"):
        first = len(text[: int(column) - 1].decode(errors="replace"))
        found.append((name, int(line), first, text.decode(errors="replace").removesuffix("\r")))
    return counts, found


def _for_git(file: str) -> str:
    """The name of a file as a pattern of git's. What is not ASCII stands for anything there: git can hold a name in other bytes than we have it, in
    latin-1 or with the accent apart. So its answer can have a file more."""
    return ":(glob)" + re.sub(r"[^ -[\]-~]+", "*", glob.escape(file))


_CHOICE = re.compile(r"(?<!\[)\{([^{},]*,[^{}]*)\}")  # of braces in braces the inner ones; without a comma they are a part of a name
_MOST_WAYS = 100  # to read one path


def files_meant(path: str, files: Collection[str]) -> Collection[str]:
    """The files that a path means, as people and other searches write one: a file or a folder with all that is in it; ``*`` inside of a name, ``**``
    over folders, ``{ts,tsx}`` and ``[ab]``; without a folder in it, a name at any depth. What a file of the project is really called comes first:
    a folder ``[id]`` or ``{{slug}}`` is that folder."""
    path = posixpath.normpath(path) if path else "."
    if path == ".":
        return files
    if called_so := [file for file in files if file == path or file.startswith(f"{path}/")]:
        return called_so
    names = "".join(f"/{file}/" for file in files)
    path = "/".join(re.sub(r"[*?[{]", r"[\g<0>]", part) if f"/{part}/" in names else part for part in path.split("/"))
    path = re.sub(r"\[[^]/]+\]", lambda found: glob.escape(found[0]) if found[0] in names else found[0], path).replace("[^", "[!")
    # the steps of each: whether folders can come before it ("**/", also the two stars of "**.ts"), and the name
    steps = re.compile(r"((?:\*\*+/+|\*(?=\*+[^*/]))*)([^/]+)")
    ways = [steps.findall(way) for way in _ways(path if "/" in path else f"**/{path}")]
    return [file for file in files if any(_leads_to(way, file) for way in ways if way)]


def _ways(path: str) -> list[str]:
    """*path* with each of the choices that its ``{a,b}`` give."""
    left, ways = [path], []
    while left:
        way = left.pop()
        if braces := _CHOICE.search(way):
            left += [way[: braces.start()] + choice.strip() + way[braces.end() :] for choice in braces[1].split(",")]
        else:
            ways.append(way)
        if len(left) + len(ways) > _MOST_WAYS:
            raise ValueError(f"The braces of this path stand for more than {_MOST_WAYS} paths: name fewer.")
    return ways


def _leads_to(way: list[tuple[str, str]], file: str) -> bool:
    """Whether the steps of a *way* lead to a file or to a folder above it. It goes over the names once, however many stars there are."""
    at = {0}  # how many of the steps can be done
    for name in file.split("/"):
        at = {n for n in at if way[n][0]} | {n + 1 for n in at if fnmatchcase(name, way[n][1])}
        if len(way) in at:
            return True
    return False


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
    for group in _fitting(names):
        yield from ("-P", "-e", rf"(?<!\w)(?:{_joined(group, _DEEPEST)})(?!\w)")


def _joined(names: list[str], deeper: int) -> str:
    """One choice of the sorted *names*, with what several begin with written once, as long as it may go *deeper*: ``test_(?:add|read)``. A git that
    does not compile Perl's patterns, as Apple's, tries each way of a choice at each word of the project."""
    ways = list[str]()
    for _, alike in groupby(names, key=lambda name: name[:1]):
        group = list(alike)
        if deeper and len(group) > 1:
            start = os.path.commonprefix([group[0], group[-1]])
            ways.append(f"{re.escape(start)}(?:{_joined([name[len(start) :] for name in group], deeper - 1)})")
        else:
            ways += map(re.escape, group)
    return "|".join(ways)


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
