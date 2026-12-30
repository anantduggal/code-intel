"""When the graph agent can reuse a finished review."""

from __future__ import annotations

import json
import shlex
import sys

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import author_rules
from code_intel.tests.test_review_around import (
    CODEX,
    PLAYED,
    _no_graph_in_the_question,  # noqa: F401 -- enable the graph
    _plays_codex,
    _review,
)
from code_intel.tests.test_review_author_rules import DECIDER, REFUSES
from code_intel.tests.test_review_issues import FLAGGED
from code_intel.tests.test_review_quick import shop, shop_template  # noqa: F401 -- fixtures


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


SPEAKS = "An empty cart is refused at the checkout from now on."


@pytest.fixture
def decider(monkeypatch, tmp_path):
    """A played Codex that also makes a rule of what the author says, and a small model of the user's: the command, what it plays, and how often each was asked."""
    asks_no_tool = f"""
import re

def ends(said):
    open(out, "w").write(json.dumps(said))
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1}}}}))
    sys.exit()

open({str(tmp_path / "model-calls")!r}, "a").write("asked\\n")
if question.startswith({author_rules.BRIEF.split(chr(10))[0]!r}):
    piece = int(re.search(r"^\\[(\\d+)\\] " + {SPEAKS!r}, question, re.M)[1])
    ends({{"rules": [{REFUSES!r} | {{"from": piece, "quote": {SPEAKS!r}}}], "looked_at": [piece]}})
if question.startswith({author_rules.READER.split(chr(10))[0]!r}):
    ends({{"answers": dict.fromkeys(re.findall(r"^## (q\\d+)$", question, re.M), "yes")}})
if given:"""
    _plays_codex(PLAYED.replace("\nif given:", asks_no_tool), monkeypatch, tmp_path)
    program, plays = tmp_path / "decider.py", tmp_path / "plays.json"
    program.write_text(DECIDER)
    (tmp_path / "says.md").write_text(f"Totals\n\n{SPEAKS}\n")

    def play(how: str = "answers") -> None:
        plays.write_text(
            json.dumps(
                {"how": how, "full": "answers", "then": "answers", "last": "answers", "of": {"checkout() fails": {"which": {"r1": 0.9}}}}
            )
        )

    play()
    return shlex.join([sys.executable, "-I", str(program), str(plays)]), play, tmp_path


def _asked(folder) -> tuple[int, int]:
    """How often the model was asked by now, and in how many rows the decider."""

    def lines(name: str) -> int:
        return len((folder / name).read_text().splitlines()) if (folder / name).exists() else 0

    return lines("model-calls"), lines("plays.json.asked")


def test_what_the_author_has_said_is_left_out_with_a_decider_and_that_answer_is_kept_for_who_asks_so(shop, decider):  # noqa: F811
    command, play, folder = decider
    says = ("--description", str(folder / "says.md"), "--format", "json")

    def issues(*more: str) -> list[str]:
        return [one["what"] for one in json.loads(_review(shop, *says, *more).stdout)["issues"]]

    assert issues("--decider", command) == [] and (asked := _asked(folder))[0] == 4 and asked[1] > 0
    assert issues("--decider", command) == [] and _asked(folder) == asked  # the kept answer
    (shop.path / ".code-intel.toml").write_text(f"[review]\ndecider = {json.dumps(shlex.split(command))}\n")
    assert issues() == ["checkout() fails for an empty cart."] and _asked(folder) == (5, asked[1])  # nor does the project choose a program
    (shop.path / ".code-intel.toml").unlink()
    whole = _asked(folder)
    for n, how in enumerate(("rubbish", "", "says all and dies", ""), 1):
        if how:
            play(how)  # another program than before, by its files
        assert issues("--decider", command) == ["checkout() fails for an empty cart."]
        assert _asked(folder)[0] == whole[0] + 4 * n  # not every finding was held against the rules, so nobody keeps that


@pytest.mark.parametrize("named", ["{}", "--model={}"], ids=["a word of its own", "behind a name"])
def test_an_answer_of_a_decider_is_kept_for_the_files_that_it_was_made_with(shop, decider, named):  # noqa: F811
    """Those of a folder that the command names, too, as of an engine or a model, however deep they lie."""
    command, _, folder = decider
    model = folder / "model" / "layers" / "1.bin"
    model.parent.mkdir(parents=True)
    model.write_text("one")
    says = ("--description", str(folder / "says.md"), "--decider", f"{command} {named.format(folder / 'model')}")
    asked = []
    for text in ("one", "another one"):
        if model.read_text() != text:
            model.write_text(text)
        for _ in range(2):
            _review(shop, *says)
            asked.append(_asked(folder)[0])
    assert asked == [4, 4, 8, 8]


def test_a_decider_can_be_set_for_every_review_and_is_no_file_of_the_project(shop, decider, monkeypatch):  # noqa: F811
    command, _, folder = decider
    monkeypatch.setenv("CODE_INTEL_DECIDER", command)
    assert json.loads(_review(shop, "--description", str(folder / "says.md"), "--format", "json").stdout)["issues"] == []
    (shop.path / "mine.sh").write_text("")
    monkeypatch.chdir(shop.path)
    for wrong, why in (
        ("./mine.sh", "give the whole path of ./mine.sh"),
        ("no-such-program", "there is no program"),
        ("'", "No closing quotation"),
    ):
        assert why in _review(shop, "--decider", wrong, code=2).output
        monkeypatch.setenv("CODE_INTEL_DECIDER", wrong)  # where no model is asked it is not needed
        assert why not in _review(shop, "--no-model").output


def test_a_word_for_the_decider_can_be_the_name_of_a_file_of_the_project(shop, decider, monkeypatch):  # noqa: F811
    """``--model small`` with a file of that name in the project: the command is set for every review, and no project stops one. Who meant the file is told so before a model is asked."""
    command, _, folder = decider
    (shop.path / "small").write_text("")
    monkeypatch.chdir(shop.path)
    done = _review(shop, "--description", str(folder / "says.md"), "--format", "json", "--decider", f"{command} --model small")
    assert json.loads(done.stdout)["issues"] == [] and _asked(folder)[1]
    assert done.stderr.index("small is a file here") < done.stderr.index("reads this change")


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
