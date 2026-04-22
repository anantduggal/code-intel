from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from search.bm25 import BM25Index
from search.embeddings import EmbeddingIndex, embed_query

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SearchResult dataclass
# ---------------------------------------------------------------------------


@dataclass
class SearchResult:
    """A single hybrid search result with ranking metadata."""

    node_id: str
    score: float
    bm25_rank: int | None
    semantic_rank: int | None
    text_snippet: str


# ---------------------------------------------------------------------------
# RRF fusion
# ---------------------------------------------------------------------------


def _rrf_fuse(
    bm25_results: list[tuple[str, float]],
    semantic_results: list[tuple[str, float]],
    k: int = 60,
) -> list[tuple[str, float, int | None, int | None]]:
    """Reciprocal Rank Fusion of BM25 and semantic result lists.

    Returns (doc_id, rrf_score, bm25_rank_or_None, semantic_rank_or_None) sorted by score descending.
    """
    bm25_ranks: dict[str, int] = {doc_id: rank + 1 for rank, (doc_id, _) in enumerate(bm25_results)}
    semantic_ranks: dict[str, int] = {doc_id: rank + 1 for rank, (doc_id, _) in enumerate(semantic_results)}

    bm25_fallback = len(bm25_results) + 1
    semantic_fallback = len(semantic_results) + 1

    all_doc_ids = set(bm25_ranks.keys()) | set(semantic_ranks.keys())
    fused: list[tuple[str, float, int | None, int | None]] = []

    for doc_id in all_doc_ids:
        bm25_r = bm25_ranks.get(doc_id, bm25_fallback)
        semantic_r = semantic_ranks.get(doc_id, semantic_fallback)
        rrf_score = 1.0 / (k + bm25_r) + 1.0 / (k + semantic_r)
        fused.append(
            (
                doc_id,
                rrf_score,
                bm25_ranks.get(doc_id),
                semantic_ranks.get(doc_id),
            )
        )

    fused.sort(key=lambda x: x[1], reverse=True)
    return fused


# ---------------------------------------------------------------------------
# HybridSearch
# ---------------------------------------------------------------------------


@dataclass
class HybridSearch:
    """Hybrid search combining BM25 and semantic embedding search via RRF."""

    bm25_index: BM25Index
    embedding_index: EmbeddingIndex
    text_representations: dict[str, str]
    client: object | None = None  # genai.Client; typed as object to avoid import at field level
    embed_fn: Callable[[str], list[float]] | None = None

    def search(self, query: str, top_k: int = 20, mode: str = "hybrid", k: int = 60) -> list[SearchResult]:
        """Search with selectable mode: 'hybrid', 'bm25', or 'semantic'."""
        if mode == "bm25":
            return self._search_bm25(query, top_k)
        elif mode == "semantic":
            return self._search_semantic(query, top_k)
        elif mode == "hybrid":
            return self._search_hybrid(query, top_k, k)
        else:
            raise ValueError(f"Unknown search mode: {mode!r}. Must be 'hybrid', 'bm25', or 'semantic'.")

    def _search_bm25(self, query: str, top_k: int) -> list[SearchResult]:
        """BM25-only search."""
        results = self.bm25_index.search(query, top_k=top_k)
        return [
            SearchResult(
                node_id=doc_id,
                score=score,
                bm25_rank=rank + 1,
                semantic_rank=None,
                text_snippet=self.text_representations.get(doc_id, "")[:200],
            )
            for rank, (doc_id, score) in enumerate(results)
        ]

    def _search_semantic(self, query: str, top_k: int) -> list[SearchResult]:
        """Semantic-only search."""
        query_emb = self.embed_fn(query) if self.embed_fn is not None else embed_query(query, client=self.client)
        results = self.embedding_index.search(query_emb, top_k=top_k)
        return [
            SearchResult(
                node_id=doc_id,
                score=score,
                bm25_rank=None,
                semantic_rank=rank + 1,
                text_snippet=self.text_representations.get(doc_id, "")[:200],
            )
            for rank, (doc_id, score) in enumerate(results)
        ]

    def _search_hybrid(self, query: str, top_k: int, k: int) -> list[SearchResult]:
        """Hybrid search: BM25 + semantic fused via RRF."""
        bm25_results = self.bm25_index.search(query, top_k=top_k)
        query_emb = self.embed_fn(query) if self.embed_fn is not None else embed_query(query, client=self.client)
        semantic_results = self.embedding_index.search(query_emb, top_k=top_k)

        fused = _rrf_fuse(bm25_results, semantic_results, k=k)
        return [
            SearchResult(
                node_id=doc_id,
                score=rrf_score,
                bm25_rank=bm25_rank,
                semantic_rank=semantic_rank,
                text_snippet=self.text_representations.get(doc_id, "")[:200],
            )
            for doc_id, rrf_score, bm25_rank, semantic_rank in fused[:top_k]
        ]


# ---------------------------------------------------------------------------
# Process grouping
# ---------------------------------------------------------------------------


def build_symbol_to_processes(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Build mapping of symbol_id -> list[process_id] from STEP_IN_PROCESS edges.

    STEP_IN_PROCESS edges: source_id = symbol, target_id = process.
    """
    mapping: dict[str, list[str]] = defaultdict(list)
    for edge in graph.get_edges(edge_type=EdgeType.STEP_IN_PROCESS):
        mapping[edge.source_id].append(edge.target_id)
    return dict(mapping)


def group_by_process(
    results: list[SearchResult],
    symbol_to_processes: dict[str, list[str]],
    graph: KnowledgeGraph,
) -> dict[str, list[SearchResult]]:
    """Group search results by process name.

    Symbols with STEP_IN_PROCESS edges are grouped under the process node's name.
    Symbols without processes go into the '_ungrouped' bucket.
    A symbol in multiple processes appears in each group.
    """
    groups: dict[str, list[SearchResult]] = defaultdict(list)

    for result in results:
        process_ids = symbol_to_processes.get(result.node_id, [])
        if not process_ids:
            groups["_ungrouped"].append(result)
        else:
            for process_id in process_ids:
                process_node = graph.get_node(process_id)
                group_name = process_node.name if process_node else process_id
                groups[group_name].append(result)

    return dict(groups)
