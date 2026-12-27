"""Shared access to source files after the caller has checked the path.

Inside :func:`each_file_once` a file is read from the disk once, however many stages ask for it, and all of them work with
the same text, also when the file changes meanwhile. What asks whether it did (``file_state``, ``fingerprint``) reads the
disk itself.
"""

from __future__ import annotations

import ast
import codecs
import contextlib
import errno
import io
import re
import threading
import tokenize
import warnings
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

from pipeline.languages.of_file import is_python_text

if TYPE_CHECKING:  # a question that needs no parser loads none
    from tree_sitter import Node

_texts: dict[str, bytes] | None = None  # absolute path -> what the file held
_utf8_texts: dict[bytes, bytes] | None = None  # raw Python bytes -> the parser's copy
_left: dict[str, tuple[Callable[[], bytes] | None, bool]] = {}  # see :func:`leave`
_COOKIE = re.compile(tokenize.cookie_re.pattern.encode(), re.ASCII)
_PHYSICAL_LINE = re.compile(rb"([^\r\n]*)(?:\r\n?|\n|$)")


@contextlib.contextmanager
def each_file_once() -> Iterator[None]:
    """Keep what is read until the outermost of these ends (re-entrant): one build, update or review of one tree. To the end,
    as dead code and search read the sources last; a text is small beside its syntax tree."""
    global _texts, _utf8_texts
    if _texts is not None:
        yield
        return
    _texts = {}
    _utf8_texts = {}
    try:
        yield
    finally:
        _texts = None
        _utf8_texts = None


def read_instead(path: Path, text: bytes) -> None:
    """Whoever reads the file until :func:`each_file_once` ends gets this ``text``."""
    assert _texts is not None
    _texts[str(path.absolute())] = text


@contextlib.contextmanager
def leaving() -> Iterator[None]:
    """What :func:`leave` says holds until this ends: for an update, and not for the build of the whole graph that may take its place."""
    try:
        yield
    finally:
        _left.clear()


def leave(path: Path, text: Callable[[], bytes] | None, *, listed: bool) -> None:
    """Whoever asks for the file while this is :func:`leaving` it finds it as an earlier build did, whatever is on the disk: an update that
    does not take an edit in must not read half of it. *text*: asked for when somebody reads it; None where there was no such file.
    *listed*: git listed it."""
    _left[str(path.absolute())] = text, listed


def is_left(path: Path) -> bool:
    return bool(_left) and str(path.absolute()) in _left


def was_there(path: Path) -> bool:
    """Of a file that :func:`is_left`."""
    return _left[str(path.absolute())][0] is not None


def left_beside(root: Path, listed: Iterable[str]) -> list[str]:
    """*listed*, git's files under *root*, as they were: without what came since, and with what went."""
    if not _left:
        return list(listed)
    top = root.absolute()
    here = {Path(path).relative_to(top).as_posix(): was_listed for path, (_, was_listed) in _left.items() if Path(path).is_relative_to(top)}
    return sorted({name for name in listed if name not in here} | {name for name, was_listed in here.items() if was_listed})


class Places:
    """Where something is written in a source, as the graph stores it (``call_at``): line from 1, column from 0 in characters."""

    def __init__(self, source: bytes) -> None:
        self._lines = None if source.isascii() else source.split(b"\n")

    def at(self, row: int, column: int) -> list[int]:
        """For a *row* from 0 and a *column* in bytes, as tree-sitter counts them."""
        return [row + 1, column if self._lines is None else len(self._lines[row][:column].decode("utf-8", errors="replace"))]

    def of(self, node: Node) -> list[int]:
        """Where *node* begins."""
        return self.at(*node.start_point)


def written_at(places: list[list[int]]) -> dict[str, Any]:
    """What a link says of *places*, all that it stands for, in the order of the text."""
    return {"call_at": places[0]} | ({"places": places} if places[1:] else {})


