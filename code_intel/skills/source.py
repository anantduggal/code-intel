"""Where a word appears in a repository's source, and what the code around each match is: lexical facts, no graph.

Why a module of its own: ``sites`` has to tell a call from a mention in a docstring, and credit a call inside a nested
function to that function. Python answers exactly from its own parser (``ast`` for scopes and imports, ``tokenize`` for
strings and comments); other languages answer from line patterns. Both answer the same questions (`SourceView`), so
the code that joins text with the graph never branches on language.

When a line pattern cannot be sure a match is prose, it says code: a code use stays open for the reader, while prose
is closed, so a wrong "prose" could hide a caller.
"""

from __future__ import annotations

import ast
import functools
import heapq
import itertools
import mmap
import os
import re
import subprocess
from array import array
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, AnyStr, NamedTuple, Protocol

from code_intel.constants import PYTHON_EXTENSIONS
from code_intel.mcp.code import _tree
from code_intel.skills.grammar import Home, Stands, home_of, names_a_module, node_at, only_looks_at_it, stands_at, takes_the_member
from pipeline.languages.of_file import as_file_says, as_text_says, is_python_text, suffix
from pipeline.scan import leads_out
from pipeline.source import parse_python, python_literal, read_source, source_utf8
from pipeline.ts_file_walker import _TS_EXTENSIONS

if TYPE_CHECKING:
    from tree_sitter import Node

#: Directories skipped when there is no git to say which files are the project's (build output, dependencies, caches).
_WALK_SKIP = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        "target",
        ".idea",
        ".vscode",
    }
)
#: The graph's own folder (``.code-intel/``, ``.code-intel-*``): never searched, even when git does not ignore it.
_OWN_STATE = ".code-intel"
MAX_FILE_BYTES = 2_000_000
_STAGED = re.compile(r"\d{6} [0-9a-f]+ [0-3]\t")  # what ``git ls-files --stage`` puts before a path that git holds
_SUBMODULE = "160000"  # its mode for a submodule
_AROUND = 200  # bytes of a big file's line shown on each side of a match
_ABOVE = 4_000  # characters above a line that a match begins: whether the line goes on from there
_IN_A_WORD = re.compile(rb"\w")
_PART = 1_000_000  # bytes of a big file that are held at one time
_AS = re.compile(r"\s+as\s+(\w+)")
_IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\b|import\b|export\s+\{|export\s+\*|use\s|#include\b|require\()")
#: What the line of an import has that names a module: ``"a/set"`` alone or behind a name of its own, ``from "a/set"``.
_IMPORTS_FROM = {
    ".go": re.compile(r"""^\s*(?:import\s*\(?\s*)?(?:[\w.]+\s+)?["`][^"`]*["`]\s*\)?\s*(?:;|//|/\*|$)"""),
    **dict.fromkeys(_TS_EXTENSIONS, re.compile(r"""\bfrom\s*["']""")),
}
# Markers that also start code (``#define``, ``--i``, ``*p = x``) count as a comment only when a space follows; a
# ``/*`` only when it is not closed again on the line (``/* a */ total()`` is code).
_COMMENT_LINE = re.compile(r"^\s*(//|/\*(?!.*\*/)|<!--|(#|--|\*)(\s|$)|\*/)")
_DIRECTIVE = re.compile(r"\s*#\s*(?:define|undef|include|if|ifdef|ifndef|elif|else|endif)\b")
_DEFINING_KEYWORDS = frozenset({"def", "class", "func", "fn", "fun", "function", "interface", "type", "struct", "enum", "trait"})
_GO_RECEIVER = re.compile(r"\bfunc\s*\(")
_CALL_AFTER = re.compile(r"\s*(?:(?:!\s*)?\(|(<))")  # name( / name!( (a Rust macro) / name<T>(, whose end `use_shape` looks up
_DECORATOR = re.compile(r"\s*@([\w.]*)")
#: The quote characters that open a string, per file extension; Rust's ``'`` also starts a lifetime (``Foo<'a>``).
_QUOTES: Mapping[str, tuple[str, ...]] = defaultdict(lambda: ('"', "'", "`"), {".rs": ('"',)})
#: Languages where ``//`` and ``/*`` start a comment anywhere on a line (in Python ``//`` divides).
_SLASH_COMMENTS = frozenset(
    {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".java", ".rs", ".kt", ".kts", ".scala", ".c", ".h"}
    | {".cc", ".cpp", ".hpp", ".cs", ".swift", ".php", ".dart", ".vue", ".svelte"}
)
#: What stands before a name in code that is a text: what is given to ``eval``, and an import.
_EVALUATED = re.compile(r"""\b(?:eval|exec|Function|setTimeout|setInterval)\(\s*[rbuf]*["'`][^"'`]*$""")
_BROUGHT_IN = re.compile(r"\bfrom\s+[\w.]+\s+import\s+(?:[\w, ]+,\s*)?$")
#: Languages where ``$`` is a letter like any other.
_DOLLAR_IN_A_NAME = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".java"})


@dataclass(frozen=True, order=True)
class Match:
    """One whole-word occurrence of a searched name."""

    path: str  # repository-relative, forward slashes
    line: int
    col: int
    text: str  # the whole line
    name: str  # which searched name matched
    above: str = field(default="", compare=False, repr=False)  # the last text before the line, where nothing stands before the match on it


class Span(NamedTuple):
    """A def or class: the lines it covers (decorators included) and its dotted name."""

    start: int
    end: int
    name: str


class Shape(Enum):
    """How a code use of a name is written."""

    DECORATOR = "decorator"  # @name
    CALL = "call"  # name( / name<T>( / name!(
    OTHER = "other"  # passed, assigned, an attribute, a type


