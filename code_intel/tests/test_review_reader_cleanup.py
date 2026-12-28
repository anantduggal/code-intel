"""Stopping the review while the reader is starting or releasing its graphs."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

import pytest

from code_intel.review.scratch import LOCK, _held, sweep
from code_intel.tests.test_review_flows_ends import ISSUE, program  # noqa: F401 -- fixture
from code_intel.tests.test_review_scratch import wait_for_snapshot_deletion

_HOLD_GRAPH_DESTRUCTION = """
import atexit, os, time
from pathlib import Path
from code_intel.review import sources
from code_intel.review.snapshot import SnapshotBuilder

snapshot_at, main = SnapshotBuilder.at, f.main

class SlowToRelease:
    def __del__(self):
        Path(destroying).touch()
        with open(release_graph, 'rb', buffering=0) as gate:
            gate.read(1)

def at(self, *args, **kwargs):
    snap = snapshot_at(self, *args, **kwargs)
    snap.graph.test_lifetime = SlowToRelease()
    return snap

def start(argv, run, ask, **kwargs):
    options = sys.argv[1:] if argv is None else argv
    repo = Path(options[options.index('--repo') + 1])
    sha = options[options.index('--head') + 1]
    reader = sources._reader(repo, sha)
    Path(reader_pid).write_text(str(reader.proc.pid))
    module = getattr(run, 'func', run).__globals__

    def model(*args):
        f.say(module['ASKS'])
        if stopping:
            with open(asked_agent, 'wb') as ready:
                ready.write(b'x')
            children = args[-1]
            while not children.is_set():
                time.sleep(0.01)
            children.check()
        use = module['Use']('m')
        if failure:
            raise module['NoRun']('The fake model failed.', use)
        issue = module['Issue']('breaks', 'pay.py', 5, 'Paying nothing fails.', severity='high')
        return module['Run']('{"issues": []}', [issue], use, complete=True)

    module['_run'] = model
    return main(argv, run, ask, **kwargs)

SnapshotBuilder.at = at
f.main = start
atexit.register(SlowToRelease().__del__)
"""


_STOP_DURING_WORKER_START = """
import concurrent.futures.thread as workers
import tempfile, threading
from concurrent.futures import Future
from pathlib import Path
from code_intel.review.latency import wait_heard

start_thread, join_thread, main = threading.Thread.start, threading.Thread.join, f.main
opened = threading.Event()
worker = None

def notice(message):
    with open(events_path, 'wb') as events:
        events.write(message)

def start(self):
    global worker
    start_thread(self)
    if threading.current_thread() is threading.main_thread() and getattr(self, '_target', None) is workers._worker:
        worker = self
        assert opened.wait(10)
        notice(b'started')
        wait_heard([Future()], timeout=30)  # hear the stop before ThreadPoolExecutor can register the worker

def join(self, *args, **kwargs):
    if self is worker:
        notice(b'joining')
    return join_thread(self, *args, **kwargs)

def start_review(argv, run, ask, **kwargs):
    def model(*args):
        with tempfile.TemporaryDirectory(prefix='ci-gt-') as folder:
            (Path(folder) / 's').touch()
            opened.set()
            with open(release_path, 'rb') as release:
                release.read(1)
        args[-1].check()
        raise AssertionError('the review should have been stopped')

    run.__globals__['_run'] = model
    return main(argv, run, ask, **kwargs)

