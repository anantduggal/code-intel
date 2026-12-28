"""A review by Codex reads the pull request and searches the code graph for what lies around it.

The command is the real one. Stand-ins answer for codex (where the graph is not there, and the pull request alone is asked about) and for the program that builds
the graph and asks (code_intel/review/one_reader.py), a process as the real one."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.intent.pull_requests import PullRequest
from code_intel.review import around, backend, flows, snapshot, unit_pass
from code_intel.review.accepted import leave_out
from code_intel.review.after import explain
from code_intel.review.backend import CLAUDE_MODEL, CODEX_MODEL, EXEC_ENV, GRAPH_MODEL
from code_intel.review.cli import _KEEPS_THE_AGENT, _asked_for
from code_intel.review.crosscheck import verdicts_for
from code_intel.review.engine import NOT_EXAMINED, review
from code_intel.review.issues import OLDER, Answer, Issue
from code_intel.review.model import EXAMINED, Report
from code_intel.review.pull_request import PushedChange
from code_intel.tests.test_review_issues import FLAGGED
from code_intel.tests.test_review_quick import EMPTY, Codex, codex, shop  # noqa: F401 -- fixtures

LONG = 60  # seconds after which a test gives up; none waits so long when it is green
_ELAPSED = re.compile(r"(?<= · )\d+(?:\.\d+)? ?s(?=\n|$)")
CODEX = ("--backend", "codex")
CHANGED = {"kind": "diff", "text": "return None", "path": "shop/cart.py", "line": 3}
INSIDE = {"path": "shop/cart.py", "line": 4, "what": "The sum is not rounded.", "severity": "medium", "evidence": []}
OUTSIDE = {
    "path": "shop/report.py",
    "line": 9,
    "what": "The monthly report stops at the first empty cart.",
    "severity": "high",
    "how": "total() gives None for an empty cart -> the report adds it to a number -> TypeError.",
    "fix": "Give 0 for an empty cart in total().",
    "evidence": [CHANGED, {"kind": "caller", "text": "sum += total(cart)", "path": "shop/report.py", "line": 9}],
}
SURE = {"path": "shop/cart.py", "line": 3, "what": "`total` gives None now, and 1 caller adds to it", "severity": "low", "source": "graph"}
SURE["evidence"] = [{"kind": "check", "text": "adds 1 to it", "path": "shop/api.py", "line": 5}]
USES = [{"model": "gpt-6.2-sol", "input": 1000, "cached": 0, "output": 10}]
NOTHING = "No issue found in the code checked around this pull request."
STOPPED = "the model gave no answer on the code around this change: it was ended before it had written its answer. codex says why: This was stopped."
UNCHECKED = "The code around this pull request was not checked: "


@pytest.fixture(autouse=True)
def _no_graph_in_the_question() -> None:
    """Here it is there (code_intel/tests/conftest.py)."""


@pytest.fixture
def graph(monkeypatch):
    """What the program with the graph does: say that it asks and print *found*, or run *instead*."""

    def says(found: list[Any] | None = None, instead: list[str] | None = None, **more: Any) -> None:
        said = json.dumps({"issues": found or [], "certain": [], "uses": USES, "seconds": 1, "calls": 2, "left": "", "steps": 2} | more)
        command = instead or [sys.executable, "-c", f"import sys; print('asks the model', file=sys.stderr, flush=True); print({said!r})"]
        monkeypatch.setattr(around, "_command", lambda *_: command)

    return says


def _review(shop, *args: str, code: int = 0, change: str = "HEAD~1..HEAD"):  # noqa: F811
    done = CliRunner().invoke(cli, ["review", change, "--repo", str(shop.path), *CODEX, *args])
    assert done.exit_code == code, done.output + str(done.exception)
    return done


def test_one_question_and_one_list_with_what_breaks_in_the_pull_request_and_outside(shop, codex, graph):  # noqa: F811
    graph([INSIDE, OUTSIDE])
    done = _review(shop)
    assert (
        "2 issues: 1 high, 1 medium, 0 low" in done.stdout
        and "gpt-6.2-sol via codex + code-intel" in done.stdout
        and "one model, asked twice: " in done.stdout
    ), done.stdout
    assert done.stdout.index(OUTSIDE["what"]) < done.stdout.index(INSIDE["what"]) and OUTSIDE["fix"] in done.stdout, done.stdout
    assert (
        codex.asked == []
        and "gpt-6.2-sol reads this change with the code graph, at OpenAI, through your codex; without the graph gpt-6.3-astra reads it."
        in done.stderr
    )
    data = json.loads(_review(shop, "--fail-on", "high", "--format", "json", code=1).stdout)
    assert [c["input"] for c in data["stats"]["model_calls"]] == [1000]


@pytest.mark.parametrize(
    "own", ["", 'openai_base_url = "https://models.example"\n'], ids=["not in its list", "a service of the user's own"]
)
def test_an_account_without_the_cheaper_model_is_reviewed_by_the_one_that_it_has(shop, codex, graph, tmp_path, monkeypatch, own):  # noqa: F811
    codex.models = codex.models if own else ["gpt-6.3-astra"]
    (tmp_path / "config.toml").write_text(own)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    graph([OUTSIDE])
    done = _review(shop)
    assert "gpt-6.3-astra reads this change with the code graph" in done.stderr and "gpt-6.3-astra via codex + code-intel" in done.stdout, (
        done.output
    )
    assert "gpt-6.2-sol" not in done.output and "gpt-6.1-sol via codex" in _review(shop, "--model", "gpt-6.1-sol").stdout


def test_the_help_names_each_option_that_keeps_the_agent():
    review = cli.commands["review"]
    named = (
        " ".join(str(review.help).split())
        .partition("These options keep the agent: ")[2]
        .partition("; and so does any other option at its default.")[0]
    )
    keep = {param.opts[0] for param in review.params if param.name in _KEEPS_THE_AGENT - {"range_spec", "quick"}}
    assert {*re.findall(r"--[a-z-]+", named)} == {*keep, "--fail-on"}, named


@pytest.mark.parametrize(
    "options",
    [
        *(("--min-severity", "error"), ("--max-findings", "1"), ("--flags-last",), ("--rules-off", "broken-call"), ("--context",)),
        *(("--fail-on", "never"), ("--draws", "1"), ("--checker", "none"), ("--backend", "codex", "--model", "gpt-6.2-sol")),
        *(("--reach-tokens", "8000"), ("--no-peers",), ("--reach-order", "nearest"), ("--llm-draws", "1")),  # at their default
    ],
    ids=" ".join,
)
def test_an_option_that_only_cuts_or_prints_keeps_the_agent(shop, codex, graph, options):  # noqa: F811
    """The user got the review without the agent, and nothing said so."""
    graph([OUTSIDE])
    done = _review(shop, *options)
    assert "gpt-6.2-sol reads this change with the code graph" in done.stderr and "as an agent" not in done.stderr, done.stderr
    assert OUTSIDE["what"] in done.stdout and "gpt-6.2-sol via codex + code-intel\n" in done.stdout, done.stdout
    assert ("CONTEXT" in done.stdout.upper().split("SUMMARY")[-1]) == ("--context" in options), done.stdout


def test_an_option_typed_at_its_default_asks_for_nothing():
    """Each of them, as the command itself lists them: a new one, too."""
    review, typed = cli.commands["review"], list[list[str]]()
    for option in review.params:
        default = option.get_default(click.Context(review))
        if getattr(option, "secondary_opts", []):
            typed.append([(option.opts if default else option.secondary_opts)[0]])
        elif isinstance(default, str | int) and not isinstance(default, bool):
            typed.append([option.opts[0], str(default)])
    asked_for = {words[0]: more for words in typed if (more := _asked_for(review.make_context("review", [*words])))}
    assert len(typed) > 10 and ["--reach-sections", ""] in typed and asked_for == {}, asked_for


def test_the_rules_that_are_off_go_to_the_program_with_the_graph(shop, codex, graph):  # noqa: F811
    said = "{'issues': [], 'uses': [], 'seconds': 1, 'calls': 2, 'left': '', 'steps': 1, 'certain': [], 'notes': sys.argv[1:]}"
    graph(
        instead=[sys.executable, "-c", f"import json, sys; print('asks the model', file=sys.stderr, flush=True); print(json.dumps({said}))"]
    )
    data = json.loads(_review(shop, "--rules-off", "broken-call", "--rules-off", "public-api", "--format", "json").stdout)
    assert [note for note in data["notes"] if note.startswith("--")] == ["--rules-off=broken-call", "--rules-off=public-api"], data["notes"]


def test_the_checks_run_where_the_json_is_asked_for_and_nowhere_else(shop, codex, graph, tmp_path):  # noqa: F811
    said = "{'issues': [], 'uses': [], 'seconds': 1, 'calls': 2, 'left': '', 'steps': 1, 'certain': [], 'notes': sys.argv[1:]}"
    graph(
        instead=[sys.executable, "-c", f"import json, sys; print('asks the model', file=sys.stderr, flush=True); print(json.dumps({said}))"]
    )
    for options, run in (
        ((), False),
        (("--format", "markdown"), False),
        (("--format", "json"), True),
        (("--out", str(tmp_path / "it")), True),
    ):
        assert ("--no-checks" in _review(shop, *options).stdout) != run, options


@pytest.mark.parametrize("options", [("--min-severity", "error"), ("--max-findings", "1")], ids=" ".join)
def test_the_list_of_the_checks_is_cut_as_in_every_other_review(shop, codex, graph, tmp_path, options):  # noqa: F811
    shop.write("shop/cart.py", (shop.path / "shop/cart.py").read_text().replace("def total(", "def total(day, "))
    shop.commit("a total has a day")
    rows = {"tests_selected": 0, "not_seen": [], **review(shop.path, "HEAD~1..HEAD").examined()}
    rows["findings"] += [rows["findings"][0] | {"rule": "new-dead-code", "severity": "info"}]
    graph([OUTSIDE], examined=rows)
    _review(shop, *options, "--out", str(tmp_path / "review.json"))
    for data in (json.loads(_review(shop, *options, "--format", "json").stdout), json.loads((tmp_path / "review.json").read_text())):
        assert [found["rule"] for found in data["findings"]] == ["broken-call"] and data["summary"]["verdict"] == "changes-requested", data
        assert [issue["what"] for issue in data["issues"]] == [OUTSIDE["what"]] and data["model"] == "gpt-6.2-sol via codex + code-intel"


@pytest.mark.parametrize(
    "options",
    [("--min-severity", "error"), ("--max-findings", "1"), ("--flags-last",), ("--rules-off", "broken-call"), ("--context",)],
    ids=" ".join,
)
def test_quick_has_no_graph_and_takes_no_option_that_works_on_it(shop, codex, options):  # noqa: F811
    assert "no option that needs the graph" in _review(shop, "--quick", *options, code=2).stderr and not codex.asked


def test_the_graph_that_is_held_to_be_printed_is_not_in_the_question(shop, codex, graph, monkeypatch, tmp_path):  # noqa: F811
    """Where the agent does not come: the list of who depends on the change was another one, and the heading said that the model had the graph."""
    (tmp_path / "python").touch(0o755)
    monkeypatch.setenv(EXEC_ENV, str(tmp_path))
    without, held = _review(shop).stdout, _review(shop, "--context").stdout
    assert codex.asked[0] == codex.asked[1] and "gpt-6.3-astra via codex\n" in without and "gpt-6.3-astra via codex\n" in held, held


NOT_THE_AGENT = ": this is not the review by Codex as an agent that searches the code graph, which goes without "


@pytest.mark.parametrize(
    ("options", "named"),
    [
        (["--reach"], "--reach"),
        (["--draws", "2"], "--draws"),
        (["--fail-on", "major"], "--fail-on"),
        (["--plain"], "--plain"),
        (["--rules", "--checker", "claude"], "--checker and --rules"),
    ],
    ids=["reach", "draws", "fail-on", "plain", "two of them"],
)
def test_an_option_that_takes_the_agent_away_is_named(shop, codex, graph, monkeypatch, options, named):  # noqa: F811
    monkeypatch.setattr("code_intel.review.backend.checking", lambda *_a: None)
    graph([OUTSIDE])
    said = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), *CODEX, *options]).stderr
    assert f"Note: {named}{NOT_THE_AGENT}{'them' if 'and' in named else 'it'}\n" in said, said


def test_no_option_is_named_where_the_agent_would_not_come_without_it_either(shop, codex, graph, monkeypatch, tmp_path):  # noqa: F811
    """A change without code, and a codex that is to run commands."""
    graph([OUTSIDE])
    (tmp_path / "python").touch(0o755)
    with monkeypatch.context() as patch:
        patch.setenv(EXEC_ENV, str(tmp_path))
        assert NOT_THE_AGENT not in _review(shop, "--reach").stderr
    assert NOT_THE_AGENT in _review(shop, "--reach").stderr
    shop.write("notes.txt", "An empty cart has no total.\n")
    shop.commit("notes")
    assert NOT_THE_AGENT not in _review(shop, "--reach").stderr


def test_the_json_has_what_the_checks_found_and_where_nobody_looked_it_says_nothing_of_them(shop, codex, graph):  # noqa: F811
    """It had no finding, no changed symbol and no test to run, and the verdict of a clean change: a script took that for an all-clear."""
    shop.write("shop/cart.py", (shop.path / "shop/cart.py").read_text().replace("def total(", "def total(day, "))
    shop.commit("a total has a day")
    whole = review(shop.path, "HEAD~1..HEAD")
    want = json.loads(json.dumps(whole.to_dict()))
    assert want["summary"]["verdict"] == "changes-requested" and [found["rule"] for found in want["findings"]] == ["broken-call"]
    graph(
        [OUTSIDE], examined={"tests_selected": want["stats"]["tests_selected"], "not_seen": ["one was not looked at"], **whole.examined()}
    )
    said, text = json.loads(_review(shop, "--format", "json").stdout), _review(shop).stdout
    assert {key: said[key] for key in (*EXAMINED, "summary")} == {key: want[key] for key in (*EXAMINED, "summary")}
    assert [issue["what"] for issue in said["issues"]] == [OUTSIDE["what"]] and said["stats"]["tests_selected"] == want["stats"][
        "tests_selected"
    ]
    assert "one was not looked at" in said["notes"] and NOT_EXAMINED not in said["notes"]
    graph([OUTSIDE])  # its checks were not through
    assert _ELAPSED.sub("", _review(shop).stdout) == _ELAPSED.sub("", text)  # who reads the text sees the issues alone
    for options in ((), ("--quick",)):
        said = json.loads(_review(shop, *options, "--format", "json").stdout)
        assert said["summary"] == {"files": 1} and not {*EXAMINED} & said.keys() and NOT_EXAMINED in said["notes"], (options, said["notes"])


def test_who_reads_the_text_sees_nothing_of_what_the_checks_found_beside_the_agent(shop, codex, graph):  # noqa: F811
    """Neither how many of them the JSON leaves out nor what the author's words say otherwise: the text shows none of the findings."""
    shop.write("shop/cart.py", (shop.path / "shop/cart.py").read_text().replace("def total(", "def total(day, "))
    shop.commit("a total has a day")
    rows = {"tests_selected": 0, "not_seen": [], **review(shop.path, "HEAD~1..HEAD").examined()}
    [one] = rows["findings"]
    rows["findings"] = [one | {"line": n, "source": "graph" if n else "description"} for n in range(52)]
    for more, code in (({}, 0), ({"steps": 1, "left": "it broke"}, 0)):
        graph([OUTSIDE], **more, examined=rows)
        text, said = _review(shop, code=code).stdout, json.loads(_review(shop, "--format", "json", code=code).stdout)
        graph([OUTSIDE], **more)
        assert _ELAPSED.sub("", _review(shop, code=code).stdout) == _ELAPSED.sub("", text)
        assert len(said["findings"]) == 50 and "2 lower-ranked finding(s) not shown (--max-findings 50)" in said["notes"], said["notes"]