def source_utf8(path: str, source: bytes) -> bytes:
    """A Python cookie applies to the first or eligible second line. Use UTF-8 for both parsers and their byte offsets."""
    if not (path.endswith((".py", ".pyi")) or source.startswith(b"#!")) or source.startswith(codecs.BOM_UTF8):
        return source  # a BOM already requires UTF-8
    lines = _PHYSICAL_LINE.finditer(source)
    declared = next(lines)
    cookie = _COOKIE.match(declared[1])
    if cookie is None and declared.end() < len(source) and tokenize.blank_re.match(declared[1]):
        declared = next(lines)
        cookie = _COOKIE.match(declared[1])
    if cookie is None or not (path.endswith(".pyi") or is_python_text(path, source)):
        return source
    if _utf8_texts is not None and (known := _utf8_texts.get(source)) is not None:
        return known
    # Ask Python about the cookie alone so the rest of the source does not affect the encoding lookup.
    try:
        name, _ = tokenize.detect_encoding(io.BytesIO(b"# coding: " + cookie[1] + b"\n").readline)
    except SyntaxError:  # Python does not recognize the declared encoding
        return source
    if codecs.lookup(name).name.startswith(("utf-8", "utf-16")):
        return source
    # Strict decoding also works for text codecs without replacement handling (e.g. IDNA).
    # If a declaration cannot decode its bytes, give the parser the original file for its usual decision.
    result = source
    with contextlib.suppress(UnicodeError, LookupError):
        text = source.decode(name).encode("utf-8")
        decoded_lines = _PHYSICAL_LINE.finditer(text)
        decoded = next(decoded_lines)
        if declared.start():
            decoded = next(decoded_lines, None)
        # A decoder such as unicode_escape can turn a literal escape into an actual line ending.
        if (
            text != source
            and decoded is not None
            and decoded[1] == declared[1]
            and all(text.count(ending) == source.count(ending) for ending in (b"\r", b"\n"))
        ):
            start, stop = cookie.span(1)
            offset = decoded.start()
            result = text[: offset + start] + b"utf-8" + text[offset + stop :]
    if _utf8_texts is not None:
        _utf8_texts[source] = result
    return result


def read_source(path: Path, *, raw: bool = False, fresh: bool = False) -> bytes:
    """Return parser input or the stored bytes. Read directly from disk when the caller is checking the live file."""
    data = path.read_bytes() if fresh else _read_bytes(path)
    return data if raw else source_utf8(str(path), data)


def _read_bytes(path: Path) -> bytes:
    if _texts is None:
        return path.read_bytes()
    where = str(path.absolute())
    if where in _left:
        text, _ = _left[where]
        if text is None:
            raise FileNotFoundError(errno.ENOENT, "not there when the graph was built", where)
        return text()
    known = _texts.get(where)
    if known is None:
        known = _texts[where] = path.read_bytes()
    return known


def read_source_text(path: Path, *, encoding: str = "utf-8", errors: str = "replace") -> str:
    """The same source as text, with universal newlines. A file of a project can be in any encoding: what is no UTF-8 is replaced, and ends nothing."""
    with io.TextIOWrapper(io.BytesIO(read_source(path, raw=encoding != "utf-8")), encoding=encoding, errors=errors) as stream:
        return stream.read()


_PARSE_WARNINGS_LOCK = threading.RLock()


@overload
def parse_python(source: bytes | str, filename: str = "<unknown>", *, mode: Literal["exec"] = "exec") -> ast.Module: ...


@overload
def parse_python(source: bytes | str, filename: str = "<unknown>", *, mode: Literal["eval"]) -> ast.Expression: ...


def parse_python(source: bytes | str, filename: str = "<unknown>", *, mode: Literal["exec", "eval"] = "exec") -> ast.mod:
    """Parse a project's Python without emitting warnings about its source. Invalid escapes warn under different
    categories across Python versions. Syntax errors still reach the caller."""
    # Warning filters are process-wide. Finish restoring them before another parser saves them.
    with _PARSE_WARNINGS_LOCK, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(source, filename=filename, mode=mode)


def python_literal(source: str | ast.AST) -> object:
    """Evaluate a Python literal, stripping leading spaces and tabs from text as literal_eval does."""
    value = parse_python(source.lstrip(" \t"), mode="eval") if isinstance(source, str) else source
    return ast.literal_eval(value)


def python_tree(source: bytes | str) -> ast.Module:
    """Parse a module, also accepting newer Python syntax where it can be read in an older form."""
    try:
        return parse_python(source)
    except SyntaxError:
        from pipeline.py_newer_syntax import in_older_syntax  # here: a question that needs no parser loads none

        older = in_older_syntax(source.encode() if isinstance(source, str) else source)
        if older is None:
            raise
        return parse_python(older)
