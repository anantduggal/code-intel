"""A review builds its base and head graphs at once, in two worker processes: the same graphs, about half the wait."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.review import snapshot
from code_intel.review.engine import review
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder

CART = "def price(item):\n    return item.price\n\n\ndef total(items):\n    return sum(price(i) for i in items)\n"
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items)\n"


def _shop(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    base = repo.commit("cart")
    repo.write("shop/cart.py", CART.replace("item.price", "item.price * item.qty"))
    return repo, base, repo.commit("price counts the quantity")


def _shape(graph):
    nodes = sorted((n.id, n.kind, n.start_line, n.end_line) for n in graph.iter_nodes())
    return nodes, sorted((e.source_id, e.target_id, str(e.type)) for e in graph.iter_edges())


def test_two_commits_build_at_once_into_the_graphs_one_at_a_time_builds(git_repo):
    repo, base, head = _shop(git_repo)
    with SnapshotBuilder(repo.path) as sb:
        bsnap, hsnap, secs = sb.pair(base, head)
        assert (bsnap.sha, hsnap.sha) == (base, head)
        assert set(secs) == {"base_graph_s", "head_graph_s", "graphs_at_once"}  # at once wherever processes can start
        assert bsnap.files == hsnap.files == ["shop/api.py", "shop/cart.py"]
    with SnapshotBuilder(repo.path) as sb:
        assert (_shape(bsnap.graph), _shape(hsnap.graph)) == (_shape(sb.at(base).graph), _shape(sb.at(head).graph))


def test_a_review_reports_the_same_findings_built_at_once(git_repo, monkeypatch):
    repo, base, head = _shop(git_repo)
    at_once = review(repo.path, f"{base}...{head}").to_dict()

    monkeypatch.setattr(SnapshotBuilder, "pair", SnapshotBuilder._in_turn)
    in_turn = review(repo.path, f"{base}...{head}").to_dict()
    for d in (at_once, in_turn):
        d.pop("stats")
    assert at_once == in_turn and at_once["summary"]["changed_symbols"] >= 1


def test_the_working_tree_side_builds_here_in_turn(git_repo):
    repo, _, head = _shop(git_repo)
    repo.write("shop/api.py", API + "\n\ndef refund(items):\n    return -total(items)\n")
    with SnapshotBuilder(repo.path) as sb:
        bsnap, hsnap, secs = sb.pair(head, WORKTREE)
    assert hsnap.sha == WORKTREE and any(n.name == "refund" for n in hsnap.graph.iter_nodes())
    assert secs["graphs_at_once"] == 0


def test_a_side_that_fails_raises_with_its_reason(git_repo, monkeypatch, tmp_path):
    repo, base, head = _shop(git_repo)
    broken = tmp_path / "python"
    broken.write_text("#!/bin/sh\necho 'out of memory' >&2\nexit 1\n")
    broken.chmod(0o755)
    monkeypatch.setattr(snapshot.sys, "executable", str(broken))  # each side's process fails as an OOM kill would
    with SnapshotBuilder(repo.path) as sb, pytest.raises(RuntimeError, match=r"failed \(rc 1\): out of memory"):
        sb.pair(base, head)


def test_a_caller_reading_its_code_from_stdin_still_builds_at_once(git_repo, tmp_path):
    """multiprocessing's spawn re-runs the caller's main script; one read from stdin made every worker die at start."""
    repo, base, head = _shop(git_repo)
    code = (
        f"from pathlib import Path\nfrom code_intel.review.snapshot import SnapshotBuilder\n"
        f"with SnapshotBuilder(Path({str(repo.path)!r})) as sb:\n"
        f"    print(sb.pair({base!r}, {head!r})[2]['graphs_at_once'])\n"
    )
    env = os.environ | {"PYTHONPATH": str(Path(snapshot.__file__).resolve().parents[2])}
    done = subprocess.run([sys.executable, "-"], input=code, capture_output=True, text=True, env=env, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "1"), done.stderr[-500:]
