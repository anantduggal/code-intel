"""What the graph agent reports when the model answers, fails or stops."""

from __future__ import annotations

import json

import pytest

from code_intel.review import backend, flows, unit_pass
from code_intel.review.accepted import leave_out
from code_intel.review.after import explain
from code_intel.review.crosscheck import verdicts_for
from code_intel.review.issues import Answer, Issue
from code_intel.review.model import Report
from code_intel.tests.test_review_around import (
    PLAYED,
    _no_graph_in_the_question,  # noqa: F401 -- enable the graph
    _plays_codex,
    _review,
)
from code_intel.tests.test_review_issues import FLAGGED
from code_intel.tests.test_review_quick import shop, shop_template  # noqa: F401 -- fixtures


def test_the_whole_way_with_the_real_program_and_its_tools(shop, monkeypatch, tmp_path):  # noqa: F811
    """Only codex is played: the program builds the graph, serves its tools, and the issue that was handed in is printed."""
    _plays_codex(PLAYED, monkeypatch, tmp_path)
    done = _review(shop, "--format", "json")
    data = json.loads(done.stdout)
    assert [(i["path"], i["line"], i["how"]) for i in data["issues"]] == [("shop/api.py", 5, "None now -> it adds 1 -> TypeError")], (
        done.output
    )
    assert data["stats"]["with_graph"]["calls"] == 1 and [c["input"] for c in data["stats"]["model_calls"]] == [1000]
    assert not any("outside" in note for note in data["notes"]), data["notes"]


@pytest.mark.parametrize(
    ("words", "stands"),
    [
        ("# The cart is free when it is empty.", True),
        ("+1 | # The cart is free\n#   when it is empty", True),
        ("Nobody wrote this sentence.", False),
        (None, False),
        (["The cart is free", "when it is empty."], True),
    ],
)
def test_a_gate_counts_what_the_change_itself_calls_meant(shop, monkeypatch, tmp_path, words, stands):  # noqa: F811
    """The agent hands it in with those words, the review lists it as left out, and --fail-on ends with 1. With words that stand nowhere it is an issue as any other."""
    shop.write("shop/cart.py", f"# The cart is free when it is empty.\n{(shop.path / 'shop/cart.py').read_text()}")
    shop.commit("said so")
    _plays_codex(PLAYED.replace('"severity": "high"', f'"meant": {words!r}, "severity": "medium"'), monkeypatch, tmp_path)
    done = _review(shop, "--format", "json", "--fail-on", "medium", code=1)
    data = json.loads(done.stdout)
    assert [i["path"] for i in data["issues"]] == ([] if stands else ["shop/api.py"]), done.output
    wanted = (
        [("shop/api.py", 5, "medium", "The cart is free when it is empty.", "shop/cart.py:1")] if stands else []
    )  # not as the agent copied it
    assert [(a["path"], a["line"], a["severity"], a["words"], a["at"]) for a in data["accepted"]] == wanted, done.output
    assert (
        "shop/api.py:5 (by shop/cart.py:1) is left out, since the change itself says that it is meant, and still counts here" in done.stderr
    ) == stands, done.stderr