def test_what_the_checks_found_stays_where_the_model_fails(shop, codex, graph):  # noqa: F811
    shop.write("shop/cart.py", (shop.path / "shop/cart.py").read_text().replace("def total(", "def total(day, "))
    shop.commit("a total has a day")
    rows = {"tests_selected": 0, "not_seen": ["one was not looked at"], **review(shop.path, "HEAD~1..HEAD").examined()}
    said = json.dumps({"certain": [], "notes": [], "examined": rows})
    ends = f"import sys; print('asks the model', file=sys.stderr, flush=True); print({said!r}); raise SystemExit('the service is down')"
    graph(instead=[sys.executable, "-c", ends])
    data = json.loads(_review(shop, "--format", "json", code=2).stdout)
    assert [found["rule"] for found in data["findings"]] == ["broken-call"] and data["changed_symbols"], data
    assert data["summary"]["verdict"] == data["verdict"] == "incomplete" and "one was not looked at" in data["notes"]


PACKAGE, PADDED = (
    '{\n  "version": "1.0"\n}\n',
    '{\n  "version": "1.0",\n  "resolutions": {"left-pad": "0.0.3"},\n  "overrides": {"left-pad": "0.0.3"}\n}\n',
)
TILL = {"go.mod": "module example.com/shop\n\ngo 1.24\n", "till/till.go": "package till\n\nfunc Open() int { return 1 }\n"}
LEAVES = {"till/go.mod": "module example.com/shop/till\n"}


