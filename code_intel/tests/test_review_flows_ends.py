"""How a review by Codex ends: by itself, by its clock, or with the review; and what it had found by then is not lost. It is started as a
program of its own; codex alone is played, and it calls the tools over MCP as codex does."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import IO

import pytest

from code_intel.review.around import GRACE
from code_intel.review.issues import OLDER
from code_intel.review.scratch import LOCK, _held, sweep
from code_intel.tests.test_review_scratch import wait_for_snapshot_deletion

HERE = Path(__file__).resolve().parents[2]
ISSUE = {"path": "pay.py", "line": 5, "what": "Paying nothing fails.", "severity": "high", "confidence": 9, "chain": "a -> b -> c"}
PLAYED = r"""
import json, os, subprocess, sys, time, tomllib

if sys.argv[1:3] == ["features", "list"]:
    exec(os.environ.get("CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS", ""))
    print("shell_tool  stable  false\nview_image  stable  false")
    sys.exit()
question, out = sys.stdin.read(), sys.argv[sys.argv.index("-o") + 1]
given = [value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c" and value.startswith("mcp_servers.")]
with open(sys.argv[0] + ".starts", "a") as starts:
    starts.write("graph " if given else "no tools ")

def stop():  # the turn is ended, as codex passes it on
    words = os.environ["CODE_INTEL_TEST_WORDS"]
    print(json.dumps({"type": "error", "message": words}), flush=True)
    print(json.dumps({"type": "turn.failed", "error": {"message": words}}), flush=True)
    sys.exit(1)

[server] = tomllib.loads("\n".join(given))["mcp_servers"].values()
tools = subprocess.Popen([server["command"], *server["args"]], env=os.environ | server["env"], stdin=-1, stdout=-1, text=True)
number = 0

def ask(method, answered=True, **params):
    global number
    number += answered
    said = {"jsonrpc": "2.0", "method": method, "params": params} | ({"id": number} if answered else {})
    print(json.dumps(said), file=tools.stdin, flush=True)
    return json.loads(tools.stdout.readline())["result"] if answered else None

def call(name, **arguments):
    return ask("tools/call", name=name, arguments=arguments)["content"][0]["text"]

ask("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "codex", "version": "0"})
ask("notifications/initialized", answered=False)
print(json.dumps({"type": "thread.started"}), flush=True)
issue = json.loads(os.environ["CODE_INTEL_TEST_ISSUE"])
"""
HAND_IN = "call('found', **issue, comes_from='cart.py:3', evidence=['caller pay.py:5 pay'], fix='Test for None in pay.')\n"
OLD = "call('found', **issue | {'line': 6, 'what': 'Was so.'}, new=False)\n"
ANSWER = "open(out, 'w').write(json.dumps({'alters': [], 'looked': [], 'issues': [issue]}))\ntools.stdin.close(); tools.wait()\n"
FOR_EVER = "import itertools\nfor _ in itertools.count():\n    text = call('callers', symbol='total')\n    time.sleep(0.1)\n"


@pytest.fixture
def program(git_repo, tmp_path, monkeypatch):
    """Start the second half on a small change, with codex played as the text says; its input stays open."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total(items):\n    if not items:\n        return 0\n    return sum(items)\n")
    repo.write("pay.py", "from cart import total\n\n\ndef pay(items):\n    return total(items) + 1\n")
    repo.commit("a shop")
    repo.write("cart.py", "def total(items):\n    if not items:\n        return None\n    return sum(items)\n")
    repo.commit("nothing has no total")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_API_KEY", "made-up")
    monkeypatch.setenv("CODE_INTEL_TEST_ISSUE", json.dumps(ISSUE))
    monkeypatch.setenv("PYTHONPATH", str(HERE))

    def start(
        played: str,
        *more: str,
        writing: float | None = None,
        own_group: bool = False,
        stop_trace: Path | None = None,
        setup: str = "",
        terminal: tuple[str, ...] | None = None,
        entry_point: bool = False,
        closed_at_start: int | None = None,
    ) -> subprocess.Popen[str]:
        codex = tmp_path / "bin" / "codex"
        codex.parent.mkdir(exist_ok=True)
        codex.write_text(f"#!{sys.executable}\n{PLAYED}{played}")
        codex.chmod(0o755)
        asked = ["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--out", str(tmp_path / "kept"), *more]
        how = "import sys; import code_intel.review.flows as f"
        if not entry_point:
            how += "; import code_intel.review.one_reader as one"
        if stop_trace is not None:
            how = "import faulthandler; faulthandler.dump_traceback_later(4, repeat=True); " + how
        if setup:
            how += f"; exec({setup!r})"
        if entry_point:
            how += f"; sys.argv[1:1] = {asked!r}; import runpy; runpy.run_module('code_intel.review.one_reader', run_name='__main__')"
        else:
            how += f"; one.WRITING = {writing if writing is not None else 'one.WRITING'}; f.main({asked!r} + sys.argv[1:], one.review, one.questions)"
        command = [sys.executable, "-P", "-c", how]
        if terminal is not None:
            argv = ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--backend", "codex", *terminal]
            outer = f"from code_intel.cli import cli; from code_intel.review import around; around._command = lambda *_: {command!r}; cli.main({argv!r})"
            command = [sys.executable, "-P", "-c", outer]
        if closed_at_start is not None:
            command = ["/bin/sh", "-c", f'exec {closed_at_start}>&-; exec "$@"', "sh", *command]

        def launch(stderr: int | IO[str]) -> subprocess.Popen[str]:
            return subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                process_group=0 if own_group else None,
            )

        if stop_trace is None:
            return launch(subprocess.PIPE)
        with stop_trace.open("w") as trace:
            return launch(trace)

    return start


