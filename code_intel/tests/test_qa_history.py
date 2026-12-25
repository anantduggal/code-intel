"""A fix that a change touches is no finding; one that wrote the line of a proven break is named with it (code_intel/qa/history.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.pr.review_post import comment_body
from code_intel.review import backend
from code_intel.review.describe import Ancestry, check_description, parse, why_of_lines
from code_intel.review.engine import review
from code_intel.review.issues import Issue, as_one
from code_intel.review.model import Finding, Report
from code_intel.tests import test_review_checks as base
from code_intel.tests.conftest import GitRepo
from code_intel.tests.test_review_describe import GUARD, _add_guard


@pytest.fixture
def shop(git_repo):
    """The review checks' shop repository (shop/pricing.py and its callers), at one commit."""
    repo = git_repo("shop")
    for path, text in (
        ("pyproject.toml", base.PYPROJECT),
        ("shop/__init__.py", base.INIT),
        ("shop/pricing.py", base.PRICING),
        ("shop/orders.py", base.ORDERS),
        ("tests/test_orders.py", base.TESTS),
    ):
        repo.write(path, text)
    repo.commit("shop")
    return repo


def _function(name: str, guard: str = "") -> str:
    return f"def {name}(value):\n{guard}    return round(value, 2)\n"


def _shallow(shop, depth: int) -> Path:
    """A clone that holds only the last *depth* commits, as a CI job's often does."""
    to = shop.path.parent / f"depth-{depth}"
    subprocess.run(["git", "clone", "-q", "--depth", str(depth), shop.path.as_uri(), str(to)], check=True, capture_output=True)
    return to


# What each file's guard came from. One later commit rewrites the first, takes the others away and brings back what the last one took out.
FIXES = {
    "rewritten": "Fix crash on None rates",
    "removed": "Fix crash on None prices (#12)",
    "typing": "fix mypy typing errors",
    "no_fix": "Default missing prices to 0 (#14)",
}
OLD = "    total = value - value * 0.05 - value * 0.01\n"


@pytest.fixture(scope="module")
def touched(tmp_path_factory) -> tuple[Path, dict[str, str], Report]:
    """(repository, the commit of each guard, the review of the change that touches what all of them wrote)"""
    repo = GitRepo(tmp_path_factory.mktemp("shop"))
    repo.write("pyproject.toml", base.PYPROJECT)
    repo.write("shop/__init__.py", "")
    for name in FIXES:
        repo.write(f"shop/{name}.py", _function(name))
    repo.write("shop/again.py", _function("again", OLD + "    value = total\n"))
    repo.commit("shop")
    commits = {}
    for name, message in FIXES.items():
        repo.write(f"shop/{name}.py", _function(name, GUARD))
        commits[name] = repo.commit(message)
    repo.write("shop/again.py", _function("again"))
    commits["again"] = repo.commit("Fix wrong discount on carts")
    for name in FIXES:
        repo.write(f"shop/{name}.py", _function(name, "    value = value if value is not None else 0\n" if name == "rewritten" else ""))
    repo.write("shop/again.py", _function("again", OLD + "    value = total\n"))
    repo.commit("Simplify the prices")
    return repo.path, commits, review(repo.path, "HEAD~1..HEAD")


def test_a_fix_that_is_touched_is_no_finding(touched):
    _, commits, report = touched
    said = repr([f.to_dict() for f in report.findings])
    assert not [name for name, sha in commits.items() if sha[:8] in said] and "written_by" not in said


def test_nor_does_the_description_have_to_defend_it(touched):
    repo, commits, report = touched
    described = check_description(report, parse("Shorter.", "test"), repo=repo)
    why = {f.facts["commit"] for f in described if f.rule == "description-why"}
    assert why == {commits["no_fix"], commits["typing"]}  # a commit with another reason is still asked for
    assert {f.severity for f in described if f.rule == "description-unclaimed-change"} <= {"info"}  # nothing loud is left behind it


ORDERS = """from shop.prices import Price, Shelf, rate


def order(price: Price):
    return Shelf(price, 2), rate(price.net, 2)
"""
PRICES = """from dataclasses import dataclass


@dataclass
class Price:
    gross: float
    net: float


class Shelf:
    def __init__(self, price, digits):
        self.price = price


def rate(value, digits):
    share = 1 - value / 100
    return round(share, 2)
"""
FIELD, SHELF, RATE = "    net: float\n", "    def __init__(self, price, digits):", "def rate(value, digits):"
#: What goes while orders.py still uses it -> (the rule, the line that a fix wrote, what stands for it after the change, the other files then)
BREAKS: dict[str, tuple[str, str, str, dict[str, str]]] = {
    "a parameter": ("broken-call", RATE, "def rate(value):", {}),
    "a constructor's parameter": ("broken-call", SHELF, "    def __init__(self, price):", {}),
    "a function": ("removed-still-referenced", PRICES[PRICES.index(RATE) :], "", {}),
    "a function's name": ("removed-still-referenced", RATE, "def rate_of(value, digits):", {}),
    "a field": ("field-contract", FIELD, "", {}),
}


