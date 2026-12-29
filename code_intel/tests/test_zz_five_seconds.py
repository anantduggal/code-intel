"""A stop while Codex and a Git history lookup are both waiting."""

from __future__ import annotations

import errno
import json
import os
import queue
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from contextlib import ExitStack, suppress

import pytest

from code_intel.review import around, flows, latency
from code_intel.review import children as child_processes
from code_intel.review.around import GRACE
from code_intel.review.fix_history import MAX_WORKERS
from code_intel.review.ignored_paths import ignored_deleted
from code_intel.review.linemap import Diff, FileDiff
from code_intel.review.one_reader import LookUp
from code_intel.review.scratch import scratch_folder, stop_waits
from code_intel.review.snapshot import WORKTREE
from code_intel.review.sources import read_blob
from code_intel.tests.test_review_flows_ends import ANSWER, STOP, program  # noqa: F401
from code_intel.tests.test_review_scratch import wait_for_snapshot_deletion


@pytest.mark.parametrize("leader_gone", [True, False], ids=["dying group", "live group"])
def test_a_git_group_refusal_does_not_interrupt_stopping_other_groups(git_repo, monkeypatch, capsys, leader_gone):
    repo = git_repo("shop")
    repo.write("cart.py", "rate = 1\n")
    repo.commit("a shop")
    children = child_processes.Children()
    first_code = "pass" if leader_gone else "import signal; signal.pause()"
    first = children.git([sys.executable, "-S", "-c", first_code], cwd=None, env=None, stdin=None, stderr=subprocess.DEVNULL)
    second = children.git(
        [sys.executable, "-S", "-c", "import signal; signal.pause()"], cwd=None, env=None, stdin=None, stderr=subprocess.DEVNULL
    )
    real_killpg, real_getpgid = os.killpg, os.getpgid
    first_wait, second_wait = first.wait, second.wait
    signalled = []

    def killpg(pid, signum):
        signalled.append(pid)
        if pid == first.pid:
            raise PermissionError(errno.EPERM, "group refused the signal")
        real_killpg(pid, signum)

    def getpgid(pid):
        if pid == first.pid and leader_gone:
            raise ProcessLookupError(errno.ESRCH, "leader is gone")
        return real_getpgid(pid)

    def run(*_args, **_kwargs):
        with children, latency.beside(children):
            raise SystemExit(128 + signal.SIGINT)

    def cannot_reap_a_live_group(*_args, **_kwargs):
        raise AssertionError("shutdown tried to wait for a group it could not kill")

    def reap_second():
        assert second.pid in signalled, "shutdown did not signal the second group"
        return second_wait(timeout=5)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(os, "getpgid", getpgid)
    monkeypatch.setattr(first, "poll", lambda: None)
    monkeypatch.setattr(second, "wait", reap_second)
    if not leader_gone:
        monkeypatch.setattr(first, "wait", cannot_reap_a_live_group)
    try:
        with pytest.raises(SystemExit) as stopped:
            flows.main(
                ["--repo", str(repo.path), "--base", "HEAD", "--head", "HEAD", "--model", "unused", "--stays"],
                run,
                lambda *_args, **_kwargs: [],
            )
        assert stopped.value.code == (128 + signal.SIGINT if leader_gone else 2), capsys.readouterr().err
        assert signalled == [first.pid, second.pid]
        assert second.returncode == -signal.SIGKILL
        if leader_gone:
            assert first.returncode == 0
        else:
            assert "PermissionError" in capsys.readouterr().err
    finally:
        for proc, wait in ((first, first_wait), (second, second_wait)):
            if proc.returncode is None:
                with suppress(ProcessLookupError, PermissionError):
                    real_killpg(proc.pid, signal.SIGKILL)
            wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()


