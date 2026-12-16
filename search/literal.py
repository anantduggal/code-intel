"""Literal retriever: exact substring search over the indexed source files, mapped to the enclosing symbol.

This is the "I pasted an error message / log line / config key" path. BM25 splits such strings into common words and
ranks whatever repeats them most. A substring match is exact, and the innermost symbol containing it is almost
always what the agent is looking for.

The corpus is every parsed source file (one that defines at least one symbol), read from the working tree the first
time it is needed and kept in memory.
"""

from __future__ import annotations

import bisect
import logging
import re
from collections.abc import Container
from pathlib import Path

from code_intel.constants import NodeKind
from search.symbols import SymbolIndex
from search.text_repr import resolve_source_path

logger = logging.getLogger(__name__)

#: Shortest query the literal retriever runs on.
MIN_LITERAL_CHARS = 4

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\Z")

#: Symbols a literal can be attributed to (the innermost one wins); otherwise the file itself.
_SPAN_KINDS = frozenset(
    k.value
    for k in (
        NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.INTERFACE,
        NodeKind.ENUM, NodeKind.TYPE_ALIAS, NodeKind.CONSTANT, NodeKind.ENDPOINT,
    )
)


def looks_like_literal(query: str) -> bool:
    """True for queries that read as text from the code (several words, punctuation, quotes), not one identifier.

    A single identifier is better served by exact-name pinning and BM25; listing every line that contains it in
    file order would only add noise to the fused ranking.
    """
    q = query.strip()
    if len(q) < MIN_LITERAL_CHARS:
        return False
    return not _IDENTIFIER.match(q)


class LiteralIndex:
    def __init__(self, symbols: SymbolIndex, source_roots: dict[str, Path]):
        self._symbols = symbols
        self._roots = source_roots
        self._texts: dict[str, str] | None = None
        self._line_starts: dict[str, list[int]] = {}
        self._spans: dict[str, list[tuple[int, int, str]]] = {}
        self._file_ids: dict[str, str] = {}
        self._order: list[str] = []
        self._longest_line: dict[str, int] = {}

    def _load(self) -> dict[str, str]:
        if self._texts is not None:
            return self._texts
        # Only parsed source files (those with at least one symbol): data, docs and config files would match pasted
        # text without pointing at any code.
        files: set[str] = set()
        for e in self._symbols.entries.values():
            if e.kind == NodeKind.FILE.value:
                self._file_ids[e.file_path] = e.id
            elif e.kind in _SPAN_KINDS and e.start_line is not None and e.end_line is not None:
                self._spans.setdefault(e.file_path, []).append((e.start_line, e.end_line, e.id))
                files.add(e.file_path)
        texts: dict[str, str] = {}
        for fp in files:
            path = resolve_source_path(fp, self._roots)
            if path is None:
                continue
            try:
                texts[fp] = path.read_text(errors="replace")
            except (OSError, ValueError):
                continue
        test_files = {e.file_path for e in self._symbols.entries.values() if e.is_test}
        self._order = sorted(texts, key=lambda fp: (fp in test_files, fp))
        self._longest_line = {fp: max(map(len, t.split("\n"))) for fp, t in texts.items()}
        self._texts = texts
        logger.info("Literal index: %d files, %d chars", len(texts), sum(len(t) for t in texts.values()))
        return texts

    def _innermost(self, fp: str, line: int) -> str | None:
        best: tuple[int, str] | None = None
        for start, end, node_id in self._spans.get(fp, ()):
            if start <= line <= end and (best is None or end - start < best[0]):
                best = (end - start, node_id)
        return best[1] if best else self._file_ids.get(fp)

    def _line_of(self, fp: str, offset: int) -> int:
        starts = self._line_starts.get(fp)
        if starts is None:
            text = self._texts[fp]  # type: ignore[index]
            starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
            self._line_starts[fp] = starts
        return bisect.bisect_right(starts, offset)

    def search(self, query: str, top_k: int = 100, allow: Container[str] | None = None) -> list[str]:
        """Ids of the symbols whose source contains ``query`` verbatim: non-test files first, then by path and line."""
        q = query.strip()
        if len(q) < MIN_LITERAL_CHARS:
            return []
        texts = self._load()
        out: list[str] = []
        seen: set[str] = set()
        # Every newline-free piece of the query must fit within one line of a file that contains it. A pasted issue
        # paragraph is longer than any line of nearly every source file, so this skips the scan of those files and
        # never drops a match (Django issue queries: ~8 ms -> under 1 ms).
        need = max(map(len, q.split("\n")))
        for fp in self._order:
            if self._longest_line.get(fp, 0) < need:
                continue
            text = texts[fp]
            pos = text.find(q)
            while pos != -1:
                node_id = self._innermost(fp, self._line_of(fp, pos))
                if node_id is not None and node_id not in seen and (allow is None or node_id in allow):
                    seen.add(node_id)
                    out.append(node_id)
                    if len(out) >= top_k:
                        return out
                pos = text.find(q, pos + 1)
        return out