threading.Thread.start, threading.Thread.join, f.main = start, join, start_review
"""


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_stopping_while_the_agent_thread_starts_waits_for_its_cleanup(program, tmp_path, monkeypatch, signum):  # noqa: F811
    event_path, release_path, scratch = (tmp_path / part for part in ("events", "release", "scratch"))
    os.mkfifo(event_path)
    os.mkfifo(release_path)
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    setup = f"events_path, release_path = {str(event_path)!r}, {str(release_path)!r}\n" + _STOP_DURING_WORKER_START
    with ExitStack() as close, selectors.DefaultSelector() as events:
        ready = os.open(event_path, os.O_RDWR | os.O_NONBLOCK)
        release = os.open(release_path, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, ready)
        close.callback(os.close, release)
        events.register(ready, selectors.EVENT_READ)
        process = program("", "--stays", setup=setup, entry_point=True)
        try:
            assert events.select(20) and os.read(ready, 64) == b"started"
            process.send_signal(signum)
            assert events.select(8) and os.read(ready, 64) == b"joining", "the review did not join its started worker"
            assert list(scratch.glob("ci-gt-*/s")) and process.poll() is None
            os.write(release, b"x")
            out, err = process.communicate(timeout=10)
            assert not out and process.returncode == (-signum if signum == signal.SIGINT else 128 + signum), err
            assert not list(scratch.glob("ci-gt-*"))
            wait_for_snapshot_deletion(scratch)
        finally:
            os.write(release, b"x")
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)


@pytest.mark.parametrize(
    "mode",
    ["terminal", "json", "checks-only", "failed", "SIGINT", "SIGTERM", "closed-input", "closed-output", "no-stdout", "no-stderr"],
)
def test_the_reader_exits_without_taking_its_graphs_apart(program, tmp_path, monkeypatch, mode):  # noqa: F811
    release, destroying, asked, reader = (tmp_path / part for part in ("release", "destroying", "asked", "reader"))
    os.mkfifo(release)
    os.mkfifo(asked)
    scratch = tmp_path / "review-scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    stopping = mode in {"SIGINT", "SIGTERM", "closed-input"}
    setup = (
        f"release_graph, destroying, asked_agent, reader_pid = {str(release)!r}, {str(destroying)!r}, {str(asked)!r}, {str(reader)!r}\n"
        f"stopping, failure = {stopping}, {mode == 'failed'}\n" + _HOLD_GRAPH_DESTRUCTION
    )
    terminal = () if mode == "terminal" else ("--format", "json") if mode in {"json", "failed"} else None
    extra = ("--checks-only",) if mode in {"checks-only", "no-stdout", "no-stderr"} else ()
    with ExitStack() as close, selectors.DefaultSelector() as events:
        release_fd = os.open(release, os.O_RDWR | os.O_NONBLOCK)
        asked_fd = os.open(asked, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, release_fd)
        close.callback(os.close, asked_fd)
        events.register(asked_fd, selectors.EVENT_READ)
        closed_at_start = {"no-stdout": 1, "no-stderr": 2}.get(mode)
        process = program("", *extra, setup=setup, terminal=terminal, entry_point=True, closed_at_start=closed_at_start)
        try:
            input_pipe = process.stdin
            assert input_pipe is not None and process.stdout is not None
            if stopping:
                assert events.select(20) and os.read(asked_fd, 1) == b"x"
                if mode == "closed-input":
                    input_pipe.close()
                    process.stdin = None
                else:
                    process.send_signal(getattr(signal, mode))
            if mode != "closed-input":
                close.callback(os.close, os.dup(input_pipe.fileno()))
            if mode == "closed-output":
                process.stdout.close()
                process.stdout = None

            out, err = process.communicate(timeout=15)
            assert not destroying.exists(), "the graph was released before process exit"
            if stopping:
                assert not out
                assert process.returncode == (-signal.SIGINT if mode == "SIGINT" else 128 + signal.SIGTERM), err
            elif mode == "closed-output":
                assert process.returncode and process.returncode > 0, err
            elif mode == "failed":
                assert process.returncode == 2 and "The fake model failed." in err and json.loads(out)["problems"]
            elif mode == "no-stdout":
                assert process.returncode == 0 and not out, err
            elif mode == "no-stderr":
                # With stderr absent, Python's print(file=None) sends progress to stdout before the answer.
                assert process.returncode == 0 and not err and json.loads(out.splitlines()[-1])["examined"] is not None
            elif mode == "checks-only":
                assert process.returncode == 0 and json.loads(out)["examined"] is not None, err
            else:
                assert process.returncode == 0 and ISSUE["what"] in out, err
            with pytest.raises(ProcessLookupError):
                os.kill(int(reader.read_text()), 0)
            wait_for_snapshot_deletion(scratch)
            assert not list(scratch.glob("code-intel-review-*"))
        finally:
            os.write(release_fd, b"xxxx")
            if process.poll() is None:
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


_HOLD_CLEARING = """
import json, os, shutil, signal, subprocess, sys
from pathlib import Path
from code_intel.review.snapshot import SnapshotBuilder

start_builder, start_process, remove_tree = SnapshotBuilder.__init__, subprocess.Popen, shutil.rmtree
folder = None

def begin_builder(self, *args, **kwargs):
    global folder
    start_builder(self, *args, **kwargs)
    folder = self._scratch.path

def removing(*args, **kwargs):
    if args[0] == folder:
        with open(ready, 'w') as notice:
            notice.write(json.dumps([str(folder), str(folder), os.getpid()]))
        with open(release, 'rb') as gate:
            gate.read(1)
    return remove_tree(*args, **kwargs)