@pytest.mark.parametrize(
    ("before", "change", "words", "rules"),
    [
        ([{"package.json": PACKAGE}], {"package.json": PACKAGE.replace("1.0", "1.1")}, "", []),
        ([{"package.json": PADDED}, {"package.json": PACKAGE}], {"package.json": PADDED}, "", ["readds-fixed-code"]),
        ([TILL, {}], LEAVES, "", ["public-api-break"]),
        ([TILL], LEAVES, "", []),  # without a tag nobody knows what was released, and a note says that
        ([{"rates.yaml": "a: 1\n"}], {"rates.yaml": "a: 2\n"}, "We renamed `add` to `total`. It is covered by test_total.", []),
        ([{"rates.yaml": "a: 1\n"}], {"rates.yaml": "a: 2\n"}, "Adds tests for the rate.", ["description-tests"]),
        ([{}], {".code-intel.toml": '[exclude]\npatterns = ["shop/api.py"]\n'}, "", []),
    ],
    ids=[
        "a version",
        "what a fix took out",
        "a released package leaves",
        "is it released",
        "true words",
        "untrue words",
        "a file leaves the graph",
    ],
)
def test_of_a_change_without_code_the_json_says_what_no_model_says(shop, codex, tmp_path, before, change, words, rules):  # noqa: F811
    """No agent comes for it. A gate reads these fields at each new version, too: they were empty, whatever the checks find."""
    shop.write("tests/test_cart.py", "from shop.cart import total\n\n\ndef test_total():\n    assert total([1]) == 1\n")
    for n, files in enumerate(before):
        if n:
            shop.git("tag", "v1.0.0")
        for path, text in files.items():
            shop.write(path, text)
        shop.write("NEWS.md", f"{n}\n")
        shop.commit("Fix the padding of empty names (#7)" if n else "it begins")
    for path, text in change.items():
        shop.write(path, text)
    shop.commit("it goes on")
    (tmp_path / "said.md").write_text(words)
    more = ("--description", str(tmp_path / "said.md")) if words else ()
    said, want, quick, plain = (
        json.loads(_review(shop, *way, *more, "--format", "json").stdout) for way in ((), ("--no-model",), ("--quick",), ("--plain",))
    )
    assert [found["rule"] for found in want["findings"]] == rules
    assert {key: said[key] for key in (*EXAMINED, "summary")} == {key: want[key] for key in (*EXAMINED, "summary")}
    assert {*want["notes"]} <= {*said["notes"]} and NOT_EXAMINED not in said["notes"] and codex.asked, said["notes"]
    for each in (quick, plain):  # they are without a graph
        assert each["summary"] == {"files": len(change)} and not {*EXAMINED} & each.keys() and NOT_EXAMINED in each["notes"], each["notes"]


@pytest.mark.parametrize(("conf", "bin_"), [("conf", "bin"), ("etc", "tools")], ids=["to a file", "through a folder that is a link"])
def test_a_link_in_the_repository_is_no_file_of_its_own_beside_open_edits(shop, codex, conf, bin_):  # noqa: F811
    """The agent's program reads a copy of the open files. A link was a file there, which no commit has: the settings behind it took the cart out of the
    graph of the open files alone, and the script behind the other was new."""
    shop.write("conf/ci.toml", '[exclude]\npatterns = ["shop/cart.py"]\n')
    shop.write("bin/ship", "#!/usr/bin/env python3\ndef ship():\n    return 1\n")
    (shop.path / "etc").symlink_to("conf")
    (shop.path / "tools").symlink_to("bin")
    (shop.path / ".code-intel.toml").symlink_to(f"{conf}/ci.toml")
    (shop.path / "ship").symlink_to(f"{bin_}/ship")
    shop.commit("two links")
    shop.write("README.md", "A shop.\n")
    said, want = (json.loads(_review(shop, *way, "--format", "json", change="HEAD").stdout) for way in ((), ("--no-model",)))
    assert {key: said[key] for key in (*EXAMINED, "summary")} == {key: want[key] for key in (*EXAMINED, "summary")}
    assert said["findings"] == said["changed_symbols"] == [] and codex.asked


def test_the_files_of_a_folder_that_became_a_link_in_an_open_edit_are_in_the_copy_of_the_agent(shop):  # noqa: F811
    """Git still lists the files that stood in it."""
    shop.write("conf/ship.py", "def ship():\n    return 1\n")
    shop.commit("a script")
    (shop.path / "conf").rename(shop.path / "etc")
    (shop.path / "conf").symlink_to("etc")
    shop.write("README.md", "A shop.\n")
    copy = snapshot.lay_out(shop.path, shop.path.parent / "copy", as_links=True)
    assert (copy / "conf/ship.py").read_text() == (copy / "etc/ship.py").read_text() == "def ship():\n    return 1\n"


def test_a_call_that_breaks_is_named_beside_open_edits_where_the_module_file_stands_behind_a_linked_folder(shop, monkeypatch, tmp_path):  # noqa: F811
    _plays_codex(PLAYED, monkeypatch, tmp_path)
    shop.write("conf/go.mod", "module example.com/shop\n\ngo 1.22\n")
    (shop.path / "etc").symlink_to("conf")
    (shop.path / "go.mod").symlink_to("etc/go.mod")
    cart = "package cart\n\nfunc Total(items []int) int {\n\treturn len(items)\n}\n"
    shop.write("cart/cart.go", cart)
    shop.write(
        "till/till.go", 'package till\n\nimport "example.com/shop/cart"\n\nfunc Pay(items []int) int {\n\treturn cart.Total(items)\n}\n'
    )
    shop.commit("a till in Go")
    shop.write("cart/cart.go", cart.replace("items []int", "items []int, day int"))
    said, want = (json.loads(_review(shop, *way, "--format", "json", change="HEAD").stdout) for way in ((), ("--no-model",)))
    assert [found["rule"] for found in want["findings"]] == ["broken-call"]
    assert {key: said[key] for key in (*EXAMINED, "summary")} == {key: want[key] for key in (*EXAMINED, "summary")}


@pytest.mark.parametrize("options", [("--rules-off", "public-api-break"), ("--min-severity", "error"), ("--context",)], ids=" ".join)
def test_an_option_that_cuts_or_prints_does_the_same_for_a_change_without_code(shop, codex, options):  # noqa: F811
    for n, files in enumerate((TILL, LEAVES)):
        for path, text in files.items():
            shop.write(path, text)
        shop.commit(f"step {n}")
        if not n:
            shop.git("tag", "v1.0.0")
    said, want = (json.loads(_review(shop, *way, *options, "--format", "json").stdout) for way in ((), ("--no-model",)))
    assert {key: said[key] for key in (*EXAMINED, "summary")} == {key: want[key] for key in (*EXAMINED, "summary")}
    assert [found["rule"] for found in said["findings"]] == (["public-api-break"] if options == ("--context",) else []) and codex.asked


def test_the_checks_of_a_change_without_code_begin_beside_the_model_and_for_the_json_alone(shop, codex, graph, tmp_path, monkeypatch):  # noqa: F811
    shop.write("rates.yaml", "a: 1\n")
    shop.commit("a rate")
    began, answer = tmp_path / "began", codex.answer
    says = f"import pathlib, sys, time; pathlib.Path({str(began)!r}).touch(); "

    def when_they_run(prompt: str) -> str:
        assert _until(began.exists), "the model was asked first"
        return answer(prompt)

    monkeypatch.setattr(codex, "answer", when_they_run)
    graph(instead=[sys.executable, "-c", says + "sys.exit('no memory is left')"])
    said = json.loads(_review(shop, "--format", "json").stdout)  # the graph cannot be built: the model's review comes all the same
    assert said["issues"] and said["summary"] == {"files": 1} and not {*EXAMINED} & said.keys(), said
    assert NOT_EXAMINED in said["notes"] and any("no memory is left" in note for note in said["notes"]), said["notes"]
    began.unlink()
    monkeypatch.setattr(codex, "answer", answer)
    assert "INCOMPLETE" not in _review(shop).stdout and not began.exists()  # who reads the text waits for no graph
    graph(instead=[sys.executable, "-c", says + f"time.sleep({LONG})"])

    def fails(prompt: str) -> str:
        assert _until(began.exists)
        raise RuntimeError("the service is down")

    monkeypatch.setattr(codex, "answer", fails)
    since = time.monotonic()
    CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), *CODEX, "--format", "json"])
    assert began.exists() and time.monotonic() - since < LONG / 2  # a review that ends takes them with it


