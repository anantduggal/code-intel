"""Write every search artifact for a built graph into the index directory (``.code-intel/``)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from code_intel.graph import KnowledgeGraph
from search.bm25 import build_bm25_index
from search.symbols import SYMBOLS_FILE, SymbolIndex

logger = logging.getLogger(__name__)


def write_search_indexes(
    graph: KnowledgeGraph,
    output_dir: str | Path,
    text_reprs: dict[str, str],
    build_bm25: Callable[[dict[str, str]], Any] = build_bm25_index,
) -> None:
    """Write the lexical search artifacts for ``graph``.

    - ``bm25_index.json``: BM25 over the per-node text representations (``text_reprs``).
    - ``text_representations.json``: those representations (result snippets).
    - ``symbols.json``: identity, location and filter fields for every node, plus exact-name lookup.

    The embedding index is built separately because it needs an embedding provider.  ``build_bm25`` is injectable so
    callers (and their tests) control how the keyword index is built.
    """
    output_dir = Path(output_dir)
    build_bm25(text_reprs).save(output_dir / "bm25_index.json")
    with open(output_dir / "text_representations.json", "w") as f:
        json.dump(text_reprs, f)
    SymbolIndex.from_graph(graph).save(output_dir / SYMBOLS_FILE)
