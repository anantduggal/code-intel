"""The graphs that reviews keep in a project: the last used ones stay, the others go, and nothing else in the folder is touched."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_intel.review import snapshot
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import SnapshotBuilder, review_cache, tree_id
from code_intel.tests.conftest import GitRepo

KEPT = 3
Shop = tuple[GitRepo, list[str]]


@pytest.fixture
def shop(git_repo, monkeypatch: pytest.MonkeyPatch) -> Shop:
    """Five commits, and a limit of three graphs."""
    monkeypatch.setattr(snapshot, "KEPT_GRAPHS", KEPT)
    repo = git_repo("shop")
    commits = []
    for n in range(5):
        repo.write("shop/cart.py", f"def total():\n    return {n}\n")
        repo.commit(f"{n}")
        commits.append(str(repo.git("rev-parse", "HEAD")).strip())
    return repo, commits


def _look_at(repo: GitRepo, commit: str, cache: Path | None = None) -> snapshot.Snapshot:
    """In a time of its own: the clock of a file can be coarse."""
    for graph in review_cache(repo.path).glob("*.pickle"):
        then = graph.stat().st_mtime - 10
        os.utime(graph, (then, then))
    with SnapshotBuilder(repo.path, cache_dir=cache or review_cache(repo.path)) as builder:
        return builder.at(commit)


def _last_changed(folder: Path, seconds_ago: float) -> None:
    then = time.time() - seconds_ago
    os.utime(folder, (then, then))


def _trees(repo: GitRepo, commits: list[str]) -> set[str]:
    return {tree_id(repo.path, commit) for commit in commits}


def _kept(cache: Path) -> set[str]:
    return {path.name.partition("-")[0] for path in cache.glob("*.pickle")}


@pytest.mark.parametrize("versions", ["one version", "each another version"])
def test_the_last_used_graphs_stay(shop: Shop, monkeypatch: pytest.MonkeyPatch, versions: str) -> None:
    repo, commits = shop
    for n, commit in enumerate(commits):
        if versions != "one version":
            monkeypatch.setattr(snapshot, "_code_version", lambda n=n: f"{n:012x}")
        _look_at(repo, commit)
    assert _kept(review_cache(repo.path)) == _trees(repo, commits[-KEPT:])
    assert len(list(review_cache(repo.path).iterdir())) == KEPT


def test_the_base_of_an_open_branch_stays(shop: Shop) -> None:
    repo, (base, *heads) = shop
    for head in heads:
        _look_at(repo, base)
        _look_at(repo, head)
    assert _kept(review_cache(repo.path)) == _trees(repo, [base, *heads[-KEPT + 1 :]])


def test_both_graphs_of_a_review_stay_whatever_the_limit(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, commits = shop
    monkeypatch.setattr(snapshot, "KEPT_GRAPHS", 0)
    for at_once in ("0", "1"):
        monkeypatch.setenv("CODE_INTEL_REVIEW_AT_ONCE", at_once)
        with SnapshotBuilder(repo.path, cache_dir=review_cache(repo.path)) as builder:
            builder.pair(commits[0], commits[1])
        assert _kept(review_cache(repo.path)) == _trees(repo, commits[:2])


def test_what_a_killed_writer_left_goes_and_what_another_writes_now_stays(shop: Shop) -> None:
    repo, commits = shop
    _look_at(repo, commits[0])
    cache = review_cache(repo.path)
    write = (
        "import sys, time; from pathlib import Path; from code_intel.review.scratch import ScratchDir; made = ScratchDir.create(Path(sys.argv[1]));"
        "(made.path / 'graph').write_text('half'); print(made.path, flush=True); time.sleep(60)"
    )
    writer = subprocess.Popen([sys.executable, "-c", write, str(cache)], stdout=subprocess.PIPE, text=True)
    assert writer.stdout is not None
    left = Path(writer.stdout.readline().strip())
    writer.send_signal(signal.SIGKILL)
    writer.wait()
    live = ScratchDir.create(cache)
    older, of_today, not_ours = (cache / name for name in ("tmpabcdefgh", "tmp12345678", "tmp_notes_1"))
    for folder, file in ((older, "graph"), (of_today, "graph"), (not_ours, "notes.txt")):
        folder.mkdir()
        (folder / file).write_text("half")
    for folder, age in ((left, 120), (older, 2 * 24 * 3600), (not_ours, 2 * 24 * 3600)):
        _last_changed(folder, age)
    _last_changed(live.path, 120)
    try:
        assert left.is_dir()
        _look_at(repo, commits[1])
        assert {path.name for path in cache.iterdir() if path.is_dir()} == {live.path.name, of_today.name, not_ours.name}
    finally:
        live.remove()


def test_a_graph_that_goes_while_it_is_looked_for_ends_no_review(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, commits = shop
    _look_at(repo, commits[0])
    differing = snapshot.differing

    def and_all_go(folder: Path, before: str, after: str, kept: Path | None = None) -> set[str]:
        for graph in review_cache(repo.path).glob("*.pickle"):
            graph.unlink()
        return differing(folder, before, after, kept)

    monkeypatch.setattr(snapshot, "differing", and_all_go)
    found = _look_at(repo, commits[1])
    assert "shop/cart.py:total:Function" in {node.id for node in found.graph.iter_nodes()}


def test_files_that_are_not_ours_stay(shop: Shop) -> None:
    repo, commits = shop
    cache = review_cache(repo.path)
    cache.mkdir(parents=True)
    others = ["notes.txt", "my.pickle", f"{'a' * 40}-mine.pickle", "abc-0123456789ab.pickle"]
    for name in others:
        (cache / name).write_text("mine")
        os.utime(cache / name, (0, 0))
    for commit in commits:
        _look_at(repo, commit)
    assert all((cache / name).read_text() == "mine" for name in others)
    assert len(list(cache.iterdir())) == KEPT + len(others)


def test_a_folder_that_a_caller_names_keeps_all(shop: Shop, tmp_path: Path) -> None:
    repo, commits = shop
    for commit in commits:
        _look_at(repo, commit, tmp_path / "cache")
    assert _kept(tmp_path / "cache") == _trees(repo, commits)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that its owner cannot write to")
def test_a_folder_that_can_only_be_read_ends_no_review(shop: Shop) -> None:
    repo, commits = shop
    for commit in commits[:KEPT]:
        _look_at(repo, commit)
    cache = review_cache(repo.path)
    cache.chmod(0o500)
    try:
        for commit in commits:
            assert _look_at(repo, commit).graph.node_count
        assert _kept(cache) == _trees(repo, commits[:KEPT])
    finally:
        cache.chmod(0o700)