def search(
    root: Path, names: Sequence[str], files: Iterable[str] | None = None, *, if_changed: tuple[list[int], Sequence[str]] | None = None
) -> list[Match]:
    """Every whole-word match of any of ``names`` in the text files under ``root``, or in these ``files`` of it alone, in line order.
    ``if_changed``: the stamp that narrowed the search and the complete list of names to use if the open file no longer has it."""
    spelled = [n.encode() for n in names]
    out: list[Match] = []
    for rel in source_files(root) if files is None else files:
        path = f"{root}/{rel}"
        asked, encoded = names, spelled
        if if_changed is None:
            source = _read(path)
        else:
            source, stamp = _read_with_stamp(path)
            if stamp != if_changed[0]:
                asked = if_changed[1]
                encoded = [n.encode() for n in asked]
        if source is None:
            out.extend(_in_big_file(root, rel, functools.partial(_each_whole, encoded)))
        elif any(name in source for name in encoded):  # most files hold none: they are not decoded
            text = source.decode("utf-8", errors="replace")
            also = also_in_a_name(as_text_says(rel, text))
            out.extend(_in_text(rel, text, ((at, name) for name in asked for at in _words(text, name, also))))
    return out


def pieces(root: Path, words: Collection[str]) -> list[Match]:
    """Every place where one of these words, given in small letters, stands in the text files under ``root``, in any case, and also as a piece
    of a longer one: ``update`` in ``lastUpdated``. One of signs alone, ``/`` or ``->``, where a text can end behind it. The ``name`` of a
    match is the word as it is given."""
    out: list[Match] = []
    spelled = {word: word.encode() for word in words}
    for rel in source_files(root) if words else ():
        source = _read(f"{root}/{rel}")
        if source is None:
            out.extend(
                replace(m, name=m.name.lower()) for m in _in_big_file(root, rel, functools.partial(_part_by_part, [*spelled.values()]))
            )
            continue
        small = source.lower()  # of ASCII letters alone
        if here := [word for word, bytes_of_it in spelled.items() if not word.isascii() or bytes_of_it in small]:
            text = source.decode("utf-8", errors="replace")
            in_small = text.lower()
            if len(in_small) != len(text):  # "İ" has two characters in small letters, and each place has to stay
                in_small = "".join(low if len(low := c.lower()) == 1 else c for c in text)
            out.extend(_in_text(rel, text, ((at, word) for word in here for at in _each(in_small, word, _ends_of(word)))))
    return out


def _ends_of(word: str) -> str | None:
    """What can stand behind a word of signs alone, a "/" is in every path; None for one with a letter, which counts everywhere."""
    return None if any(c.isalnum() for c in word) else " \t\r\n\"'`?#&;,)|<\\"


def _each(text: AnyStr, word: AnyStr, ends: AnyStr | None) -> Iterator[int]:
    """Where a word stands in a text, with one of the ``ends`` or nothing behind it: a plain search is many times faster than one with a
    pattern."""
    at = text.find(word)
    while at != -1:
        end = at + len(word)
        if ends is None or text[end : end + 1] in ends:
            yield at
        at = text.find(word, end)


def _in_text(rel: str, text: str, places: Iterable[tuple[int, str]]) -> Iterator[Match]:
    number, start, end, line = 1, 0, -1, ""  # of the line that was last looked at
    for at, name in sorted(places):
        if at > end:
            if (begins := text.rfind("\n", start, at) + 1) > start:  # "\n" only: the parser counts no other line break
                number, start = number + text.count("\n", start, begins), begins
            end = found if (found := text.find("\n", at)) != -1 else len(text)
            line = text[start:end]
        begins = at - start <= _AROUND and not line[: at - start].strip()
        yield Match(rel, number, at - start, line, name, text[max(start - _ABOVE, 0) : start] if begins else "")


def is_a_comment_line(line: str) -> bool:
    return _line(line).is_comment


def is_a_name(word: str) -> bool:
    """Whether a search for it as one word can find it: a name of one of our languages, and no route, no text."""
    return re.fullmatch(r"#?[\w$]+", word) is not None


def has_a_name(line: str, names: Iterable[str], path: str) -> bool:
    """Whether one of the names stands in this line of the file."""
    return any(True for name in names for _ in _words(line, name, also_in_a_name(path)))


def hands_it_on(line: str, names: Iterable[str], path: str) -> bool:
    """Whether a line with a link to something of these names takes it as a value (``{"a": price}``, ``key=price``): each line does that does
    not show every one of the names called, or something looked up on it."""
    at = [Match(path, 0, col, line, name) for name in names for col in _words(line, name, also_in_a_name(path))]
    return not at or any(use_shape(m) is Shape.OTHER and not line[m.col + len(m.name) :].lstrip().startswith(".") for m in at)


def also_in_a_name(path: str) -> str:
    """What belongs to a name in this file beside letters, digits and "_": there ``price`` is another name than ``$price``."""
    return "$" if os.path.splitext(path)[1] in _DOLLAR_IN_A_NAME else ""


@functools.lru_cache(maxsize=64)
def _alone(letter: str, also: str) -> re.Pattern[str]:
    """A letter that is a word. It stands first in the pattern, so the search itself passes over whatever else has it in it."""
    one, more = re.escape(letter), re.escape(also)
    return re.compile(rf"{one}(?![\w{more}])(?<![\w{more}]{one})")


def _words(text: str, name: str, also: str = "") -> Iterator[int]:
    """Where ``name`` stands as a whole word, as ``\b`` has it, and with ``also`` in a word; a plain search is much faster than one with a
    pattern."""
    if len(name) == 1:  # it is in every line, and hardly ever a word
        yield from (found.start() for found in _alone(name, also).finditer(text))
        return
    at = text.find(name)
    while at != -1:
        end = at + len(name)
        if not any(c.isalnum() or c == "_" or (c and c in also) for c in (text[at - 1 : at], text[end : end + 1])):
            yield at
        at = text.find(name, end)


