"""A review asks git each thing once, however many functions the change touches."""

from __future__ import annotations

import subprocess
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from code_intel.qa.history import check_undoes_recent_fix
from code_intel.review.checks import ALL_CHECKS
from code_intel.review.context_sections import history
from code_intel.review.describe import check_description, parse
from code_intel.review.engine import review
from code_intel.review.facts import history_facts
from code_intel.review.model import Report

FUNCTIONS = 8


def _module(guarded: int, call: str = "load(value)") -> str:
    """Functions of which the first *guarded* have a guard, each in a block of its own."""
    guard = "    if value is None:\n        return 0\n"
    return "def load(value):\n    return value\n" + "".join(
        f"\n\ndef price_{n}(value):\n{guard if n < guarded else ''}    first = {call}\n    return first\n" for n in range(FUNCTIONS)
    )


@pytest.fixture
def shop(git_repo):
    """A module whose guards came in one by one, each with a fix of its own, and which a formatter went over afterwards."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/prices.py", _module(0))
    repo.commit("shop")
    for n in range(1, FUNCTIONS + 1):
        repo.write("shop/prices.py", _module(n))
        repo.commit(f"Fix crash on a missing price, #{n}")
    repo.write("shop/prices.py", _module(FUNCTIONS, "load( value )"))
    repo.commit("a hand that likes spaces")
    repo.write("shop/prices.py", _module(FUNCTIONS))
    repo.commit("style: run black")
    return repo


def _without_guards(repo: Any, functions: int) -> None:
    """The change under review: the first *functions* lose their guard and what the formatter wrote."""
    text = _module(FUNCTIONS).split("\n\n\ndef price_")
    bare = _module(0, "value").split("\n\n\ndef price_")
    repo.write("shop/prices.py", "\n\n\ndef price_".join([text[0], *bare[1 : functions + 1], *text[functions + 1 :]]))
    repo.commit("simplify")


def _review(repo: Path) -> Report:
    return review(repo, "HEAD~1..HEAD", checks=ALL_CHECKS)


def _said(repo: Path, report: Report) -> dict[str, Any]:
    """All that a review says of the history of the lines that the change takes away."""
    assert report.context is not None
    return {
        "undone": [f.to_dict() for f in check_undoes_recent_fix(report.context)],
        "why": [f.to_dict() for f in check_description(report, parse("Simplify.", "test"), repo=repo)],
        "facts": [f.to_dict() for f in history_facts(repo, report)],
        "history": history(report.context).text,
    }


@pytest.fixture
def asked(monkeypatch) -> list[tuple[str, ...]]:
    """What git is asked, each question with all its words."""
    questions: list[tuple[str, ...]] = []
    begin: Callable[..., None] = subprocess.Popen.__init__

    def noted(self: Any, args: Any, *rest: Any, **more: Any) -> None:
        if not isinstance(args, str) and args[0] == "git":
            questions.append(tuple(map(str, args[1:])))
        begin(self, args, *rest, **more)

    monkeypatch.setattr(subprocess.Popen, "__init__", noted)
    return questions


def _about_the_past(questions: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    return [q for q in questions if {"--git-path", "-s"} & set(q) or any(word.endswith(".git-blame-ignore-revs") for word in q)]


def test_what_does_not_depend_on_the_function_is_asked_once(shop, asked) -> None:
    counts = []
    for functions in (2, FUNCTIONS):
        _without_guards(shop, functions)
        asked.clear()
        assert _said(shop.path, _review(shop.path))["why"]
        twice = {q: n for q, n in Counter(_about_the_past(asked)).items() if n > 1}
        assert not twice
        counts.append(sum("--git-path" in q or any(word.endswith("-revs") for word in q) for q in asked))
        blames = [q for q in asked if "blame" in q]
        assert len(blames) == len(set(blames))
        shop.write("shop/prices.py", _module(FUNCTIONS))
        shop.commit("back")
    assert counts == [2, 2]  # whether the clone is cut, and which commits the project lists


def test_a_file_of_a_commit_starts_no_program_of_its_own(shop, asked) -> None:
    _without_guards(shop, FUNCTIONS)
    asked.clear()
    _said(shop.path, _review(shop.path))
    assert not [
        q for q in asked if "show" in q and any(":" in word and not word.startswith("-") for word in q if "ignore-revs" not in word)
    ]


def test_two_reviews_at_the_same_time_say_what_each_says_alone(shop, git_repo) -> None:
    other = git_repo("other")
    other.write("shop/__init__.py", "")
    other.write("shop/prices.py", _module(0))
    other.commit("shop")
    other.write("shop/prices.py", _module(FUNCTIONS))
    other.commit("Fix all prices at once, #99")
    _without_guards(shop, FUNCTIONS)
    _without_guards(other, 3)
    alone = [_said(repo.path, _review(repo.path)) for repo in (shop, other)]
    assert "#99" in str(alone[1]) and "#99" not in str(alone[0])
    paths = [shop.path, other.path] * 2
    reports = [_review(path) for path in paths]
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(_said, paths, reports)) == alone * 2