def begin_process(command, *args, **kwargs):
    if command[0] != '/bin/rm':
        return start_process(command, *args, **kwargs)
    assert command[1:3] == ['-rf', '--'] and Path(command[-1]).parent == folder.parent
    helper = '''import json, os, subprocess, sys
from pathlib import Path
ready, release, original, first, *rest = sys.argv[1:]
assert first != rest[-1] and Path(first).name != '.lock' and Path(first).exists()
subprocess.run(['/bin/rm', '-rf', '--', first], check=True)
with open(ready, 'w') as notice:
    notice.write(json.dumps([original, rest[-1], os.getpid()]))
with open(release, 'rb') as gate:
    gate.read(1)
os.execv('/bin/rm', ['/bin/rm', '-rf', '--', *rest])'''
    return start_process([sys.executable, '-c', helper, ready, release, str(folder), *map(str, command[3:])], *args, **kwargs)

def model(*args, **kwargs):
    f.say(one.ASKS)
    if interrupt:
        os.kill(os.getpid(), interrupt)
    use = one.Use('m')
    if failed:
        raise one.NoRun('The fake model failed.', use)
    issue = one.Issue('breaks', 'pay.py', 5, 'Paying nothing fails.', severity='high')
    return one.Run('{"issues": []}', [issue], use, complete=True)

SnapshotBuilder.__init__ = begin_builder
shutil.rmtree = removing
subprocess.Popen = begin_process
one._run = model
"""


@pytest.mark.parametrize("mode", ["terminal", "json", "failed", "checks-only", "killed", "SIGINT", "SIGTERM"])
def test_the_review_ends_while_its_locked_snapshot_is_still_being_removed(program, tmp_path, monkeypatch, mode):  # noqa: F811
    ready, release = tmp_path / "clearing-ready", tmp_path / "clearing-release"
    os.mkfifo(ready)
    os.mkfifo(release)
    scratch = tmp_path / "review-scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    interrupt = getattr(signal, mode) if mode in ("SIGINT", "SIGTERM") else 0
    setup = f"ready, release, failed, interrupt = {str(ready)!r}, {str(release)!r}, {mode == 'failed'}, {int(interrupt)}\n" + _HOLD_CLEARING
    cli = None if interrupt or mode == "checks-only" else () if mode == "terminal" else ("--format", "json")
    more = ("--checks-only",) if mode == "checks-only" else ()
    with ExitStack() as close, selectors.DefaultSelector() as events:
        notice = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        gate = os.open(release, os.O_RDWR | os.O_NONBLOCK)
        close.callback(os.close, notice)
        close.callback(os.close, gate)
        events.register(notice, selectors.EVENT_READ)
        process = program("", *more, setup=setup, terminal=cli)
        assert process.stdin is not None
        # Keep the reader's input open while communicate bounds both output pipes.
        close.callback(os.close, os.dup(process.stdin.fileno()))
        try:
            assert events.select(20), "snapshot removal did not start"
            original, path, cleaner = json.loads(os.read(notice, 4096))
            folder = Path(path)
            out, err = process.communicate(timeout=8)
            assert not Path(original).exists(), "the old snapshot path must be gone before deletion"
            assert _held(folder / LOCK), "the snapshot is still held after the review ends"
            expected = {2} if mode == "failed" else {0}
            if interrupt:
                expected = {128 + interrupt, -interrupt} if interrupt == signal.SIGINT else {128 + interrupt}
            assert process.returncode in expected, err
            if interrupt:
                assert out == ""
            elif mode == "terminal":
                assert ISSUE["what"] in out
            elif mode == "checks-only":
                assert json.loads(out)["examined"] is not None
            elif mode == "failed":
                assert "The fake model failed." in err
                assert json.loads(out)["problems"]
            else:
                assert ISSUE["what"] in out and json.loads(out)
            if mode == "killed":
                assert any(entry.name != LOCK for entry in folder.iterdir())
                os.kill(cleaner, signal.SIGKILL)
                deadline = time.monotonic() + 10
                while _held(folder / LOCK) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert (folder / LOCK).is_file() and not _held(folder / LOCK)
                assert sweep(folder.parent, now=folder.stat().st_mtime + 61) == [folder]
            else:
                os.write(gate, b"x")
                deadline = time.monotonic() + 10
                while folder.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            assert not folder.exists()
        finally:
            os.write(gate, b"x")
            if process.poll() is None:
                process.communicate(timeout=20)
