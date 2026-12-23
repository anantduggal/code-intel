"""Shared access to source files after the caller has checked the path."""

import io
from pathlib import Path


def read_source(path: Path) -> bytes:
    """Return the bytes used by the parsers, preserving original line endings."""
    return path.read_bytes()


def read_source_text(path: Path, *, encoding: str | None = None, errors: str = "strict") -> str:
    """Read the same source with Path.read_text's decoding and universal newlines."""
    with io.TextIOWrapper(io.BytesIO(read_source(path)), encoding=encoding, errors=errors) as stream:
        return stream.read()
