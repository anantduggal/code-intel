"""What the author names and accepts is left out after the search, and neither the search nor the check sees a word of it.

The review by Codex with the graph reads the author's text with the change and takes out itself what is meant (test_review_on_purpose.py, test_review_around.py); its
short one is in test_review_quick.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.intent import pull_requests
from code_intel.review import accepted, backend
from code_intel.review import cli as review_cli
from code_intel.review.accepted import Accepted, leave_out
from code_intel.review.issues import Answer, Issue
from code_intel.review.model import Report
from code_intel.review.pull_request import PushedChange
from code_intel.review.render import issue_comment, render_answer, render_answer_markdown
from code_intel.tests.test_review_issues import plays

CART = "def total(items):\n    return sum(items)\n\n\ndef page(items):\n    return total(items) + 1\n"
#: ``Rename ...`` is a claim that code-intel checks against the change, and its finding quotes the sentence.
SAYS = (
    "Easier totals\n\nRename `total` to `amount`. An empty cart\ngives `None` from now on, which the shop wants.\n<!-- a hidden word -->\n"
)
ACCEPTS = "An empty cart gives `None` from now on"
ONCE = ["--draws", "1", "--checker", "none"]
WAYS = {
    "codex with the graph": ["--backend", "codex", "--reach"],
    "claude": ["--backend", "claude", *ONCE],
    "claude, checked by codex": ["--backend", "claude", "--draws", "1", "--checker", "codex"],
    "claude in the folder": ["--backend", "claude-agent", *ONCE],
    "claude without the graph": ["--backend", "claude", "--plain", *ONCE],
    "each unit": ["--backend", "claude", "--units", "--units-only", *ONCE],
    "each unit and the whole": ["--backend", "claude", "--units", *ONCE],
}


@pytest.fixture
def shop(git_repo, monkeypatch, tmp_path):
    """A shop with a changed cart. Both CLIs note what they are asked and name one problem, which the author's words accept."""
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0.1"\n')
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.commit("shop")
    repo.write("shop/cart.py", CART.replace("sum(items)", "sum(items) or None"))
    repo.commit("empty carts")
    (tmp_path / "says.md").write_text(SAYS)
    problem = {"path": "shop/cart.py", "line": 2, "symbol": "total", "what": "None | for an empty cart", "severity": "high"}
    verdict = {"id": 1, "real": "yes", "severity": "major", "new": "yes"}
    said = {"walk": [], "verdict": "bug", "issues": [problem | {"confidence": 9, "evidence": []}], "verdicts": [verdict]}
    real, asked = backend.subprocess.run, []

    def fake(argv, **kw):
        if argv[0] not in ("codex", "claude"):
            return real(argv, **kw)
        asked.append(kw["input"])
        failed = repo.fails and _of_the_author(kw["input"])
        reply = json.dumps(said | {"issues": repo.problems, "answers": [{"id": 1, "named": repo.named, "words": ACCEPTS}]})
        if argv[0] == "codex":
            Path(argv[argv.index("-o") + 1]).write_text("" if failed else reply)
        out = json.dumps({"result": reply}) if argv[0] == "claude" and not failed else ""
        if repo.stopped:  # as the claude program says it
            return type("Proc", (), {"stdout": json.dumps({"is_error": True, "result": repo.stopped}), "stderr": "", "returncode": 1})()
        return type("Proc", (), {"stdout": out, "stderr": "no network" if failed else "", "returncode": int(failed)})()

    plays(monkeypatch, fake)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name in ("codex", "claude", "gh") else None)
    monkeypatch.setattr(backend, "_hands_left", lambda _env, _cwd: [])
    monkeypatch.setenv("CODEX_API_KEY", "made-up")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)

    def ask_gh(_folder, said) -> subprocess.Popen[bytes]:
        """``gh`` as a program of its own: it prints what the test has it print, or hangs. It reads that from a file: Linux takes no
        argument of more than 128 KiB."""
        answer = repo.gh()
        hangs = isinstance(answer, float)
        out, code = ("", 0) if hangs else (answer.stdout, answer.returncode)
        (prints := tmp_path / "gh.out").write_text(out)
        script = f"import sys, time; time.sleep({answer if hangs else 0}); sys.stdout.write(open({str(prints)!r}).read()); sys.exit({code})"
        repo.gh_asked.append(subprocess.Popen([sys.executable, "-I", "-c", script], stdout=said))
        return repo.gh_asked[-1]

    monkeypatch.setattr(pull_requests, "_ask_gh", ask_gh)
    repo.gh_asked, repo.problems = [], said["issues"]
    repo.gh = lambda *_argv, **_kw: pytest.fail("gh is asked for a repository without a remote")
    repo.asked, repo.says, repo.fails, repo.named, repo.stopped = asked, str(tmp_path / "says.md"), False, "yes", ""
    return repo