def _end(process: subprocess.Popen[str]) -> tuple[int, str, str]:
    """Its exit, what it said and its errors, with its input left open until it has ended."""
    assert process.stdout is not None and process.stderr is not None
    out, err = process.stdout.read(), process.stderr.read()
    return process.wait(60), out, err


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
from pathlib import Path

start_thread, join_thread, main = threading.Thread.start, threading.Thread.join, f.main
opened, block = threading.Event(), threading.Event()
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
        block.wait(30)  # the test signals this thread before ThreadPoolExecutor can register the worker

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
def test_stopping_while_the_agent_thread_starts_waits_for_its_cleanup(program, tmp_path, monkeypatch, signum):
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
def test_the_reader_exits_without_taking_its_graphs_apart(program, tmp_path, monkeypatch, mode):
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
def test_the_review_ends_while_its_locked_snapshot_is_still_being_removed(program, tmp_path, monkeypatch, mode):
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


def test_it_ends_by_itself_while_its_input_stays_open(program):
    """A thread of it waits for that input. Python aborted here, with a window on the user's screen, as long as the thread read through sys.stdin."""
    for _ in range(3):
        status, out, err = _end(program(ANSWER))
        assert status == 0 and "Fatal Python error" not in err, err
        assert [i["path"] for i in json.loads(out)["issues"]] == ["pay.py"]


def test_who_asks_for_ever_is_told_the_time_and_what_it_handed_in_comes_back(program, tmp_path):
    began = time.monotonic()
    status, out, err = _end(program(HAND_IN + OLD + FOR_EVER, "--seconds", "2", writing=1))
    said = json.loads(out)
    assert status == 0 and time.monotonic() - began < 40, err
    issue, old = said["issues"]
    assert (old["what"], old["why"], issue["why"]) == ("Was so.", OLDER, "")
    assert (issue["path"], issue["line"], issue["how"], issue["evidence"][0]["path"], issue["evidence"][0]["line"]) == (
        "pay.py",
        5,
        "a -> b -> c",
        "cart.py",
        3,
    )
    assert issue["fix"] == "Test for None in pay."
    assert said["problems"] == ["not read to the end: its time was over before it had written its answer, and these it had by then"]
    assert (
        "TimeoutExpired" in (tmp_path / "kept" / "ended.txt").read_text()
        and "thread.started" in (tmp_path / "kept" / "events.jsonl").read_text()
    )
    calls = json.loads((tmp_path / "kept" / "calls.json").read_text())
    asked = [call for call in calls if call["tool"] != "found"]
    assert calls[0]["tool"] == "found" and calls[0]["args"]["path"] == "pay.py" and said["calls"] == len(asked)
    assert calls[2]["in_time"] and not calls[-1]["in_time"]


def test_a_slow_model_hears_that_its_time_is_over_and_its_whole_answer_comes(program):
    """It thinks long before each question and never stops asking by itself: then it is told that there are no more, and what it writes is waited for."""
    slow = "while 'No more calls' not in call('callers', symbol='total'):\n    time.sleep(1.5)\ntime.sleep(3)\n"
    status, out, err = _end(program(slow + ANSWER, "--seconds", "4", writing=20))
    said = json.loads(out)
    assert status == 0 and [i["path"] for i in said["issues"]] == ["pay.py"], err
    assert said["left"] == "its 4 seconds were used up, with 1 question still open"


