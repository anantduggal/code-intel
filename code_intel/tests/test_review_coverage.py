"""A review that could not see the change says so and fails: it never passes as a clean change with no findings."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from pipeline.languages.python import PythonPlugin

CART = "def price(item):\n    return item.price\n\n\ndef total(items):\n    return sum(price(i) for i in items)\n"
CART_HEAD = CART.replace("return item.price", "return item.price * item.qty")


@pytest.fixture
def shop(git_repo):
    """A shop repo whose second commit changes ``price``; returns (repo, base sha, head sha)."""
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    base = repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    return repo, base, repo.commit("price counts the quantity")


def review(repo, spec):
    result = CliRunner().invoke(cli, ["review", "--no-model", spec, "--repo", str(repo.path), "--format", "json", "--no-cache"])
    return result.exit_code, json.loads(result.stdout), result.stderr


def test_a_review_that_saw_the_change_has_no_problems(shop):
    repo, base, head = shop
    code, data, err = review(repo, f"{base}...{head}")
    assert (code, data["problems"], err) == (0, [], "")
    assert data["summary"]["verdict"] != "incomplete" and data["summary"]["changed_symbols"] >= 1


def test_a_change_in_a_language_whose_grammar_is_missing_fails_and_names_it(shop, monkeypatch):
    repo, base, head = shop
    monkeypatch.setattr(PythonPlugin, "available", lambda self: False)
    code, data, err = review(repo, f"{base}...{head}")
    assert code == 2 and data["summary"]["verdict"] == "incomplete"
    assert data["problems"] == [
        "1 changed source file(s) not in the base graph, so not reviewed: the python grammar is not installed (e.g. shop/cart.py)",
        "1 changed source file(s) not in the head graph, so not reviewed: the python grammar is not installed (e.g. shop/cart.py)",
    ]
    assert "Error: incomplete review: 1 changed source file(s) not in the head graph" in err


def test_a_range_whose_base_already_contains_the_head_fails_instead_of_passing_empty(shop):
    repo, base, head = shop  # head...base: the base side holds the change already, as after a merge
    code, data, err = review(repo, f"{head}...{base}")
    assert code == 2 and data["summary"]["findings"] == 0
    assert data["problems"] == [
        f"the range {head}...{base} has no changes: base and head hold the same tree (a wrong "
        "base or head? a base branch that already contains the change?)"
    ]
    assert "Error: incomplete review: the range" in err


def test_a_file_a_path_rule_leaves_out_is_a_note_not_a_failure(git_repo):
    repo = git_repo("shop")
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["shop/generated/"]\n')
    repo.write("shop/cart.py", CART)
    repo.write("shop/generated/codes.py", "CODES = 1\n")
    base = repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.write("shop/generated/codes.py", "CODES = 2\n")
    code, data, _ = review(repo, f"{base}...{repo.commit('regenerate')}")
    assert (code, data["problems"]) == (0, [])
    assert any(
        n.startswith("1 changed source file(s) not in the head graph, so not reviewed: a path rule")
        and n.endswith("(e.g. shop/generated/codes.py)")
        for n in data["notes"]
    )


def test_a_changed_python_file_that_does_not_parse_fails_instead_of_vanishing(shop):
    repo, _, head = shop
    repo.write("shop/cart.py", CART_HEAD.replace("def total(items):", "def total(items:"))
    code, data, _ = review(repo, f"{head}...{repo.commit('a typo')}")
    assert code == 2  # without this, the file's symbols would read as removed and the review would pass
    [problem] = data["problems"]  # the true cause: CPython's own error (its wording varies by Python version)
    assert problem.startswith(
        "1 changed source file(s) not in the head graph, so not reviewed: the Python parser could not read it: "
        "CPython rejects it too: SyntaxError: "
    )
    assert problem.endswith("(e.g. shop/cart.py)")


def test_a_changed_migration_the_parser_skips_as_generated_is_a_note(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("alembic/versions/0001_cart.py", "def upgrade():\n    pass\n")
    base = repo.commit("cart")
    repo.write("alembic/versions/0001_cart.py", "def upgrade():\n    return None\n")
    code, data, _ = review(repo, f"{base}...{repo.commit('migration')}")
    assert (code, data["problems"]) == (0, [])
    assert any("skips generated code by path" in n and n.endswith("(e.g. alembic/versions/0001_cart.py)") for n in data["notes"])