def _of_the_author(question: str) -> bool:
    return question.startswith(accepted.QUESTION.splitlines()[0])


def _way(more: tuple[str, ...]) -> tuple[str, ...]:
    """By Claude without the graph, where a test names no other."""
    return more if {"--backend", "--no-model", "--dump-units"} & {*more} else (*WAYS["claude without the graph"], *more)


def _review(shop, *more: str, stdin: str | None = None, code: int = 0) -> str:
    more = _way(more)
    shop.asked.clear()
    result = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *more], input=stdin)
    assert result.exit_code == code, result.output
    return result.stdout


@pytest.mark.parametrize("way", WAYS)
def test_the_search_and_the_check_are_asked_the_same_with_and_without_the_author_s_words(shop, way):
    shop.named = "no"
    _review(shop, *WAYS[way])
    without = sorted(shop.asked)
    for how, stdin in ((shop.says, None), ("-", SAYS)):
        out = json.loads(_review(shop, *WAYS[way], "--description", how, "--format", "json", stdin=stdin))
        [one] = [question for question in shop.asked if _of_the_author(question)]
        assert sorted(question for question in shop.asked if question != one) == without
        assert "Easier totals" in one and "a hidden word" not in one and "Easier totals" not in "".join(without)
        assert [i["what"] for i in out["issues"]] == ["None | for an empty cart"] and out["accepted"] == []


@pytest.mark.parametrize("way", WAYS)
def test_what_the_author_accepts_is_left_out_before_it_is_checked(shop, way):
    out = json.loads(_review(shop, *WAYS[way], "--description", shop.says, "--format", "json"))
    assert (out["issues"], [(a["what"], a["words"]) for a in out["accepted"]]) == ([], [("None | for an empty cart", ACCEPTS)])
    assert _of_the_author(shop.asked[-1]) and not (out["rejected"] or out["unverified"])  # nobody is asked to check it


def test_what_is_left_out_is_told_with_its_place_and_the_author_s_words(shop):
    text = _review(shop, "--description", shop.says, "--fail-on", "minor")
    assert (
        text.count("No issues left; 1 left out, which the author names and accepts") == 2 and "No issues found" not in text
    )  # above and below
    assert f"  - HIGH shop/cart.py:2  None | for an empty cart  The author: “{ACCEPTS}”" in text
    markdown = _review(shop, "--description", shop.says, "--format", "markdown")
    assert f"- HIGH `shop/cart.py:2` None | for an empty cart The author: “{ACCEPTS}”" in markdown


def test_an_end_by_claude_is_told_from_its_first_words_and_nobody_asks_again(shop):
    shop.stopped = "This request was stopped by a check of the service. " + "What it says of that is long. " * 30
    done = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *WAYS["claude"]])
    assert (
        done.exit_code == 2
        and "(claude has no answer and says why: This request was stopped by a check of the service. What" in done.output
    ), done.output
    assert len(shop.asked) == 1


@pytest.mark.parametrize("way", ["codex with the graph", "claude"])
def test_a_call_that_fails_leaves_every_issue_in_and_the_review_says_so(shop, way):
    shop.fails = True
    out = json.loads(_review(shop, *WAYS[way], "--description", shop.says, "--format", "json"))
    assert (len(out["issues"]), out["accepted"]) == (1, [])
    assert any(note.startswith("THE DESCRIPTION WAS NOT READ: nothing is left out") for note in out["notes"])


