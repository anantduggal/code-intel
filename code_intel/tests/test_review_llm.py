"""`code-intel review --llm`'s switches: at most N findings, most likely first; several draws, kept as a union."""

from __future__ import annotations

import itertools
import json
import threading

import pytest

from code_intel.review.engine import review
from code_intel.review.llm import INSTRUCTIONS, build_prompt, llm_pass

CART = """def total(items):
    return sum(items)


def tax(amount):
    return amount * 0.2


def ship(weight):
    return weight * 2
"""


@pytest.fixture
def cart(git_repo):
    """Each of `total` (line 2), `tax` (line 6) and `ship` (line 10) changes its one line of body."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.commit("cart")
    repo.write("shop/cart.py", CART.replace("sum(items)", "sum(items) + 1").replace("0.2", "0.25").replace("* 2", "* 3"))
    repo.commit("change all three")
    return repo


def _answer(*places: tuple[str, int]) -> str:
    """A model answer naming each (symbol, line) of shop/cart.py as a warning, in this order."""
    found = [{"path": "shop/cart.py", "line": ln, "severity": "warning", "symbol": s, "title": s} for s, ln in places]
    return json.dumps({"findings": found})


def _model(*answers: str):
    """A fake model giving these answers, one per call, whatever thread calls it."""
    lock, turns = threading.Lock(), itertools.cycle(answers)

    def complete(_prompt: str, _model: str) -> str:
        with lock:
            answer = next(turns)
        if answer == "fail":
            raise RuntimeError("the model is down")
        return answer

    return complete


def _llm_order(report) -> list[int | None]:
    return [f.line for f in report.ranked() if f.source == "llm"]


def test_without_switches_the_prompt_is_unchanged_and_with_one_it_asks_for_a_ranked_few():
    plain, ranked = build_prompt("DIFF", "GRAPH"), build_prompt("DIFF", "GRAPH", max_findings=5)
    assert plain.startswith(INSTRUCTIONS + "\n\n") and "at most" not in plain
    assert ranked.startswith(INSTRUCTIONS + "\nReport at most 5 findings, the one most likely to be a real problem first.")


def test_the_models_order_survives_the_reports_ranking(cart):
    report = review(cart.path, "HEAD~1..HEAD")
    llm_pass(cart.path, report, complete=_model(_answer(("ship", 10), ("total", 2))))
    assert _llm_order(report) == [10, 2]  # not path and line order


def test_a_place_more_draws_report_ranks_first_and_counts_once_per_draw(cart):
    report = review(cart.path, "HEAD~1..HEAD")
    model = _model(
        _answer(("ship", 10), ("total", 2)),
        _answer(("total", 1), ("total", 2)),  # line 1 is within 2 lines of 2: the same place, one vote
        _answer(("total", 2), ("tax", 6)),
    )
    kept = llm_pass(cart.path, report, draws=3, complete=model)
    assert len(kept) == 3 and _llm_order(report)[0] in (1, 2)
    assert _llm_order(report)[1:] == [10, 6]  # one draw each: ship ranked first in its draw, tax second
    assert "3 of 3 draws" in report.notes[-1] and "3 kept after the graph check and the union" in report.notes[-1]


def test_a_failed_draw_is_left_out_and_only_all_failing_is_an_error(cart):
    report = review(cart.path, "HEAD~1..HEAD")
    llm_pass(cart.path, report, draws=2, complete=_model("fail", _answer(("tax", 6))))
    assert _llm_order(report) == [6] and "1 of 2 draws" in report.notes[-1]
    with pytest.raises(RuntimeError, match="the model is down"):
        llm_pass(cart.path, review(cart.path, "HEAD~1..HEAD"), draws=2, complete=_model("fail"))


def test_the_cli_passes_both_switches(cart, monkeypatch):
    from click.testing import CliRunner

    from code_intel.cli import cli

    prompts: list[str] = []
    model = _model(_answer(("tax", 6)))
    monkeypatch.setattr("code_intel.review.llm._anthropic_complete", lambda p, m: prompts.append(p) or model(p, m))
    args = ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(cart.path), "--format", "json", "--no-cache", "--llm"]
    out = json.loads(CliRunner().invoke(cli, [*args, "--llm-findings", "3", "--llm-draws", "2"]).stdout)
    assert len(prompts) == 2 and all("Report at most 3 findings" in p for p in prompts)
    assert any("2 of 2 draws" in n for n in out["notes"])


@pytest.mark.parametrize("llm", [True, False])
def test_the_model_of_the_pass_is_named_before_it_is_asked(cart, monkeypatch, llm):
    import click
    from click.testing import CliRunner

    from code_intel.cli import cli

    model = _model(_answer(("tax", 6)))
    monkeypatch.setattr("code_intel.review.llm._anthropic_complete", lambda p, m: click.echo("ASKED", err=True) or model(p, m))
    args = ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(cart.path), "--no-cache", *(["--llm", "--llm-draws", "1"] if llm else [])]
    lines = CliRunner().invoke(cli, args).stderr.splitlines()
    named = [i for i, line in enumerate(lines) if " reads this change, at Anthropic" in line]
    assert len(named) == lines.count("ASKED") == int(llm) and (not llm or named[0] < lines.index("ASKED"))
