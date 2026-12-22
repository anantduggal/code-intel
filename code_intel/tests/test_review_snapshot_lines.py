"""A review side reads its files back from git when its scratch copy is gone (code_intel/review/sources.py)."""

from __future__ import annotations

import pickle
import shutil
import subprocess

from code_intel.review import sources
from code_intel.review.snapshot import Snapshot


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
