"""Shared machinery for tree-sitter language plug-ins driven by a spec and tags queries.

Queries live in ``pipeline/languages/queries/``. Files named ``<lang>-tags.scm`` are vendored verbatim from the
grammar's own repository (MIT/Apache grammars only; attribution in ``THIRD_PARTY_NOTICES.md``); ``<lang>.scm`` holds
code-intel's own captures. Grammars come from their PyPI packages (``tree-sitter-<lang>``), never from a bundle.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

QUERIES_DIR = Path(__file__).parent / "queries"


@dataclass(frozen=True)
class LanguageSpec:
    """A language for the spec-driven plug-ins: its id and file extensions, the grammar package and the function in it
    that returns the tree-sitter language, and the query files to run. ``builtins`` and ``default_excludes`` are set by
    some specs but nothing reads them: the plug-ins apply their own rules in code."""

    id: str
    extensions: frozenset[str]
    grammar_module: str
    queries: tuple[str, ...]  # file names under QUERIES_DIR, concatenated in order
    builtins: frozenset[str] = frozenset()
    default_excludes: tuple[str, ...] = ()  # pipeline.scan pattern shapes
    language_function: str = "language"


@dataclass
class Grammar:
    """Lazily built tree-sitter Language, Parser and Query for a spec."""

    spec: LanguageSpec
    _cache: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def language(self):
        """The tree-sitter Language from ``spec.grammar_module``, built on first use."""
        from tree_sitter import Language

        module = importlib.import_module(self.spec.grammar_module)
        return Language(getattr(module, self.spec.language_function)())

    @cached_property
    def parser(self):
        """A Parser for :attr:`language`, built on first use and then reused."""
        from tree_sitter import Parser

        return Parser(self.language)

    @cached_property
    def query(self):
        """The spec's query files compiled into one Query, on first use."""
        from tree_sitter import Query

        return Query(self.language, query_source(self.spec.queries))

    def parse(self, source: bytes):
        """The syntax tree of ``source``."""
        return self.parser.parse(source)

    def matches(self, node) -> list[tuple[int, dict[str, list[Any]]]]:
        """Every match of :attr:`query` under ``node``: its pattern index and its captures by name."""
        from tree_sitter import QueryCursor

        return QueryCursor(self.query).matches(node)


def lines_with_name(root: Any, name: str) -> set[int]:
    """The lines on which the code of a syntax tree has a *name*: no comment, and no text that is a value."""
    found, todo, wanted = set(), [root], name.encode()
    while todo:
        node = todo.pop()
        todo += node.children
        if not node.child_count and node.text == wanted and "string" not in node.type:
            found.add(node.start_point[0] + 1)
        elif node.type == "preproc_arg":  # what a C macro stands for has no tree
            words = re.compile(rb"(?<!\w)" + re.escape(wanted) + rb"(?!\w)")
            found |= {node.start_point[0] + 1 + i for i, line in enumerate(node.text.split(b"\n")) if words.search(line)}
    return found


def query_source(names: tuple[str, ...]) -> str:
    """The named files under ``QUERIES_DIR``, read and joined with newlines in the given order."""
    return "\n".join((QUERIES_DIR / n).read_text() for n in names)


def written_at(node, source: bytes) -> list[int]:
    """``[line, column]`` where a node begins, the line from 1 and the column from 0 in characters: the form of ``call_at``."""
    row, column = node.start_point
    return [row + 1, len(source[node.start_byte - column : node.start_byte].decode("utf-8", errors="replace"))]


def text(node, source: bytes) -> str:
    """The source text a node spans, decoded as UTF-8 with undecodable bytes replaced."""
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
