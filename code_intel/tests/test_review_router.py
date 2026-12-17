"""The review router: the tier from the change's features, every part valued and costed, and drops under budget."""

from __future__ import annotations

import json

import pytest

from code_intel.review.engine import review
from code_intel.review.router import Budget, CostModel, Features, plan, tier_of

MODELS = """from dataclasses import dataclass


@dataclass
class Order:
    id: int
    total: float


def total_of(order):
    return order.total
"""
PRICED = CostModel(price=(3.0, 15.0))  # an illustrative price table entry: $ per M input / output tokens


@pytest.fixture
def svc(git_repo):
    repo = git_repo("svc")
    repo.write("svc/__init__.py", "")
    repo.write("svc/models.py", MODELS)
    repo.write("README.md", "# svc\n")
    repo.commit("base")
    return repo


def _edit(repo, path: str, old: str, new: str):
    p = repo.path / path
    p.write_text(p.read_text().replace(old, new, 1))
    repo.commit(f"edit {path}")
    return review(repo.path, "HEAD~1..HEAD")


def _decisions(p) -> dict[str, str]:
    return {s.part: s.decision for s in p.steps}


def test_a_docs_only_change_gets_one_draw_and_nothing_else(svc):
    p = plan(_edit(svc, "README.md", "# svc", "# svc, the order service"), diff_chars=200)
    assert (p.tier, p.why, p.draws, p.checks) == ("T0", "only docs files changed", 1, "")
    assert _decisions(p) == {"review": "run", "draw-2": "skipped", "checker": "skipped"}


def test_a_code_change_loads_the_skills_its_kind_of_code_matches(svc):
    p = plan(_edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n"), diff_chars=300)
    assert p.tier == "T1" and p.draws == 2 and p.runs("checker")
    assert [i.name for i in p.items] == ["skill:model-fields"] and "### model-fields" in p.checks


def test_over_a_dollar_budget_the_least_value_per_dollar_goes_first(svc):
    report = _edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n")
    full = plan(report, diff_chars=300, cost=PRICED)
    one_draw = next(s.dollars for s in full.steps if s.part == "review")
    assert one_draw is not None
    p = plan(report, diff_chars=300, cost=PRICED, budget=Budget(dollars=one_draw * 1.2))
    decided = _decisions(p)
    assert decided["draw-2"] == "dropped" and decided["skill:model-fields"] == "run"  # a whole draw vs a few hundred tokens
    assert p.to_dict()["est"]["dollars"] <= one_draw * 1.2


def test_over_a_time_budget_the_checker_goes_unless_the_tier_requires_it(svc):
    report = _edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n")
    p = plan(report, diff_chars=300, budget=Budget(seconds=40))
    assert _decisions(p)["checker"] == "dropped" and "time budget" in next(s.why for s in p.steps if s.part == "checker")


def test_a_part_the_ledger_shows_does_not_pay_is_routed_off_with_no_budget(svc):
    report = _edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n")
    p = plan(report, diff_chars=300, ledger={"skill:model-fields": 0.0, "draw-2": 0.4})
    steps = {s.part: s for s in p.steps}
    assert steps["skill:model-fields"].decision == "dropped" and p.items == []
    assert (steps["draw-2"].value, steps["draw-2"].value_from) == (0.4, "ledger")
    assert steps["checker"].value_from == "prior"


def test_a_dollar_budget_without_a_price_is_recorded_as_not_enforced(svc):
    p = plan(_edit(svc, "svc/models.py", "return order.total", "return order.total + 0"), diff_chars=100, budget=Budget(dollars=0.01))
    assert "dollar budget is not enforced" in p.notes[0] and p.to_dict()["est"]["dollars"] is None


@pytest.mark.parametrize(
    ("features", "tier"),
    [
        (Features(1, 4, "", public=1, hubs=0, callers_outside=3, errors=0), "T2"),  # public reach outside the diff
        (Features(1, 4, "", public=1, hubs=0, callers_outside=0, errors=0), "T1"),  # public, but nothing outside calls it
        (Features(1, 4, "", public=0, hubs=0, callers_outside=0, errors=1), "T2"),  # a graph finding at error severity
        (Features(2, 9, "tests", public=0, hubs=0, callers_outside=0, errors=0), "T0"),
        (Features(0, 0, "", public=0, hubs=0, callers_outside=0, errors=0), "T0"),
    ],
)
def test_the_tier_comes_from_the_change_features_alone(features: Features, tier: str):
    assert tier_of(features)[0] == tier


def test_the_plan_record_is_json_with_its_schema(svc):
    p = plan(_edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n"), diff_chars=300)
    d = json.loads(json.dumps(p.to_dict()))
    assert d["schema"] == "code-intel.review-plan/1" and d["draws"] == 2 and d["checker"] is True
    assert {s["part"] for s in d["steps"]} == {"review", "draw-2", "checker", "skill:model-fields"}


def test_review_with_skills_gives_the_model_the_routed_checks_and_records_the_plan(svc, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.review import backend

    prompts: list[str] = []
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", lambda p, _m: prompts.append(p) or '{"issues": []}'))
    _edit(svc, "svc/models.py", "    total: float\n", "    total: float\n    note: str\n")
    out = tmp_path / "report.json"
    args = ["review", "HEAD~1..HEAD", "--repo", str(svc.path), "--no-cache", "--checker", "none", "--draws", "1"]
    assert CliRunner().invoke(cli, [*args, "--skills", "--out", str(out)]).exit_code == 0
    assert CliRunner().invoke(cli, args).exit_code == 0
    plan_record = json.loads(out.read_text())["stats"]["plan"]
    assert plan_record["tier"] == "T1" and [x["name"] for x in plan_record["loaded"]] == ["skill:model-fields"]
    assert "### model-fields" in prompts[0] and "### model-fields" not in prompts[1]  # off without the flag
