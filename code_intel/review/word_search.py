"""Where names stand in a project's text: one search of git for all of them.

git tries every pattern on every line. With a pattern for each name, 80 names in a project of 6,000 Python files took minutes, so
all names go into as few patterns as they fit in. Every search for more than one name goes through here.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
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
    if not wanted:
        return []
    at = ["--no-index"] if head is None else ["--untracked"] if head == WORKTREE else []
    rev = [head] if head is not None and head != WORKTREE else []
    patterns = _perl(wanted) if _knows_perl() else _extended(wanted)
    args = ("grep", "-z", "-n", "-I", *patterns)
    found = grep_rows(folder, *args, *at, *rev, "--", *paths)
    hidden = {os.fsencode(name) for name in hidden_files(folder)} if head == WORKTREE else set[bytes]()
    if hidden:  # of these, what git holds
        found = [row for row in found if row[0] not in hidden]
        found += [row for row in grep_rows(folder, *args, "--cached", "--", *paths) if row[0] in hidden]
    before = f"{head}:" if rev else ""
    return [(path.decode(errors="replace").removeprefix(before), line, text) for path, line, text in found]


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
