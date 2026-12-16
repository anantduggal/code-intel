"""Reciprocal rank fusion: absent documents score zero, weights apply, ties are deterministic."""

from __future__ import annotations

import pytest

from search.hybrid import _rrf_fuse, rrf_fuse


def test_absent_document_gets_nothing_from_that_list():
    fused = rrf_fuse([["a", "b"], ["b"]], k=60)
    scores = {d: s for d, s, _ in fused}
    assert scores["a"] == pytest.approx(1 / 61)
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert [d for d, _, _ in fused] == ["b", "a"]


def test_short_precise_list_is_not_outvoted_by_a_long_noisy_one():
    """One literal hit (d50) must beat the head of a 100-long keyword list it also appears in.

    With the old "absent = rank len+1" rule, d0 scored 1/61 + 1/62 and beat d50 (1/111 + 1/61).
    """
    noisy = [f"d{i}" for i in range(100)]
    fused = rrf_fuse([noisy, ["d50"]])
    assert fused[0][0] == "d50"


def test_weights_scale_each_list():
    fused = rrf_fuse([["a"], ["b"]], weights=[1.0, 2.0])
    assert [d for d, _, _ in fused] == ["b", "a"]
    assert fused[0][1] == pytest.approx(2 / 61)


def test_ranks_report_none_for_absent_lists():
    fused = rrf_fuse([["a", "b"], ["c"]])
    ranks = {d: r for d, _, r in fused}
    assert ranks == {"a": [1, None], "b": [2, None], "c": [None, 1]}


def test_ties_are_deterministic():
    first = [d for d, _, _ in rrf_fuse([["a", "b"], ["b", "a"]])]
    again = [d for d, _, _ in rrf_fuse([["a", "b"], ["b", "a"]])]
    assert first == again == ["a", "b"]


def test_duplicate_ids_within_a_list_use_the_first_rank():
    fused = rrf_fuse([["a", "a", "b"]])
    assert {d: r for d, _, r in fused} == {"a": [1], "b": [3]}


def test_weight_count_must_match_list_count():
    with pytest.raises(ValueError):
        rrf_fuse([["a"], ["b"]], weights=[1.0])


def test_two_list_wrapper_keeps_its_shape():
    fused = _rrf_fuse([("a", 3.0), ("b", 2.0)], [("b", 0.9)])
    assert fused[0] == ("b", pytest.approx(1 / 62 + 1 / 61), 2, 1)
    assert fused[1] == ("a", pytest.approx(1 / 61), 1, None)