def _each_whole(names: Sequence[bytes], data: mmap.mmap) -> Iterator[tuple[int, int]]:
    """Where a big file has these names as whole words, in the order of the file. All of it can be one line: the first of a line is not enough."""

    def of(name: bytes) -> Iterator[tuple[int, int]]:
        end = 0
        while (at := data.find(name, end)) != -1:
            end = at + len(name)
            if _IN_A_WORD.search(data[max(at - 1, 0) : at] + data[end : end + 1]) is None:
                yield at, end

    return heapq.merge(*map(of, names))


def _part_by_part(words: Sequence[bytes], data: mmap.mmap) -> Iterator[tuple[int, int]]:
    """Where a big file has one of these words, in any case."""
    beyond = max(map(len, words))  # a word can begin in one part and end in the next, and there is what stands behind it
    ends = {word: end.encode() if (end := _ends_of(word.decode())) is not None else None for word in words}
    for begin in range(0, len(data), _PART):
        small = data[begin : begin + _PART + beyond].lower()
        yield from sorted((begin + at, begin + at + len(word)) for word in words for at in _each(small, word, ends[word]) if at < _PART)


def _in_big_file(root: Path, rel: str, places: Callable[[mmap.mmap], Iterator[tuple[int, int]]]) -> Iterator[Match]:
    """The matches in a file that is too big to hold (generated, or data), at these ``places`` in the order of the file, with the text around."""
    path = root / rel
    try:
        if path.stat().st_size <= MAX_FILE_BYTES:
            return  # it cannot be read now
        with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            number, begins, seen = 1, 0, 0  # of the line that was last looked at, and how far: a line can be as long as the file
            for first, last in places(data) if b"\0" not in data[:8192] else ():
                while (end := data.find(b"\n", seen, first)) != -1:
                    number, begins, seen = number + 1, end + 1, end + 1
                seen, stop = first, data.find(b"\n", last, last + _AROUND)
                before = data[max(begins, first - _AROUND) : first].decode("utf-8", errors="replace")
                above = "" if before.strip() else data[max(begins - _ABOVE, 0) : begins].decode("utf-8", errors="replace")
                after = data[first : stop if stop != -1 else last + _AROUND].decode("utf-8", errors="replace")
                yield Match(rel, number, len(before), before + after, data[first:last].decode(), above)
    except OSError:
        return