def _broken(repo: GitRepo, rule: str, fixed: str, after: str, others: dict[str, str], message: str, prices: str = PRICES) -> Finding:
    """The review's finding of a break, where a commit with this message wrote the lines that go."""
    repo.write("shop/__init__.py", "")
    repo.write("shop/prices.py", prices.replace(fixed, "# not yet\n"))
    repo.commit("shop")
    repo.write("shop/prices.py", prices)
    repo.write("shop/orders.py", ORDERS)
    repo.commit(message)
    repo.git("commit", "-q", "--amend", "--no-edit", "--date=2026-01-03T12:00:00")  # made anew today
    for path, text in {"shop/prices.py": "# Below this line each has another number.\n" + prices.replace(fixed, after), **others}.items():
        repo.write(path, text)
    repo.commit("Simplify the prices")
    [found] = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == rule]
    return found


@pytest.mark.parametrize("what", BREAKS)
def test_the_fix_that_wrote_the_line_of_a_break_is_named_with_it(git_repo, what):
    fixed, plain = git_repo("fixed"), git_repo("plain")
    found, other = _broken(fixed, *BREAKS[what], "Fix wrong rates (#12)"), _broken(plain, *BREAKS[what], "Rates with digits (#12)")
    sha = fixed.git("log", "-1", "--format=%h", "--abbrev=8", "HEAD~1")
    line = 1 + PRICES[: PRICES.index(BREAKS[what][1])].count("\n")
    said = f'The line that goes, shop/prices.py:{line} before this change, was written on 2026-01-03 by {sha} "Fix wrong rates (#12)".'
    assert (found.message, "written_by" in other.facts) == (f"{other.message} {said}", False)
    assert found.evidence == other.evidence  # each is a place that breaks: for the model, for the grade and in the count
    assert (found.severity, found.confidence, found.title) == (other.severity, other.confidence, other.title)
    assert said in comment_body(found.to_dict())


def test_a_review_shows_it_with_the_issue(git_repo):
    repo = git_repo("shop")
    said = _broken(repo, *BREAKS["a parameter"], "Fix wrong rates (#12)").facts["written_by"]
    for form in ("text", "markdown"):
        shown = CliRunner().invoke(cli, ["review", "--repo", str(repo.path), "HEAD~1..HEAD", "--no-model", "--format", form]).output
        assert said in " ".join(shown.split()), form


REST, FUNCTION = PRICES[: PRICES.index(RATE)], PRICES[PRICES.index(RATE) :]
LONG = FUNCTION.replace(RATE, "def rate(\n    value,\n    digits,\n):")
SHORTER, INNER = LONG.replace("    digits,\n", ""), "    def inner(x, y=1):"
WITH_INNER = f"):\n{INNER}\n        return x\n"
IMPORTED = "from shop.base import (\n    net_of,\n    rate,\n)\n"
OVERRIDE = "    def cost(self):\n        return 0\n"
SHELVES = f"\n\nclass Base:\n{OVERRIDE.replace('0', '1')}\n\nclass Low(Base):\n    low = True\n\n{OVERRIDE}\n\ndef cost_of(shelf: Base):\n    return shelf.cost()\n"
#: What a fix wrote and the finding is not to say -> (the prices, the severity, the rule, the lines of the fix, what stands for them then, the files then)
SILENT: dict[str, tuple[str, str, str, str, str, dict[str, str]]] = {
    "the first line of a longer signature stays, also where the function moves": (
        REST + LONG, "error", "broken-call", LONG, "", {"shop/prices.py": SHORTER + "\n\n" + REST},
    ),
    "another function begins on the line that changes": (
        REST + LONG.replace("):\n", WITH_INNER), "error", "broken-call", INNER, "",
        {"shop/prices.py": REST + SHORTER.replace("):\n", WITH_INNER.replace("y=1", "y=2"))},
    ),
    "a function moves to another file as it is": (PRICES, "error", "removed-still-referenced", FUNCTION, "", {"shop/rates.py": FUNCTION}),
    "a longer import loses a name and moves": (
        IMPORTED + REST, "error", "removed-still-referenced", IMPORTED, "", {"shop/prices.py": REST + "\n\n" + IMPORTED.replace("    rate,\n", "")},
    ),
    "another definition of the name comes, the first stays": (
        PRICES, "error", "broken-call", RATE, "", {"shop/prices.py": PRICES + "\n\ndef rate(value):\n    return value\n"},
    ),
    "no break is shown, the method of the base may do as well": (PRICES + SHELVES, "warning", "override-drift", OVERRIDE, "", {}),
}  # fmt: skip


