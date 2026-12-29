"""Parse each source file once per build and share the tree across pipeline stages.

Several stages (symbol extraction, import resolution, call tracing, type analysis,
entry points) each read and tree-sitter-parse the same files. Inside a
:func:`parse_session`, :func:`cached_parse` returns the tree already parsed for the
same bytes and grammar, so each distinct file content is parsed once. Outside a
session it parses directly, so long-running processes keep no trees.

The key is the content plus the grammar, not the path: an edited file
never gets a stale tree, and identical files (empty ``__init__.py``) share one.
Trees are only read by the stages (never edited), so sharing them is safe. Python works out the hash of a ``bytes`` once and keeps it in the
object, and a build reads each file once: so asking again costs the same however long the file is, and a file of ten thousand functions is
asked for that often.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from tree_sitter import Language, Node, Parser, Tree

from pipeline.source import each_file_once

if TYPE_CHECKING:
    from pipeline.ts_parser import Parsed

F = TypeVar("F", bound=Callable[..., Any])


@dataclass
class _Session:
    trees: dict[tuple[bytes, Language | None], Tree] = field(default_factory=dict)
    typescript: dict[str, tuple[Parsed, dict[str, list[Node]]]] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0
    owned_by_build: bool = False


_session: _Session | None = None


def typescript_files() -> dict[str, tuple[Parsed, dict[str, list[Node]]]] | None:
    """A parse and its call captures travel together, never across builds."""
    return _session.typescript if _session is not None else None


@contextlib.contextmanager
def parse_session() -> Iterator[_Session]:
    """Share parsed trees until the outermost session exits (re-entrant)."""
    global _session
    if _session is not None:
        yield _session
        return
    _session = _Session()
    try:
        yield _session
    finally:
        _session.typescript.clear()
        _session = None


def with_parse_session(fn: F) -> F:
    """Decorator: run *fn*, a build or what works like one, inside a :func:`parse_session`, reading each file once.

    The texts end with *fn*, also where a caller's session goes on: a tree is found by its content, but a text by its path,
    and between two builds of one session the file may change."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with each_file_once():
            if _session is not None:
                # Trees indexed by content can be shared. A handover by graph
                # path belongs to this build, even in a caller's parse session.
                session = _session
                outer, session.typescript = session.typescript, {}
                try:
                    return fn(*args, **kwargs)
                finally:
                    session.typescript = outer
            with parse_session() as session:
                if session is not None:
                    session.owned_by_build = True
                return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def release_build_trees() -> None:
    """Free native trees after the last syntax pass, before graph-wide allocations.

    A caller that opened its own parse session may still need its trees after
    this build. Leave that cache and the session's hit/miss counters alone.
    """
    if _session is not None and _session.owned_by_build:
        _session.trees.clear()
        _session.typescript.clear()


def let_go_of_typescript() -> None:
    """Drop route trees even in a caller's session. Other grammars still serve heritage and type analysis."""
    if _session is not None:
        for key in [key for key in _session.trees if key[1] in _typescript()]:
            del _session.trees[key]


def cached_parse(parser: Parser, source: bytes) -> Tree:
    """``parser.parse(source)``, reusing this session's tree for the same bytes and grammar."""
    session = _session
    if session is None:
        return _parse(parser, source)
    key = (source, parser.language)
    tree = session.trees.get(key)
    if tree is None:
        tree = _parse(parser, source)
        session.trees[key] = tree
        session.misses += 1
    else:
        session.hits += 1
    return tree


def _parse(parser: Parser, source: bytes) -> Tree:
    """``parser.parse(source)``; Python that CPython parses but the grammar rejects is read through
    :func:`pipeline.py_recover.recover`, so no stage loses a valid file."""
    tree = parser.parse(source)
    if tree.root_node.has_error and parser.language == _python():
        from pipeline.py_recover import recover

        fixed = recover(source).source
        if fixed is not None:
            tree = parser.parse(fixed)
    return tree


@functools.cache
def _python() -> Language:
    import tree_sitter_python

    return Language(tree_sitter_python.language())


@functools.cache
def _typescript() -> tuple[Language, ...]:
    import tree_sitter_typescript

    return Language(tree_sitter_typescript.language_tsx()), Language(tree_sitter_typescript.language_typescript())
