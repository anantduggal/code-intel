"""eval/contextpack/plans.py: how a plan is scored against what the fix touched."""

import pytest

from eval.contextpack.plans import score

pytestmark = pytest.mark.measuring


def test_score_counts_boundary_overlap_once_and_keeps_added_tests_in_denominator():
    task = {"task": "boundary", "base_commit": "same"}
    target = {"file": "prices.py", "name": "price", "start": 3, "end": 5}
    plan = {"targets": [target, dict(target, start=5, end=6, name="sale")], "tests": [{"file": "test_old.py"}]}
    gold = dict(
        task,
        hunks=[{"path": "prices.py", "start": 5, "end": 5}, {"path": "other.py", "start": 3, "end": 5}],
        funcs=["prices.py:price", "other.py:total"],
        files=["prices.py", "other.py"],
        test_files=["test_old.py", "test_added.py"],
    )
    metrics = score(dict(task, plan=plan), gold)["metrics"]
    assert metrics["precision@5"] == 2 / 5 and metrics["recall@5"] == 1 / 2
    assert metrics["test_recall"] == 1 / 2 and metrics["func@5"] == 0
    assert score(dict(task, error="TimeoutExpired"), gold)["metrics"]["recall@5"] == 0
    assert score(task, dict(gold, test_files=[]))["metrics"]["test_recall"] is None
    with pytest.raises(ValueError, match="Mismatched"):
        score(task, dict(gold, base_commit="different"))


def test_scoring_removes_only_the_declared_mount_and_preserves_constructors():
    keys = {"task": "nested", "base_commit": "a"}
    gold = dict(
        keys,
        files=["frontend/a.ts"],
        funcs=["frontend/a.ts:Box.__init__"],
        test_files=["frontend/a.test.ts"],
        hunks=[{"path": "frontend/a.ts", "start": 5, "end": 5}],
    )
    target = {"file": "frontend/frontend/a.ts", "name": "Box", "start": 4, "end": 6}
    plan = {"targets": [target], "tests": [{"file": "frontend/frontend/a.test.ts"}]}
    assert score(dict(keys, plan=plan), gold)["metrics"]["file@5"] == 0
    metrics = score(dict(keys, plan=plan, mount="frontend/"), gold)["metrics"]
    assert metrics["func@5"] == 0
    assert metrics["file@5"] == metrics["test_recall"] == metrics["point@1"] == 1
