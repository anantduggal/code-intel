"""A PR's graph and model consume the same time budget."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from code_intel.review import router
from code_intel.review.model import ChangedSymbol, Report


def _plan(monkeypatch, *, elapsed=0.0, seconds=60.0, dollars=None, high_risk=False):
    report = Report("base", "head", "a", "b")
    report.stats["elapsed_s"] = elapsed
    report.context = SimpleNamespace(added_by_file={"prices.py": {2}}, removed_by_file={})
    if high_risk:
        report.changed = [ChangedSymbol("price", "price", "function", "prices.py", 1, "modified", public=True, callers_outside_diff=2)]
    monkeypatch.setattr(router, "candidates", lambda _: [])
    cost = router.CostModel(latency_s=0, in_tokens_per_s=750, out_tokens=600, out_tokens_per_s=60, checker_s=25, price=(1, 10))
    return router.plan(report, 0, budget=router.Budget(seconds=seconds, dollars=dollars), cost=cost)


def test_graph_time_counts_and_a_free_parallel_draw_cannot_save_wall(monkeypatch):
    assert _plan(monkeypatch, elapsed=15).runs("checker")
    plan = _plan(monkeypatch, elapsed=16)
    assert plan.runs("review") and plan.runs("draw-2")
    assert not plan.runs("checker")


def test_overspent_time_still_honors_the_dollar_budget(monkeypatch):
    plan = _plan(monkeypatch, high_risk=True, elapsed=61, dollars=0.02)
    assert plan.runs("review") and plan.runs("checker")
    assert plan.notes and not plan.runs("draw-2")
    assert plan.to_dict()["est"]["dollars"] <= 0.02


def test_actual_model_latency_displaces_only_the_unstarted_checker(monkeypatch):
    plan = _plan(monkeypatch)
    assert plan.runs("checker")
    assert not router.admit_checker(plan, elapsed_s=36, findings=1)
    assert not plan.to_dict()["checker"]
    assert plan.runs("review")


def test_tight_budget_keeps_a_required_checker_and_records_the_overrun(monkeypatch):
    plan = _plan(monkeypatch, high_risk=True)
    assert router.admit_checker(plan, elapsed_s=59, findings=1)
    assert plan.notes


def test_no_candidates_never_calls_a_checker(monkeypatch):
    plan = _plan(monkeypatch, high_risk=True)
    assert not router.admit_checker(plan, elapsed_s=10, findings=0)
    assert not plan.runs("checker")


@pytest.mark.parametrize("seconds", [None, 60.0])
def test_exact_fit_and_unlimited_budget_keep_the_check(monkeypatch, seconds):
    plan = _plan(monkeypatch, seconds=seconds)
    assert router.admit_checker(plan, elapsed_s=35, findings=2)


@pytest.mark.parametrize("seconds", [-1, float("inf"), float("nan")])
def test_invalid_time_cannot_disable_the_budget(monkeypatch, seconds):
    with pytest.raises(ValueError, match="time budget"):
        _plan(monkeypatch, seconds=seconds)


@pytest.mark.parametrize(("extra", "draws"), [([], 1), (["--draws", "3"], 3)])
def test_cli_timed_draws_and_no_empty_checker(git_repo, monkeypatch, tmp_path, extra, draws):
    import json

    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.review import backend

    repo = git_repo("catalog")
    repo.write("prices.py", "def price(amount):\n    return amount\n")
    repo.commit("base")
    repo.write("prices.py", "def price(amount):\n    return amount + 1\n")
    repo.commit("adjust price")
    prompts = []
    monkeypatch.setattr(backend, "pick", lambda _: ("fake", lambda prompt, _: prompts.append(prompt) or '{"issues": []}'))
    monkeypatch.setattr(backend, "checker", lambda _: ("codex", lambda *_: pytest.fail("no findings to check"), "m"))
    out = tmp_path / "answer.json"
    result = CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--time-budget", "120", "--out", str(out), *extra]
    )
    assert result.exit_code == 0, result.output
    stats = json.loads(out.read_text())["stats"]
    plan = stats["plan"]
    assert plan["draws"] == len(prompts) == draws
    assert not plan["checker"] and plan["budget"]["seconds"] == 120
    assert plan["elapsed_before_plan_s"] > 0
    assert {"model_s", "prompt_s", "ground_s"} <= stats["timings"].keys()


def test_routing_off_the_checker_preserves_caller_evidence(git_repo, monkeypatch):
    from time import perf_counter

    from code_intel.review.cli import _admit
    from code_intel.review.engine import review
    from code_intel.review.issues import Answer, Issue

    repo = git_repo("parser")
    repo.write("reader.py", "def _parse(value):\n    return value\n\ndef read():\n    return _parse('ok')\n")
    repo.commit("base")
    repo.write("reader.py", "def _parse(value):\n    return value.strip()\n\ndef read():\n    return _parse('ok')\n")
    repo.commit("strip input")
    report = review(repo.path, "HEAD~1..HEAD")
    claim = {"parameter": "value", "condition": "none"}
    issue = Issue("major", "reader.py", 2, "Null input fails", symbol="_parse", input_claim=claim)
    answer = Answer(issues=[issue])
    plan = _plan(monkeypatch, elapsed=16)
    assert not _admit(report, answer, plan, perf_counter())
    assert answer.unreachable == answer.unverified == 1
    assert answer.issues == [issue] and issue.proof == "minor" and issue.severity == "low"
    assert "UNREACHABLE INPUT" in issue.why and issue.evidence[0].line == 5
