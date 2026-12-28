"""When the graph agent can reuse a finished review."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.test_review_around import (
    CODEX,
    PLAYED,
    _no_graph_in_the_question,  # noqa: F401 -- enable the graph
    _plays_codex,
    _review,
)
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