def source_files(root: Path) -> list[str]:
    """The files to search: git's tracked and untracked-but-not-ignored files, so a file the agent has just written
    counts, and those of its submodules; outside a git work tree, every file under ``root`` but build output and dependencies. Never
    the graph's own folder."""
    try:
        res = subprocess.run(
            ["git", "ls-files", "-z", "--stage", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _walk(root)
    if res.returncode != 0:
        return _walk(root)
    files: dict[str, bool] = {}  # each once, one with a conflict too, and whether it is a submodule: git names that as one entry
    for entry in res.stdout.decode("utf-8", errors="replace").split("\0"):
        stage, _, path = entry.partition("\t") if _STAGED.match(entry) else ("", "", entry)
        if path and not path.startswith(_OWN_STATE) and not path.endswith("/"):  # "/": a repository of its own that this one does not hold
            files[path] = stage.startswith(_SUBMODULE)
    outside = set(leads_out(root, files))
    modules = [f for f, is_module in files.items() if is_module and f not in outside and (root / f / ".git").exists()]
    here = [f for f, is_module in files.items() if not is_module and f not in outside]
    return here + [f"{m}/{f}" for m in modules for f in source_files(root / m)]


def _walk(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_SKIP and not d.startswith(_OWN_STATE))
        out.extend(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/") for f in sorted(filenames))
    outside = set(leads_out(root, out))
    return [f for f in out if f not in outside]


def _read(path: str) -> bytes | None:
    """The bytes of a text file, none of a binary one (a NUL byte in its first 8 KiB). None when it is too big, or cannot be read now."""
    return _read_with_stamp(path)[0]


def _read_with_stamp(path: str) -> tuple[bytes | None, list[int] | None]:
    """Use the stamp of the open file: the name on disk can have changed since the index chose it."""
    try:
        with open(path, "rb", buffering=0) as file:
            info = os.fstat(file.fileno())
            if info.st_size > MAX_FILE_BYTES:
                return None, None
            data = file.read()
    except OSError:
        return None, None
    return b"" if b"\0" in data[:8192] else source_utf8(path, data), [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


# ------------------------------------------------------------------------------------------------ one line


class _Line:
    """What stands where on a line, read once. A bundle is one line of up to `MAX_FILE_BYTES` with thousands of matches, so a
    match looks its column up here and never reads the line again."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._places: dict[str, array[int]] = {}
        self._comments: dict[tuple[str, ...], tuple[list[int], list[int]]] = {}
        self._literals: dict[tuple[int, int], str] = {}

    def places(self, pattern: str) -> array[int]:
        """The columns where a pattern starts, in order."""
        if pattern not in self._places:
            self._places[pattern] = array("I", (found.start() for found in re.finditer(pattern, self.text)))
        return self._places[pattern]

    def last(self, pattern: str, end: int) -> int:
        """The last column before ``end`` where the pattern starts, or -1."""
        places = self.places(pattern)
        i = bisect_left(places, end)
        return places[i - 1] if i else -1

    def next(self, pattern: str, start: int) -> int:
        """The first column from ``start`` on where the pattern starts, or -1."""
        places = self.places(pattern)
        i = bisect_left(places, start)
        return places[i] if i < len(places) else -1

    def in_quotes(self, quote: str, col: int) -> bool:
        """An odd number of these quotes, the escaped ones left out, before the column."""
        return bisect_left(self.places(rf"(?<!\\){quote}"), col) % 2 == 1

    def in_comment(self, col: int, quotes: tuple[str, ...]) -> bool:
        """A ``//``, or a ``/*`` not closed again, outside any string before the column."""
        if quotes not in self._comments:
            line, block = ([i for i in self.places(p) if not any(self.in_quotes(q, i) for q in quotes)] for p in (r"/(?=/)", r"/(?=\*)"))
            self._comments[quotes] = line, block
        line, block = self._comments[quotes]
        end = col - 1  # both characters of a marker stand before the column
        opened = bisect_left(block, end)
        return bool(line and line[0] < end) or bool(opened and self.last(r"\*(?=/)", end) < block[opened - 1])

    def in_template_code(self, col: int) -> bool:
        """Inside a JS template literal, but within a ``${...}`` substitution, which is code."""
        return self.last(r"\$(?=\{)", col - 1) > max(self.last("`", col), self.last(r"\}", col))

    def literal(self, col: int, quotes: Sequence[str]) -> str:
        """The quoted literal around the column, or ``""``."""
        for q in quotes:
            i, j = self.last(q, col), self.next(q, col)
            if i != -1 and j != -1 and not self.in_quotes(q, i):
                if (i, j) not in self._literals:
                    self._literals[i, j] = self.text[i + 1 : j]
                return self._literals[i, j]
        return ""

    @functools.cached_property
    def is_comment(self) -> bool:
        return bool(_COMMENT_LINE.match(self.text))

    @functools.cached_property
    def is_import(self) -> bool:
        return bool(_IMPORT_LINE.match(self.text))

    @functools.cached_property
    def decorator(self) -> range:
        """The columns of a name that the line, up to there, only decorates with: ``@name``, ``@pkg.name``."""
        found = _DECORATOR.match(self.text)
        return range(found.start(1), found.end(1) + 1) if found else range(0)

    @functools.cached_property
    def _wide(self) -> tuple[list[int], list[int]]:
        """The columns of the characters outside ASCII, and how many bytes more than characters there are up to each."""
        at = [] if self.text.isascii() else [i for i, c in enumerate(self.text) if c > "\x7f"]
        return at, list(itertools.accumulate((len(self.text[i].encode()) - 1 for i in at), initial=0))

    def byte_column(self, col: int) -> int:
        """The column in UTF-8 bytes, as Python's parser counts."""
        at, more = self._wide
        return col + more[bisect_left(at, col)]


@functools.lru_cache(maxsize=1)  # the matches come line by line
def _line(text: str) -> _Line:
    return _Line(text)


# ------------------------------------------------------------------------------------------------ what a match is


def _end_before(m: Match) -> int:
    """The column where the text before the match ends, blanks left out."""
    end = m.col
    while end and m.text[end - 1].isspace():
        end -= 1
    return end


def use_shape(m: Match) -> Shape:
    """How the code use at ``m`` is written: a decoration, a call, or any other use."""
    line, end = _line(m.text), _end_before(m)
    if (end and m.text[end - 1] == "@") or m.col in line.decorator:
        return Shape.DECORATOR
    after = _CALL_AFTER.match(m.text, m.col + len(m.name))
    if after and after.group(1):  # ``<``: the first ``>`` has to stand before the bracket
        closed = line.next(">", after.end())
        return Shape.CALL if closed != -1 and closed == line.next(r">(?=\s*\()", after.end()) else Shape.OTHER
    return Shape.CALL if after else Shape.OTHER


def receiver(m: Match) -> str:
    """The expression the name is looked up on (``self``, ``self.ctx``, ``super()``); ``""`` for a bare name."""
    dot = _end_before(m) - 1
    return m.text[_line(m.text).last(r"[^\w.()\[\]]", dot) + 1 : dot] if dot >= 0 and m.text[dot] == "." else ""


def is_bare(m: Match) -> bool:
    """Whether the name is looked up on nothing: neither ``gone.Load`` nor Rust's ``gone::Load``."""
    return m.text[m.col - 1 : m.col] != "." and m.text[max(m.col - 2, 0) : m.col] != "::"


#: A text that stands first behind a bracket, or begins its line: the first argument of a call.
STANDS_FIRST = re.compile(r"""(?:^|\()\s*["'`]""")


@functools.lru_cache(maxsize=64)  # one literal can hold thousands of matches
def names_itself(literal: str, name: str, *, in_go: bool = False) -> bool:
    """A string literal that IS the name (``"total"``, ``"pkg.mod.total"``, ``"mod:total"``), as getattr, registries
    and config keys spell it. ``in_go``: there an address asks for what is exported, as gRPC does with ``"/shop.Till/Pay"``. With a small
    letter it is that of a package, ``"example.com/kit/sort"``; what Go tells of such a function, in a stack, has a dot before the name."""
    v = literal.strip()
    return v == name or v.endswith(("." + name, ":" + name)) or (v.endswith("/" + name) and not (in_go and not name[0].isupper()))


def is_commented(m: Match) -> bool:
    """Whether the match is in a comment of an assembler file, where ``//`` and ``/*`` begin one anywhere on a line, and ``#`` at its start, but
    for a line of C's preprocessor: ``# define TRAP call on_trap``."""
    line = _line(m.text)
    return (line.is_comment and not _DIRECTIVE.match(m.text)) or line.in_comment(m.col, _QUOTES[""])


def is_in_a_text(line: str, col: int) -> bool:
    """Whether a text in double quotes is open at this place of the line."""
    return _line(line).in_quotes('"', col)


def runs_as_text(m: Match) -> bool:
    """Whether the words around the match are code that runs the name, or brings it in, though they stand in a string: ``lib.pay(4)`` for
    ``python -c``, ``from lib import pay``, and ``pay(4)`` where ``eval`` gets it. A name in a sentence is none."""
    called = m.text[m.col + len(m.name) :].lstrip().startswith("(")
    before = m.text[max(m.col - _AROUND, 0) : m.col]
    return (called and (before.endswith(".") or _EVALUATED.search(before) is not None)) or _BROUGHT_IN.search(before) is not None


def innermost(spans: Sequence[Span], line: int) -> str:
    """The name of the smallest span holding ``line`` (the first one on a tie), or ``""``."""
    best: Span | None = None
    for s in spans:
        if s.start <= line <= s.end and (best is None or s.end - s.start < best.end - best.start):
            best = s
    return best.name if best else ""


def _keyword_before(m: Match) -> bool:
    """A defining keyword right before the match (``def total``, ``pub fn total``, ``func (s *S) total``)."""
    end = _end_before(m)
    if end in (0, m.col):
        return False
    if m.text[end - 1] == ")":
        return bool(_GO_RECEIVER.search(m.text, m.text.rfind(")", 0, end - 1) + 1, end - 1))
    return m.text[_line(m.text).last(r"\W", end) + 1 : end] in _DEFINING_KEYWORDS


def first_on_line(m: Match) -> bool:
    """The match is the first place of its name on the line."""
    letter = rf"[\w{re.escape(also_in_a_name(m.path))}]"
    return _line(m.text).next(rf"(?<!{letter}){re.escape(m.name)}(?!{letter})", 0) == m.col


# ------------------------------------------------------------------------------------------------ per-file views


class SourceView(Protocol):
    """The lexical questions ``sites`` asks of one file."""

    def enclosing(self, line: int) -> str | None:
        """The innermost def or class around ``line``, dotted (``Class.method``, ``outer.inner``); ``""`` at module
        level; None when this view cannot tell (the graph's spans decide)."""
        ...

    def text_at(self, m: Match) -> str | None:
        """None when the match is code. In a string or comment: the string's value when the match sits in a one-line
        string literal, else ``""``."""
        ...

    def in_docs(self, m: Match) -> bool:
        """The match is in a comment or in a docstring, which nothing runs. Asked where `text_at` says text."""
        ...

    def defines(self, m: Match) -> bool:
        """The match is the name a definition introduces."""
        ...

    def imports(self, m: Match) -> bool:
        """The match is part of an import or re-export statement."""
        ...

    def import_alias(self, m: Match) -> str | None:
        """The name this import binds the match to (``import x as y`` gives ``y``), if it renames it."""
        ...

    def local(self, m: Match) -> bool:
        """The match names something local, never a def elsewhere: a parameter, a ``name=`` keyword label, or a name
        its function binds for itself (assigns, loops over, catches) and does not import, define or declare global."""
        ...

    def stands(self, m: Match) -> Stands:
        """What stands there, asked of a use in code that nothing else explains."""
        ...

    def names_a_module(self, m: Match) -> bool:
        """The match is a word in the path of a module that an import names."""
        ...

    def home(self, first: int, last: int, name: str) -> Home | None:
        """The function that alone can name the function defined on these lines (see `home_of`)."""
        ...

    def takes_the_member(self, m: Match) -> bool:
        """The line takes what it finds under the name on something else, and neither calls nor only looks at it: ``Box(x.price)``."""
        ...

    def only_looks_at_it(self, m: Match) -> bool:
        """The line surely gives the function of the name to nobody: ``given is price`` (see `only_looks_at_it`)."""
        ...

    @property
    def source(self) -> bytes:
        """The text of the file."""
        ...


def view_of(root: Path, path: str, def_starts: Mapping[int, Collection[str]]) -> SourceView:
    """The exact view for a Python file that parses, the line-pattern view for anything else. ``def_starts``: the
    names of the graph's defs by first line, which tell a definition the line patterns cannot (a Java or JS method)."""
    if suffix(path) in ("", *PYTHON_EXTENSIONS):
        try:
            text = read_source(root / path, fresh=True).decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            view = PythonView.parse(text) if path.endswith(".pyi") or is_python_text(path, text) else None
        except OSError:
            view = None
        if view is not None:
            return view
    ext = suffix(as_file_says(root, path))
    return LineView(_QUOTES[ext], def_starts, ext in _SLASH_COMMENTS, root / path)


@dataclass
class LineView:
    """Line patterns for any language: a comment line or a trailing comment, an odd number of quotes before the
    match, a defining keyword."""

    quotes: tuple[str, ...] = ('"', "'", "`")
    def_starts: Mapping[int, Collection[str]] = field(default_factory=dict)
    slash_comments: bool = False  # ``//`` and ``/*`` start a comment mid-line
    file: Path | None = None

    def enclosing(self, line: int) -> str | None:
        """Always None: line patterns cannot see scopes, so the graph's spans decide."""
        return None

    def text_at(self, m: Match) -> str | None:
        """``""`` in a comment: a comment line, or a ``//`` or unclosed ``/*`` outside strings before the match where
        those start comments. In a string (the first of ``quotes``, in order, that occurs an odd number of times
        unescaped before the match): the raw text between the nearest quotes around the match, escapes as written, or
        ``""`` when the line has no closing quote or an escaped quote sits between the opening one and the match.
        None otherwise: code, which includes a backtick string's ``${...}`` (after the last backtick, a ``${`` with no
        ``}`` after it)."""
        line = _line(m.text)
        if line.is_comment or (self.slash_comments and line.in_comment(m.col, self.quotes)):
            return ""
        open_quote = next((q for q in self.quotes if line.in_quotes(q, m.col)), None)
        if open_quote is None or (open_quote == "`" and line.in_template_code(m.col)):
            return None
        return line.literal(m.col, self.quotes)

    def in_docs(self, m: Match) -> bool:
        line = _line(m.text)
        return line.is_comment or (self.slash_comments and line.in_comment(m.col, self.quotes))

    def defines(self, m: Match) -> bool:
        """A defining keyword right before the match, or the graph has a def of this name starting on this line and
        the match is the name's first whole-word occurrence on it."""
        return _keyword_before(m) or (m.name in self.def_starts.get(m.line, ()) and first_on_line(m))

    def imports(self, m: Match) -> bool:
        """The line starts like an import or re-export: ``import``, ``from x import``, ``export {``, ``export *``,
        ``use``, ``#include`` or ``require(``."""
        return _line(m.text).is_import

    def import_alias(self, m: Match) -> str | None:
        """On an import line, ``y`` when ``<name> as y`` stands at the match; otherwise None. ``default`` is none: JavaScript
        reserves the word (ECMA-262, 12.7.2), so what is exported as that has another name where it is used."""
        alias = _AS.match(m.text, m.col + len(m.name))
        if alias is None or alias.group(1) == "default" or not (self.imports(m) or self.stands(m) is Stands.IMPORT):
            return None
        return alias.group(1)

    def local(self, m: Match) -> bool:
        """Always False: line patterns cannot see bindings, so every use stays open."""
        return False

    @functools.cached_property
    def _source(self) -> bytes:
        return (_read(os.fspath(self.file)) if self.file is not None else None) or b""

    @property
    def source(self) -> bytes:
        """The text of the file; read once, and only when the grammar is asked."""
        return self._source

    def stands(self, m: Match) -> Stands:
        """What stands there by the file's grammar. It is read only for a use that nothing else explains."""
        return stands_at(self.source, self._extension, m.line, _line(m.text).byte_column(m.col), m.name)

    def names_a_module(self, m: Match) -> bool:
        """By the file's grammar, too, which is asked only where the line can be such an import."""
        if self._extension in _IMPORTS_FROM and not _IMPORTS_FROM[self._extension].search(m.text):
            return False
        return names_a_module(node_at(self.source, self._extension, m.line, _line(m.text).byte_column(m.col), m.name))

    def home(self, first: int, last: int, name: str) -> Home | None:
        """TypeScript."""
        tree = _tree(self.source, self._extension) if self._extension in _TS_EXTENSIONS else None
        return home_of(tree, self.source, first, last, name) if tree is not None else None

    def takes_the_member(self, m: Match) -> bool:
        """By the file's grammar."""
        return takes_the_member(self._node_at(m))

    def only_looks_at_it(self, m: Match) -> bool:
        """By the file's grammar."""
        return only_looks_at_it(self._node_at(m))

    def _node_at(self, m: Match) -> Node | None:
        return node_at(self.source, self._extension, m.line, _line(m.text).byte_column(m.col), m.name)

    @functools.cached_property
    def _extension(self) -> str:
        return (self.file.suffix or suffix(as_text_says(self.file.name, self.source))) if self.file is not None else ""


@dataclass
class PythonView:
    """A Python file read by the build's parser, which is asked at the place itself: a file of thousands of lines would take a question
    a tenth of a second to go through. Python's own parser is only needed for :meth:`local`."""

    root: Node
    source: bytes
    #: The first and the last line of a statement at the top of the file, and a name -> its local uses there.
    locals_of: dict[tuple[int, int, str], set[tuple[int, int]]] = field(default_factory=dict)
    values: dict[int, str] = field(default_factory=dict)  # where a one-line string begins -> its value

    @classmethod
    def parse(cls, text: str) -> PythonView | None:
        """None when the file does not parse (then `LineView` answers)."""
        source = text.encode()
        root = _tree(source, ".py")
        return cls(root, source) if root is not None and not root.has_error else None

    @functools.cached_property
    def _lines(self) -> list[bytes]:
        return self.source.split(b"\n")

    def _around(self, m: Match) -> Iterator[Node]:
        """What stands at the match, and then what is around that, from the inside."""
        column = _line(m.text).byte_column(m.col)
        node = self.root.descendant_for_point_range((m.line - 1, column), (m.line - 1, column + len(m.name.encode())))
        while node is not None:
            yield node
            node = node.parent

    def enclosing(self, line: int) -> str | None:
        """The innermost def or class around ``line`` by the parser, decorators included; ``""`` at module level.
        Never None."""
        text = self._lines[line - 1]
        at = line - 1, len(text) - len(text.lstrip())
        node, names, inner = self.root.descendant_for_point_range(at, at), list[str](), None
        while node is not None:
            definition = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
            if definition is not None and definition.type in _DEFINITIONS and definition != inner:
                names.append(_text_of(definition.child_by_field_name("name")))
                inner = definition
            node = node.parent
        return ".".join(reversed(names))

    def text_at(self, m: Match) -> str | None:
        """The value of the one-line string literal holding the match; ``""`` in a comment, a multi-line string, a
        bytes literal or an f-string's literal text; None in code, the code in an f-string's ``{...}`` included (a
        string or comment inside it still counts as one)."""
        for node in self._around(m):
            if node.type == "interpolation":
                return None
            if node.type == "comment":
                return ""
            if node.type == "string":
                if node.start_byte not in self.values:
                    self.values[node.start_byte] = _literal(_text_of(node)) if node.start_point.row == node.end_point.row else ""
                return self.values[node.start_byte]
        return None

    def in_docs(self, m: Match) -> bool:
        """A string that is a statement of its own is a docstring, wherever it stands."""
        string = next((node for node in self._around(m) if node.type == "string"), None)
        return string is None or (string.parent is not None and string.parent.type == "expression_statement")

    def defines(self, m: Match) -> bool:
        """The match is the name of a def or class."""
        node, around, *_ = [*itertools.islice(self._around(m), 2), None, None]
        return around is not None and around.type in _DEFINITIONS and around.child_by_field_name("name") == node

    def imports(self, m: Match) -> bool:
        """The match is part of an import statement (on any line of a multi-line one)."""
        return any(node.type in _IMPORTS for node in self._around(m))

    def import_alias(self, m: Match) -> str | None:
        """The ``as`` name an import gives the match (``from m import total as t`` gives
        ``t``; for ``import a.b as c``, the match ``b`` gives ``c``); None when it is not renamed there."""
        node, name, renamed, *_ = [*itertools.islice(self._around(m), 3), None, None, None]
        if name is None or renamed is None or renamed.type != "aliased_import" or renamed.child_by_field_name("name") != name:
            return None
        return _text_of(renamed.child_by_field_name("alias")) if name.children[-1] == node else None

    def stands(self, m: Match) -> Stands:
        """A bare name is no method but in the body of a class (reference, Attribute references and Class definitions)."""
        node, *around = self._around(m)
        if _is_member(node, around):
            return Stands.CODE
        inner = node
        for outer in around:
            if outer.type in ("function_definition", "lambda") and outer.child_by_field_name("body") == inner:
                return Stands.ALONE
            if outer.type == "class_definition" and outer.child_by_field_name("body") == inner:
                return Stands.CODE
            inner = outer
        return Stands.ALONE

    def names_a_module(self, m: Match) -> bool:
        """The match is in ``a.b`` of ``from a.b import x`` or of ``import a.b`` (reference, The import statement)."""
        return names_a_module(next(self._around(m), None))

    def home(self, first: int, last: int, name: str) -> Home | None:
        """Of a function in a function, as `home_of` has it."""
        return home_of(self.root, self.source, first, last, name)

    def takes_the_member(self, m: Match) -> bool:
        """``x.price``, and ``getattr(x, "price")``."""
        return takes_the_member(next(self._around(m), None))

    def only_looks_at_it(self, m: Match) -> bool:
        """``price.cache_clear()``."""
        return only_looks_at_it(next(self._around(m), None))

    def local(self, m: Match) -> bool:
        """The use at the match is local by Python's scoping rule (see `SourceView.local`). What a name is in a statement of the file is
        found once, from that one alone: nothing around it is a function."""
        node, *around = self._around(m)
        if _is_member(node, around) or not around:  # ``x.name`` is looked up on x, never in a scope
            return False
        statement = [node, *around][-2]  # the last is the file
        first, last = statement.start_point.row + 1, statement.end_point.row + 1
        if (first, last, m.name) not in self.locals_of:
            self.locals_of[first, last, m.name] = _local_uses(self._lines[first - 1 : last], first, m.name)
        return (m.line, _line(m.text).byte_column(m.col)) in self.locals_of[first, last, m.name]


_DEFINITIONS = frozenset({"function_definition", "class_definition"})  # as the grammar of Python names them
_IMPORTS = frozenset({"import_statement", "import_from_statement", "future_import_statement"})


def _is_member(node: Node, around: Sequence[Node]) -> bool:
    """``name`` of ``x.name``."""
    return bool(around) and around[0].type == "attribute" and around[0].child_by_field_name("attribute") == node


def _text_of(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def _literal(token: str) -> str:
    """The value of a one-line string token, or ``""`` when it is not a plain string literal (bytes, an f-string)."""
    try:
        value = python_literal(token)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return ""
    return value if isinstance(value, str) else ""


# ------------------------------------------------------------------------------------------------ Python scopes
# Which uses of a name are local, by Python's own rule: a name a function binds anywhere in its body is local to it
# throughout, unless declared ``global`` (or ``nonlocal``: then the enclosing function decides). Only bindings that
# cannot be the target count: a parameter, an assignment, a loop, ``with`` or ``except`` target. A function that
# imports the name or defines a nested def or class of it may hold the target itself, so its uses stay open, as do
# class bodies (an attribute there can be an override). Defaults, decorators and annotations run in the outer scope.

_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSION = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NEW_SCOPE = (*_FUNCTION, ast.ClassDef, *_COMPREHENSION)
_Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
_Comprehension = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp


class _Binding(Enum):
    """How one scope binds the name: what a bare use of it there refers to."""

    NONE = "none"  # not bound here: the enclosing scope decides
    LOCAL = "local"  # a parameter or an assignment: never the target
    MAYBE_TARGET = "maybe"  # an import, a nested def or class, ``global``: may be the target
    NONLOCAL = "nonlocal"  # the enclosing function decides
    CLASS = "class"  # a class body: open there; skipped by the functions inside it


class _Name(NamedTuple):
    """The name whose uses are looked for, and where."""

    name: str
    lines: list[int]  # that have it, in order

    def is_in(self, node: ast.AST) -> bool:
        """Whether a line of the node has it. What has none neither binds nor uses it: most of a long class need not be walked through."""
        if (last := getattr(node, "end_lineno", None)) is None:  # arguments, a generator: these have no place of their own
            return True
        first = min([getattr(node, "lineno", 1), *(d.lineno for d in getattr(node, "decorator_list", ()))])  # they stand above it
        at = bisect_left(self.lines, first)
        return at < len(self.lines) and self.lines[at] <= last


def _local_uses(statement: list[bytes], first: int, name: str) -> set[tuple[int, int]]:
    """(line, UTF-8 byte column) of every local use of ``name`` in a statement at the top of a file, whose lines these are from line
    ``first`` on: parameters, keyword labels, names a function binds for itself."""
    try:
        parts = parse_python(b"\n".join(statement)).body
    except (SyntaxError, ValueError):
        return set()
    out: set[tuple[int, int]] = set()
    sought = _Name(name, [n for n, line in enumerate(statement, 1) if name.encode() in line])
    for part in parts:
        _visit(part, sought, (), out)
    return {(line + first - 1, column) for line, column in out}


def _visit(node: ast.AST, name: _Name, scopes: tuple[_Binding, ...], out: set[tuple[int, int]]) -> None:
    """``scopes``: how each enclosing function, comprehension or class body binds ``name``, innermost last."""
    if not name.is_in(node):
        return
    if _is_local_use(node, name.name, scopes):
        out.add((getattr(node, "lineno", 0), getattr(node, "col_offset", 0)))
    if isinstance(node, _FUNCTION):
        _visit_function(node, name, scopes, out)
    elif isinstance(node, _COMPREHENSION):
        first, *rest = node.generators
        _visit(first.iter, name, scopes, out)  # the first iterable runs in the enclosing scope
        inner = (*scopes, _binding(node, name))
        for part in (first.target, *first.ifs, *rest, *_results(node)):
            _visit(part, name, inner, out)
    elif isinstance(node, ast.ClassDef):
        for part in (*node.decorator_list, *node.bases, *node.keywords):
            _visit(part, name, scopes, out)
        for stmt in node.body:
            _visit(stmt, name, (*scopes, _Binding.CLASS), out)
    else:
        for child in ast.iter_child_nodes(node):
            _visit(child, name, scopes, out)


def _is_local_use(node: ast.AST, name: str, scopes: Sequence[_Binding]) -> bool:
    if isinstance(node, ast.keyword):  # f(name=...): a label for f's parameter
        return node.arg == name
    if isinstance(node, ast.arg):
        return node.arg == name
    return isinstance(node, ast.Name) and node.id == name and _resolves_locally(scopes)


def _visit_function(fn: _Function, name: _Name, scopes: tuple[_Binding, ...], out: set[tuple[int, int]]) -> None:
    """Decorators, defaults and annotations in the scope around ``fn``; parameters and body in its own."""
    for part in _outer_parts(fn):
        _visit(part, name, scopes, out)
    inner = (*scopes, _binding(fn, name))
    for part in (*_params(fn.args), *_body(fn)):
        _visit(part, name, inner, out)


def _outer_parts(fn: _Function) -> list[ast.AST]:
    """The parts of a function evaluated where it is defined: defaults, annotations, decorators, return type."""
    a = fn.args
    parts: list[ast.AST] = [*a.defaults, *filter(None, a.kw_defaults)]
    parts += filter(None, (x.annotation for x in _params(a)))
    if not isinstance(fn, ast.Lambda):
        parts += [*fn.decorator_list, *filter(None, [fn.returns])]
    return parts


def _params(a: ast.arguments) -> list[ast.arg]:
    return [x for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None]


def _resolves_locally(scopes: Sequence[_Binding]) -> bool:
    """A bare name, used in the innermost of ``scopes``, refers to a local binding (not to a module-level def)."""
    for depth, binding in enumerate(reversed(scopes)):
        if binding is _Binding.LOCAL:
            return True
        if binding is _Binding.MAYBE_TARGET or (binding is _Binding.CLASS and depth == 0):
            return False
    return False


def _binding(scope: _Function | _Comprehension, name: _Name) -> _Binding:
    """How ``scope`` binds ``name`` in its own body; an import, def, class or ``global`` outranks an assignment."""
    found = {_binding_of(node, name.name) for node in _own_nodes(scope, name)}
    if isinstance(scope, _FUNCTION) and _is_param(scope.args, name.name):
        found.add(_Binding.LOCAL)
    return next((b for b in (_Binding.MAYBE_TARGET, _Binding.NONLOCAL, _Binding.LOCAL) if b in found), _Binding.NONE)


def _stored(n: ast.Name) -> list[str]:
    return [n.id] if isinstance(n.ctx, (ast.Store, ast.Del)) else []


def _caught(n: ast.ExceptHandler) -> list[str]:
    return [n.name] if n.name else []


def _imported(n: ast.Import | ast.ImportFrom) -> list[str]:
    return [a.asname or a.name.split(".")[0] for a in n.names]


#: Per kind of node: the names it binds in the scope that holds it, and what a use of such a name then refers to.
_BINDERS: tuple[tuple[type | tuple[type, ...], Callable[[Any], list[str]], _Binding], ...] = (
    (ast.Name, _stored, _Binding.LOCAL),
    (ast.ExceptHandler, _caught, _Binding.LOCAL),
    ((ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef), lambda n: [n.name], _Binding.MAYBE_TARGET),
    ((ast.Import, ast.ImportFrom), _imported, _Binding.MAYBE_TARGET),
    (ast.Global, lambda n: n.names, _Binding.MAYBE_TARGET),
    (ast.Nonlocal, lambda n: n.names, _Binding.NONLOCAL),
)


def _binding_of(node: ast.AST, name: str) -> _Binding:
    """What one node binds ``name`` to, in the scope that holds it."""
    for kinds, bound, binding in _BINDERS:
        if isinstance(node, kinds):
            return binding if name in bound(node) else _Binding.NONE
    return _Binding.NONE


def _is_param(a: ast.arguments, name: str) -> bool:
    return any(x.arg == name for x in _params(a))


def _results(node: _Comprehension) -> list[ast.expr]:
    return [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]


def _body(scope: _Function) -> list[ast.AST]:
    return [scope.body] if isinstance(scope, ast.Lambda) else list(scope.body)


def _own_nodes(scope: _Function | _Comprehension, name: _Name) -> list[ast.AST]:
    """The nodes evaluated in ``scope`` itself that ``name`` can stand in: not inside a nested function, class or comprehension (their names are
    their own), but each nested def or class node itself (its name binds here)."""
    if isinstance(scope, _COMPREHENSION):
        first, *rest = scope.generators
        stack: list[ast.AST] = [first.target, *first.ifs, *rest, *_results(scope)]
    else:
        stack = _body(scope)
    out: list[ast.AST] = []
    while stack:
        node = stack.pop()
        if not name.is_in(node):
            continue
        out.append(node)
        if not isinstance(node, _NEW_SCOPE):
            stack.extend(ast.iter_child_nodes(node))
    return out
