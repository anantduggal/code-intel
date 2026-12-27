"""How the second half of a review ends: by itself, by its clock, or with the review; and what it had found by then is not lost. It is started as a
program of its own; codex alone is played, and it calls the tools over MCP as codex does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from textwrap import indent

import pytest

from code_intel.review.around import GRACE
from code_intel.review.issues import OLDER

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
    starts.write("graph " if given else "alone ")

def stop():  # the turn is ended, as codex passes it on
    words = os.environ["CODE_INTEL_TEST_WORDS"]
    print(json.dumps({"type": "error", "message": words}), flush=True)
    print(json.dumps({"type": "turn.failed", "error": {"message": words}}), flush=True)
    sys.exit(1)

if not given:  # the first step, which has no tools
    exec(os.environ.get("CODE_INTEL_TEST_DOES", ""))
    time.sleep(float(os.environ.get("CODE_INTEL_TEST_ALONE", "0")))
    open(out, "w").write(os.environ.get("CODE_INTEL_TEST_FIRST", '{"issues": []}'))
    sys.exit()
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

    def start(played: str, *more: str, writing: float | None = None, first: str = "", way: str = "") -> subprocess.Popen[str]:
        monkeypatch.setenv("CODE_INTEL_TEST_DOES", first)
        codex = tmp_path / "bin" / "codex"
        codex.parent.mkdir(exist_ok=True)
        codex.write_text(f"#!{sys.executable}\n{PLAYED}{played}")
        codex.chmod(0o755)
        asked = ["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--out", str(tmp_path / "kept"), *more]
        how = f"import code_intel.review.flows as f; f.WRITING = {writing if writing is not None else 'f.WRITING'}; f.main({asked!r}{way})"
        return subprocess.Popen(
            [sys.executable, "-P", "-c", how], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

    return start


def _end(process: subprocess.Popen[str]) -> tuple[int, str, str]:
    """Its exit, what it said and its errors, with its input left open until it has ended."""
    assert process.stdout is not None and process.stderr is not None
    out, err = process.stdout.read(), process.stderr.read()
    return process.wait(60), out, err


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
    assert said["left"] == "its time was over before it had written its answer, and these it had by then"
    assert (
        "TimeoutExpired" in (tmp_path / "kept" / "ended.txt").read_text()
        and "thread.started" in (tmp_path / "kept" / "events.jsonl").read_text()
    )
    calls = json.loads((tmp_path / "kept" / "calls.json").read_text())
    more = json.loads((tmp_path / "kept" / "again1" / "calls.json").read_text())  # its lead got no word, and was asked once more
    asked = [call for call in (*calls, *more) if call["tool"] != "found"]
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
    assert status == 0 and said["left"] == "its time was over before it had written its answer, and these it had by then", err
    assert said["open"][0] == said["left"] and len(said["issues"]) == 1


def test_an_answer_that_takes_longer_than_the_questions_is_waited_for(program):
    """There is one end for the questions and the answer, counted from the first question and not from the start of the program."""
    status, out, err = _end(program("call('callers', symbol='total')\ntime.sleep(4)\n" + ANSWER, "--seconds", "1", writing=8))
    assert status == 0 and json.loads(out)["left"] == "", err
    assert len(json.loads(out)["issues"]) == 1


def test_who_never_answers_and_handed_nothing_in_takes_nothing_from_the_first_step(program, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_TEST_FIRST", json.dumps({"issues": [ISSUE]}))
    status, out, err = _end(program("call('callers', symbol='total')\ntime.sleep(60)\n", "--seconds", "1", writing=1))
    said = json.loads(out)
    assert status == 0 and [issue["what"] for issue in said["issues"]] == [ISSUE["what"]], err
    assert said["open"][0] == "its time was over before it had written its answer" and said["looked"] == 0
    steps = [
        line
        for line in err.splitlines()
        if line in ("the graph of the base is there", "the graph of the head is there", "a question answered")
    ]
    assert steps == ["the graph of the base is there", "the graph of the head is there", "a question answered"], err


WORDS = f"This request was stopped by a check of the service.\n{'What it says of that is long, and names no line. ' * 14}The end of it."
STOP = "tools.stdin.close(); tools.wait()\nstop()\n"
#: What codex does with the tools, what the first step does, and where the review says how it ended.
ENDS = {
    "with something handed in": (HAND_IN + STOP, "", "left", "alone graph "),
    "with nothing handed in": ("call('callers', symbol='total')\n" + STOP, "", "problems", "alone graph "),
    "in the first step": (STOP, "stop()", "left", "alone "),
    "when it was asked once more": (
        "if open(sys.argv[0] + '.starts').read().count('graph') > 1:\n" + indent(STOP, "    ") + ANSWER,
        "",
        "open",
        "alone graph graph ",
    ),
}


@pytest.mark.parametrize("as_json", [False, True], ids=["words", "words in JSON"])
@pytest.mark.parametrize(("played", "first", "where", "starts"), ENDS.values(), ids=ENDS)
def test_an_end_is_told_in_the_words_that_codex_has_for_it_and_nobody_is_asked_after_it(
    program, tmp_path, monkeypatch, played, first, where, starts, as_json
):
    """A review said only that it "was ended", or had the last of the words and not the first, which say why."""
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", json.dumps({"error": {"message": WORDS, "code": "stopped"}}) if as_json else WORDS)
    monkeypatch.setenv("CODE_INTEL_TEST_FIRST", json.dumps({"issues": [ISSUE | {"path": "cart.py", "line": 3}]}))
    (tmp_path / "says.md").write_text(
        "Nothing in the cart has no total now, and that is meant.\n"
    )  # else nobody asks whether a point is meant
    status, out, err = _end(program(played, "--says", str(tmp_path / "says.md"), first=first))
    said = json.loads(out.splitlines()[-1])
    told = said[where] if isinstance(said[where], str) else " | ".join(said[where])
    assert status == (2 if first else 0), err
    assert "says why: This request was stopped by a check of the service. What it says" in told and "The end of it." not in told
    assert (tmp_path / "bin" / "codex.starts").read_text() == starts
    if not first:
        assert any(note.startswith("noticed by the graph, not checked: pay.py:5") for note in said["notes"]), said["notes"]
        assert any("whether the author means" in note and "was ended" in note for note in said["notes"])
        assert {"cart.py"} <= {issue["path"] for issue in said["issues"]}  # what the first step found stands


def test_codex_that_ends_by_itself_says_so(program):
    """It warns of a switch that it lacks in the middle of a sound run, by an item of the type "error"."""
    warns = 'print(json.dumps({"type": "item.completed", "item": {"type": "error", "message": "no code mode"}}), flush=True)\n'
    status, out, err = _end(program(HAND_IN + warns + "tools.stdin.close(); tools.wait()\nsys.exit('it broke')\n"))
    said = json.loads(out)
    assert status == 0 and "by then: codex ended by itself, with exit 1: " in said["left"] and said["left"].endswith("it broke"), err
    assert "says why" not in out and len(said["issues"]) == 1


def test_a_connection_that_was_lost_is_not_put_on_anybody(program, monkeypatch):
    """codex passes that on in the same way as a check of the service, and only the words tell them apart."""
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", "stream disconnected before completion: error sending request")
    status, out, err = _end(program(HAND_IN + STOP))
    assert status == 0 and json.loads(out)["left"] == (
        "it was ended before it had written its answer, and these it had by then. codex says why: stream disconnected before completion: error sending request"
    ), err


ONE_READER = ", run=__import__('code_intel.review.one_reader', fromlist=['review']).review"


@pytest.mark.parametrize("handed_in", [HAND_IN, ""], ids=["with something handed in", "with nothing handed in"])
def test_that_the_one_reader_was_ended_is_told_with_the_words_for_it(program, monkeypatch, handed_in):
    """A check of the service, a limit that is used up, a connection that was lost: the review said only that it was ended."""
    monkeypatch.setenv("CODE_INTEL_TEST_WORDS", WORDS)
    status, out, err = _end(program(handed_in + STOP, way=ONE_READER))
    ended = "it was ended before it had written its answer"
    why = " codex says why: This request was stopped by a check of the service. What it says"
    assert (status, len(json.loads(out)["issues"])) == ((0, 1) if handed_in else (2, 0)), err
    assert (f"{ended}, and these it had by then.{why}" in json.loads(out)["problems"][0]) if handed_in else (f"{ended}.{why}" in err), err


@pytest.mark.parametrize("way", ["", ONE_READER], ids=["two steps", "one reader"])
def test_closing_the_input_ends_it_and_the_model_with_it(program, tmp_path, way):
    """The one reader waited for the model to end by itself, up to a quarter of an hour, and that was paid for."""
    process = program(f"open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n", way=way)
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
        "seconds are left for questions. Ask for the last that you need in one call, then write your answer.]"
        in (tmp_path / "said").read_text()
    )


def test_closing_the_input_ends_it_while_the_first_step_reads(program, tmp_path, monkeypatch):
    """That one runs beside the building of the graph, and nobody waits for its answer any more."""
    monkeypatch.setenv("CODE_INTEL_TEST_ALONE", "60")
    process = program(ANSWER)
    assert process.stdin is not None and process.stderr is not None
    for line in process.stderr:
        if "the graph of the head is there" in line:
            break
    began = time.monotonic()
    process.stdin.close()
    assert process.wait(20) == 143 and time.monotonic() - began < 15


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


def test_a_stop_while_codex_is_asked_for_its_tools_leaves_nothing_behind(program, tmp_path, monkeypatch):
    """That question had a minute of its own and heard of no stop. Whoever started the review ends it hard after five seconds, and its folders stayed."""
    asked, temp = tmp_path / "asked", tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv("CODE_INTEL_TEST_ASKED_FOR_ITS_TOOLS", f"open({str(asked)!r}, 'w').write(str(os.getpid())); time.sleep(60)")
    process = program(ANSWER)
    while not (asked.exists() and asked.read_text()):
        time.sleep(0.05)
    assert process.stdin is not None
    process.stdin.close()  # as the review does that nobody waits for any more
    assert process.wait(GRACE) != 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(asked.read_text()), 0)
    assert sorted(path.name for path in temp.iterdir()) == []


@pytest.mark.parametrize("step", ["the first", "with the graph"])
def test_a_second_stop_leaves_no_program_behind(program, tmp_path, step):
    """A job runner sends one when it closes the input, too. This codex takes no notice of the first that it gets."""
    pid = tmp_path / "pid"
    waits = f"signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    process = program(f"import signal\n{waits}\n", first=f"import signal; {waits}" if step == "the first" else "")
    while not (pid.exists() and pid.read_text()):
        time.sleep(0.1)
    process.terminate()
    time.sleep(0.7)
    process.terminate()
    assert process.wait(20) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
