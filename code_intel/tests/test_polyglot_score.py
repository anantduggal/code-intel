"""Missing targets remain misses and a small sample cannot produce a spurious confidence interval."""

import pytest

from eval.dead.polyglot.declarations import Claim
from eval.dead.polyglot.deletion import Verdict
from eval.dead.polyglot.score import compare

pytestmark = pytest.mark.measuring


def test_shared_denominator_includes_other_tools_and_unsure_counts_against_precision() -> None:
    first, second, third, uncertain = [Claim(f"{name}.ts", 1, name) for name in "abcd"]
    rows = [Verdict(key, "dead", "") for key in (first, second, third)] + [Verdict(uncertain, "unsure", "unmapped")]
    result = compare(rows, {first, second, uncertain}, {second}, draws=200)
    assert result.candidate.precision == result.candidate.recall == result.candidate.f1 == 2 / 3
    assert result.competitor.f1 == 0.5
    assert result.shared_hits == 1
    assert result.interval == compare(reversed(rows), {first, second, uncertain}, {second}, draws=200).interval


def test_cluster_sampling_keeps_multiple_definitions_in_one_file_together() -> None:
    keys = {Claim("cart.go", i, f"item{i}") for i in range(1, 61)}
    result = compare([Verdict(key, "dead", "") for key in keys], keys, set())
    assert result.interval is None
    assert result.competitor.precision is None
    assert result.competitor.recall == 0


def test_empty_pool_is_not_a_win() -> None:
    result = compare([], set(), set())
    assert result.candidate.f1 is None and result.interval is None


def test_missing_or_duplicate_verdicts_fail_closed() -> None:
    key = Claim("Shop.java", 2, "update")
    row = Verdict(key, "alive", "")
    with pytest.raises(ValueError, match="Every claim"):
        compare([], {key}, set())
    with pytest.raises(ValueError, match="Duplicate"):
        compare([row, row], set(), {key})
