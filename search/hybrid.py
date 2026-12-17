from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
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
    #: Which retrievers found this result: "exact" (pinned by exact name), "meta", "semantic", ...
    sources: tuple[str, ...] = ()
    #: Query terms this result's records contain (set for multi-term queries), so weak hits are visible as such.
    matched_terms: tuple[str, ...] = ()
    #: First line of the definition, when the symbol index knows it (for file:line references).
    start_line: int | None = None
    #: The node's own name and kind, when the symbol index knows them. A community's or a process's id does not hold
    #: them: ``community:<hash>:Community``, ``process:endpoint:ANY:/path/``.
    name: str | None = None
    kind: str | None = None


# ---------------------------------------------------------------------------
# RRF fusion
# ---------------------------------------------------------------------------


#: How deep each retriever's list is before fusion. Fusing lists cut at the caller's top_k (often 10) throws away
#: the documents that two retrievers agree on just below the cut.
FUSION_DEPTH = 100


def rrf_fuse(
    ranked_lists: Sequence[Sequence[str]],
    weights: Sequence[float] | None = None,
    k: int = 60,
) -> list[tuple[str, float, list[int | None]]]:
    """Weighted Reciprocal Rank Fusion (Cormack, Clarke & Buettcher, SIGIR 2009) of N ranked id lists.

    ``score(d) = sum_i weights[i] / (k + rank_i(d))`` over the lists that contain ``d`` (ranks start at 1).
    A document missing from a list gets nothing from that list.  Scoring it as if it were ranked just past the end
    of the list would give every non-match the largest credit a miss can get, so a short, precise list -- one
    literal match, one exact name -- would be outvoted by a long, noisy one.

    Ties are broken by the best rank the document reached in any list, then by first appearance, so the output is
    deterministic.

    Returns ``(doc_id, score, ranks)`` sorted by score descending, where ``ranks[i]`` is the 1-based rank of the
    document in ``ranked_lists[i]`` or ``None`` if absent.
    """
    if weights is None:
        weights = [1.0] * len(ranked_lists)
    if len(weights) != len(ranked_lists):
        raise ValueError(f"got {len(weights)} weights for {len(ranked_lists)} ranked lists")

    rank_maps: list[dict[str, int]] = []
    order: dict[str, int] = {}
    for ids in ranked_lists:
        ranks: dict[str, int] = {}
        for pos, doc_id in enumerate(ids, 1):
            ranks.setdefault(doc_id, pos)
            order.setdefault(doc_id, len(order))
        rank_maps.append(ranks)

    fused: list[tuple[str, float, list[int | None]]] = []
    for doc_id in order:
        per_list = [ranks.get(doc_id) for ranks in rank_maps]
        score = sum(w / (k + r) for w, r in zip(weights, per_list) if r is not None)
        fused.append((doc_id, score, per_list))

    fused.sort(key=lambda x: (-x[1], min(r for r in x[2] if r is not None), order[x[0]]))
    return fused


def _rrf_fuse(
    bm25_results: list[tuple[str, float]],
    semantic_results: list[tuple[str, float]],
    k: int = 60,
) -> list[tuple[str, float, int | None, int | None]]:
    """Two-list form of :func:`rrf_fuse` for BM25 + semantic results.

    Returns (doc_id, rrf_score, bm25_rank_or_None, semantic_rank_or_None) sorted by score descending.
    """
    fused = rrf_fuse([[d for d, _ in bm25_results], [d for d, _ in semantic_results]], k=k)
    return [(doc_id, score, ranks[0], ranks[1]) for doc_id, score, ranks in fused]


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
        """Hybrid search: BM25 + semantic fused via RRF over lists FUSION_DEPTH deep."""
        depth = max(top_k, FUSION_DEPTH)
        bm25_results = self.bm25_index.search(query, top_k=depth)
        query_emb = self.embed_fn(query) if self.embed_fn is not None else embed_query(query, client=self.client)
        semantic_results = self.embedding_index.search(query_emb, top_k=depth)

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
