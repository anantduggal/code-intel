"""A prepared side may serve different diffs without sharing the answers between them."""

from __future__ import annotations

from dataclasses import replace

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.review import checks
from code_intel.review.engine import review_snapshots
from code_intel.review.linemap import git_diff
from code_intel.review.pack import pack_context
from code_intel.review.reach import reach_context
from code_intel.review.resident import PreparedSide
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder


def _answer(report):
    payload = report.to_dict()
    payload["stats"] = {key: value for key, value in payload["stats"].items() if key != "timings"}
    return payload, pack_context(report, report.context), reach_context(report.context, 8000)


def _no_walk(*args, **kwargs):
    pytest.fail("a prepared side must answer from its index")


def test_two_diffs_share_a_base_without_another_graph_walk(git_repo, monkeypatch):
    repo = git_repo("catalog")
    repo.write("prices.py", "def price(amount):\n    return amount\n")
    repo.write("orders.py", "from prices import price\n\ndef total():\n    return price(amount=5) + price(amount=7)\n")
    repo.write("test_orders.py", "from orders import total\n\ndef test_total():\n    assert total() == 12\n")
    base = repo.commit("catalog")
    repo.write("prices.py", "def price(value):\n    return value\n")
    broken = repo.commit("rename parameter")
    repo.write("orders.py", "def total():\n    return 12\n")
    removed = repo.commit("remove both calls")
    with SnapshotBuilder(repo.path) as builder:
        left = builder.at(base)
        heads = [builder.at(sha) for sha in (broken, removed)]
        diffs = [git_diff(repo.path, base, head.sha) for head in heads]
        # Oracle uses the original exhaustive dead-code candidate list.
        with monkeypatch.context() as patch:
            patch.setattr(checks, "_dead_candidates", lambda ctx: sorted(ctx.hix.symbols))
            expected = [_answer(review_snapshots(left, head, diff)) for head, diff in zip(heads, diffs, strict=True)]
        assert any(f["rule"] == "broken-call" for f in expected[0][0]["findings"])
        assert expected[0][0]["tests_to_run"]
        prepared = PreparedSide(left)
        right = [PreparedSide(head) for head in heads]
        monkeypatch.setattr(KnowledgeGraph, "iter_nodes", _no_walk)
        monkeypatch.setattr(KnowledgeGraph, "iter_edges", _no_walk)
        for i in (0, 1, 0):
            report = review_snapshots(prepared, right[i], diffs[i])
            assert _answer(report) == expected[i]
            report.context.base._lines["prices.py"] = ["poison"]
            report.context.hix._selected.clear()


def test_prepared_side_rejects_worktrees_swapped_commits_and_expired_scratch(git_repo):
    repo = git_repo("catalog")
    repo.write("prices.py", "def price(): return 5\n")
    sha = repo.commit("catalog")
    with SnapshotBuilder(repo.path) as builder:
        snap = builder.at(sha)
        with pytest.raises(ValueError, match="committed"):
            PreparedSide(replace(snap, sha=WORKTREE))
        side = PreparedSide(snap)
        with pytest.raises(ValueError, match="stale"):
            side.for_revision("0" * 40)
    with pytest.raises(ValueError, match="expired"):
        side.for_revision(sha)


def test_only_changed_files_need_decorator_span_checks(git_repo, monkeypatch):
    repo = git_repo("catalog")
    repo.write("unchanged.py", "@trace\ndef quiet(): return 5\n")
    repo.write("prices.py", "@trace\ndef price(): return 5\n")
    base = repo.commit("catalog")
    repo.write("prices.py", "@logged\ndef price(): return 5\n")
    head = repo.commit("change decorator")
    seen = set()
    original = checks._touches

    def track(node, lines, snapshot):
        seen.add(node.file_path)
        return original(node, lines, snapshot)

    monkeypatch.setattr(checks, "_touches", track)
    with SnapshotBuilder(repo.path) as builder:
        report = review_snapshots(builder.at(base), builder.at(head), git_diff(repo.path, base, head), checks=())
        assert seen == {"prices.py"}
        assert any("price:" in sid for sid in report.context.modified_ids)


@pytest.mark.parametrize("dropped_side", ["head", "base"])
def test_unread_side_does_not_turn_a_touched_symbol_into_a_change(git_repo, dropped_side, monkeypatch):
    repo = git_repo("catalog")
    valid = "def price(amount): return amount\n"
    invalid = "def price(amount): return amount +\n"
    repo.write("prices.py", invalid if dropped_side == "base" else valid)
    base = repo.commit("catalog")
    repo.write("prices.py", invalid if dropped_side == "head" else valid)
    head = repo.commit("change the definition itself")
    with SnapshotBuilder(repo.path) as builder:
        left = PreparedSide(builder.at(base))
        right = PreparedSide(builder.at(head))
        monkeypatch.setattr(KnowledgeGraph, "iter_nodes", _no_walk)
        monkeypatch.setattr(KnowledgeGraph, "iter_edges", _no_walk)
        report = review_snapshots(left, right, git_diff(repo.path, base, head))
        assert any(f"not in the {dropped_side} graph" in problem and "prices.py" in problem for problem in report.not_in_graph)
        assert not report.context.added_ids
        assert not report.context.removed_ids
        assert not report.context.modified_ids