def test_that_it_was_ended_is_said_also_when_no_question_came_too_late(program):
    status, out, err = _end(program(HAND_IN + "call('callers', symbol='total')\ntime.sleep(60)\n", "--seconds", "4", writing=1))
    said = json.loads(out)
    [why] = said["problems"]
    assert status == 0 and why == "not read to the end: its time was over before it had written its answer, and these it had by then", err
    assert why in said["open"] and len(said["issues"]) == 1


def test_an_answer_that_takes_longer_than_the_questions_is_waited_for(program):
    """There is one end for the questions and the answer, counted from the first question and not from the start of the program."""
    status, out, err = _end(program("call('callers', symbol='total')\ntime.sleep(4)\n" + ANSWER, "--seconds", "1", writing=8))
    assert status == 0 and json.loads(out)["left"] == "", err
    assert len(json.loads(out)["issues"]) == 1


def test_who_never_answers_and_handed_nothing_in_has_read_nothing(program):
    status, out, err = _end(program("call('callers', symbol='total')\ntime.sleep(60)\n", "--seconds", "1", writing=1))
    said = json.loads(out)
    assert status == 2 and said["issues"] == [] and said["left"] == "its time was over before it had handed in anything", err


WORDS = f"This request was stopped by a check of the service.\n{'What it says of that is long, and names no line. ' * 14}The end of it."
STOP = "tools.stdin.close(); tools.wait()\nstop()\n"


@pytest.mark.parametrize("as_json", [False, True], ids=["words", "words in JSON"])
@pytest.mark.parametrize("handed_in", [HAND_IN, ""], ids=["with something handed in", "with nothing handed in"])
def test_an_end_is_told_in_the_words_that_codex_has_for_it_and_nobody_is_asked_after_it(program, tmp_path, monkeypatch, handed_in, as_json):
    """A review said only that it "was ended", or had the last of the words and not the first, which say why. They are for the error output: a report is posted."""
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", json.dumps({"error": {"message": WORDS, "code": "stopped"}}) if as_json else WORDS)
    status, out, err = _end(program(handed_in + STOP))
    said = json.loads(out)
    [told] = said["problems"] if handed_in else [said["left"]]
    assert (status, len(said["issues"])) == ((0, 1) if handed_in else (2, 0)), err
    by_then = "written its answer, and these it had by then" if handed_in else "handed in anything"
    assert told.endswith(f"it was ended before it had {by_then}: the error output has the reason") and "stopped by a check" not in out
    assert "says why: This request was stopped by a check of the service. What it says" in err and "The end of it." not in err
    assert (tmp_path / "bin" / "codex.starts").read_text() == "graph "


def test_codex_that_ends_by_itself_says_so(program):
    """It warns of a switch that it lacks in the middle of a sound run, by an item of the type "error"."""
    warns = 'print(json.dumps({"type": "item.completed", "item": {"type": "error", "message": "no code mode"}}), flush=True)\n'
    status, out, err = _end(program(HAND_IN + warns + "tools.stdin.close(); tools.wait()\nsys.exit('it broke')\n"))
    said = json.loads(out)
    [why] = said["problems"]
    assert status == 0 and why.endswith(
        "it ended before it had written its answer, and these it had by then: the error output has the reason"
    )
    assert "codex ended by itself, with exit 1: " in err and "it broke" in err and "it broke" not in out, err
    assert "says why" not in out and len(said["issues"]) == 1


def test_a_connection_that_was_lost_is_not_put_on_anybody(program, monkeypatch):
    """codex passes that on in the same way as a check of the service, and only the words tell them apart."""
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", "stream disconnected before completion: error sending request")
    status, out, err = _end(program(HAND_IN + STOP))
    assert status == 0 and json.loads(out)["problems"] == [
        "not read to the end: it was ended before it had written its answer, and these it had by then: the error output has the reason"
    ], err
    assert "says why: stream disconnected before completion: error sending request" in err


