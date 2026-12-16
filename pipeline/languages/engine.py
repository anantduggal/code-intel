"""Shared machinery for tree-sitter language plug-ins driven by a spec and tags queries.

Queries live in ``pipeline/languages/queries/``. Files named ``<lang>-tags.scm`` are vendored verbatim from the
grammar's own repository (MIT/Apache grammars only; attribution in ``THIRD_PARTY_NOTICES.md``); ``<lang>.scm`` holds
code-intel's own captures. Grammars come from their PyPI packages (``tree-sitter-<lang>``), never from a bundle.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

QUERIES_DIR = Path(__file__).parent / "queries"


@dataclass(frozen=True)
class LanguageSpec:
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
        from tree_sitter import Language

        module = importlib.import_module(self.spec.grammar_module)
        return Language(getattr(module, self.spec.language_function)())

    @cached_property
    def parser(self):
        from tree_sitter import Parser

        return Parser(self.language)

    @cached_property
    def query(self):
        from tree_sitter import Query

        return Query(self.language, query_source(self.spec.queries))

    def parse(self, source: bytes):
        return self.parser.parse(source)

    def matches(self, node) -> list[tuple[int, dict[str, list[Any]]]]:
        from tree_sitter import QueryCursor

        return QueryCursor(self.query).matches(node)


def query_source(names: tuple[str, ...]) -> str:
    return "\n".join((QUERIES_DIR / n).read_text() for n in names)


def text(node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
