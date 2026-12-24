"""Shared access to source files after the caller has checked the path.

Inside :func:`each_file_once` a file is read from the disk once, however many stages ask for it, and all of them work with
the same text, also when the file changes meanwhile. What asks whether it did (``file_state``, ``fingerprint``) reads the
disk itself.
"""

from __future__ import annotations

import ast
import contextlib
import io
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # a question that needs no parser loads none
    from tree_sitter import Node

_texts: dict[str, bytes] | None = None  # absolute path -> what the file held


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
    known = _texts.get(where)
    if known is None:
        known = _texts[where] = path.read_bytes()
    return known


def read_source_text(path: Path, *, encoding: str | None = None, errors: str = "strict") -> str:
    """Read the same source with Path.read_text's decoding and universal newlines."""
    with io.TextIOWrapper(io.BytesIO(read_source(path)), encoding=encoding, errors=errors) as stream:
        return stream.read()


def python_tree(source: bytes | str) -> ast.Module:
    """``ast.parse`` without a word on the terminal: an invalid escape is for the project to hear, not for who asks about its code. Every
    kind of warning, since Python 3.11 calls that one a DeprecationWarning; where warnings are errors it would hide the real fault. A file in
    the syntax of a newer Python than this one is read, too (``type Reply = Order | Item``)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return ast.parse(source)
        except SyntaxError:
            from pipeline.py_newer_syntax import in_older_syntax  # here: a question that needs no parser loads none

            older = in_older_syntax(source.encode() if isinstance(source, str) else source)
            if older is None:
                raise
            return ast.parse(older)
