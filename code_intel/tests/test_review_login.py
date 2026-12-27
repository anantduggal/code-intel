"""A Codex login that its service no longer takes: the Claude that is there reads the change, or the review says what to do, before
anything of the change is sent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from threading import Thread

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.tests.test_review_issues import plays

ASK_THE_SERVICE = backend._account_is_gone  # the tests' own guard puts another one in its place
#: A codex that answers as version 0.179 does: what it says to each question, by its method.
CODEX = """#!{python}
import json, sys, time
SAYS = json.loads({says!r})
for line in sys.stdin:
    asked = json.loads(line)
    print(line, end="", file=open({log!r}, "a"))
    if "id" not in asked: continue
    said = SAYS.get(str(asked["params"].get("refreshToken")), {{"result": {{}}}})
    if said == "ends": sys.exit(1)
    if said == "waits": open({waits!r}, "w").write("x"); time.sleep(5); said = {gone!r}
    print(json.dumps({{"method": "account/updated", "params": {{}}}}), flush=True)
    print("no json" if said == "noise" else json.dumps({{"id": asked["id"]}} | said), flush=True)
"""
REFUSED = {"error": {"code": -32603, "message": "workspace routing discovery unauthorized (401)"}}


@pytest.fixture
def limit(tmp_path, monkeypatch):
    """The time limit passes when the program writes into this pipe that it waits: no test waits for a clock."""
    os.mkfifo(pipe := tmp_path / "waits")
    held = os.open(pipe, os.O_RDWR)  # so that no writer ever waits for a reader
    threads = []

    class Limit:
        def __init__(self, seconds, end):
            assert seconds == backend.ACCOUNT_TIMEOUT
            self.end = end

        def start(self):
            threads.append(Thread(target=lambda: (os.read(held, 1), self.end())))
            threads[-1].start()

        def cancel(self):
            self.end = lambda: None
            os.write(held, b"x")

    monkeypatch.setattr(backend.threading, "Timer", Limit)
    yield pipe
    for thread in threads:
        thread.join(10)
    os.close(held)


GONE, KNOWN = ({"result": {"account": a, "requiresOpenaiAuth": True}} for a in (None, {"type": "chatgpt"}))


@pytest.mark.parametrize(
    ("first", "renewed", "gone"),
    [
        (KNOWN, GONE, False),  # it holds, and is not renewed
        (GONE, GONE, True),
        (REFUSED, GONE, True),
        (REFUSED, KNOWN, False),  # the renewal worked
        (REFUSED, {"error": {"code": -32603, "message": "routing discovery failed"}}, False),  # nobody there
        ({"error": {"code": -32600, "message": "unknown method"}}, {"error": {"code": -32600, "message": "unknown method"}}, False),
        (REFUSED, "ends", False),
        (REFUSED, "waits", False),
    ],
)
def test_a_login_is_out_only_when_codex_itself_has_no_account_to_it(tmp_path, limit, first, renewed, gone):
    log, program = tmp_path / "asked", tmp_path / "codex"
    says = json.dumps({"False": first, "True": renewed})
    program.write_text(CODEX.format(python=sys.executable, says=says, log=str(log), waits=str(limit), gone=GONE))
    program.chmod(0o755)
    assert ASK_THE_SERVICE({"PATH": f"{tmp_path}:{os.environ['PATH']}"}, str(tmp_path)) is gone  # one that waits is ended: it would say so
    asked = [json.loads(line) for line in log.read_text().splitlines()]
    assert [a["method"] for a in asked] == ["initialize", "initialized", "account/read", "account/read"][: 3 if first == KNOWN else 4]


@pytest.fixture
def shop(git_repo, monkeypatch, tmp_path):
    """An open edit, both programs, and a login in codex's file; ``asked``: who got a question."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total(items):\n    return sum(items)\n")
    repo.commit("shop")
    repo.write("cart.py", "def total(items):\n    return sum(items) or None\n")
    repo.asked, repo.there, repo.checks = [], {"codex", "claude"}, 0
    real = subprocess.run

    def fake(argv, **kw):
        if argv[0] not in ("codex", "claude"):
            return real(argv, **kw)
        repo.asked.append(argv[0])
        issue = {"path": "cart.py", "line": 2, "symbol": "total", "what": "None for no items", "confidence": 9, "evidence": [], "fix": ""}
        said = json.dumps({"walk": [], "issues": [issue], "verdicts": [{"id": 1, "real": "yes", "proof": "return sum(items) or None"}]})
        if argv[0] == "codex":
            open(argv[argv.index("-o") + 1], "w").write(said)
        return type("Proc", (), {"stdout": json.dumps({"result": said}) if argv[0] == "claude" else "", "stderr": "", "returncode": 0})()

    def out(_env, _cwd):
        repo.checks += 1
        return True

    plays(monkeypatch, fake)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name in repo.there else None)
    monkeypatch.setattr(backend, "_hands_left", lambda _env, _cwd: [])
    monkeypatch.setattr(backend, "_account_is_gone", out)
    for name in ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    (home := tmp_path / "codex-home").mkdir()
    (home / "auth.json").write_text('{"tokens": {"access_token": "made-up"}}')
    monkeypatch.setenv("CODEX_HOME", str(home))
    repo.login = home / "auth.json"
    return repo


