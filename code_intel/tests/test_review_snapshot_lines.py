"""A review side reads its files back from git when its scratch copy is gone (code_intel/review/sources.py)."""

from __future__ import annotations

import os
import pickle
import shutil
import subprocess

import pytest

from code_intel.review import sources
from code_intel.review.linemap import git_diff
from code_intel.review.snapshot import NamedFiles, Snapshot, SnapshotBuilder, working_files
from code_intel.review.sources import WORKTREE, read_listed


def _side(git_repo, tmp_path) -> Snapshot:
    repo = git_repo("shop")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.write("shop/api.py", "from shop.cart import total\n")
    repo.write("shop/empty.py", "")
    repo.commit("shop")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo.path, capture_output=True, text=True, check=True).stdout.strip()
    files = ["shop/cart.py", "shop/api.py", "shop/empty.py"]
    return Snapshot("HEAD", sha, tmp_path / "scratch-gone", None, files, repo.path)  # pyright: ignore[reportArgumentType]


def test_a_side_whose_scratch_copy_is_gone_reads_each_file_from_one_git_process(git_repo, tmp_path, monkeypatch):
    side = _side(git_repo, tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("one process per file")))

    assert side.lines("shop/cart.py") == ["def total(items):", "    return sum(items)"]
    assert side.lines("shop/api.py") == ["from shop.cart import total"]
    assert side.lines("shop/empty.py") == []
    assert side.lines("shop/absent.py") == [] and side.lines("shop") == []  # not a file of the side


def test_a_snapshot_pickled_before_reads_back_too(git_repo, tmp_path):
    side = _side(git_repo, tmp_path)
    state = pickle.loads(pickle.dumps(side))
    del state.__dict__["_known"]  # as a cache written before the field

    assert state.lines("shop/api.py") == ["from shop.cart import total"]


def test_a_reader_that_dies_or_fails_mid_read_is_replaced_and_the_file_still_reads(git_repo, tmp_path, monkeypatch):
    side = _side(git_repo, tmp_path)
    assert side.lines("shop/cart.py")[0] == "def total(items):"
    reader = sources._READERS[(str(side.repo), side.sha)]
    reader.proc.kill()
    reader.proc.wait()

    assert side.lines("shop/api.py") == ["from shop.cart import total"]  # a dead reader is replaced

    failing = sources._READERS[(str(side.repo), side.sha)]
    monkeypatch.setattr(failing, "read", lambda path: (_ for _ in ()).throw(OSError("ended mid-object")))
    assert side.repo is not None
    assert sources.read_blob(side.repo, side.sha, "shop/empty.py") == b""  # dropped, read on a fresh reader
    assert sources._READERS[(str(side.repo), side.sha)] is not failing


def test_a_repository_replaced_by_a_copy_of_itself_still_reads(git_repo, tmp_path):
    side = _side(git_repo, tmp_path)
    assert side.repo is not None
    assert sources.read_blob(side.repo, side.sha, "shop/cart.py") is not None
    shutil.copytree(side.repo, tmp_path / "copy")
    shutil.rmtree(side.repo)
    shutil.move(tmp_path / "copy", side.repo)

    assert sources.read_blob(side.repo, side.sha, "shop/api.py") == b"from shop.cart import total\n"
    assert sources.read_blob(side.repo, side.sha, "shop/absent.py") is None