@pytest.mark.parametrize(("pickaxe", "frozen"), [(False, False), (True, False), (True, True)])
def test_stopping_tool_probe_cancels_a_git_history_read(program, tmp_path, monkeypatch, pickaxe, frozen):  # noqa: F811
    """The feature probe ignores SIGTERM and Git waits until the review ends it."""
    feature, history, temp = (tmp_path / name for name in ("feature", "history", "temp"))
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv(
        "CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS",
        "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(feature)!r}, 'w').write(str(os.getpid())); signal.pause()",
    )
    git = shutil.which("git")
    assert git is not None
    if pickaxe:
        repo = tmp_path / "shop"
        for n in range(MAX_WORKERS + 1):
            (repo / f"price_{n}.py").write_text(f"def price_for_kind_{n}(items):\n    return sum(items) + {n}\n")
        for args in (["add", "."], ["commit", "--amend", "--no-edit", "-q"]):
            subprocess.run([git, *args], cwd=repo, check=True, capture_output=True)
    started = tmp_path / "history-started"
    match = "any(arg.startswith('-G') for arg in sys.argv[1:])" if pickaxe else "'--format=%s' in sys.argv[1:]"
    held = MAX_WORKERS if pickaxe else 1
    fake_git = tmp_path / "bin" / "git"
    fake_git.parent.mkdir(exist_ok=True)
    fake_git.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        f"if 'log' in sys.argv[1:] and {match}:\n"
        f"    open({str(started)!r}, 'a').write(str(os.getpid()) + '\\n')\n"
        f"    open({str(history)!r}, 'w').write(str(os.getpid()) + '\\n')\n"
        "    signal.pause()\n"
        f"os.execv({git!r}, [{git!r}, *sys.argv[1:]])\n"
    )
    fake_git.chmod(0o755)

    pids = []
    with ExitStack() as close, selectors.DefaultSelector() as ready:
        expected = {}
        for path, count in ((feature, 1), (history, held)):
            os.mkfifo(path)
            # Keep the write side open so an empty pipe only wakes select once its child announces itself.
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            close.callback(os.close, fd)
            ready.register(fd, selectors.EVENT_READ)
            expected[fd] = count
        process = program(ANSWER, own_group=True)
        assert process.stdin is not None
        verified = False
        try:
            by = time.monotonic() + 15
            while ready.get_map():
                events = ready.select(max(0, by - time.monotonic()))
                assert events, "Both children must announce themselves before the stop"
                for key, _ in events:
                    announced = [int(pid) for pid in os.read(key.fd, 128).splitlines()]
                    pids.extend(announced)
                    expected[key.fd] -= len(announced)
                    if expected[key.fd] <= 0:
                        ready.unregister(key.fd)
            if frozen:
                os.kill(process.pid, signal.SIGSTOP)
                monkeypatch.setattr(around, "GRACE", 0.05)
                review = around.Around.__new__(around.Around)
                review._process = process
                review._watch = threading.Thread()
                review._watch.start()
                review._stop()
                assert process.returncode == -signal.SIGKILL
                for pid in pids:
                    state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
                    assert not state.strip() or state.strip().startswith("Z"), state
            else:
                process.stdin.close()
                assert process.wait(GRACE) == 143
                for pid in pids:
                    with pytest.raises(ProcessLookupError):
                        os.kill(pid, 0)
                wait_for_snapshot_deletion(temp)
                assert not list(temp.iterdir())
                assert len(started.read_text().splitlines()) == held
            verified = True
        finally:
            if not verified:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                process.stdin.close()
                known = set(pids)
                if started.exists():
                    known.update(map(int, started.read_text().splitlines()))
                for pid in known:
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                process.wait(GRACE)


def test_stopping_a_git_batch_read_signals_its_group_once(tmp_path, monkeypatch):
    """The stop and the reader's EOF cleanup own the same Git child."""
    started = tmp_path / "started"
    os.mkfifo(started)
    fake = tmp_path / "git"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "assert sys.argv[1:] == ['cat-file', '--batch']\n"
        "assert sys.stdin.readline() == 'sha:row.py\\n'\n"
        f"open({str(started)!r}, 'w').write(str(os.getpid()))\n"
        "signal.pause()\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    signal_group = os.killpg
    signaled = []

    def once(pid, number):
        assert not signaled
        signal_group(pid, number)
        signaled.append(pid)

    monkeypatch.setattr(os, "killpg", once)
    with ExitStack() as close, selectors.DefaultSelector() as ready:
        fd = os.open(started, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, fd)
        ready.register(fd, selectors.EVENT_READ)
        with ThreadPoolExecutor(1) as pool, child_processes.Children() as children:
            reading = pool.submit(children.call, read_blob, tmp_path, "sha", "row.py")
            assert ready.select(10)
            pid = int(os.read(fd, 64))
            children.stop()
            with pytest.raises(SystemExit):
                reading.result(GRACE)
    assert signaled == [pid]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# Announce the exact wait, not an estimate of when the review falls asleep. On the old path, the
