"""A review's scratch folder goes when the review ends, also when it is stopped, and a dead review's is swept."""

from __future__ import annotations

import inspect
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import code_intel
from code_intel.review.graph_tools import GraphTools
from code_intel.review.model import Report
from code_intel.review.scratch import LOCK, PREFIX, REMOVING, ScratchDir, stop_waits, sweep
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests import conftest

ROOT = Path(code_intel.__file__).resolve().parents[1]


def wait_for_snapshot_deletion(root: Path) -> None:
    """A handed-over snapshot can outlive the process that started clearing it."""
    deadline = time.monotonic() + 10
    while left := list(root.glob(f"{PREFIX}*{REMOVING}")):
        assert time.monotonic() < deadline, left
        time.sleep(0.01)


# A review whose snapshot stalls at one stage (argv[3]) and says so by touching a file (argv[2]).
STALLED_REVIEW = """
import hashlib, sys
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
import code_intel.review.snapshot as snapshot
from code_intel.review.engine import review
from code_intel.review.latency import wait_heard

def stall_after(step):
    def stalled(*args, **kwargs):
        step(*args, **kwargs)
        Path(sys.argv[2]).touch()
        wait_heard([Future()], timeout=300)
    return stalled

if sys.argv[3] == "extract":  # at the first file, whose content gets its name: git archive still has the rest of the tree to write
    snapshot.hashlib = SimpleNamespace(new=stall_after(hashlib.new), sha256=hashlib.sha256)
elif sys.argv[3] == "graph":
    snapshot.build_graph = stall_after(lambda *args, **kwargs: None)
else:  # both sides building at once, each in its own process: stand-ins that never finish, their pids recorded
    import subprocess
    started = []

    def start_side(self, sha):
        work = self._scratch.path / f"side-{sha}"
        work.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], stderr=subprocess.PIPE)
        started.append(proc.pid)
        if len(started) == 2:
            Path(sys.argv[2] + ".pids").write_text(" ".join(map(str, started)))
            if sys.argv[3] == "starting":  # it runs, and the review does not know it yet: the stop comes just here
                import os, signal
                came, comes = os.pipe()
                os.set_blocking(comes, False)
                signal.set_wakeup_fd(comes)
            Path(sys.argv[2]).touch()
            if sys.argv[3] == "starting":
                os.read(came, 1)
        return sha, proc, work

    snapshot.SnapshotBuilder._start_side = start_side
    if sys.argv[3] == "ending":  # the stop comes again while the first side is being ended
        import os, signal
        wait = subprocess.Popen.wait

        def stopped_again(self, *args, **kwargs):
            if self.pid in started:
                subprocess.Popen.wait = wait
                os.kill(os.getpid(), signal.SIGTERM)
            return wait(self, *args, **kwargs)

        subprocess.Popen.wait = stopped_again
review(Path(sys.argv[1]), "HEAD~1..HEAD")
"""


@pytest.fixture
def default_sigterm():
    """SIGTERM at its default for the test, whatever the runner set."""
    previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    yield
    signal.signal(signal.SIGTERM, previous)