@pytest.mark.parametrize(
    ("row", "remarks", "code"),
    [
        (None, [], 1),
        (None, [{"path": "shop/cart.py", "line": 1, "what": "Another name for total would be easier to read.", "severity": "low"}], 1),
        ({"holds": True, "at": "shop/api.py:5", "code": "return total(items) + 1", "why": "The currency is missing."}, [], 1),
        ({"holds": False, "at": "shop/api.py:5", "code": "return total(items) + 1", "why": "Nobody calls it."}, [], 0),
    ],
    ids=["no answer", "no answer, and a remark at its line", "it holds", "taken back with a line"],
)
def test_a_gate_does_not_open_for_a_proven_break_that_the_agent_gave_no_answer_to(shop, monkeypatch, tmp_path, row, remarks, code):  # noqa: F811
    """The check had proven that a call no longer fits. The agent said nothing of it, so it stood in a note, and the review ended with 0."""
    shop.write("shop/cart.py", "def total(items, currency):\n    return 1\n")
    shop.commit("a currency")
    leads = json.dumps([{"n": 1, "issue": "", "fits": []} | row] if row else [])
    answer = f'{{"issues": json.loads({json.dumps(remarks)!r}), "leads": json.loads({leads!r}), "withdrawn"'
    _plays_codex(PLAYED.replace('{"issues": [], "withdrawn"', answer).replace("if place in text:", "if False:"), monkeypatch, tmp_path)
    done = _review(shop, "--format", "json", "--fail-on", "high", code=code)
    data, said = (
        json.loads(done.stdout),
        "code-intel's own checks find an error that the agent did not answer, and it counts here: shop/cart.py:1 ",
    )
    assert ([i["path"] for i in data["issues"]], said in done.stderr) == (
        ["shop/cart.py"] if remarks or (row and code) else [],
        row is None,
    ), done.output
    assert any(note.startswith("noticed by the graph, not checked: shop/cart.py:1") for note in data["notes"]) == (row is None), data[
        "notes"
    ]
    ways = (("medium",), ("low",), ("high", "--context"), ("high", "--min-severity", "warning"), ("high", "--max-findings", "5"))
    if row is None:
        again = _review(shop, "--format", "json", "--fail-on", "high", code=1)
        assert "nothing paid" in again.stderr and said in again.stderr
        assert json.loads(again.stdout)["findings"] == data["findings"]
    for way in ways if row is None else ():
        said_so = said in _review(shop, "--fail-on", *way, code=1).stderr
        assert said_so == (not remarks or way != ("low",)), way  # there the remark itself counts, and no line is needed
    for open_ in ((), ("--fail-on", "never")):
        assert said not in _review(shop, *open_).stderr


CUT = '{"issues": [{"path": "shop/cart.py", "line": 3, "what": "It is None.", "severity": "low"}, {"path": "shop/cart.py", "what": "An em'


@pytest.mark.parametrize(
    ("answer", "handed_in", "code", "places", "told"),
    [
        (
            "It is fine.",
            True,
            2,
            ["shop/api.py"],
            "not read to the end: its answer could not be read, and what it had handed in by then is here",
        ),
        ("It is fine.", False, 2, [], "its answer could not be read"),
        (CUT, True, 2, ["shop/api.py", "shop/cart.py"], "not read to the end: its answer is cut off or broken"),
        (None, True, 2, ["shop/api.py"], "these it had by then: the error output has the reason"),
        (None, False, 2, [], "it was ended before it had handed in anything: the error output has the reason"),
    ],
    ids=[
        "nothing can be read",
        "nothing can be read, and nothing was handed in",
        "one point is finished",
        "it was ended",
        "it was ended with nothing handed in",
    ],
)
def test_what_was_handed_in_stands_whatever_the_answer_looks_like(shop, monkeypatch, tmp_path, answer, handed_in, code, places, told):  # noqa: F811
    """The review ended with 0 after one small point, for whoever asks with --fail-on, too: nobody had read the change to its end, and the gate opened."""
    played = PLAYED.replace("answer = json.dumps(", f"answer = {answer!r} or json.dumps(").replace("if place in text:", f"if {handed_in}:")
    said = {"type": "turn.failed", "error": {"message": "You have hit your usage limit."}}
    played = played if answer else played.replace("answer = None or", f"print(json.dumps({said!r}), flush=True)\nsys.exit(1)\nanswer = ")
    _plays_codex(played.replace('"severity": "high"', '"severity": "low"'), monkeypatch, tmp_path)
    done = _review(shop, "--format", "json", "--fail-on", "high", code=code)
    data = json.loads(done.stdout)
    assert sorted(i["path"] for i in data["issues"]) == places and told in done.stdout, done.output
    assert data["verdict"] == "incomplete" and ("Error: incomplete review: not read to the end" in done.stderr) == handed_in, done.output
    assert "NoRun" not in done.output, done.output  # a name of the program says nothing to a user
    assert "usage limit" not in done.stdout and ("says why: You have hit your usage limit." in done.stderr) == (not answer), done.output
    assert not list((shop.path / ".code-intel" / "review-cache").glob("answer-*.json"))
    if answer:
        assert "did not say what" not in done.output and data["stats"]["api_price"]["silent"] == 0, done.output


def _ended(words: str, handed_in: bool, monkeypatch, tmp_path) -> None:
    """codex is played, and the service ends its run with these *words*."""
    said = {"type": "turn.failed", "error": {"message": words}}
    ends = f"print(json.dumps({said!r}), flush=True)\nsys.exit(1)\nanswer = json.dumps("
    _plays_codex(PLAYED.replace("if place in text:", f"if {handed_in}:").replace("answer = json.dumps(", ends), monkeypatch, tmp_path)


