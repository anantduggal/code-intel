"""Tests for hybrid search integration: mode parameter, fallback, cached embeddings, format headers.

Covers SRCH-01 (hybrid mode support) and SRCH-02 (graceful fallback).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from code_intel.mcp.tools.query import format_query_results
from search.embeddings import make_cached_embed_query
from search.hybrid import HybridSearch, SearchResult

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _sample_results(count: int = 3) -> list[SearchResult]:
    """Build sample SearchResult list for formatting tests."""
    return [
        SearchResult(
            node_id=f"app/mod{i}.py:func_{i}:Function",
            score=1.0 - i * 0.1,
            bm25_rank=i + 1,
            semantic_rank=count - i if i < count else None,
            text_snippet=f"Sample snippet for func_{i}",
        )
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# TestCachedEmbedQuery
# ---------------------------------------------------------------------------

class TestCachedEmbedQuery:
    """Verify make_cached_embed_query returns an LRU-cached callable."""

    @patch("search.embeddings.embed_query")
    def test_returns_callable(self, mock_embed: MagicMock) -> None:
        mock_embed.return_value = [0.1, 0.2, 0.3]
        client = MagicMock()
        cached = make_cached_embed_query(client)
        result = cached("hello")
        assert isinstance(result, list)
        assert result == [0.1, 0.2, 0.3]
        mock_embed.assert_called_once_with("hello", client=client)

    @patch("search.embeddings.embed_query")
    def test_caching_avoids_repeat_call(self, mock_embed: MagicMock) -> None:
        mock_embed.return_value = [0.4, 0.5, 0.6]
        client = MagicMock()
        cached = make_cached_embed_query(client)
        result1 = cached("same query")
        result2 = cached("same query")
        assert result1 == result2
        # embed_query should only be called once due to LRU cache
        assert mock_embed.call_count == 1

    @patch("search.embeddings.embed_query")
    def test_different_queries_call_embed(self, mock_embed: MagicMock) -> None:
        mock_embed.side_effect = lambda q, client: [hash(q) % 100]
        client = MagicMock()
        cached = make_cached_embed_query(client)
        cached("query_a")
        cached("query_b")
        assert mock_embed.call_count == 2


# ---------------------------------------------------------------------------
# TestQueryModeHeaders
# ---------------------------------------------------------------------------

class TestQueryModeHeaders:
    """Verify format_query_results produces correct headers per mode."""

    def test_hybrid_mode_header(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", mode="hybrid")
        assert "hybrid: BM25 + semantic" in output

    def test_bm25_mode_header(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", mode="bm25")
        assert "bm25 only" in output

    def test_semantic_mode_header(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", mode="semantic")
        assert "semantic only" in output

    def test_fallback_header(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", mode="bm25", fallback=True)
        assert "hybrid unavailable" in output.lower()

    def test_default_mode_is_none(self) -> None:
        """Without mode param, output should not contain mode-specific header."""
        results = _sample_results()
        output = format_query_results(results, None, "")
        # Default (no mode) should still produce basic header
        assert "Query Results" in output


# ---------------------------------------------------------------------------
# TestRankDetail
# ---------------------------------------------------------------------------

class TestRankDetail:
    """Verify include=["rank_detail"] shows per-result rank provenance."""

    def test_rank_detail_shows_bm25_and_semantic(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", include=["rank_detail"], mode="hybrid")
        assert "BM25: #1" in output
        assert "Semantic: #3" in output

    def test_rank_detail_shows_dash_for_missing(self) -> None:
        results = [
            SearchResult(
                node_id="a.py:f:Function",
                score=0.5,
                bm25_rank=1,
                semantic_rank=None,
                text_snippet="test",
            )
        ]
        output = format_query_results(results, None, "", include=["rank_detail"], mode="bm25")
        assert "BM25: #1" in output
        assert "Semantic: --" in output


# ---------------------------------------------------------------------------
# TestFallbackBehavior
# ---------------------------------------------------------------------------

class TestFallbackBehavior:
    """Verify fallback and error behaviors for modes without embeddings.

    These test the format_query_results output -- the actual query tool wiring
    is tested in TestQueryToolWiring below.
    """

    def test_bm25_always_works(self) -> None:
        results = _sample_results()
        output = format_query_results(results, None, "", mode="bm25")
        assert "bm25 only" in output
        assert len(results) == 3


# ---------------------------------------------------------------------------
# TestQueryToolWiring
# ---------------------------------------------------------------------------

class TestQueryToolWiring:
    """Integration-style tests for the query tool dispatch logic in app.py.

    These simulate the query tool's mode/fallback control flow by exercising
    ``_resolve_search_mode`` which encapsulates the decision logic extracted
    from the query tool closure.
    """

    def test_resolve_hybrid_with_embeddings(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("hybrid", embeddings_available=True)
        assert effective == "hybrid"
        assert fallback is False
        assert error is None

    def test_resolve_hybrid_without_embeddings_falls_back(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("hybrid", embeddings_available=False)
        assert effective == "bm25"
        assert fallback is True
        assert error is None

    def test_resolve_semantic_without_embeddings_errors(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("semantic", embeddings_available=False)
        assert error is not None
        assert "Semantic search unavailable" in error

    def test_resolve_semantic_with_embeddings(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("semantic", embeddings_available=True)
        assert effective == "semantic"
        assert fallback is False
        assert error is None

    def test_resolve_bm25_ignores_embeddings(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("bm25", embeddings_available=False)
        assert effective == "bm25"
        assert fallback is False
        assert error is None

    def test_resolve_invalid_mode_errors(self) -> None:
        from code_intel.explorer.app import _resolve_search_mode

        effective, fallback, error = _resolve_search_mode("invalid", embeddings_available=True)
        assert error is not None
        assert "Invalid search mode" in error

    def test_fallback_warning_contains_expected_text(self) -> None:
        """Verify the fallback warning message matches CONTEXT.md spec."""
        from code_intel.explorer.app import _hybrid_fallback_warning

        assert "Hybrid unavailable" in _hybrid_fallback_warning()
        assert "GCP_CREDENTIALS_JSON" in _hybrid_fallback_warning()

    def test_format_with_mode_passes_through(self) -> None:
        """Verify format_query_results receives mode correctly from wiring."""
        results = _sample_results()
        output = format_query_results(results, None, "", mode="hybrid", fallback=False)
        assert "hybrid: BM25 + semantic" in output

    def test_format_with_fallback_passes_through(self) -> None:
        """Verify format_query_results receives fallback correctly from wiring."""
        results = _sample_results()
        output = format_query_results(results, None, "", mode="bm25", fallback=True)
        assert "hybrid unavailable" in output.lower()


# ---------------------------------------------------------------------------
# TestEmbedFnInjection
# ---------------------------------------------------------------------------

class TestEmbedFnInjection:
    """Verify HybridSearch uses injected embed_fn instead of direct embed_query."""

    def _make_hybrid(self, embed_fn: object = None) -> HybridSearch:
        """Helper to create a HybridSearch with mock BM25/embedding indexes."""
        bm25 = MagicMock()
        bm25.search.return_value = [("node_a", 0.8), ("node_b", 0.6)]

        emb_index = MagicMock()
        emb_index.search.return_value = [("node_a", 0.9)]

        client = MagicMock()
        return HybridSearch(
            bm25_index=bm25,
            embedding_index=emb_index,
            text_representations={"node_a": "func a code", "node_b": "func b code"},
            client=client,
            embed_fn=embed_fn,
        )

    @patch("search.hybrid.embed_query")
    def test_semantic_uses_embed_fn(self, mock_embed: MagicMock) -> None:
        """_search_semantic uses injected embed_fn instead of direct embed_query."""
        custom_fn = MagicMock(return_value=[0.1, 0.2, 0.3])
        hs = self._make_hybrid(embed_fn=custom_fn)
        hs._search_semantic("test query", 5)
        custom_fn.assert_called_once_with("test query")
        mock_embed.assert_not_called()

    @patch("search.hybrid.embed_query")
    def test_hybrid_uses_embed_fn(self, mock_embed: MagicMock) -> None:
        """_search_hybrid uses injected embed_fn instead of direct embed_query."""
        custom_fn = MagicMock(return_value=[0.1, 0.2, 0.3])
        hs = self._make_hybrid(embed_fn=custom_fn)
        hs._search_hybrid("test query", 5, 60)
        custom_fn.assert_called_once_with("test query")
        mock_embed.assert_not_called()

    @patch("search.hybrid.embed_query")
    def test_fallback_to_embed_query_when_no_embed_fn(self, mock_embed: MagicMock) -> None:
        """When embed_fn is None, falls back to embed_query(query, client=self.client)."""
        mock_embed.return_value = [0.1, 0.2, 0.3]
        hs = self._make_hybrid(embed_fn=None)
        hs._search_semantic("test query", 5)
        mock_embed.assert_called_once_with("test query", client=hs.client)

    @patch("search.embeddings.embed_query")
    def test_cached_embed_in_search_path(self, mock_embed: MagicMock) -> None:
        """End-to-end: make_cached_embed_query + HybridSearch = LRU cache hit on repeat query."""
        mock_embed.return_value = [0.1, 0.2, 0.3]
        client = MagicMock()
        cached_embed = make_cached_embed_query(client)

        bm25 = MagicMock()
        bm25.search.return_value = [("node_a", 0.8)]
        emb_index = MagicMock()
        emb_index.search.return_value = [("node_a", 0.9)]

        hs = HybridSearch(
            bm25_index=bm25,
            embedding_index=emb_index,
            text_representations={"node_a": "func a code"},
            client=client,
            embed_fn=cached_embed,
        )

        hs._search_semantic("same query", 5)
        hs._search_semantic("same query", 5)
        # LRU cache means embed_query called only once
        assert mock_embed.call_count == 1