def test_closing_the_input_ends_it_and_the_model_with_it(program, tmp_path):
    """The review waited for the model to end by itself, up to a quarter of an hour, and that was paid for."""
    process = program(f"open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    for _ in range(300):
        if (tmp_path / "pid").exists() and (tmp_path / "pid").read_text():
            break
        time.sleep(0.1)
    assert process.stdin is not None
    process.stdin.close()
    assert process.wait(20) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_the_command_itself_starts_the_one_agent_and_shows_what_it_handed_in(program, tmp_path, monkeypatch):
    """From the shell to the model: one start of codex, with the tools of the graph, whose question says to search; and its issue stands in the review."""
    kept = f"open({str(tmp_path / 'question')!r}, 'w').write(question)\n"
    done = "open(out, 'w').write(json.dumps({'issues': [], 'withdrawn': [], 'ruled_out': []}))\ntools.stdin.close(); tools.wait()\n"
    program(kept + HAND_IN + done).kill()  # it only lays the played codex down
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    argv = [
        sys.executable,
        "-P",
        "-m",
        "code_intel.cli",
        "review",
        "HEAD~1..HEAD",
        "--repo",
        str(tmp_path / "shop"),
        "--backend",
        "codex",
        "--fail-on",
        "high",
    ]
    (tmp_path / "bin" / "codex.starts").unlink(missing_ok=True)
    said = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
    assert said.returncode == 1 and "Paying nothing fails." in said.stdout and "pay.py:5" in said.stdout, said.stdout + said.stderr
    assert "one model, asked once" in said.stdout and (tmp_path / "bin" / "codex.starts").read_text() == "graph "
    assert "You are an agent: search the project" in (tmp_path / "question").read_text()


def test_the_last_seconds_are_said(program, tmp_path):
    note = f"open({str(tmp_path / 'said')!r}, 'w').write(call('callers', symbol='total'))\n"
    status, _out, err = _end(program(note + ANSWER, "--seconds", "30"))
    assert status == 0, err
    assert (
        "seconds are left for questions. Ask for the last that you need in one call, then hand in with found(..) what you have found and not handed in yet, and write your answer.]"
        in (tmp_path / "said").read_text()
    )


def test_a_codex_that_runs_another_program_ends_with_it(program, tmp_path, monkeypatch):
    """The one of npm does where its Node cannot put the other one in its own place: it hands on what ends it."""
    pid = tmp_path / "pid"
    child = f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    wraps = (
        f"import signal\nchild = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "signal.signal(signal.SIGTERM, lambda *_: (child.terminate(), sys.exit(143)))\nchild.wait()\n"
    )
    process = program(wraps)
    while not (pid.exists() and pid.read_text()):
        time.sleep(0.1)
    assert process.stdin is not None
    process.stdin.close()
    assert process.wait(20) == 143
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def _review_processes(root: int) -> list[tuple[int, str]]:
    """Snapshot the review and its descendants, including process state, without printing their arguments."""
    said = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,comm="], capture_output=True, text=True, timeout=2, check=True)
    by_parent: dict[int, list[int]] = {}
    rows = {}
    for row in said.stdout.splitlines():
        pid, parent, state, command = row.split(maxsplit=3)
        rows[int(pid)] = f"{pid} {parent} {state} {command}"
        by_parent.setdefault(int(parent), []).append(int(pid))

    tree = [root]
    for pid in tree:
        tree.extend(by_parent.get(pid, []))
    return [(pid, rows[pid]) for pid in tree if pid in rows]


def test_a_stop_while_codex_is_asked_for_its_tools_leaves_nothing_behind(program, tmp_path, monkeypatch):
    """That question had a minute of its own and heard of no stop. Whoever started the review ends it hard after five seconds, and its folders stayed."""
    asked, temp, trace = (tmp_path / name for name in ("asked", "temp", "stop.stderr"))
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv("CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS", f"open({str(asked)!r}, 'w').write(str(os.getpid())); time.sleep(60)")
    process = program(ANSWER, stop_trace=trace)
    while not (asked.exists() and asked.read_text()):
        time.sleep(0.05)
    assert process.stdin is not None
    process.stdin.close()  # as the review does that nobody waits for any more
    try:
        status = process.wait(GRACE)
    except subprocess.TimeoutExpired:
        processes = _review_processes(process.pid)
        stack = trace.read_text(errors="replace")
        for pid, _ in reversed(processes):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait(timeout=2)
        tree = "\n".join(row for _, row in processes)
        pytest.fail(f"review remained alive five seconds after stdin closed\nPID PPID STATE COMMAND\n{tree}\n{stack}", pytrace=False)
    assert status != 0, trace.read_text(errors="replace")
    with pytest.raises(ProcessLookupError):
        os.kill(int(asked.read_text()), 0)
    assert sorted(path.name for path in temp.iterdir()) == []


def test_a_second_stop_leaves_no_program_behind(program, tmp_path):
    """A job runner sends one when it closes the input, too. This codex takes no notice of the first that it gets."""
    pid = tmp_path / "pid"
    waits = f"signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    process = program(f"import signal\n{waits}\n")
    while not (pid.exists() and pid.read_text()):
        time.sleep(0.1)
    process.terminate()
    time.sleep(0.7)
    process.terminate()
    assert process.wait(20) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
