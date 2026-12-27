"""A stop while Codex and a Git history lookup are both waiting."""

from __future__ import annotations

import os
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress

import pytest

from code_intel.review import around
from code_intel.review import children as child_processes
from code_intel.review.around import GRACE
from code_intel.review.fix_history import MAX_WORKERS
from code_intel.review.sources import read_blob
from code_intel.tests.test_review_flows_ends import ANSWER, program  # noqa: F401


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
    match = "any(arg.startswith('-S') for arg in sys.argv[1:])" if pickaxe else "'--format=%s' in sys.argv[1:]"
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
