"""Shared access to source files after the caller has checked the path.

Inside :func:`each_file_once` a file is read from the disk once, however many stages ask for it, and all of them work with
the same text, also when the file changes meanwhile. What asks whether it did (``file_state``, ``fingerprint``) reads the
disk itself.
"""

import ast
import contextlib
import io
import warnings
from collections.abc import Iterator
from pathlib import Path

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
    kind of warning, since Python 3.11 calls that one a DeprecationWarning; where warnings are errors it would hide the real fault."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(source)