def _run(shop, *how: str):
    return CliRunner().invoke(cli, ["review", "--repo", str(shop.path), "--no-cache", *how])


@pytest.mark.parametrize(
    "how", [[], ["--draws", "1"], ["--checker", "none"], ["--checker", "claude"], ["--backend", "claude"], ["--reach"]]
)
def test_the_claude_that_is_there_reads_and_checks_and_the_line_says_why(shop, how):
    res = _run(shop, *how)
    assert res.exit_code == 0, res.stderr
    assert set(shop.asked) == {"claude"} and shop.checks == 1  # codex gets nothing, and it is asked once
    [note] = [line for line in res.stderr.splitlines() if " reads this change, at " in line]
    assert "OpenAI" not in note
    assert note.endswith("It does not go to Codex: codex cannot use its login right now, and `codex login` makes a new one.")


@pytest.mark.parametrize(
    ("there", "how"),
    [({"codex"}, []), ({"codex", "claude"}, ["--backend", "codex"]), ({"codex", "claude"}, ["--backend", "claude", "--checker", "codex"])],
)
def test_where_codex_alone_can_or_shall_read_it_the_review_stops_before_anything_is_sent(shop, there, how):
    shop.there = there
    res = _run(shop, *how)
    assert (res.exit_code, res.stdout, shop.asked) == (2, "", [])
    assert "codex cannot use its login right now, and `codex login` makes a new one" in res.stderr


@pytest.mark.parametrize("how", [[], ["--checker", "codex"]])
def test_findings_of_another_review_do_not_go_to_a_codex_that_cannot_log_in(shop, tmp_path, how):
    (tmp_path / "found.json").write_text(json.dumps([{"path": "cart.py", "line": 2, "title": "None for no items", "model": "claude"}]))
    res = _run(shop, "--verify", str(tmp_path / "found.json"), *how)
    assert (res.exit_code, shop.asked) == (2, []) and "codex cannot use its login right now" in res.stderr


#: Says that it waits, and leaves a file when nobody ends it. One program: what starts another just then could outlive its group.
WAITS = "import sys, time; print('x', file=open(sys.argv[1], 'w'), flush=True); time.sleep(5); open(sys.argv[2], 'w')"


def test_a_wrapper_is_ended_with_the_program_that_it_started(tmp_path, limit):
    (tmp_path / "codex").write_text(f"#!/bin/sh\n'{sys.executable}' -c \"{WAITS}\" '{limit}' '{tmp_path / 'outlived'}' &\nwait\n")
    (tmp_path / "codex").chmod(0o755)
    assert ASK_THE_SERVICE({"PATH": f"{tmp_path}:{os.environ['PATH']}"}, str(tmp_path)) is False
    assert not (tmp_path / "outlived").exists()  # its child holds the output: to end the wrapper alone would wait for it


@pytest.mark.parametrize("how", [["--backend", "claude"], ["--model", "claude-sonnet-5-6"], ["--reach"]])
def test_a_review_that_has_no_use_for_codex_does_not_ask_for_its_login(shop, monkeypatch, how):
    monkeypatch.setattr("code_intel.review.around.Around.sees", lambda *_: True)  # so an option that takes the agent away is named, too
    res = _run(shop, *how, "--checker", "none")
    assert (res.exit_code, set(shop.asked), shop.checks) == (0, {"claude"}, 0), res.stderr
    assert "login" not in res.stderr and ("Codex" in res.stderr) == ("--reach: this is not the review by Codex" in res.stderr) == (
        how == ["--reach"]
    )


@pytest.mark.parametrize("how", [["--checker", "codex"], ["--draws", "2"], ["--units"]], ids=" ".join)
def test_where_claude_reads_it_for_an_option_alone_that_option_is_named(shop, monkeypatch, how):
    monkeypatch.setattr("code_intel.review.around.Around.sees", lambda *_: True)
    monkeypatch.setattr(backend, "_account_is_gone", lambda *_: False)
    res = _run(shop, *how)
    assert res.exit_code == 0 and "claude-opus-5-5 reads this change, at " in res.stderr, res.stderr
    assert f"Note: {how[0]}: this is not the review by Codex as an agent that searches the code graph" in res.stderr, res.stderr


def test_what_codex_cannot_say_is_not_asked(shop, monkeypatch):
    for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        with monkeypatch.context() as patch:
            patch.setenv(name, "made-up")
            assert backend.login_out() == ""
    config = shop.login.parent / "config.toml"
    config.write_text('openai_base_url = "https://models.example.org"\n')
    assert backend.login_out() == ""
    config.unlink()
    shop.login.write_text('{"auth_mode": "apikey", "OPENAI_API_KEY": "made-up"}')
    assert backend.login_out() == "" and shop.checks == 0


def test_after_a_new_login_it_is_asked_again(shop, monkeypatch):
    assert backend.login_out() and backend.login_out() and shop.checks == 1
    monkeypatch.setattr(backend, "_account_is_gone", lambda _env, _cwd: False)
    shop.login.write_text('{"tokens": {"access_token": "a new one"}}')
    os.utime(shop.login, ns=(1, 1))
    assert backend.login_out() == ""
