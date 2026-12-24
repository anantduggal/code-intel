"""The optional independent workers and default refresh return the same review."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.review import snapshot
from code_intel.review.backend import export_tree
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


def test_two_commits_build_at_once_into_the_graphs_one_at_a_time_builds(git_repo, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_REVIEW_AT_ONCE", "1")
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
    monkeypatch.setenv("CODE_INTEL_REVIEW_AT_ONCE", "1")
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
    monkeypatch.setenv("CODE_INTEL_REVIEW_AT_ONCE", "1")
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
    env = os.environ | {"CODE_INTEL_REVIEW_AT_ONCE": "1", "PYTHONPATH": str(Path(snapshot.__file__).resolve().parents[2])}
    done = subprocess.run([sys.executable, "-"], input=code, capture_output=True, text=True, env=env, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "1"), done.stderr[-500:]


POINTER = "version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 3\n"


def _filtered(git_repo, attributes: str, filename: str):
    """A repo whose file *filename* goes through a filter that is required and fails, as an LFS smudge does without a
    network or a login."""
    repo = git_repo("filtered")
    repo.write(".gitattributes", attributes)
    repo.write(filename, POINTER)
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.commit("base")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items) or 0\n")
    head = repo.commit("head")
    driver = attributes.split("filter=")[1].split()[0]
    repo.git("config", f"filter.{driver}.smudge", "false")
    repo.git("config", f"filter.{driver}.required", "true")
    return repo, head


def test_an_lfs_file_is_read_as_its_pointer_so_the_review_still_runs(git_repo, tmp_path):
    repo, head = _filtered(git_repo, "*.bin filter=lfs -text\n", "assets/logo.bin")
    assert subprocess.run(["git", "archive", head], cwd=repo.path, capture_output=True).returncode != 0  # plain archive fails
    snapshot.extract(repo.path, head, tmp_path / "out")
    assert (tmp_path / "out/assets/logo.bin").read_text() == POINTER
    assert [c.name for c in review(repo.path, "HEAD~1..HEAD").changed] == ["total"]


def test_the_model_gets_an_lfs_file_as_its_pointer_too(git_repo, tmp_path):
    """Its files were laid out by a second copy of the same steps, without this one: the review failed, or fetched large files."""
    repo, head = _filtered(git_repo, "*.bin filter=lfs -text\n", "assets/logo.bin")
    assert (export_tree(repo.path, head, tmp_path / "out") / "assets/logo.bin").read_text() == POINTER


def test_a_file_that_can_be_run_can_be_run_in_the_copy_too(git_repo, tmp_path):
    repo = git_repo("scripts")
    for name in ("bin/show", "notes.txt"):
        repo.write(name, "#!/bin/sh\necho shown\n")
    (repo.path / "bin/show").chmod(0o755)
    there = export_tree(repo.path, repo.commit("scripts"), tmp_path / "out")
    assert [os.access(there / name, os.X_OK) for name in ("bin/show", "notes.txt")] == [True, False]


def test_a_side_without_a_file_is_empty(git_repo, tmp_path):
    """A repository that begins with an empty commit, and a change that takes every file away."""
    repo = git_repo("shop")
    first = repo.commit("begin")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    second = repo.commit("shop")
    repo.remove("shop/cart.py")
    last = repo.commit("gone")
    (tmp_path / "out").mkdir()
    for sha in (first, last):
        assert list(export_tree(repo.path, sha, tmp_path / "out").iterdir()) == []
    assert [(c.name, c.change) for c in review(repo.path, f"{first}..{second}").changed] == [("total", "added")]
    assert [(c.name, c.change) for c in review(repo.path, f"{second}..{last}").changed] == [("total", "removed")]


def test_a_file_that_an_archive_rewrites_is_read_as_it_is_stored(git_repo, tmp_path):
    repo = git_repo("shop")
    repo.write(".gitattributes", "version.py export-subst\n")
    repo.write("version.py", 'COMMIT = "$Format:%H$"\n')
    sha = repo.commit("shop")
    snapshot.extract(repo.path, sha, tmp_path / "one")
    for tree in (tmp_path / "one", export_tree(repo.path, sha, tmp_path / "two")):
        assert (tree / "version.py").read_text() == 'COMMIT = "$Format:%H$"\n'


def test_a_side_git_cannot_read_raises_with_gits_reason(git_repo, tmp_path):
    repo, head = _filtered(git_repo, "*.key filter=crypt -text\n", "api.key")
    with pytest.raises(RuntimeError, match=r"git archive \w+ failed: .*smudge filter crypt failed"):
        snapshot.extract(repo.path, head, tmp_path / "out")


@pytest.mark.parametrize(("forced", "at_once"), [("", 0), ("1", 1), ("0", 0)])
def test_reviews_build_in_turn_unless_told(git_repo, monkeypatch, forced, at_once):
    repo, base, head = _shop(git_repo)
    monkeypatch.setenv("CODE_INTEL_REVIEW_AT_ONCE", forced)
    with SnapshotBuilder(repo.path) as sb:
        bsnap, hsnap, secs = sb.pair(base, head)
    assert secs["graphs_at_once"] == at_once and (bsnap.sha, hsnap.sha) == (base, head)