@pytest.mark.parametrize("why", SILENT)
def test_no_fix_is_named_where_its_line_stays_or_is_not_the_one(git_repo, why):
    repo = git_repo("shop")
    prices, severity, rule, fixed, after, others = SILENT[why]
    repo.write("shop/base.py", "def net_of(value):\n    return value\n\n\n" + FUNCTION)
    found = _broken(repo, rule, fixed, after, others, "Fix wrong rates", prices)
    assert (found.severity, "written_by" in found.facts) == (severity, False)


def test_the_person_is_told_and_the_model_that_reviews_is_not(git_repo, monkeypatch):
    repo, asked = git_repo("shop"), []
    said = _broken(repo, *BREAKS["a parameter"], "Fix wrong rates (#12)").facts["written_by"]
    claim = {"path": "shop/orders.py", "line": 5, "what": "order() gives rate() one value too many.", "severity": "high", "confidence": 9}
    answers = {
        "claude": {"verdict": "bug", "walk": [], "issues": [claim | {"symbol": "order", "evidence": [], "fix": ""}]},
        "codex": {"verdicts": []},
    }

    def stand_in(name):
        return lambda prompt, _model: asked.append((name, prompt)) or json.dumps(answers[name])

    monkeypatch.setattr(backend, "pick", lambda _name: ("claude", stand_in("claude")))
    monkeypatch.setattr(backend, "checker", lambda _name: ("codex", stand_in("codex"), "checker"))
    how = ["--no-cache", "--backend", "claude"]
    shown = CliRunner().invoke(cli, ["review", "--repo", str(repo.path), "HEAD~1..HEAD", *how]).output
    assert said in " ".join(shown.split())
    assert {name for name, _ in asked} == {"claude", "codex"} and not [name for name, prompt in asked if "Fix wrong rates" in prompt]


def test_it_stays_with_the_issue_when_the_model_reports_the_same_failure():
    ours, theirs = Issue("blocker", "a.py", 1, "It breaks.", written_by="Said."), Issue("minor", "a.py", 1, "It ends in a TypeError.")
    ours.severity, theirs.severity = "low", "high"  # so it is told in the words of the model
    told = as_one(ours, theirs)
    assert (told.what, told.written_by) == ("It ends in a TypeError.", "Said.")


def test_of_many_breaks_in_a_file_each_is_told_its_fix(git_repo):
    repo, names = git_repo("shop"), [f"rate_{n}" for n in range(21)]
    first, fixed = ("".join(f"def {name}({given}):\n    return value\n\n\n" for name in names) for given in ("value", "value, digits"))
    repo.write("shop/__init__.py", "")
    for prices, message in ((first, "shop"), (fixed, "Fix wrong rates"), (first, "Simplify the prices")):
        repo.write("shop/prices.py", prices)
        repo.write(
            "shop/orders.py",
            f"from shop.prices import {', '.join(names)}\n\n\ndef order(v):\n" + "".join(f"    {n}(v, 2)\n" for n in names),
        )
        repo.commit(message)
    broken = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "broken-call"]
    assert [len(broken), sum("written_by" in f.facts for f in broken)] == [21, 21]


def test_a_shallow_clone_names_no_fix_where_its_history_starts(git_repo):
    """Git gives every older line to the commit where the clone was cut."""
    repo = git_repo("shop")
    _broken(repo, *BREAKS["a parameter"], "Fix wrong rates")
    said = {
        depth: ["written_by" in f.facts for f in review(_shallow(repo, depth), "HEAD~1..HEAD").findings if f.rule == "broken-call"]
        for depth in (2, 3)
    }
    assert said == {2: [False], 3: [True]}


def test_a_line_that_was_formatted_after_the_cut_has_no_known_author(shop):
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Mail")
    text = (shop.path / "shop/pricing.py").read_text()
    spaced = GUARD.replace(" or ", "  or  ")
    shop.write("shop/pricing.py", text.replace(GUARD, spaced))
    formatted = shop.commit("style: run black")
    line = 1 + text.replace(GUARD, spaced).splitlines(keepends=True).index(spaced)
    assert [r.sha for r in why_of_lines(Ancestry(shop.path, formatted), "shop/pricing.py", [line])] != [formatted]
    assert why_of_lines(Ancestry(_shallow(shop, 2), formatted), "shop/pricing.py", [line]) == []