@pytest.mark.parametrize("fmt", ["text", "json", "markdown"])
@pytest.mark.parametrize(
    ("way", "handed_in"),
    [((), True), ((), False), (("--quick",), False), (("--plain", "--backend", "codex"), False)],
    ids=["the agent, with one issue handed in", "the agent", "quick", "plain"],
)
def test_a_review_that_a_safety_check_ended_says_that_there_is_none_and_what_to_do(shop, monkeypatch, tmp_path, fmt, way, handed_in):  # noqa: F811
    """The agent's said "No issues found in what was read", the others printed nothing, not even with --format json; and all told the user to rephrase a request that was not theirs."""
    _ended(FLAGGED, handed_in, monkeypatch, tmp_path)
    done = _review(shop, *way, "--format", fmt, code=2)
    data = json.loads(done.stdout) if fmt == "json" else {}
    assert ("This change has no review" in done.stdout) != handed_in and ("1 issue" in done.stdout) == handed_in, done.output
    assert "No issues found" not in done.stdout and "code-intel checks only" not in done.stdout, done.output
    [told] = [line for line in data.get("problems", done.stdout.splitlines()) if "safety check" in line]
    for text in (told, done.stderr):
        assert "OpenAI's safety check ended the run" in text and "says why" not in text, done.output
        assert (
            f'Codex passes on, and the request in it is code-intel\'s question (or your --prompt-file), not your change: "{FLAGGED}"'
            in text
        ), done.output
    assert not data or (data["verdict"], len(data["issues"])) == ("incomplete", handed_in), done.output


def test_a_quick_review_that_ended_for_another_reason_has_no_advice_of_ours(shop, monkeypatch, tmp_path):  # noqa: F811
    _ended("You have hit your usage limit.", False, monkeypatch, tmp_path)
    done = _review(shop, "--quick", code=2)
    assert (
        "This change has no review" in done.stdout
        and "Error: the model review failed (codex has no answer and says why: You" in done.stderr
    )
    assert "second run" not in done.output and "--backend" not in done.output, done.output


@pytest.mark.parametrize("fmt", ["text", "json", "markdown"])
@pytest.mark.parametrize(
    "way",
    [("--quick",), ("--plain", "--backend", "codex"), ("--backend", "claude", "--checker", "none")],
    ids=["quick", "plain", "Claude"],
)
def test_what_a_service_says_of_an_error_stays_out_of_the_report(shop, monkeypatch, tmp_path, fmt, way):  # noqa: F811
    """It can hold a piece of a key or an inner address, and a report is posted: as before, these reviews say it on stderr alone."""
    why = "401 Unauthorized: made-up-key at https://inner.example"

    def refused(_prompt: str, _model: str) -> str:
        raise backend.WasEnded("claude", why)

    _ended(why, False, monkeypatch, tmp_path)
    monkeypatch.setattr(backend, "pick", lambda _name: ("claude", refused))
    done = _review(shop, *way, "--format", fmt, "--out", str(tmp_path / "out.json"), code=2)
    for text in (done.stdout, (tmp_path / "out.json").read_text()):
        assert "This change has no review" in text and "the model gave no answer: the error output has the reason" in text, text
        assert "made-up-key" not in text and "inner.example" not in text, text
    assert why in done.stderr, done.stderr


@pytest.mark.parametrize("way", [("--quick",), ("--backend", "claude", "--checker", "none")], ids=["quick", "Claude"])
def test_an_answer_that_nobody_can_read_is_not_quoted_in_the_report(shop, monkeypatch, tmp_path, way):  # noqa: F811
    """A service can give its error as an answer: the end of it was in the report."""
    why = "Request failed: 401 made-up-key at https://inner.example"
    _plays_codex(PLAYED.replace("answer = json.dumps(", f"answer = {why!r} or json.dumps("), monkeypatch, tmp_path)
    monkeypatch.setattr(backend, "pick", lambda _name: ("claude", lambda _prompt, _model: why))
    done = _review(shop, *way, code=2)
    assert "its answer could not be read, and the error output has more" in done.stdout and "made-up-key" not in done.stdout, done.stdout
    assert "made-up-key" in done.stderr, done.stderr