@pytest.mark.parametrize("way", [WAYS["claude"], WAYS["codex with the graph"], ["--no-model"]], ids=["claude", "codex", "no model"])
def test_where_the_text_and_the_change_do_not_agree_a_reader_is_told(shop, way):
    """The model is not shown it, so nobody else would say it; and ``--fail-on warning`` can rest on it."""
    title = "The description says `total` is renamed to `amount`, but `total` still exists"
    told = f"{title} (the description says: “Rename `total` to `amount`.”)"
    text = _review(shop, *way, "--description", shop.says, "--fail-on", "warning", code=1)
    assert f"\nTHE DESCRIPTION AND THE CHANGE DO NOT AGREE\n  - shop/cart.py:1  {told}\n" in text
    assert f"\n- `shop/cart.py:1` {told}\n" in _review(shop, *way, "--description", shop.says, "--format", "markdown")
    assert "DO NOT AGREE" not in _review(shop, *way)


def test_without_a_model_nobody_is_asked_and_the_text_is_checked_against_the_change(shop):
    out = json.loads(_review(shop, "--no-model", "--description", shop.says, "--format", "json"))
    assert not shop.asked and "description-claim-unmet" in {f["rule"] for f in out["findings"]}


def _left_out(answers: object, said: str = SAYS) -> tuple[list[int], list[int], list[str]]:
    """The lines of the issues that stay and of those that are left out, and the notes, for three issues and one answer."""
    answer = Answer(issues=[Issue("major", "a.py", n, "x") for n in (1, 2, 3)])
    leave_out(answer, said, lambda _question, _model: answers if isinstance(answers, str) else json.dumps({"answers": answers}), "m")
    return [i.line or 0 for i in answer.issues], [a.issue.line or 0 for a in answer.accepted], answer.notes


def _say(n: object, named: str, words: str = "") -> dict[str, object]:
    return {"id": n, "named": named, "words": words}


def test_only_words_that_stand_in_the_text_accept_an_issue():
    rows = [_say(1, "yes", ACCEPTS), _say(2, "yes", "An empty cart gives 0"), _say("3", "no", ACCEPTS)]
    note = "issue(s) stay: the model says the author accepts them, but quotes no words from the text with 8 letters or more"
    assert _left_out(rows) == ([2, 3], [1], [f"1 of 3 {note}"])
    assert _left_out([_say(1, "yes"), _say(2, "yes", " \n"), _say(3, "yes", "a hidden word")]) == ([1, 2, 3], [], [f"3 of 3 {note}"])
    assert _left_out([_say(1, "yes", "e"), _say(2, "yes", "."), _say(3, "yes", "An empt")]) == (
        [1, 2, 3],
        [],
        [f"3 of 3 {note}"],
    )  # too few


def test_of_a_no_and_a_yes_for_one_issue_the_no_counts():
    for rows in ([_say(1, "no"), _say(1, "yes", ACCEPTS)], [_say(1, "yes", ACCEPTS), _say(1, "no")]):
        assert _left_out([*rows, _say(2, "yes", ACCEPTS), _say(3, "no")])[:2] == ([1, 3], [2])


@pytest.mark.parametrize("hides", ["<!--\n{}\n-->", "<!-- {}", "   <!--\n\n{}\n"])
def test_what_a_pull_request_does_not_show_accepts_nothing(hides):
    assert _left_out([_say(1, "yes", ACCEPTS)], "Easier totals\n" + hides.format(ACCEPTS))[:2] == ([1, 2, 3], [])
    shown = f"Use `<!--` for a comment. {ACCEPTS}."  # in a line it hides nothing
    assert _left_out([_say(1, "yes", ACCEPTS)], shown)[:2] == ([2, 3], [1])