# input watcher takes the condition lock before signalling itself, so the main thread is in wait().
_WATCH_A_WAIT = r"""
import selectors, signal, threading, sys, os
original_condition_wait = threading.Condition.wait
original_select = selectors.DefaultSelector.select
original_wait = getattr(one, "wait", None)
condition_to_enter = None
announced = in_target_wait = False

def announce(condition=None):
    global announced, condition_to_enter
    if announced:
        return
    condition_to_enter = condition
    announced = True
    with open(ready_path, "w") as fifo:
        fifo.write("wait\n")

def condition_wait(condition, timeout=None):
    if threading.current_thread() is threading.main_thread():
        frame = sys._getframe(1)
        if (phase == "runs" and frame.f_code.co_name == "result"
            and sys._getframe(3).f_code.co_name == "result_iterator") or (in_target_wait and timeout != 0):
            announce(condition)
    return original_condition_wait(condition, timeout)

def selector_wait(selector, timeout=None):
    if in_target_wait and threading.current_thread() is threading.main_thread():
        announce()
    return original_select(selector, timeout)

def watch():
    while os.read(0, 64):
        pass
    if condition_to_enter is not None:
        with condition_to_enter:
            pass
    signal.pthread_kill(threading.get_ident(), stop_signal)

def watch_wait(wait, modern):
    def watched(futures, timeout=None, **options):
        global in_target_wait
        caller = sys._getframe(1).f_code.co_name
        in_target_wait = (phase == "runs" and modern and caller == "review"
            or phase == "checks" and caller == "end" and timeout is None
            or phase == "grace" and caller == "end" and timeout is not None and timeout > 0)
        try:
            return wait(futures, timeout, **options)
        finally:
            in_target_wait = False
    return watched

threading.Condition.wait = condition_wait
selectors.DefaultSelector.select = selector_wait
f._end_with_the_input = watch
if original_wait is not None:
    one.wait = watch_wait(original_wait, False)
if hasattr(one, "wait_heard"):
    one.wait_heard = watch_wait(one.wait_heard, True)
if phase in ("checks", "grace"):
    from code_intel.review.children import run_git
    def held_checks(*args):
        run_git([sys.executable, "-c", held])
        raise AssertionError("the held check returned")
    if phase == "checks":
        one.examined = held_checks
    else:
        one.candidates, one.LAST_LOOK = held_checks, 60
"""


@pytest.mark.parametrize(
    ("phase", "signum"), [("runs", signal.SIGTERM), ("checks", signal.SIGTERM), ("grace", signal.SIGTERM), ("runs", signal.SIGINT)]
)
def test_the_review_hears_a_stop_sent_to_the_input_thread(program, tmp_path, monkeypatch, phase, signum):  # noqa: F811
    """The input watcher receives the signal while main is in the model or final-check wait."""
    fifo, temp, trace = (tmp_path / name for name in ("ready", "temp", "trace"))
    os.mkfifo(fifo)
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    held = f"import os, signal; open({str(fifo)!r}, 'w').write(str(os.getpid()) + '\\n'); signal.pause()"
    if phase == "runs":
        monkeypatch.setenv("CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS", held)
    setup = f"ready_path = {str(fifo)!r}\nphase = {phase!r}\nstop_signal = {int(signum)}\nheld = {held!r}\n" + _WATCH_A_WAIT

    with ExitStack() as close, selectors.DefaultSelector() as ready:
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, fd)
        ready.register(fd, selectors.EVENT_READ)
        process = program(ANSWER, own_group=True, stop_trace=trace, setup=setup)
        pid = None
        try:
            gathered = b""
            deadline = time.monotonic() + 15
            while b"wait" not in gathered.splitlines() or pid is None:
                assert ready.select(max(0, deadline - time.monotonic())), trace.read_text()
                gathered += os.read(fd, 128)
                pid = next((int(row) for row in gathered.splitlines() if row.isdigit()), None)
            assert process.stdin is not None
            process.stdin.close()
            assert process.wait(GRACE) in (-signum, 128 + signum), trace.read_text()
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            wait_for_snapshot_deletion(temp)
            assert not list(temp.iterdir())
        finally:
            if process.poll() is None:
                if pid is not None:
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)


