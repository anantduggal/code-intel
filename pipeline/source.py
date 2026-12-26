"""Shared access to source files after the caller has checked the path.

Inside :func:`each_file_once` a file is read from the disk once, however many stages ask for it, and all of them work with
the same text, also when the file changes meanwhile. What asks whether it did (``file_state``, ``fingerprint``) reads the
disk itself.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import io
import threading
import warnings
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

if TYPE_CHECKING:  # a question that needs no parser loads none
    from tree_sitter import Node

_texts: dict[str, bytes] | None = None  # absolute path -> what the file held
_left: dict[str, tuple[Callable[[], bytes] | None, bool]] = {}  # see :func:`leave`


@contextlib.contextmanager
def each_file_once() -> Iterator[None]:
    """Keep what is read until the outermost of these ends (re-entrant): one build, update or review of one tree. To the end,
    as dead code and search read the sources last; a text is small beside its syntax tree."""
    global _texts
    if _texts is not None:
        yield
        return
    _texts = {}
    try:
        yield
    finally:
        _texts = None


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


def read_source(path: Path) -> bytes:
    """Return the bytes used by the parsers, preserving original line endings."""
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
    with io.TextIOWrapper(io.BytesIO(read_source(path)), encoding=encoding, errors=errors) as stream:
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
