"""Search with and without embeddings: which mode runs, what the answer says about it, and a question is embedded once."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from code_intel.explorer.app import _resolve_search_mode
from code_intel.mcp.tools.query import format_query_results
from search.embeddings import make_cached_embed_query
from search.hybrid import HybridSearch, SearchResult


@pytest.mark.parametrize(
    ("asked", "embeddings", "runs", "fallback", "error"),
    [
        ("hybrid", True, "hybrid", False, None),
        ("hybrid", False, "bm25", True, None),
        ("semantic", True, "semantic", False, None),
        ("semantic", False, "semantic", False, "Semantic search unavailable"),
        ("bm25", False, "bm25", False, None),
        ("fuzzy", True, "fuzzy", False, "Invalid search mode"),
    ],
)
def test_the_mode_that_runs(asked: str, embeddings: bool, runs: str, fallback: bool, error: str | None) -> None:
    mode, fell_back, said = _resolve_search_mode(asked, embeddings_available=embeddings)
    assert (mode, fell_back) == (runs, fallback)
    assert said is None if error is None else error in (said or "")


@pytest.mark.parametrize(
    ("mode", "fallback", "said"),
    [
        ("hybrid", False, "hybrid: bm25 + semantic"),
        ("bm25", False, "bm25 only"),
        ("semantic", False, "semantic only"),
        ("bm25", True, "hybrid unavailable"),
        (None, False, "query results"),
    ],
)
def test_an_answer_names_the_mode_it_came_from(mode: str | None, fallback: bool, said: str) -> None:
    found = [SearchResult(node_id="app/a.py:f:Function", score=1.0, bm25_rank=1, semantic_rank=None, text_snippet="")]
    how = {} if mode is None else {"mode": mode, "fallback": fallback}
    assert said in format_query_results(found, None, "", **how).lower()


def test_rank_detail_shows_the_place_in_each_list_and_a_dash_for_none() -> None:
    found = [
        SearchResult(node_id=f"app/a.py:{name}:Function", score=0.5, bm25_rank=1, semantic_rank=rank, text_snippet="")
        for name, rank in (("both", 3), ("one", None))
    ]
    lines = format_query_results(found, None, "", include=["rank_detail"], mode="hybrid").splitlines()
    assert any("both" in line and "BM25: #1" in line and "Semantic: #3" in line for line in lines), lines
    assert any("one" in line and "BM25: #1" in line and "Semantic: --" in line for line in lines), lines


def _search(client: object, embed_fn: object) -> HybridSearch:
    bm25, vectors = MagicMock(), MagicMock()
    bm25.search.return_value = [("a", 0.8), ("b", 0.6)]
    vectors.search.return_value = [("a", 0.9)]
    return HybridSearch(bm25_index=bm25, embedding_index=vectors, text_representations={"a": "", "b": ""}, client=client, embed_fn=embed_fn)  # type: ignore[arg-type]


def test_a_question_is_embedded_once_in_every_mode_that_needs_it() -> None:
    client = MagicMock()
    with patch("search.embeddings.embed_query", side_effect=lambda query, client: [float(len(query))]) as embed:
        found = _search(client, make_cached_embed_query(client))
        for question in ("cart", "cart", "orders"):
            found.search(question, mode="semantic")
            found.search(question, mode="hybrid")
        assert [call.args for call in embed.call_args_list] == [("cart",), ("orders",)]
        assert embed.call_args.kwargs == {"client": client}


def test_without_a_cache_the_question_goes_to_the_client() -> None:
    client = MagicMock()
    with patch("search.hybrid.embed_query", return_value=[0.1]) as embed:
        _search(client, None).search("cart", mode="semantic")
    embed.assert_called_once_with("cart", client=client)