def test_wait_hears_a_stray_byte_and_keeps_a_stop_until_the_protected_work_is_done(monkeypatch):
    future: Future[int] = Future()
    ready: queue.Queue[bool] = queue.Queue()
    select = selectors.DefaultSelector.select
    seen = []

    def announced(selector, timeout=None):
        ready.put(True)
        return select(selector, timeout)

    def send():
        for signum in (signal.SIGUSR1, signal.SIGTERM, None):
            if not ready.get():
                return
            if signum is None:
                future.set_result(7)
            else:
                signal.pthread_kill(threading.get_ident(), signum)

    monkeypatch.setattr(selectors.DefaultSelector, "select", announced)
    previous = signal.signal(signal.SIGUSR1, lambda signum, _frame: seen.append(signum))
    worker = threading.Thread(target=send, daemon=True)
    try:
        with scratch_folder(), pytest.raises(SystemExit) as stopped:
            worker.start()
            with stop_waits():
                try:
                    assert latency.wait_heard([future]).done == {future}
                    assert future.result() == 7
                finally:
                    ready.put(False)
                    worker.join()
        assert stopped.value.code == 128 + signal.SIGTERM
        assert seen == [signal.SIGUSR1]
    finally:
        signal.signal(signal.SIGUSR1, previous)


def test_a_late_lookup_completion_cannot_write_to_a_closed_wakeup_pipe(monkeypatch):
    done: Future[None] = Future()
    pending: Future[None] = Future()
    done.set_result(None)
    assert latency.wait_heard([done, pending], return_when=FIRST_COMPLETED).not_done == {pending}
    writes = []
    with monkeypatch.context() as record:
        record.setattr(os, "write", lambda fd, message: writes.append((fd, message)))
        pending.set_result(None)
    assert not writes


@pytest.mark.parametrize("step", ["wakeup fd", "future callback"])
def test_wait_restores_the_signal_handler_and_the_pipe_when_stopped_during_setup(monkeypatch, step):
    pending: Future[None] = Future()
    condition = threading.Condition(threading.Lock())
    monkeypatch.setattr(pending, "_condition", condition)
    set_wakeup_fd, add_callback = signal.set_wakeup_fd, pending.add_done_callback

    def setting(fd, **options):
        previous = set_wakeup_fd(fd, **options)
        if fd >= 0:
            signal.raise_signal(signal.SIGTERM)
        return previous

    def adding(callback):
        condition.acquire()
        signal.raise_signal(signal.SIGTERM)
        condition.release()
        add_callback(callback)

    if step == "wakeup fd":
        monkeypatch.setattr(signal, "set_wakeup_fd", setting)
    else:
        monkeypatch.setattr(pending, "add_done_callback", adding)

    host = set_wakeup_fd(-1)
    try:
        with scratch_folder():
            handler = signal.getsignal(signal.SIGTERM)
            with pytest.raises(SystemExit) as stopped:
                latency.wait_heard([pending])
            assert stopped.value.code == 128 + signal.SIGTERM
            assert signal.getsignal(signal.SIGTERM) is handler
        assert set_wakeup_fd(-1) == -1
        assert condition.acquire(blocking=False)
        condition.release()
        pending.set_result(None)
    finally:
        set_wakeup_fd(host)


@pytest.mark.parametrize("mode", ["answer", "limit", "stop"])
def test_a_review_ends_while_the_second_half_of_a_lookup_keeps_computing(program, git_repo, tmp_path, monkeypatch, mode):  # noqa: F811
    """A held lookup leaves time for the review to end and for available findings to be returned."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total(items, day):\n    return sum(items) + day\n")
    repo.git("add", "cart.py")
    repo.git("commit", "--amend", "--no-edit", "-q")
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", "You have hit your usage limit")
    mark, go, temp, trace = (tmp_path / name for name in ("ready", "go", "temp", "trace"))
    os.mkfifo(mark)
    os.mkfifo(go)
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv(
        "CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS",
        f"open({str(mark)!r}, 'w').write('probe ' + str(os.getpid()) + '\\n'); open({str(go)!r}).read(1)",
    )
    setup = f"""
from code_intel.review.latency import in_order, together
one.LAST_LOOK = 0
def calculate():
    with open({str(mark)!r}, "w") as ready:
        ready.write("look\\n")
    while True:
        pass
