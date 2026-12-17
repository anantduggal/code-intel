"""Design drift must score the same siblings as an exhaustive review."""

from __future__ import annotations

from code_intel.review import drift, neighbours
from code_intel.review.engine import review_snapshots
from code_intel.review.linemap import git_diff
from code_intel.review.resident import PreparedSide
from code_intel.review.snapshot import SnapshotBuilder


def test_structural_scores_match_all_pairs_while_skipping_unrelated_functions(git_repo, monkeypatch):
    repo = git_repo("catalog")
    helpers = "def first(): return 1\ndef second(): return 2\n"
    related = "@router.command\ndef archive(): return 3\ndef fetchItem(item): return 4\ndef compute(): return first() + second()\n"
    noise = "".join(f"def other_{i}(): return {i}\n" for i in range(100))
    repo.write("catalog.py", helpers + related + noise)
    base = repo.commit("catalog")
    repo.write("catalog.py", helpers + related + noise + "@router.command\ndef fetch_order(item): return first() + second()\n")
    head = repo.commit("new handler")
    monkeypatch.setattr(neighbours, "embedder", lambda: None)
    with SnapshotBuilder(repo.path) as builder:
        left = PreparedSide(builder.at(base))
        right = PreparedSide(builder.at(head))
        ctx = review_snapshots(left, right, git_diff(repo.path, base, head), checks=()).context
        target = next(n for n in ctx.hix.symbols.values() if n.name == "fetch_order")
        ctx.hub_min = 10  # Both helpers are rare in this comparison.
        profiles = {}
        actual = drift.find_siblings(ctx, target, set(), profiles)
        monkeypatch.setattr(drift.SiblingIndex, "related", lambda self, ix, profile: set(self.functions))
        exhaustive = drift.find_siblings(ctx, target, set())
        assert actual == exhaustive
        assert {s.node.name for s in actual} == {"archive", "fetchItem", "compute"}
        assert not any("other_" in sid for sid in profiles)