def test_nothing_that_is_printed_can_wipe_or_hide_the_rest():
    """A terminal's control signs, and an open comment on a page."""
    wipes = "\x1b[2K\x1b[1A\u202e<!-- An empty cart gives `None`"
    report, one = (
        Report("a", "b", "a" * 40, "b" * 40),
        Issue("blocker", "a.py", 1, f"lost {wipes}", symbol="total", severity="high", also=[f"b.py:7, low: {wipes}"]),
    )
    answer = Answer(
        issues=[Issue("minor", "b.py", 2, f"kept {wipes}", severity="low", severity_why=wipes, why=wipes, also=[wipes])],
        accepted=[Accepted(one, wipes)],
        model="m",
    )
    for shown in (render_answer(report, answer), render_answer_markdown(report, answer)):
        assert not set(shown) & set("\x1b\u202e") and "An empty cart gives `None`" in shown and "HIGH" in shown and "b.py:7, low" in shown
        assert "1 issue: 0 high, 0 medium, 1 low; 1 left out, which the author names and accepts" in shown
    page = render_answer_markdown(report, answer)
    assert page.count("<!--") == 1 and page.rstrip().endswith("-->")  # the line for machines at its end


CODE = "Say so:\n```html\n<!-- cart -->\n<b>\n    empty\n</b>\n```\nor `` ` <!-- `` in it. \U0001f469\u200d\U0001f4bb \u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"


def test_code_in_a_remark_or_a_fix_stays_as_it_is_written():
    """Its lines, its indentation, a comment in it, and the joiners of an emoji or a Persian word."""
    issue = Issue("minor", "a.py", 1, CODE, fix=CODE, severity="low")
    assert issue_comment(issue) == f"**LOW** · {CODE}\n\n**Fix:** {CODE}\n\n_Proof: minor._"
    assert f"   fix        {CODE}\n" in render_answer(Report("a", "b", "a" * 40, "b" * 40), Answer(issues=[issue], model="m"))


def test_a_finding_of_our_own_that_is_left_out_shows_what_it_rests_on(shop):
    shop.write("shop/cart.py", CART.replace("def total(items)", "def total(items, rate)"))
    shop.commit("a rate")
    text = _review(shop, *WAYS["claude"], "--description", shop.says)
    out = json.loads(_review(shop, *WAYS["claude"], "--description", shop.says, "--format", "json"))
    [own] = [a for a in out["accepted"] if a["source"] != "model"]
    left_out = text[text.index("LEFT OUT") :]
    assert own["evidence"] and all(f"{e['path']}:{e['line']}" in left_out for e in own["evidence"][:4])


def test_an_issue_without_an_answer_stays_and_is_counted():
    stay, out, notes = _left_out([_say(2, "yes", ACCEPTS)])
    assert (stay, out) == ([1, 3], [2]) and notes == ["2 of 3 issue(s) stay: the model did not say whether the author accepts them"]


@pytest.mark.parametrize("answer", ["", "I cannot say.", "{", '{"answers": 3}', '{"other": []}', "[]"])
def test_an_answer_that_cannot_be_read_leaves_every_issue_in(answer, capsys):
    stay, out, [note] = _left_out(answer)
    assert (stay, out) == ([1, 2, 3], []) and "its answer could not be read" in note
    assert "not the JSON object that was asked for" in capsys.readouterr().err


@pytest.mark.parametrize(("said", "issues"), [("", 1), (" \n<!-- what does this change? -->\n", 1), (SAYS, 0)])
def test_nobody_is_asked_about_nothing(said, issues):
    asked: list[str] = []
    answer = Answer(issues=[Issue("major", "a.py", 1, "x")] * issues)
    leave_out(answer, said, lambda question, _model: asked.append(question) or "", "m")
    assert not asked and len(answer.issues) == issues and not answer.notes


@pytest.fixture
def pull_request(shop):
    """The shop's branch has an open pull request: ``gh`` says so, and ends in what this fixture returns."""
    shop.git("remote", "add", "origin", "https://example.com/shop.git")
    says = {"number": 42, "title": "Easier totals", "body": SAYS, "state": "OPEN", "headRefOid": shop.head()}
    shop.gh = lambda: subprocess.CompletedProcess([], 0, json.dumps(says), "")
    return says