one.candidates = lambda _ctx: together(lambda: None, lambda: in_order([calculate, lambda: None], 2))[1]
"""

    with ExitStack() as close, selectors.DefaultSelector() as ready:
        mark_fd, go_fd = (os.open(path, os.O_RDWR | os.O_NONBLOCK) for path in (mark, go))
        close.callback(os.close, mark_fd)
        close.callback(os.close, go_fd)
        ready.register(mark_fd, selectors.EVENT_READ)
        process = program(STOP if mode == "limit" else ANSWER, own_group=True, stop_trace=trace, setup=setup)
        probe = None
        try:
            gathered = b""
            deadline = time.monotonic() + 15
            while b"look" not in gathered.splitlines() or probe is None:
                assert ready.select(max(0, deadline - time.monotonic())), trace.read_text()
                gathered += os.read(mark_fd, 128)
                probe = next((int(line.split()[1]) for line in gathered.splitlines() if line.startswith(b"probe ")), None)
            if mode == "stop":
                assert process.stdin is not None
                process.stdin.close()
                assert process.wait(GRACE) == 143, trace.read_text()
            else:
                os.write(go_fd, b"x")
                assert process.wait(30) == (2 if mode == "limit" else 0), trace.read_text()
                assert process.stdout is not None
                result = json.load(process.stdout)
                assert "broken-call" in [found["rule"] for found in result["examined"]["findings"]]
                if mode == "limit":
                    assert not result["issues"]
                    assert result["left"].endswith("the error output has the reason") and "usage limit" in trace.read_text()
                else:
                    assert [issue["path"] for issue in result["issues"]] == ["pay.py"]
                    assert (
                        "Nobody has looked whether the project has some of the new code already: the agent was through before"
                        in result["notes"]
                    )
            with pytest.raises(ProcessLookupError):
                os.kill(probe, 0)
            wait_for_snapshot_deletion(temp)
            assert not list(temp.iterdir())
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)


def test_lookup_end_does_not_wait_for_a_future_that_is_handing_over_its_result():
    replay = """
import ctypes, threading
from concurrent.futures import Future
from code_intel.review.children import Children
from code_intel.review.one_reader import LookUp

publishing, release = threading.Event(), threading.Event()
set_result = Future.set_result
inject = ctypes.pythonapi.PyThreadState_SetAsyncExc

def held_result(future, value):
    publishing.set()
    release.wait()
    set_result(future, value)

def inject_then_release(thread, error):
    changed = inject(thread, error)
    release.set()
    return changed

Future.set_result = held_result
ctypes.pythonapi.PyThreadState_SetAsyncExc = inject_then_release
look = LookUp(Children())
future = look.submit(lambda: 7)
publishing.wait()
look.end()
release.set()
assert future.result() == 7
"""
    subprocess.run([sys.executable, "-c", replay], check=True, timeout=GRACE)


def test_stopping_a_lookup_reaps_the_git_using_its_scratch_folder(git_repo, tmp_path, monkeypatch):
    repo = git_repo("ignored")
    repo.write(".gitignore", "old.py\n")
    repo.commit("ignore old path")
    mark, temp = tmp_path / "ready", tmp_path / "temp"
    os.mkfifo(mark)
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    git = shutil.which("git")
    assert git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "git"
    shim.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "if 'check-ignore' in sys.argv[1:]:\n"
        f"    open({str(mark)!r}, 'w').write(str(os.getpid()))\n"
        "    signal.pause()\n"
        f"os.execv({git!r}, [{git!r}, *sys.argv[1:]])\n"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    with ExitStack() as close, selectors.DefaultSelector() as ready:
        fd = os.open(mark, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, fd)
        ready.register(fd, selectors.EVENT_READ)
        lookup = LookUp(child_processes.Children())
        lookup.submit(ignored_deleted, repo.path, Diff("HEAD", WORKTREE, [FileDiff("old.py", None)]))
        assert ready.select(GRACE), "the scratch Git process did not start"
        pid = int(os.read(fd, 64))
        assert list(temp.iterdir()), "the lookup must have its scratch folder open"
        ending = threading.Thread(target=lookup.end, daemon=True)
        ending.start()
        try:
            ending.join(GRACE)
            assert not ending.is_alive()
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert not list(temp.iterdir())
        finally:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            ending.join(GRACE)


def test_wait_counts_a_cancelled_future_before_any_worker_observes_it(monkeypatch):
    cancelled: Future[None] = Future()
    pending: Future[None] = Future()
    assert cancelled.cancel()

    def must_not_sleep(*_args):
        pytest.fail("the cancelled future is already done")

    monkeypatch.setattr(selectors.DefaultSelector, "select", must_not_sleep)
    result = latency.wait_heard([cancelled, pending], return_when=FIRST_COMPLETED)
    assert result.done == {cancelled}
    assert result.not_done == {pending}