@pytest.mark.parametrize(
    ("stage", "signum"),
    [(stage, signal.SIGTERM) for stage in ("extract", "graph", "sides", "starting", "ending")] + [("graph", signal.SIGINT)],
)
def test_a_review_stopped_mid_snapshot_leaves_no_scratch_folder(git_repo, tmp_path, stage, signum):
    repo = git_repo("shop")
    for i in range(4):  # 400 KB, more than a pipe holds: git is still writing when the review stops mid-extract
        repo.write(f"shop/catalog_{i}.py", "PRICE = 1\n" * 10_000)
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.commit("cart")
    repo.write("shop/cart.py", "def total(items, tax):\n    return sum(items) * tax\n")
    repo.commit("tax")
    tmp, started = tmp_path / "tmp", tmp_path / "started"
    tmp.mkdir()
    at_once = "1" if stage in ("sides", "starting", "ending") else "0"  # the two sides in their own processes, or both here in turn
    env = {**os.environ, "TMPDIR": str(tmp), "PYTHONPATH": str(ROOT), "CODE_INTEL_REVIEW_AT_ONCE": at_once}
    child = subprocess.Popen([sys.executable, "-c", STALLED_REVIEW, str(repo.path), str(started), stage], env=env, stderr=subprocess.PIPE)
    try:
        _wait_for(started, child)
        assert len(list(tmp.glob(f"{PREFIX}*"))) == 1  # mid-snapshot: its scratch folder is there
        child.send_signal(signum)
        status = child.wait(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    wait_for_snapshot_deletion(tmp)
    assert not list(tmp.glob(f"{PREFIX}*"))
    expected = {128 + signum, -signum} if signum == signal.SIGINT else {128 + signum}
    assert status in expected
    if at_once == "1":  # no side process outlives the review: each was killed before its folder went
        for pid in map(int, Path(f"{started}.pids").read_text().split()):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


def test_a_live_process_reaps_all_fifty_snapshot_cleaners(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    spawn, start = subprocess.Popen, threading.Thread.start
    started, reapers = [], []

    def remember_spawn(command, *args, **kwargs):
        child = spawn(command, *args, **kwargs)
        if command[0] == "/bin/rm":
            started.append(child.pid)
        return child

    def remember_thread(thread):
        if thread.name == "snapshot-cleanup":
            reapers.append(thread)
        start(thread)

    monkeypatch.setattr(subprocess, "Popen", remember_spawn)
    monkeypatch.setattr(threading.Thread, "start", remember_thread)
    for _ in range(50):
        with SnapshotBuilder(tmp_path) as builder:
            (builder._scratch.path / "file").touch()
    assert len(started) == len(reapers) == 50
    for thread in reapers:
        thread.join(timeout=10)
        assert not thread.is_alive()
    for pid in started:
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    assert not list(tmp_path.glob(f"{PREFIX}*"))


def test_a_snapshot_is_removed_synchronously_if_rm_cannot_start(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def cannot_start(*args, **kwargs):
        raise OSError("could not start rm")

    with SnapshotBuilder(tmp_path) as builder:
        folder = builder._scratch.path
        (folder / "file").touch()
        monkeypatch.setattr(subprocess, "Popen", cannot_start)

    assert not folder.exists() and not list(tmp_path.glob(f"{PREFIX}*"))


def test_making_a_scratch_folder_first_removes_the_ones_no_live_review_holds(tmp_path, default_sigterm):
    live = ScratchDir.create(tmp_path)
    try:
        now = time.time()
        _age(live.path, now, 3600)  # an hour-long review is still alive: its lock is held
        _folder(tmp_path / f"{PREFIX}dead", now, age_s=120)
        _folder(tmp_path / f"{PREFIX}starting", now, age_s=5)  # made, not yet locked
        _folder(tmp_path / f"{PREFIX}older-code-yesterday", now, age_s=2 * 86400, lock=False)
        _folder(tmp_path / f"{PREFIX}older-code-running", now, age_s=3600, lock=False)
        _folder(tmp_path / "another-tool-yesterday", now, age_s=2 * 86400, lock=False)

        removed = sweep(tmp_path, now)

        assert sorted(p.name for p in removed) == [f"{PREFIX}dead", f"{PREFIX}older-code-yesterday"]
        kept = ["another-tool-yesterday", f"{PREFIX}older-code-running", f"{PREFIX}starting", live.path.name]
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(kept)
    finally:
        live.remove()
    assert not live.path.exists()


def test_sigterm_ends_the_process_only_while_a_scratch_folder_exists(tmp_path, default_sigterm):
    first, second = ScratchDir.create(tmp_path), ScratchDir.create(tmp_path)
    assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
    first.remove()
    assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL  # the second folder still needs it
    second.remove()
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_ctrl_c_does_not_come_between_what_ends_the_programs():
    """Somebody presses it twice: the second one left a program running that takes its time to end."""
    ended = []
    with pytest.raises(KeyboardInterrupt), stop_waits():
        signal.raise_signal(signal.SIGINT)
        ended.append("the program")
    assert ended and signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_stop_while_a_scratch_folder_is_deleted_leaves_nothing_of_it(tmp_path, default_sigterm, monkeypatch):
    deletes = shutil.rmtree

    def struck(path, **more):
        signal.raise_signal(signal.SIGTERM)
        deletes(path, **more)

    folder = ScratchDir.create(tmp_path)
    monkeypatch.setattr(shutil, "rmtree", struck)
    with pytest.raises(SystemExit):
        folder.remove()
    assert not list(tmp_path.iterdir()) and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_ctrl_c_while_the_graph_tools_end_leaves_nothing_of_them(tmp_path, monkeypatch):
    """Their folder is no scratch folder, so no later review removes it."""
    deletes = shutil.rmtree

    def struck(path, **more):
        signal.raise_signal(signal.SIGINT)
        deletes(path, **more)

    with pytest.raises(KeyboardInterrupt), GraphTools(Report("one", "two", "1", "2"), tmp_path) as tools:
        monkeypatch.setattr(shutil, "rmtree", struck)
    assert tools.folder is not None and not tools.folder.exists()


def test_a_host_that_handles_sigterm_keeps_its_own_handler(tmp_path):
    def host(_signum, _frame):
        return None

    previous = signal.signal(signal.SIGTERM, host)
    try:
        scratch = ScratchDir.create(tmp_path)
        assert signal.getsignal(signal.SIGTERM) is host
        scratch.remove()
        assert signal.getsignal(signal.SIGTERM) is host
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert not scratch.path.exists()


def _folder(path: Path, now: float, *, age_s: float, lock: bool = True) -> None:
    path.mkdir()
    if lock:
        (path / LOCK).touch()
    _age(path, now, age_s)


def _age(path: Path, now: float, age_s: float) -> None:
    os.utime(path, (now - age_s, now - age_s))


def _wait_for(marker: Path, child: subprocess.Popen[bytes], timeout_s: float = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while not marker.exists():
        if child.poll() is not None:
            pytest.fail(f"the review ended before its snapshot stalled: {child.stderr.read().decode() if child.stderr else ''}")
        if time.monotonic() > deadline:
            pytest.fail("the review's snapshot did not start")
        time.sleep(0.05)


def test_a_test_that_forgets_its_scratch_folder_fails_by_name(tmp_path, default_sigterm):
    request = SimpleNamespace(node=SimpleNamespace(nodeid="tests/test_a.py::test_forgets"))
    guard = inspect.unwrap(conftest._no_forgotten_scratch_folder)
    tidy, forgetful = guard(request), guard(request)
    next(tidy)
    ScratchDir.create(tmp_path).remove()
    assert next(tidy, None) is None
    next(forgetful)
    left = ScratchDir.create(tmp_path)
    try:
        with pytest.raises(pytest.fail.Exception, match=r"tests/test_a\.py::test_forgets left 1 scratch folder"):
            next(forgetful)
    finally:
        left.remove()
