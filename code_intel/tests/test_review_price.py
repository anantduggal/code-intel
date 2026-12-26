"""The price at the end of a review: every model call, at the maker's API price."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.folder_tools import Head
from code_intel.review.price import Reply, Use, api_price, counted, load_prices, price_line

ASTRA, OPUS = backend.CODEX_MODEL, backend.CLAUDE_MODEL
ISSUE = {
    "path": "a.py",
    "line": 2,
    "symbol": "total",
    "what": "total() now gives None for no items.",
    "fix": "Give 0.",
    "severity": "major",
}


def _calls(*uses: Use) -> list[Use]:
    calls: list[Use] = []
    for use in uses:
        counted(lambda _p, _m, use=use: Reply("", use), calls)("", use.model)
    return calls


def _line(calls: list[Use]) -> str:
    return price_line(api_price(calls))


def test_every_model_that_a_review_asks_by_itself_has_a_price_with_source_and_date():
    prices = load_prices()
    assert {ASTRA, OPUS, "claude-sonnet-5-5"} <= prices.keys()
    assert all(p["source"].startswith("https://") and p["as_of"] and p["input"] < p["cache_write"] for p in prices.values())


def test_the_price_is_each_kind_of_token_at_its_own_price(monkeypatch):
    price = {"input": 8, "cached_input": 0.4, "cache_write": 10, "output": 40}
    monkeypatch.setattr("code_intel.review.price.load_prices", lambda: {"m": price})
    told = Use("m", input=1_000_000, cached=600_000, written=300_000, output=100_000)
    assert api_price(_calls(told))["dollars"] == [8.04, 8.04]  # 0.1 at 8, 0.6 at 0.4, 0.3 at 10, 0.1 at 40
    unsaid = Use("m", input=1_000_000, cached=600_000, output=100_000)  # all that is new may have been written to a cache
    assert api_price(_calls(unsaid))["dollars"] == [7.44, 8.24]
    assert (
        _line(_calls(told, Use("other", 5, dollars=0.5)))
        == "Estimated API price: 8.54 dollars (1,000,005 tokens in, 600,000 of them cached, 100,000 out)"
    )
    assert (
        _line(_calls(Use("m", input=1_000, written=0))) == "Estimated API price: 0.008 dollars (1,000 tokens in, 0 of them cached, 0 out)"
    )
    said = _calls(Use("m", input=0, written=0))  # a 0 that was said
    assert _line(said) == "Estimated API price: 0.000 dollars (0 tokens in, 0 of them cached, 0 out)"


def test_the_price_is_that_of_the_speed_that_was_asked_for_on_that_day(monkeypatch):
    rates = {"fast": [{"times": 2}], "ultrafast": [{"times": 3, "until": "2027-02-28"}, {"times": 6}]}
    price = {"input": 2, "cached_input": 0.1, "cache_write": 2.5, "output": 10, "speeds": rates}
    monkeypatch.setattr("code_intel.review.price.load_prices", lambda: {"m": price})

    def dollars(day: str, **more: str) -> list[float] | None:
        return api_price(_calls(Use("m", 1_000_000, 500_000, 0, 100_000, **more)), day)["dollars"]  # type: ignore[arg-type]

    assert dollars("2027-02-28") == [2.05, 2.05] and dollars("2027-02-28", lacks="ultrafast") == [2.05, 2.05]
    assert dollars("2027-02-28", speed="fast") == dollars("2027-03-01", speed="fast") == [4.1, 4.1]
    assert dollars("2027-02-28", speed="ultrafast") == [6.15, 6.15] and dollars("2027-03-01", speed="ultrafast") == [12.3, 12.3]
    assert dollars("2027-02-28", speed="warp") is None
    calls = _calls(Use("m", 1_000_000, written=0, speed="fast"), Use("other", 5, dollars=0.5), Use("n", 0, dollars=0.0, lacks="fast"))
    said = "4.50 dollars, m at the fast speed, n at the standard speed, for it has no fast one here (1,000,005 tokens in, "
    assert _line(calls).startswith(f"Estimated API price: {said}")
    assert _line(_calls(Use("m", 5, speed="warp"))).startswith(
        "Estimated API price: not known, no price is known for m at the warp speed (5 "
    )


def test_what_is_not_known_is_said_and_never_filled_in():
    calls = _calls(Use(ASTRA, 1_000, output=10), Use("a-new-model", 500))
    assert _line(calls) == "Estimated API price: not known, no price is known for a-new-model (1,500 tokens in, 0 of them cached, 10 out)"

    def fails(_prompt, _model):
        raise RuntimeError("the network")

    with pytest.raises(RuntimeError):
        counted(fails, calls)("", ASTRA)
    assert "1 of 3 call(s) did not say what they took and no price" in _line(calls) and api_price(calls)["dollars"] is None


def _said(argv, **_kw):
    """Stand-ins for both programs: codex says its tokens in its events, claude its price too."""
    usage = {"input_tokens": 141_000, "cached_input_tokens": 110_000, "cache_write_input_tokens": 0, "output_tokens": 3_400}
    if argv[:2] == ["codex", "features"]:
        return SimpleNamespace(returncode=0, stdout="".join(f"{hand} stable false\n" for hand in backend.CODEX_HANDS), stderr="")
    if argv[0] == "codex":
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps({"issues": [ISSUE]}))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"type": "turn.completed", "usage": usage}), stderr="")
    tokens = {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 70, "output_tokens": 5}
    return SimpleNamespace(
        returncode=0, stdout=json.dumps({"result": '{"issues": []}', "usage": tokens, "total_cost_usd": 0.25}), stderr=""
    )


@pytest.fixture
def asked(git_repo, monkeypatch):
    repo = git_repo()
    repo.write("a.py", "def total(xs):\n    return sum(xs)\n")
    repo.commit("one")
    repo.write("a.py", "def total(xs):\n    return sum(xs) if xs else None\n")
    repo.commit("two")
    run = subprocess.run
    monkeypatch.setattr(backend.subprocess, "run", lambda argv, **kw: (_said if argv[0] in ("codex", "claude") else run)(argv, **kw))
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CODEX_API_KEY", "made-up")  # a login, on every machine

    def review(*args: str) -> str:
        res = CliRunner().invoke(cli, ["review", "HEAD~1...HEAD", "--repo", str(repo.path), *args])
        assert res.exit_code == 0, res.output
        return res.stdout

    return review


def test_a_review_ends_with_the_price_of_all_its_calls(asked):
    one = asked("--backend", "codex", "--checker", "none", "--draws", "1")
    assert one.endswith("\n  Estimated API price: 0.43 to 0.49 dollars (141,000 tokens in, 110,000 of them cached, 3,400 out)\n")
    both = asked("--backend", "codex", "--draws", "2", "--checker", "auto", "--format", "markdown")  # two answers, and Claude checks them
    assert "\nEstimated API price: 1.11 to 1.23 dollars (282,100 tokens in, 220,070 of them cached, 6,805 out)\n" in both
    stats = json.loads(asked("--backend", "codex", "--draws", "2", "--checker", "auto", "--format", "json"))["stats"]
    assert [c["model"] for c in stats["model_calls"]] == [ASTRA, ASTRA, OPUS] and stats["model_calls"][-1]["dollars"] == 0.25
    assert stats["api_price"]["dollars"] == pytest.approx([1.106, 1.23])
    assert "API price" not in asked("--no-model")


TOLD = {"input_tokens": 9, "cached_input_tokens": 0}
DONE = {"type": "turn.completed"}


@pytest.mark.parametrize(
    "events",
    [[], [DONE], [DONE | {"usage": TOLD}], [DONE | {"usage": TOLD | {"output_tokens": 1}}, DONE]],
    ids=["no event", "no usage", "no output count", "one turn of two without usage"],
)
def test_an_answer_without_its_token_counts_has_no_price(asked, monkeypatch, events):
    run = backend.subprocess.run

    def silent(argv, **kw):
        proc = run(argv, **kw)
        if argv[0] == "codex" and "features" not in argv:
            proc.stdout = "\n".join(map(json.dumps, events))
        elif argv[0] == "claude":
            proc.stdout = json.dumps({"result": json.dumps({"issues": [ISSUE]})})
        return proc

    monkeypatch.setattr(backend.subprocess, "run", silent)
    for who in ("codex", "claude"):
        out = asked("--backend", who, "--checker", "none", "--draws", "1")
        assert out.endswith("\n  Estimated API price: not known, 1 of 1 call(s) did not say what they took\n"), out


def test_the_speed_is_for_a_review_that_asks_codex(asked, git_repo):
    for more in (["--backend", "claude", "--checker", "none"], ["--backend", "codex", "--no-model"]):
        res = CliRunner().invoke(cli, ["review", "HEAD~1...HEAD", "--repo", str(git_repo().path), "--speed", "fast", *more])
        assert res.exit_code == 2 and "does not ask Codex" in res.output
    assert "gpt-6.3-astra at the fast speed (141,000 tokens in" in asked("--backend", "codex", "--speed", "fast")
    asked("--backend", "claude", "--checker", "codex", "--speed", "fast")  # Codex checks there
    with backend.at_speed("fast"):
        said = backend.who_reads("claude", OPUS, "codex")
        alone = backend.gets_it("codex", ASTRA, "checks the findings"), backend.gets_it("api", OPUS)  # as --verify tells who checks
    price = "for 2 times the standard price; --speed standard takes the standard one."
    assert f"{ASTRA} checks what it says, at OpenAI, through your codex. {ASTRA} answers at the fast speed, {price}" in said
    assert alone[0].endswith(f"{ASTRA} answers at the fast speed, {price}") and "speed" not in alone[1]


def test_a_check_by_codex_and_the_api_say_what_they_took(asked, monkeypatch):
    stats = json.loads(asked("--backend", "claude", "--format", "json"))["stats"]
    assert {c["model"]: c["input"] for c in stats["model_calls"]}[OPUS] == 100
    assert backend.codex_complete("check", ASTRA).use == Use(ASTRA, 141_000, 110_000, None, 3_400)  # type: ignore[attr-defined]


def test_a_codex_that_fails_says_why_in_its_own_words(tmp_path, monkeypatch):
    events = [{"type": "thread.started"}, {"type": "turn.failed", "error": {"message": "You have hit your usage limit."}}]
    failed = SimpleNamespace(returncode=1, stdout="\n".join(map(json.dumps, events)), stderr="noise")
    monkeypatch.setattr(backend.subprocess, "run", lambda argv, **_kw: _said(argv) if "features" in argv else failed)
    monkeypatch.setenv("CODEX_API_KEY", "none")
    with pytest.raises(RuntimeError, match="You have hit your usage limit"):
        backend.codex_review_complete(Head(tmp_path, "HEAD"))("review", ASTRA)