def _until(there, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while not there() and time.monotonic() < end:
        time.sleep(0.01)
    return there()


def test_the_agent_hears_whose_words_are_to_be_checked(shop, codex, graph, tmp_path, monkeypatch):  # noqa: F811
    """Those of a pull request that was found by itself are read with the change and not checked, as in every other review."""
    said = "{'issues': [], 'uses': [], 'seconds': 1, 'calls': 2, 'left': '', 'steps': 1, 'certain': [], 'notes': sys.argv[1:]}"
    graph(
        instead=[sys.executable, "-c", f"import json, sys; print('asks the model', file=sys.stderr, flush=True); print(json.dumps({said}))"]
    )
    (tmp_path / "said.md").write_text("Nothing breaks.\n")
    for more, source in (((), []), (("--description", str(tmp_path / "said.md")), [f"--source={tmp_path / 'said.md'}"])):
        notes = json.loads(_review(shop, *more, "--format", "json").stdout)["notes"]
        assert [note for note in notes if note.startswith("--source")] == source, notes


def test_the_help_names_the_models_that_read_a_change_and_the_report_that_comes_out(shop, codex, graph):  # noqa: F811
    helps = {option.name: getattr(option, "help", "") for option in cli.commands["review"].params}
    assert all(model in helps["review_model"] for model in (CLAUDE_MODEL, GRAPH_MODEL, CODEX_MODEL)), helps["review_model"]
    graph([OUTSIDE])
    assert json.loads(_review(shop, "--format", "json").stdout)["schema"] in helps["fmt"], helps["fmt"]


def test_an_older_issue_stands_where_its_severity_puts_it_says_so_and_closes_no_gate(shop, codex, graph):  # noqa: F811
    """It stood behind all others and in a list of its own, also where it was the worst of the review."""
    graph([INSIDE, OUTSIDE | {"why": OLDER}])
    data = json.loads(_review(shop, "--format", "json", "--fail-on", "high").stdout)
    assert [(i["what"], i.get("older", False)) for i in data["issues"]] == [(OUTSIDE["what"], True), (INSIDE["what"], False)]
    said, body = _review(shop).stdout, _review(shop, "--format", "markdown").stdout
    assert said.index("2 issues: 1 high, 1 medium, 0 low") < said.index(OUTSIDE["what"]) < said.index(OLDER) < said.index(INSIDE["what"]), (
        said
    )
    assert body.index(OUTSIDE["what"]) < body.index(OLDER) and '<!-- code-intel-review: {"high":0,"medium":1,"low":0} -->' in body, body
    # the table stands on top, far from the words that say so
    assert "| 1 | high, there before | `" in body and "| 2 | medium | `" in body, body


@pytest.mark.parametrize("way", ["a comment", "the text of the pull request", "a text that is given"])
def test_what_the_change_says_itself_opens_no_gate_and_is_listed_with_and_without_one(shop, codex, graph, monkeypatch, tmp_path, way):  # noqa: F811
    """Else whoever opens a pull request could also open the gate that it has to pass. The text that `--description` names comes from who sets the gate."""
    pushed = PushedChange(
        shop.git("rev-parse", "HEAD~1"), shop.head(), "pull request #7", PullRequest(7, "Totals", "It is meant.", shop.head())
    )
    monkeypatch.setattr("code_intel.review.pull_request.pull_request", lambda *_a: pushed)
    (tmp_path / "pr.md").write_text("It is meant.\n")
    at = "shop/cart.py:2" if way == "a comment" else "description"
    graph(
        [], dropped=[INSIDE | {"by": "the author", "at": at, "why": "It is meant."}, INSIDE | {"by": "code-intel", "at": "shop/api.py:1"}]
    )
    change = ["HEAD~1..HEAD", "--description", str(tmp_path / "pr.md")] if way == "a text that is given" else ["--pr", "7"]

    def ends(*gate: str) -> tuple[int, str]:
        done = CliRunner().invoke(cli, ["review", *change, "--repo", str(shop.path), *CODEX, *gate])
        assert "No issues left; 1 left out, which the author names and accepts" in done.stdout, done.output
        assert done.stdout.count(INSIDE["what"]) == 1 and "\u201cIt is meant.\u201d" in done.stdout, done.output
        return done.exit_code, done.stderr

    shut = way != "a text that is given"
    code, said = ends("--fail-on", "medium")
    assert (code, "shop/cart.py:4 (by " in said and "still counts here" in said) == (int(shut), shut), said
    for gate in ((), ("--fail-on", "high")):
        code, said = ends(*gate)
        assert (code, "still counts" in said) == (0, False), said


def test_a_change_that_is_too_large_is_reviewed_and_opens_no_gate(shop, codex, graph):  # noqa: F811
    large = "3,600 changed lines, more than one review can judge well: split it. Not read by the model: shop/late.py (600 changed lines)"
    graph([OUTSIDE], first=[large])
    assert f"INCOMPLETE REVIEW: {large}" in _review(shop).stdout
    assert "does not pass" not in _review(shop, "--fail-on", "high", code=1).stderr  # it is shut by what was found
    graph([INSIDE], first=[large])
    assert "`[review] most_lines` in .code-intel.toml" in _review(shop, "--fail-on", "high", code=2).stderr


def test_what_the_graph_is_certain_of_stands_there_whatever_the_model_says(shop, codex, graph):  # noqa: F811
    graph([], certain=[SURE])
    assert "1 issue: 0 high, 0 medium, 1 low" in (said := _review(shop).stdout) and SURE["what"] in said, said
    both = OUTSIDE | {"path": "shop/api.py", "line": 5, "what": "checkout() fails for an empty cart."}
    graph([both, OUTSIDE], certain=[SURE])  # the model names the same failure where it is seen, with a worse grade; and another one
    data = json.loads(_review(shop, "--format", "json").stdout)
    assert [(i["path"], i["severity"], len(i.get("also", []))) for i in data["issues"]] == [
        ("shop/api.py", "high", 1),
        ("shop/report.py", "high", 0),
    ]


@pytest.mark.parametrize(
    "instead, why",
    [
        ([sys.executable, "-c", "raise SystemExit('no room on the disk')"], "no room on the disk"),
        (["/no/such/program"], "No such file"),
        ([sys.executable, "-c", f"import time; time.sleep({LONG})"], "the code graph was not ready after 0.2 seconds"),
    ],
    ids=["it fails", "it cannot start", "it takes too long"],
)
def test_without_the_graph_the_pull_request_alone_is_asked_and_that_is_said(shop, codex, graph, monkeypatch, instead, why):  # noqa: F811
    graph(instead=instead)
    monkeypatch.setattr(around, "GRAPH_SECONDS", 0.2 if "not ready" in why else LONG)
    monkeypatch.setattr(around, "GRACE", 0.1)
    said = _review(shop).stdout
    assert EMPTY["what"] in said and "gpt-6.3-astra via codex" in said and len(codex.asked) == 1, said
    assert said.count(UNCHECKED) == 1 and why in said and NOTHING not in said, said


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_a_model_that_was_asked_is_not_asked_again_and_what_nobody_checked_is_a_note(shop, codex, graph, fmt):  # noqa: F811
    asks = "import sys; print('asks the model', file=sys.stderr, flush=True)"
    noticed = f"noticed by the graph, not checked: shop/cart.py:3 {SURE['what']}"
    for ends in (
        f"print({json.dumps({'certain': [], 'notes': [noticed]})!r}); raise SystemExit('the service is down')",
        "print('no answer')",
    ):
        graph(instead=[sys.executable, "-c", f"{asks}; {ends}"])
        done = _review(shop, "--format", fmt, code=2)
        assert "the model review failed" in done.stderr and codex.asked == [] and "the model gave no answer" in done.stdout, done.output
        assert (noticed in done.stdout) == ("SystemExit" in ends) and NOTHING not in done.stdout and "ISSUES" not in done.stdout, (
            done.output
        )
        assert fmt == "text" or ((data := json.loads(done.stdout))["verdict"], data["issues"]) == ("incomplete", []), done.output


def test_a_model_that_is_asked_while_the_wait_ends_is_not_asked_again(shop, codex, graph, monkeypatch):  # noqa: F811
    """It says so after the last look, while it is being ended."""
    graph(instead=[sys.executable, "-c", "import sys; sys.stdin.read(); print('asks the model', file=sys.stderr); sys.exit(143)"])
    monkeypatch.setattr(around, "GRAPH_SECONDS", 0.2)
    done = _review(shop, code=2)
    assert codex.asked == [] and "the model gave no answer: it ended with 143" in done.stdout, done.output


@pytest.mark.parametrize("fmt", ["text", "markdown", "json"])
def test_why_a_call_failed_is_for_the_error_output_also_when_the_search_dies_after_it(shop, codex, graph, fmt):  # noqa: F811
    """The last line of a program that died was taken for the reason, and this one is the service's."""
    failed = f"{backend.NO_ANSWER}401 Unauthorized: sk-made-up"
    says = (
        f"import os, sys; print('asks the model', file=sys.stderr); print({failed!r}, file=sys.stderr, flush=True); os.kill(os.getpid(), 9)"
    )
    graph(instead=[sys.executable, "-c", says])
    done = _review(shop, "--format", fmt, code=2)
    assert "the model gave no answer: it ended with -9" in done.stdout and "sk-made-up" not in done.stdout, done.output
    assert done.stderr.count(failed) == 1, done.output


def test_what_is_for_the_error_output_goes_nowhere_when_there_is_none(monkeypatch, capsys):
    """Python prints to the standard output then, where the report goes: its JSON could not be read any more."""
    monkeypatch.setattr(sys, "stderr", None)
    assert backend.apart(RuntimeError("401 Unauthorized: sk-made-up")) == "the error output has the reason"
    assert capsys.readouterr().out == ""


def test_why_there_was_no_graph_is_said_also_when_the_other_way_fails(shop, codex, graph, monkeypatch):  # noqa: F811
    graph(instead=["/no/such/program"])
    monkeypatch.setattr("code_intel.review.cli._answer", lambda *_a, **_k: sys.exit(2))
    assert UNCHECKED in _review(shop, code=2).stderr


def test_a_limit_leaves_out_the_least_of_the_model_s_and_says_so(shop, codex, graph):  # noqa: F811
    graph([INSIDE, OUTSIDE], certain=[SURE])
    done = _review(shop, "--max-issues", "1", "--model", "gpt-mine")
    assert OUTSIDE["what"] in done.stdout and SURE["what"] in done.stdout and INSIDE["what"] not in done.stdout, done.stdout
    assert "--max-issues 1: 1 more of the model's is not shown" in done.stdout, done.stdout
    assert "gpt-mine reads this change with the code graph, at OpenAI, through your codex." in done.stderr, done.stderr


def test_what_the_graph_is_certain_of_and_an_older_issue_at_its_place_are_two(shop, codex, graph):  # noqa: F811
    """A gate counts what is new: as one they would count as neither."""
    for older, many in (({}, 1), ({"why": OLDER}, 2)):
        graph([SURE | {"what": "It fails here.", "severity": "medium"} | older], certain=[SURE])
        assert len(json.loads(_review(shop, "--format", "json").stdout)["issues"]) == many


def test_an_older_issue_takes_no_place_from_a_new_one(shop, codex, graph):  # noqa: F811
    """A severe one would push the new one out of a list that is cut, and with it open the gate."""
    graph([OUTSIDE | {"why": OLDER}, INSIDE | {"severity": "low"}])
    data = json.loads(_review(shop, "--max-issues", "1", "--fail-on", "low", "--format", "json", code=1).stdout)
    assert [i["what"] for i in data["issues"]] == [INSIDE["what"]] and data["pre_existing"] == []


def test_an_answer_that_is_there_stands_when_the_program_breaks_off_while_it_ends(shop, codex, graph):  # noqa: F811
    """It was read and paid for: nobody asks again, and the review does not say that there was no answer."""
    said = json.dumps({"issues": [INSIDE], "certain": [], "uses": USES, "calls": 2, "looked": 1})
    asks = f"import sys; print({around.ASKS!r}, file=sys.stderr, flush=True)"
    graph(instead=[sys.executable, "-c", f"{asks}; print({said!r}, flush=True); sys.exit('no memory is left')"])
    data = json.loads(_review(shop, "--format", "json").stdout)
    assert [i["what"] for i in data["issues"]] == [INSIDE["what"]] and codex.asked == [] and data["verdict"] != "incomplete", data


def test_a_graph_that_is_there_in_time_is_waited_for(shop, codex, graph, monkeypatch):  # noqa: F811
    monkeypatch.setattr(around, "GRAPH_SECONDS", 1)
    said = json.dumps({"issues": [OUTSIDE], "certain": [], "uses": USES, "looked": 3})
    asks = f"import sys, time; print('{around.THERE}\\n{around.ASKS}', file=sys.stderr, flush=True)"
    graph(instead=[sys.executable, "-c", f"{asks}; time.sleep(1.5); print({said!r})"])
    data = json.loads(_review(shop, "--format", "json").stdout)
    assert [i["what"] for i in data["issues"]] == [OUTSIDE["what"]] and data["notes"] == [NOT_EXAMINED] and codex.asked == [], data


def test_who_waits_for_the_graph_is_told_once(shop, codex, graph, monkeypatch):  # noqa: F811
    graph()
    assert "building the code graph" not in _review(shop).output
    said = json.dumps({"issues": [INSIDE], "certain": [], "uses": USES, "looked": 0})
    asks = f"import sys, time; print('{around.ASKS}', file=sys.stderr, flush=True)"
    graph(instead=[sys.executable, "-c", f"{asks}; time.sleep(1); print({said!r})"])
    monkeypatch.setattr(around, "_QUIET", 0)
    done = _review(shop)
    assert done.stderr.count("building the code graph of both sides, kept for the next time") == 1, done.output
    assert "kept for" not in _review(shop, "--no-cache").output


def test_nobody_waits_for_a_graph_where_no_file_of_the_change_can_be_read(shop, codex, graph):  # noqa: F811
    """One generated file: the review said nothing for a minute and a half, until a graph was there that nobody asked."""
    note = "Not read, or not to the end: shop/client.py (marked as generated)"
    first = {"issues": [], "certain": [], "uses": [], "looked": 0, "open": [], "notes": [note], "steps": 0}
    graph(instead=[sys.executable, "-c", f"import time; print({json.dumps(first)!r}, flush=True); time.sleep({LONG})"])
    began = time.monotonic()
    data = json.loads(_review(shop, "--format", "json").stdout)
    assert time.monotonic() - began < LONG / 2 and codex.asked == [] and data["verdict"] == "not-reviewed", data
    assert data["notes"] == [note, UNCHECKED + "nobody was asked", NOT_EXAMINED], data["notes"]
    failed = f"import sys; print({json.dumps(first | {'steps': 1, 'left': 'it broke'})!r}, flush=True); sys.exit('it broke')"
    half = """import sys; sys.stdout.write('{"issues": [{"pa'); sys.exit('it broke')"""
    for broken in (failed, half):  # it says something, too, and that is no review
        graph(instead=[sys.executable, "-c", broken])
        codex.asked.clear()
        data = json.loads(_review(shop, "--format", "json").stdout)
        assert codex.asked and data["issues"] and UNCHECKED + "it broke" in data["notes"], data


def test_the_list_that_a_note_names_is_in_the_json(shop, codex, graph):  # noqa: F811
    """Of what the program noticed and nobody checked ten are named, and the note about the others led to nothing."""
    leads = [flows.Lead(f"total does not fit `pay_{n}`", [("shop/pay.py", n)]) for n in range(1, 13)]
    rows = flows._checked(None, leads, None)
    rows[0]["side"] = "LEFT"  # it stands on a line that the change deletes
    notes = flows._apart([], rows, None, "")
    more, _, where = notes[-1].partition(" more (--format json: ")
    assert len(notes) == 11 and more == "noticed by the graph, not checked: 2", notes
    asks = "import sys; print('asks the model', file=sys.stderr, flush=True)"
    fails = f"{asks}; print({json.dumps({'leads': rows, 'notes': notes})!r}); sys.exit('the service is down')"
    for code in (0, 2):  # also where the model gave no answer
        graph([INSIDE], looked=3, leads=rows, notes=notes, instead=[sys.executable, "-c", fails] if code else None)
        found = json.loads(_review(shop, "--format", "json", code=code).stdout)
        assert notes[-1] in found["notes"] and bool(found["issues"]) == (code == 0), found
        for key in where.removesuffix(")").split("."):
            found = found[key]
        assert [(row["path"], row["line"], row["side"], row["what"], row["holds"]) for row in found] == [
            ("shop/pay.py", n, "LEFT" if n == 1 else "", leads[n - 1].what, None) for n in range(1, 13)
        ]


def test_in_how_many_parts_a_long_change_is_read_is_said_before_the_answer(shop, codex, graph):  # noqa: F811
    parts = "this change is long: gpt-6.3-astra reads it in 2 parts, each asked by itself"
    said = json.dumps({"issues": [INSIDE], "certain": [], "uses": USES, "looked": 3, "steps": 2})
    script = f"import sys; print({around.TELLS + parts!r}, file=sys.stderr); print({around.ASKS!r}, file=sys.stderr, flush=True); print({said!r})"
    graph(instead=[sys.executable, "-c", script])
    done = _review(shop)
    assert f"Note: {parts}\n" in done.stderr and "one model, asked twice" in done.stdout, done.output
    for steps, often in ((1, "once"), (3, "3 times")):
        graph([INSIDE], looked=3, steps=steps)
        assert f"one model, asked {often}: " in _review(shop).stdout


def test_what_was_done_around_the_change_is_said_where_nothing_was_found_there(shop, codex, graph):  # noqa: F811
    """And no more than that: which places were not looked at is in the JSON."""
    app, late = "who relies on app.yaml is not in the graph", "its time was over"
    for found, more, said in (
        ([], {"open": [app]}, [NOTHING]),
        ([INSIDE], {}, [NOTHING]),
        ([INSIDE | {"path": "", "line": None}], {}, [NOTHING]),  # a point without a file is none around the change
        ([OUTSIDE], {"looked": 3}, []),
        ([INSIDE | {"also": ["It shows here. (shop/report.py:8)"]}], {"looked": 3}, []),
        ([], {"looked": 3, "certain": [OUTSIDE]}, []),
        ([], {"calls": 0, "open": [app]}, [UNCHECKED + app]),
        ([], {"calls": 0, "open": []}, [UNCHECKED + "the model asked the code graph nothing"]),
        ([], {"left": late}, [f"The review was cut short, so there can be more: {late}", NOTHING]),
        ([None], {"certain": [None]}, ["2 of the issues could not be read, so there are more", NOTHING]),
    ):
        graph(found, **more)
        data = json.loads(_review(shop, "--format", "json").stdout)
        assert data["notes"] == [*said, NOT_EXAMINED] and data["stats"]["with_graph"]["open"] == more.get("open"), (more, data["notes"])


@pytest.mark.parametrize(
    ("found", "more", "code", "verdict"),
    [
        ([INSIDE], {"notes": ["Not read, or not to the end: package-lock.json (a lock file)"]}, 0, "changes-requested"),
        ([], {"notes": ["Not read, or not to the end: shop/client.py (marked as generated)"], "uses": []}, 0, "not-reviewed"),
        ([INSIDE], {"problems": ["not read: shop/w5.py (the model could not answer for this part: its time was over)"]}, 2, "incomplete"),
        ([INSIDE], {"problems": [STOPPED], "notes": ["noticed by the graph, not checked: shop/api.py:5 adds 1 to it"]}, 2, "incomplete"),
    ],
    ids=["a file beside others", "the only file", "a part without an answer", "a step that was ended"],
)
def test_what_nobody_read_is_named_and_what_was_found_beside_it_stands(shop, codex, graph, found, more, code, verdict):  # noqa: F811
    """A lock file without room was named in the JSON alone, a large generated file ended the review with 2, and so did a part without an answer, which
    took what was found in the others with it."""
    graph(found, looked=3, **more)
    out = _review(shop, code=code).stdout
    assert all(line in out for line in (*more.get("notes", []), *more.get("problems", []), *(issue["what"] for issue in found))), out
    assert json.loads(_review(shop, "--format", "json", code=code).stdout)["verdict"] == verdict


def test_quick_a_model_that_runs_commands_and_a_change_without_code_ask_as_before(shop, codex, graph, monkeypatch, tmp_path):  # noqa: F811
    graph(instead=[sys.executable, "-c", "import sys; assert '--checks-only' in sys.argv; print('{}')"])
    with monkeypatch.context() as none:
        none.setattr(around, "_command", lambda *_: pytest.fail("a graph was built"))
        _review(shop, "--quick", "--format", "json")
    (tmp_path / "python").touch(0o755)
    with monkeypatch.context() as told:
        told.setenv(EXEC_ENV, str(tmp_path))  # a model that is to run commands
        _review(shop)
    shop.write("README.md", "A shop.\n")
    shop.commit("what it is")
    assert "code graph" not in _review(shop).output
    (tmp_path / "pr.md").write_text("The monthly report stops at the first empty cart from now on, which the shop wants.\n")
    codex.accepts = {EMPTY["what"]: "The monthly report stops at the first empty cart from now on"}
    data = json.loads(_review(shop, "--description", str(tmp_path / "pr.md"), "--format", "json").stdout)
    assert [row["what"] for row in data["accepted"]] == [EMPTY["what"]]


@pytest.mark.parametrize("with_graph", [True, False], ids=["with the graph", "without"])
def test_what_the_author_accepts_is_named_with_the_graph_and_left_out_without(shop, codex, graph, tmp_path, with_graph):  # noqa: F811
    text = tmp_path / "pr.md"
    text.write_text("The monthly report stops at the first empty cart from now on, which the shop wants.\n")
    codex.accepts = dict.fromkeys((OUTSIDE["what"], EMPTY["what"]), "The monthly report stops at the first empty cart from now on")
    graph([OUTSIDE], instead=None if with_graph else ["/no/such/program"])
    done = _review(shop, "--description", str(text), "--format", "json")
    data = json.loads(done.stdout)
    left_out = [row["what"] for row in data["accepted"]]
    if with_graph:
        assert OUTSIDE["what"] in [i["what"] for i in data["issues"]] and left_out == [] and codex.asked == [], done.output
    else:  # the review as it is without a graph, whole
        assert left_out == [EMPTY["what"]] and EMPTY["what"] not in [i["what"] for i in data["issues"]], done.output


@pytest.mark.parametrize("why", ["the graph cannot be asked", "it is asked for by its number", "no code is changed", ""])
def test_the_open_pull_request_is_looked_up_once_by_each_review(shop, codex, graph, monkeypatch, why):  # noqa: F811
    """With the graph its text is read with the change. Where the graph cannot be asked, the review without it takes the text that was found."""
    accepts, looked = "An empty cart has no total from now on", []

    class Looks:
        def __init__(self, repo: Path) -> None:
            looked.append(repo)

        def __call__(self) -> PullRequest:
            return PullRequest(42, "Easier totals", accepts, shop.head())

        def end(self) -> None: ...

    monkeypatch.setattr("code_intel.intent.pull_requests.OpenPullRequest", Looks)
    pushed = PushedChange(shop.git("rev-parse", "HEAD~1"), shop.head(), "pull request #7", PullRequest(7, "Totals", accepts, shop.head()))
    monkeypatch.setattr("code_intel.review.pull_request.pull_request", lambda *_a: pushed)
    codex.accepts = {EMPTY["what"]: accepts}
    graph([OUTSIDE], instead=["/no/such/program"] if why else None)
    if why == "no code is changed":
        shop.write("notes.txt", "Nobody pays for an empty cart.\n")
        shop.commit("a note")
        codex.finds = [[EMPTY | {"path": "notes.txt", "line": 1}]]
    change = ["--pr", "7"] if "number" in why else ["HEAD~1..HEAD"]
    done = CliRunner().invoke(cli, ["review", *change, "--repo", str(shop.path), *CODEX, "--format", "json"])
    data = json.loads(done.stdout)
    assert (data["pull_request"], len(looked)) == ((7, 0) if "number" in why else (42, 1)), done.output
    assert [row["what"] for row in data["accepted"]] == ([EMPTY["what"]] if why else []), done.output


@pytest.mark.parametrize("which", ["the one under review", "another commit", "left alone", "by its number"])
def test_the_review_with_the_graph_gets_the_text_of_the_pull_request_that_it_is_about(shop, codex, graph, monkeypatch, which):  # noqa: F811
    """Nobody has to give it. What the text says is meant still counts for a gate: whoever stands before it wrote that."""
    wanted, given = "The monthly report stops at the first empty cart from now on.", list[str]()
    head = shop.git("rev-parse", "HEAD~1") if which == "another commit" else shop.head()
    pull = PullRequest(42, "Easier totals", wanted, head)
    looks = type("Looks", (), {"__init__": lambda *_: None, "__call__": lambda _: pull, "end": lambda _: None})
    monkeypatch.setattr("code_intel.intent.pull_requests.OpenPullRequest", looks)
    pushed = PushedChange(shop.git("rev-parse", "HEAD~1"), shop.head(), "pull request #42", pull)
    monkeypatch.setattr("code_intel.review.pull_request.pull_request", lambda *_a: pushed)
    graph([INSIDE], dropped=[OUTSIDE | {"by": "the author", "at": "description", "why": wanted}])
    command = around._command
    monkeypatch.setattr(around, "_command", lambda *args: given.append(args[-1].read_text()) or command(*args))
    change = ["--pr", "42"] if which == "by its number" else ["HEAD~1..HEAD"]
    more = ["--no-description"] if which == "left alone" else []
    done = CliRunner().invoke(cli, ["review", *change, "--repo", str(shop.path), *CODEX, *more, "--fail-on", "high", "--format", "json"])
    is_read = which in ("the one under review", "by its number")
    assert (given, json.loads(done.stdout)["pull_request"]) == (([pull.text], 42) if is_read else ([""], None)), done.output
    assert ("reads the text of #42, too" in done.stderr) == (which == "the one under review")
    assert done.exit_code == 1 and "is left out, since the change itself says that it is meant, and still counts here" in done.stderr


WANTED = OUTSIDE | {"severity": "medium", "by": "the author", "at": "shop/cart.py:1", "why": "An empty cart has no total from now on."}


@pytest.mark.parametrize("fmt", ["text", "markdown", "json"])
def test_what_the_change_itself_calls_meant_is_listed_with_the_words_of_the_author(shop, codex, graph, fmt):  # noqa: F811
    """Whoever ran the review without --fail-on heard nothing of it, not even that something was left out: an author who called a fault wanted took it from the list."""
    taken_back = OUTSIDE | {"what": "The agent took this back.", "by": "the model", "at": "shop/cart.py:4", "why": "It is rounded there."}
    old_line = WANTED | {
        "path": "shop/cart.py",
        "line": 2,
        "side": "LEFT",
        "what": "The old total is gone.",
        "severity": "low",
        "at": "description",
    }
    graph([], dropped=[WANTED, taken_back, old_line])
    done = _review(shop, "--format", fmt)
    said, words = done.stdout, WANTED["why"]
    assert "No issues left; 2 left out, which the author names and accepts" in said and "took this back" not in said, said
    assert NOTHING not in said, said  # one of them stands in the code around the change
    if fmt == "json":
        rows = [(a["path"], a["line"], a["severity"], a["what"], a["words"], a["at"], a["why"]) for a in json.loads(said)["accepted"]]
        assert rows == [
            ("shop/report.py", 9, "medium", WANTED["what"], words, "shop/cart.py:1", ""),
            ("shop/cart.py", 2, "low", "The old total is gone.", words, "description", ""),
        ]
        return
    left_out = said[said.index("LEFT OUT" if fmt == "text" else "**Left out**") :]
    tick = "" if fmt == "text" else "`"
    for grade, place, author in (("MEDIUM", "shop/report.py:9", f" ({tick}shop/cart.py:1{tick})"), ("LOW", "shop/cart.py:2 (before)", "")):
        [row] = [line for line in left_out.splitlines() if f"{grade} {tick}{place}{tick}" in line]
        assert f"The author{author}: \u201c{words}\u201d" in row, left_out


@pytest.mark.parametrize(
    ("rows", "code"), [([WANTED | {"at": "description"}], 0), ([WANTED | {"at": "description"}, WANTED | {"line": 12}], 1)]
)
def test_what_a_text_that_you_give_accepts_is_listed_and_counts_at_no_gate(shop, codex, graph, tmp_path, rows, code):  # noqa: F811
    """It was thrown away unseen. What the change says itself still counts, whatever text is given."""
    given = tmp_path / "said.md"
    given.write_text(WANTED["why"])
    graph([], dropped=rows)
    done = _review(shop, "--format", "json", "--description", str(given), "--fail-on", "medium", code=code)
    assert [(a["line"], a["at"]) for a in json.loads(done.stdout)["accepted"]] == [(row["line"], row["at"]) for row in rows], done.output
    assert "shop/report.py:9 " not in done.stderr and ("shop/report.py:12 (by shop/cart.py:1) is left out" in done.stderr) == bool(code), (
        done.stderr
    )


def test_what_is_left_out_is_listed_where_another_issue_shuts_the_gate(shop, codex, graph):  # noqa: F811
    """The line on stderr names it only where nothing else ends the gate, so it stood nowhere."""
    graph([INSIDE], dropped=[WANTED])
    done = _review(shop, "--fail-on", "medium", code=1)
    assert "is left out" not in done.stderr and "1 issue: 0 high, 1 medium, 0 low; 1 left out" in done.stdout, done.output
    assert WANTED["what"] in done.stdout[done.stdout.index("LEFT OUT") :], done.output


def test_an_issue_that_cannot_be_read_takes_no_other_with_it(shop, codex, graph):  # noqa: F811
    odd = [OUTSIDE | {"severity": "critical", "line": 30}, None, {"path": "shop/x.py"}, OUTSIDE | {"what": 5}, OUTSIDE | {"how": ["a"]}]
    near = OUTSIDE | {
        "path": "shop/cart.py",
        "line": "3",
        "also": None,
        "what": "It stops there.",
    }  # a number as text, compared with SURE's
    nowhere = {"path": "", "line": None, "what": "It has no place.", "severity": "high"}
    graph([*odd, near, nowhere, OUTSIDE | {"evidence": None, "line": None}], certain=[SURE])
    out = _review(shop).stdout
    assert "NOT GRADED shop/report.py:30" in out and "It stops there." in out and "It has no place." in out and "4 issues" in out, out
    assert "4 of the issues could not be read, so there are more" in out, out


def test_a_program_that_still_says_something_is_waited_for(monkeypatch, tmp_path):
    """By a clock that goes on by two thirds of the time it may be silent with each step it says: three steps are twice that time. It says one
    step at each look at the clock, which waits for it: so none is missed, and none comes between the look and what is made of it."""
    program = """
import pathlib, sys, time
def at_look(n):
    while not pathlib.Path(sys.argv[1], f"look {n}").exists():
        time.sleep(0.01)
for n in range(1, 4):
    at_look(n)
    print(sys.argv[2], file=sys.stderr, flush=True)
    pathlib.Path(sys.argv[1], f"said {n}").touch()
at_look(7)  # three looks with nothing new: it is waited for all the same
print("all")
"""
    command = [sys.executable, "-c", program, str(tmp_path), around.THERE]  # so the time for the graph, by the real clock, has no say
    second, looks = around.Around(command, "a model"), count()

    def clock() -> float:
        look = next(looks)  # the first one is before the program is waited for
        (tmp_path / f"look {look}").touch()
        while look in (1, 2, 3) and not (tmp_path / f"said {look}").exists():
            assert second._watch.is_alive()  # one that broke off says no more
            time.sleep(0.01)
        return min(look, 3) * around.SILENT * 2 / 3

    monkeypatch.setattr(around, "time", SimpleNamespace(monotonic=clock))
    second._wait()
    waited = not second._watch.is_alive()
    second.end()
    assert waited and second._said == [b"all\n"]


def test_ctrl_c_ends_the_program_too(shop, codex, graph, monkeypatch, tmp_path):  # noqa: F811
    pid = tmp_path / "pid"
    graph(instead=["/bin/sh", "-c", f"echo $$ > {shlex.quote(str(pid))}; exec cat > /dev/null"])

    def stopped(*_: object) -> None:
        assert os.getpgid(int(_is_there(pid))) != os.getpgid(0)  # a Ctrl-C in the terminal reaches the review alone, which ends the other
        raise KeyboardInterrupt

    monkeypatch.setattr(around.Around, "until_it_asks", stopped)
    _review(shop, code=1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def _is_there(file: Path) -> str:
    while not (file.exists() and file.read_text().strip()):
        time.sleep(0.01)
    return file.read_text()


#: Plays codex: it looks up in the graph who calls the changed function, and hands in one of them.
PLAYED = r"""
import json, os, subprocess, sys, tomllib

if sys.argv[1:] == ["--version"]:
    print("codex played")
    sys.exit()

if sys.argv[1:3] == ["features", "list"]:
    print("shell_tool  stable  false\nview_image  stable  false")
    sys.exit()
question, out = sys.stdin.read(), sys.argv[sys.argv.index("-o") + 1]
given = [value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c" and value.startswith("mcp_servers.")]
if given:
    [server] = tomllib.loads("\n".join(given))["mcp_servers"].values()
    tools = subprocess.Popen([server["command"], *server["args"]], env=os.environ | server["env"], stdin=-1, stdout=-1, text=True)

    def ask(method, number=None, **params):
        said = {"jsonrpc": "2.0", "method": method, "params": params} | ({"id": number} if number else {})
        print(json.dumps(said), file=tools.stdin, flush=True)
        return json.loads(tools.stdout.readline())["result"] if number else None

    ask("initialize", 1, protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "codex", "version": "0"})
    ask("notifications/initialized")
    text = ask("tools/call", 2, name="callers", arguments={"symbol": "total"})["content"][0]["text"]
    place = "5 |     return total(items) + 1"
    issue = {"path": "shop/api.py", "line": 5, "what": "checkout() fails for an empty cart.", "severity": "high", "confidence": 9}
    issue |= {"chain": "None now -> it adds 1 -> TypeError", "comes_from": "shop/cart.py:3", "evidence": ["caller shop/api.py:5 checkout"]}
    if place in text:
        ask("tools/call", 3, name="found", arguments=issue)
    tools.stdin.close()
    tools.wait()
answer = json.dumps({"issues": [], "withdrawn": [], "ruled_out": []})
with open(out, "w") as file:
    file.write(answer)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 10}}))
"""


def _plays_codex(program: str, monkeypatch, tmp_path) -> None:
    path = tmp_path / "bin" / "codex"
    path.parent.mkdir()
    path.write_text(f"#!{sys.executable}\n{program}")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{path.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_API_KEY", "made-up")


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


def test_reusing_a_finished_review_asks_the_played_model_once(shop, monkeypatch, tmp_path):  # noqa: F811
    calls = tmp_path / "model-calls"
    played = PLAYED.replace(
        "question, out =",
        f"if sys.argv[1] == 'exec':\n    with open({str(calls)!r}, 'a') as count: count.write('asked\\n')\nquestion, out =",
    )
    _plays_codex(played, monkeypatch, tmp_path)
    first = _review(shop, "--format", "json", "--fail-on", "high", code=1)
    second = _review(shop, "--format", "json", "--fail-on", "high", code=1)

    assert calls.read_text() == "asked\n"
    original, replayed = json.loads(first.stdout), json.loads(second.stdout)
    original.pop("stats")
    assert replayed.pop("stats")["model_calls"] == []
    assert original == replayed
    assert "nothing paid" in second.stderr and "reads this change" not in second.stderr
    assert "examined" not in next((shop.path / ".code-intel" / "review-cache").glob("answer-*.json")).read_text()

    text = _review(shop, "--format", "text")
    assert "checkout() fails for an empty cart" in text.stdout
    assert calls.read_text() == "asked\n"

    _review(shop, "--refresh-review")
    kept = list((shop.path / ".code-intel" / "review-cache").glob("answer-*.json"))
    assert len(kept) == 1
    contents = kept[0].read_bytes()
    _review(shop, "--no-cache")
    assert kept[0].read_bytes() == contents
    kept[0].write_text("broken")
    _review(shop)
    assert calls.read_text().splitlines() == ["asked"] * 4


def test_worktree_review_cache_reads_open_edits_and_reasks_after_an_edit(shop, monkeypatch, tmp_path):  # noqa: F811
    calls = tmp_path / "model-calls"
    played = PLAYED.replace(
        "question, out =",
        f"if sys.argv[1] == 'exec':\n    with open({str(calls)!r}, 'a') as count: count.write('asked\\n')\nquestion, out =",
    )
    _plays_codex(played, monkeypatch, tmp_path)
    cli_args = ["review", "HEAD~1", "--repo", str(shop.path), *CODEX, "--format", "json"]
    assert CliRunner().invoke(cli, cli_args).exit_code == 0
    hit = CliRunner().invoke(cli, cli_args)
    assert hit.exit_code == 0 and "nothing paid" in hit.stderr
    shop.write("shop/settings.py", "fee = 1\n")
    changed = CliRunner().invoke(cli, cli_args)
    assert changed.exit_code == 0 and "nothing paid" not in changed.stderr
    assert calls.read_text().splitlines() == ["asked"] * 2


@pytest.mark.parametrize(
    ("answer", "reused"),
    [
        ('{"issues": []', False),
        ('{"issues": [], "line": b12}', False),
        (r'{"issues": [], "description": "\ud83d"}', False),
        ('I could not review. An example is {"issues": []}.', False),
        ('```json\n{"issues": []}\n```', True),
    ],
    ids=["repaired bracket", "repaired value", "repaired escape", "quoted example", "fenced answer"],
)
def test_a_parsed_agent_answer_is_saved_only_when_it_is_whole(shop, monkeypatch, tmp_path, answer, reused):  # noqa: F811
    played = PLAYED.replace("if place in text:", "if False:").replace(
        'with open(out, "w") as file:', f'answer = {answer!r}\nwith open(out, "w") as file:'
    )
    _plays_codex(played, monkeypatch, tmp_path)

    first = _review(shop, "--format", "json")
    assert json.loads(first.stdout)["issues"] == []
    again = _review(shop, "--format", "json")
    assert ("nothing paid" in again.stderr) is reused
    entries = (shop.path / ".code-intel" / "review-cache").glob("answer-*.json")
    assert any(entries) is reused


def test_a_review_with_a_size_advisory_reuses_the_answer(shop, monkeypatch, tmp_path):  # noqa: F811
    shop.write(".code-intel.toml", "[review]\nmost_lines = 12\n")
    shop.write("shop/new.py", "\n".join(f"value_{n} = {n}" for n in range(35)) + "\n")
    shop.commit("a change above the repository's review limit")
    _plays_codex(PLAYED, monkeypatch, tmp_path)
    first = json.loads(_review(shop, "--format", "json").stdout)
    again = _review(shop, "--format", "json")
    second = json.loads(again.stdout)
    assert first["problems"] == second["problems"]
    assert any("split it" in line for line in second["problems"])
    assert "nothing paid" in again.stderr and "reads this change" not in again.stderr


@pytest.mark.parametrize("docs_only", [True, False], ids=["docs only", "clean"])
def test_refresh_review_works_without_changes_for_the_graph_agent(shop, monkeypatch, tmp_path, docs_only):  # noqa: F811
    calls = tmp_path / "model-calls"
    played = PLAYED.replace(
        "question, out =",
        f"if sys.argv[1] == 'exec':\n    with open({str(calls)!r}, 'a') as count: count.write('asked\\n')\nquestion, out =",
    )
    _plays_codex(played, monkeypatch, tmp_path)
    change = "HEAD"
    if docs_only:
        shop.write("README.md", "A documentation change.\n")
        shop.commit("docs alone")
        change = "HEAD~1..HEAD"
    for _ in range(2):
        done = _review(shop, "--refresh-review", "--format", "json", change=change)
        assert "nothing paid" not in done.stderr
    assert (calls.read_text().splitlines() if calls.exists() else []) == ["asked"] * (2 if docs_only else 0)


def test_a_review_that_deliberately_sets_aside_a_large_lock_file_is_kept(shop, monkeypatch, tmp_path):  # noqa: F811
    def locked(version):
        return json.dumps(
            {"packages": {f"node_modules/p{n}": {"version": f"{version}.0.{n}", "integrity": f"sha512-{n:064d}"} for n in range(2000)}},
            indent=1,
        )

    shop.write("package-lock.json", locked(1))
    shop.commit("a lock file")
    shop.write("package-lock.json", locked(2))
    shop.write("shop/new.py", "value = 1\n")
    shop.commit("a code change and a large regenerated lock")
    _plays_codex(PLAYED, monkeypatch, tmp_path)
    first = _review(shop, "--format", "json")
    again = _review(shop, "--format", "json")
    assert "package-lock.json" in first.stdout and "a lock file" in first.stdout
    assert "nothing paid" in again.stderr


def test_rule_selection_changes_the_cached_agent_answer_and_the_fresh_checks(shop, monkeypatch, tmp_path):  # noqa: F811
    shop.write("shop/cart.py", "def total(items, currency):\n    return 1\n")
    shop.commit("require a currency")
    calls = tmp_path / "model-calls"
    played = PLAYED.replace("if place in text:", "if False:").replace(
        "question, out =",
        f"if sys.argv[1] == 'exec':\n    with open({str(calls)!r}, 'a') as count: count.write('asked\\n')\nquestion, out =",
    )
    _plays_codex(played, monkeypatch, tmp_path)

    def review_without(rule, exit_code, *, reused):
        result = _review(shop, "--format", "json", "--fail-on", "high", "--rules-off", rule, code=exit_code)
        assert ("nothing paid" in result.stderr) is reused
        report = json.loads(result.stdout)
        assert "findings" in report
        return report["findings"]

    without_break = review_without("broken-call", 0, reused=False)
    without_api = review_without("public-api-break", 1, reused=False)
    assert not any(row["rule"] == "broken-call" for row in without_break)
    assert any(row["rule"] == "broken-call" for row in without_api)
    assert review_without("broken-call", 0, reused=True) == without_break
    assert review_without("public-api-break", 1, reused=True) == without_api
    assert calls.read_text().splitlines() == ["asked"] * 2


def test_a_stopped_review_with_a_hand_in_is_never_reused(shop, monkeypatch, tmp_path):  # noqa: F811
    stop = tmp_path / "stop"
    stop.touch()
    calls = tmp_path / "model-calls"
    event = {"type": "turn.failed", "error": {"message": FLAGGED}}
    played = PLAYED.replace('"severity": "high"', '"severity": "low"').replace(
        "question, out =",
        f"if sys.argv[1] == 'exec':\n    with open({str(calls)!r}, 'a') as count: count.write('asked\\n')\nquestion, out =",
    )
    played = played.replace(
        "answer = json.dumps(",
        f"if os.path.exists({str(stop)!r}):\n    print(json.dumps({event!r}), flush=True)\n    sys.exit(1)\nanswer = json.dumps(",
    )
    _plays_codex(played, monkeypatch, tmp_path)
    stopped = _review(shop, "--format", "json", "--fail-on", "high", code=2)
    stopped_data = json.loads(stopped.stdout)
    assert stopped_data["verdict"] == "incomplete" and len(stopped_data["issues"]) == 1
    assert not list((shop.path / ".code-intel" / "review-cache").glob("answer-*.json"))

    stop.unlink()
    completed = _review(shop, "--format", "json", "--fail-on", "high")
    assert "nothing paid" not in completed.stderr
    assert json.loads(completed.stdout)["verdict"] == "needs-attention"
    replay = _review(shop, "--format", "json", "--fail-on", "high")
    assert "nothing paid" in replay.stderr
    assert calls.read_text().splitlines() == ["asked", "asked"]