def _ran(shop, *more: str, change: str = "HEAD~1..HEAD") -> tuple[int, dict, str]:
    more = _way(more)
    shop.asked.clear()
    result = CliRunner().invoke(cli, ["review", *change.split(), "--repo", str(shop.path), "--no-cache", "--format", "json", *more])
    return result.exit_code, json.loads(result.stdout), result.stderr


@pytest.mark.parametrize("way", WAYS)
def test_without_a_description_the_open_pull_request_says_it(shop, pull_request, way):
    code, out, said = _ran(shop, *WAYS[way])
    assert (code, out["issues"], [a["words"] for a in out["accepted"]], out["pull_request"]) == (0, [], [ACCEPTS], 42)
    assert "reads the text of #42, too" in said and "--no-description" in said
    assert "description-claim-unmet" not in {f["rule"] for f in out.get("findings", ())}  # only what one gives is checked


def test_open_edits_unpushed_commits_and_github_s_merge_are_of_it(shop, pull_request):
    shop.write("shop/other.py", "x = 1\n")
    assert _ran(shop, change="")[1]["pull_request"] is None and not shop.gh_asked  # open edits alone: the pull request is their base
    assert _ran(shop, change="HEAD~1")[1]["pull_request"] == 42
    shop.commit("not pushed yet")
    assert _ran(shop, change="HEAD~2..HEAD")[1]["pull_request"] == 42
    shop.git("checkout", "-q", "-b", "main-moved", "HEAD~2")
    shop.write("shop/moved.py", "y = 1\n")
    base = shop.commit("main moved")
    shop.git("merge", "-q", "--no-ff", "-m", "GitHub's merge", pull_request["headRefOid"])
    assert _ran(shop, change=f"{base}..HEAD")[1]["pull_request"] == 42


def test_the_plain_command_on_a_branch_reads_it_and_on_the_base_branch_does_not_ask(shop, pull_request):
    """Without a range it takes in the commits since the branch that this one goes to. On that one itself, open edits are alone."""
    base = shop.git("branch", "--show-current")
    shop.write("shop/other.py", "x = 1\n")
    assert _ran(shop, change="")[1]["pull_request"] is None and not shop.gh_asked
    shop.git("checkout", "-q", "-b", "easier-totals")
    shop.git("branch", "-f", base, "HEAD~1")
    _, out, said = _ran(shop, change="")
    assert (out["issues"], len(out["accepted"]), out["pull_request"]) == ([], 1, 42) and "reads the text of #42" in said
    asked = len(shop.gh_asked)
    assert _ran(shop, change="HEAD")[1]["pull_request"] is None and len(shop.gh_asked) == asked


def _raises(error: BaseException):
    def ask(*_argv, **_kw):
        raise error

    return ask


NOBODY = {
    "it is merged": {"state": "MERGED"},
    "it is closed": {"state": "CLOSED"},
    "it ends elsewhere": {"headRefOid": "0" * 40},
    "it ends before this change": {"headRefOid": "HEAD~1"},
    "no commit is named": {"headRefOid": ""},
    "gh is not logged in": subprocess.CompletedProcess([], 4, "", "gh auth login"),
    "it is no answer": subprocess.CompletedProcess([], 0, "welcome", ""),
    "it is another answer": subprocess.CompletedProcess([], 0, "[]", ""),
    "gh hangs": 60.0,
    "gh cannot start": PermissionError("gh"),
}


@pytest.mark.parametrize("why", NOBODY)
def test_where_nobody_says_it_the_review_is_as_without(shop, pull_request, monkeypatch, why):
    answer = NOBODY[why]
    if isinstance(answer, dict):
        pull_request |= answer
    elif isinstance(answer, subprocess.CompletedProcess):
        shop.gh = lambda: answer
    elif isinstance(answer, float):
        monkeypatch.setattr(pull_requests, "_GH_TIMEOUT", 0.1)
        shop.gh = lambda: answer
    else:
        shop.gh = _raises(answer)
    code, out, said = _ran(shop)
    assert (code, len(out["issues"]), out["accepted"], out["pull_request"]) == (0, 1, [], None)
    assert not re.search(r"\bgh\b|#\d", said) and not any(map(_of_the_author, shop.asked))