def test_with_units_a_review_without_an_answer_is_an_error_alone(shop, monkeypatch, tmp_path):  # noqa: F811
    """As before: the note on the units that failed has the service's words, and there was no report for it to stand in."""
    monkeypatch.setattr(unit_pass, "_wait", lambda _s: None)
    _ended("401 Unauthorized: made-up-key at https://inner.example", False, monkeypatch, tmp_path)
    done = _review(shop, "--units", "--backend", "codex", "--out", str(tmp_path / "out.json"), code=2)
    assert not done.stdout and not (tmp_path / "out.json").exists(), done.stdout
    assert "Error: the model review failed (codex has no answer and says why: 401 Unauthorized" in done.stderr


@pytest.mark.parametrize(
    ("config", "whose"),
    [("", "OpenAI's safety check"), ('model_provider = "ours"', "the safety check of the service in your Codex config")],
)
def test_a_safety_check_is_openais_only_where_codex_asks_openai(monkeypatch, tmp_path, config, whose):
    """codex has a sentence of its own for it, and a service of the user's can answer the same: both were called OpenAI's."""
    (tmp_path / "config.toml").write_text(config)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    why = backend.why_there_is_none(backend.WasEnded("codex", "This request has been flagged for possible cybersecurity risk."))
    assert why.startswith(f"{whose} ended the run. ") and why.count("OpenAI") == (not config), why


@pytest.mark.parametrize(
    ("claude", "key", "told"),
    [(True, "", "--backend claude"), (False, "made-up", "--backend api"), (False, "", "A second run can go through. Codex")],
)
def test_claude_is_named_only_where_it_can_be_asked(monkeypatch, tmp_path, claude, key, told):
    """Who has no Claude was sent to it, and the review ended with "needs the claude CLI on PATH"."""
    if claude:
        (tmp_path / "claude").write_text("#!/bin/sh\n")
        (tmp_path / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(backend, "find_spec", lambda _name: True)
    why = backend.why_there_is_none(
        backend.WasEnded("codex", "This request has been flagged for possible cybersecurity risk.")
    )  # codex's own words, where the service has none
    assert told in why and why.count("--backend") == bool(claude or key), why


def test_the_service_s_words_stand_whole_in_every_note(shop, monkeypatch):  # noqa: F811
    """Where the check, the author's text or the fixes end that way the review goes on, and its note was cut off in the middle of them."""

    def stops(_prompt: str, _model: str) -> str:
        raise backend.WasEnded("codex", FLAGGED)

    monkeypatch.setattr(backend, "_claude_here", lambda: "claude")
    report, answer = Report("a", "b", "HEAD~1", "HEAD"), Answer(issues=[Issue("major", "shop/cart.py", 1, "x")])
    leave_out(answer, "An empty cart gives `None` from now on", stops, "m")
    _none, unchecked = verdicts_for(shop.path, report, answer.issues, stops, "m", "", [None])
    check = backend.Checking(("codex", stops, "m"), ("claude", lambda _prompt, _model: "{}", "m"))
    check.complete("is it so?", "m")
    with explain(answer.issues, shop.path, report, stops, "m") as fixes:
        told = [answer.notes[0], unchecked, fixes().missing, check.errors[0]]
    assert not [one for one in told if FLAGGED not in one]
    longest = FLAGGED.ljust(600, ".")
    ended = backend.NoRun(flows._how_it_ended(backend.WasEnded("codex", longest), False), backend.Use("m"))
    assert longest in str(flows.Unread([ended], [], []))


def test_the_whole_way_when_codex_fails(shop, monkeypatch, tmp_path):  # noqa: F811
    """Codex is started once, and what the graph noticed reaches the user without its answer, as a note: nobody checked it."""
    shop.write("shop/cart.py", "def total(items, currency):\n    return 1\n")
    shop.commit("a currency")
    asked = tmp_path / "asked"
    fails = f"import sys\nif 'exec' in sys.argv: open({str(asked)!r}, 'a').write('x'); sys.exit('the service is down')\n{PLAYED}"
    _plays_codex(fails, monkeypatch, tmp_path)
    done = _review(shop, "--format", "json", code=2)
    data = json.loads(done.stdout)
    assert (data["verdict"], data["issues"], asked.read_text()) == ("incomplete", [], "x"), done.output
    assert any(note.startswith("noticed by the graph, not checked: shop/cart.py:") for note in data["notes"]), done.output
    assert [row["path"] for row in data["stats"]["with_graph"]["leads"]] == ["shop/cart.py"], data["stats"]["with_graph"]