def test_past_the_cap_idle_readers_close_and_one_in_use_stays_open(git_repo, tmp_path):
    repo = git_repo("many")
    shas = []
    for n in range(sources.MAX_READERS + 3):
        repo.write("a.py", f"x = {n}\n")
        repo.commit(f"v{n}")
        shas.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo.path, capture_output=True, text=True, check=True).stdout.strip())
    sources.read_blob(repo.path, shas[0], "a.py")
    busy = sources._READERS[(str(repo.path), shas[0])]
    busy.lock.acquire()  # mid-read on another thread
    try:
        assert [sources.read_blob(repo.path, sha, "a.py") for sha in shas[1:]] == [f"x = {n}\n".encode() for n in range(1, len(shas))]
        assert busy.proc.poll() is None and len(sources._READERS) <= sources.MAX_READERS + 1
    finally:
        busy.lock.release()


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
@pytest.mark.parametrize("seeded", [False, True], ids=["built whole", "built on the base"])
def test_the_graph_of_open_edits_holds_nothing_that_the_user_hides_from_git(git_repo, flag, seeded):
    repo = git_repo("shop")
    repo.write("shop/login.py", 'def login(key="none"):\n    return key\n')
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.commit("start")
    repo.git("update-index", flag, "shop/login.py")
    own = 'def login(key="my own password"):\n    return key\n\n\ndef mine():\n    return "my own password"\n'
    repo.write("shop/login.py", own)
    repo.write("shop/cart.py", "def total(items, rate):\n    return sum(items) * rate\n")
    with SnapshotBuilder(repo.path) as sb:
        snap = sb.at(WORKTREE, seed=sb.at("HEAD") if seeded else None)
        names = {n.name for n in snap.graph.iter_nodes()}
        assert {"login", "total"} <= names and "mine" not in names
        assert "my own password" not in repr([vars(n) if hasattr(n, "__dict__") else n for n in snap.graph.iter_nodes()])
        assert not [f for f in snap.root.rglob("*.py") if "my own password" in f.read_text()]
        assert "items, rate" in (snap.root / "shop/cart.py").read_text()
    assert snap.lines("shop/login.py") == ['def login(key="none"):', "    return key"]  # also when the copy is gone
    assert snap.lines("shop/cart.py")[0] == "def total(items, rate):" and (repo.path / "shop/login.py").read_text() == own


def test_a_link_to_a_file_whose_changes_are_hidden_gives_what_git_holds(git_repo):
    repo = git_repo("shop")
    repo.write("shop/login.py", 'KEY = "none"\n')
    (repo.path / "shop/link.py").symlink_to("login.py")
    repo.commit("start")
    repo.git("update-index", "--skip-worktree", "shop/login.py")
    repo.write("shop/login.py", 'KEY = "my own password"\n')
    (repo.path / "shop/new.py").symlink_to("link.py")
    files = working_files(repo.path)
    assert {read_listed(repo.path, path, files) for path in ("shop/login.py", "shop/link.py", "shop/new.py")} == {b'KEY = "none"\n'}
    [new] = git_diff(repo.path, repo.head(), WORKTREE).files  # not the hidden one: git does not name it
    assert (new.new_path, [h.added for h in new.hunks]) == ("shop/new.py", [{1: 'KEY = "none"'}])


def test_a_hidden_link_says_nothing_of_the_file_that_it_leads_to(git_repo):
    repo = git_repo("shop")
    repo.write("real.py", "REAL = 1\n")
    repo.write("other.py", "OTHER = 1\n")
    for link in ("conf.py", "turned.py"):
        (repo.path / link).symlink_to("real.py")
    repo.commit("start")
    repo.git("update-index", "--skip-worktree", "conf.py", "turned.py")
    (repo.path / "turned.py").unlink()
    (repo.path / "turned.py").symlink_to("other.py")
    repo.write("real.py", "REAL = 2\n")
    files = working_files(repo.path)
    assert [read_listed(repo.path, path, files) for path in ("real.py", "other.py", "conf.py")] == [
        b"REAL = 2\n",
        b"OTHER = 1\n",
        b"real.py",
    ]
    assert NamedFiles().read(repo.path / "real.py") == b"REAL = 2\n"


def test_a_second_name_of_a_hidden_file_is_a_file_of_its_own_as_git_says(git_repo):
    repo = git_repo("shop")
    repo.write("login.py", 'KEY = "none"\n')
    repo.commit("start")
    repo.git("update-index", "--assume-unchanged", "login.py")
    repo.write("login.py", 'KEY = "my own password"\n')
    os.link(repo.path / "login.py", repo.path / "copy.py")
    assert read_listed(repo.path, "copy.py", working_files(repo.path)) == (repo.path / "copy.py").read_bytes()  # as a copy would be


def test_a_hidden_file_is_known_by_other_letters_too_where_the_disk_takes_them(git_repo):
    repo = git_repo("shop")
    repo.write("vend/rates.py", "RATE = 1\n")
    (repo.path / "link.py").symlink_to("Vend/Rates.py")
    repo.commit("start")
    if not (repo.path / "VEND").exists():
        pytest.skip("this disk tells the letters apart")
    repo.git("update-index", "--skip-worktree", "vend/rates.py")
    repo.write("vend/rates.py", "RATE = 'my own password'\n")
    assert {NamedFiles(ignored=given).read(repo.path / "VEND/rates.py") for given in (False, True)} == {b"RATE = 1\n"}
    assert read_listed(repo.path, "link.py", working_files(repo.path)) == b"RATE = 1\n"