@pytest.mark.parametrize("how", [["--no-description"], ["--no-model"], ["--dump-units", "--units"]])
def test_nobody_looks_for_one_where_it_is_not_wanted(shop, pull_request, how):
    shop.gh = lambda *_argv, **_kw: pytest.fail("gh is asked")
    assert _review(shop, *how)


def test_the_github_run_says_it_without_gh(shop, pull_request, tmp_path, monkeypatch):
    shop.gh = lambda *_argv, **_kw: pytest.fail("gh is asked")
    event = {"number": 7, "title": "Easier totals", "body": SAYS, "state": "open", "head": {"sha": shop.head()}}
    (tmp_path / "event.json").write_text(json.dumps({"pull_request": event}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    assert _ran(shop)[1]["pull_request"] == 7
    (tmp_path / "event.json").write_text(json.dumps({"pull_request": event | {"body": None, "title": None}}))
    assert not any(map(_of_the_author, _ran(shop) and shop.asked))  # it has no words


def test_a_text_that_nobody_gave_opens_no_gate(shop, pull_request):
    code, out, said = _ran(shop, "--fail-on", "minor")
    assert (code, out["issues"], len(out["accepted"])) == (1, [], 1)
    assert "--fail-on minor: shop/cart.py:2 is left out, since #42 accepts it, and still counts here" in said
    assert _ran(shop, "--fail-on", "minor", "--description", shop.says)[0] == 0
    shop.named = "no"
    code, out, said = _ran(shop, "--fail-on", "minor")
    assert (code, len(out["issues"])) == (1, 1) and "still counts" not in said


def test_the_text_of_a_pull_request_that_is_asked_for_opens_no_gate_either(shop, pull_request, monkeypatch):
    """`--pr`: what it accepts is left out and still counts, but for a text that is given; and nobody looks for the branch's own."""
    shop.gh = lambda *_argv, **_kw: pytest.fail("gh is asked for the pull request of the branch")
    ends = shop.git("rev-parse", "HEAD~1"), shop.head()
    pushed = PushedChange(*ends, "pull request #7", pull_requests.PullRequest(7, "Easier totals", SAYS, ends[1]))
    monkeypatch.setattr("code_intel.review.pull_request.pull_request", lambda *_a: pushed)
    asks = ["--pr", "7", "--fail-on", "minor"]
    code, out, said = _ran(shop, *asks, change="")
    assert (code, out["issues"], len(out["accepted"]), out["pull_request"]) == (1, [], 1, 7)
    assert "since #7 accepts it, and still counts here" in said
    assert _ran(shop, *asks, "--description", shop.says, change="")[0] == 0
    _, out, _ = _ran(shop, *asks, "--no-description", change="")
    assert (len(out["issues"]), out["accepted"]) == (1, []) and not any(map(_of_the_author, shop.asked))


def test_a_review_that_does_not_need_the_answer_does_not_wait_for_it(shop, pull_request, monkeypatch):
    """Where no issue is found, and where the review ends with an error."""
    shop.gh = lambda: 60.0
    began = time.monotonic()
    shop.problems = []
    assert _ran(shop)[1]["issues"] == []
    monkeypatch.setattr(review_cli, "_answer", _raises(SystemExit(3)))
    result = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *_way(())])
    assert result.exit_code == 3 and time.monotonic() - began < 50
    assert len(shop.gh_asked) == 2 and all(asked.poll() is not None for asked in shop.gh_asked)


def test_a_long_text_of_a_pull_request_is_read_whole(shop, pull_request):
    pull_request["body"] = "word " * 40_000 + SAYS
    assert _ran(shop)[1]["pull_request"] == 42
