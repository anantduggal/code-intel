"""A changed file the graphs lack never stops the review. The review reads that file from its diff and text alone,
every other file keeps its graph context, and the review says which files and why: a line in ``not_in_graph``, one
entry per file in ``stats.not_in_graph``, a note on stderr before any graph is built, and the line in the rendered
review. Only an explicit range with no changes stops the review (exit 2), before any model call."""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.snapshot import SnapshotBuilder
from pipeline.languages.python import PythonPlugin

CART = "def price(item):\n    return item.price\n\n\ndef total(items):\n    return sum(price(i) for i in items)\n"
CART_HEAD = CART.replace("return item.price", "return item.price * item.qty")
ORDERS = "def count(orders):\n    return len(orders)\n"
REPORT = "from shop.orders import count\n\n\ndef summary(orders):\n    return f'{count(orders)} orders'\n"

# a real syntax error; syntax newer than this Python (3.13 type-parameter defaults); a form CPython 3.9+
# parses that the grammar lacks (a starred list in a bare tuple; the parser now reads it, via pipeline.py_recover)
TYPO = CART_HEAD.replace("def total(items):", "def total(items:")
NEWER = CART_HEAD + "\n\ndef first[T = int](items: list[T]) -> T:\n    return items[0]\n"
GAP = CART_HEAD + "\n\ndef pair(item, extra):\n    return item, *[e for e in extra]\n"


@pytest.fixture
def shop(git_repo):
    """A shop repo whose second commit changes ``price``; returns (repo, base sha, head sha)."""
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    base = repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    return repo, base, repo.commit("price counts the quantity")


@pytest.fixture
def two_files(git_repo):
    """A shop repo with cart, orders and a report that calls ``count``; returns (repo, base sha)."""
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("shop/orders.py", ORDERS)
    repo.write("shop/report.py", REPORT)
    return repo, repo.commit("shop")


def review(repo, spec):
    result = CliRunner().invoke(cli, ["review", "--no-model", spec, "--repo", str(repo.path), "--format", "json", "--no-cache"])
    return result.exit_code, json.loads(result.stdout), result.stderr


@pytest.fixture
def model(monkeypatch) -> list[str]:
    """A fake reviewer that finds nothing; returns the prompts it was given."""
    prompts: list[str] = []
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", lambda p, _m: prompts.append(p) or '{"issues": []}'))
    return prompts


def reviewed(repo, base: str, head: str, *extra: str) -> tuple[int, dict[str, Any], str]:
    result = CliRunner().invoke(
        cli,
        [
            "review",
            f"{base}...{head}",
            "--repo",
            str(repo.path),
            "--no-cache",
            "--checker",
            "none",
            "--draws",
            "1",
            "--format",
            "json",
            *extra,
        ],
    )
    return result.exit_code, json.loads(result.stdout), result.stderr


def test_a_review_that_saw_the_change_has_no_problems(shop):
    repo, base, head = shop
    code, data, err = review(repo, f"{base}...{head}")
    assert (code, data["problems"], data["not_in_graph"], err) == (0, [], [], "")
    assert data["summary"]["verdict"] != "incomplete" and data["summary"]["changed_symbols"] >= 1


def test_a_change_in_a_language_whose_grammar_is_missing_is_reviewed_and_names_it(shop, monkeypatch):
    repo, base, head = shop
    monkeypatch.setattr(PythonPlugin, "available", lambda self: False)
    code, data, err = review(repo, f"{base}...{head}")
    assert code == 0 and data["problems"] == [] and data["summary"]["verdict"] == "no-blocking-findings"
    tail = "the python grammar is not installed (shop/cart.py). No graph check or graph context covers them: the review "
    assert data["not_in_graph"] == [
        f"1 changed source file(s) not in the base graph: {tail}reads them from their diff and text alone",
        f"1 changed source file(s) not in the head graph: {tail}reads them from their diff and text alone",
    ]
    assert {(f["path"], f["side"], f["deliberate"]) for f in data["stats"]["not_in_graph"]} == {
        ("shop/cart.py", "base", False),
        ("shop/cart.py", "head", False),
    }
    assert (
        "Note: shop/cart.py will not be in the head graph: the python grammar is not installed; the review reads it "
        "from its diff and text alone"
    ) in err


def test_a_range_whose_base_already_contains_the_head_stops_before_any_model_call(shop, monkeypatch):
    repo, base, head = shop  # head...base: the base side holds the change already, as after a merge
    monkeypatch.setattr(backend, "pick", lambda _name: ("claude", lambda *_: pytest.fail("no model call for an empty range")))
    result = CliRunner().invoke(cli, ["review", f"{head}...{base}", "--repo", str(repo.path), "--format", "json", "--no-cache"])
    data = json.loads(result.stdout)
    assert result.exit_code == 2 and data["summary"]["findings"] == 0 and data["summary"]["verdict"] == "incomplete"
    assert data["problems"] == [
        f"the range {head}...{base} has no changes: base and head hold the same tree (a wrong "
        "base or head? a base branch that already contains the change?)"
    ]
    assert "Error: incomplete review: the range" in result.stderr


def test_a_file_a_path_rule_leaves_out_is_a_note(git_repo):
    repo = git_repo("shop")
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["shop/generated/"]\n')
    repo.write("shop/cart.py", CART)
    repo.write("shop/generated/codes.py", "CODES = 1\n")
    base = repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.write("shop/generated/codes.py", "CODES = 2\n")
    code, data, _ = review(repo, f"{base}...{repo.commit('regenerate')}")
    assert (code, data["problems"], data["not_in_graph"]) == (0, [], [])
    assert any(
        n.startswith("1 changed source file(s) not in the head graph, so not reviewed: a path rule")
        and n.endswith("(e.g. shop/generated/codes.py)")
        for n in data["notes"]
    )
    assert {"path": "shop/generated/codes.py", "side": "head", "deliberate": True}.items() <= data["stats"]["not_in_graph"][0].items()


def test_a_changed_python_file_with_a_syntax_error_is_reviewed_from_its_diff_and_text(two_files, model):
    repo, base = two_files
    repo.write("shop/cart.py", TYPO)
    repo.write("shop/orders.py", ORDERS.replace("len(orders)", "len(orders) - 1"))
    code, data, err = reviewed(repo, base, repo.commit("a typo, and count drops one"))
    assert code == 0 and data["problems"] == [] and data["summary"]["verdict"] == "no-blocking-findings"
    [line] = data["not_in_graph"]  # the true cause: CPython's own error (its wording varies by Python version)
    assert line.startswith(
        "1 changed source file(s) not in the head graph: the Python parser could not read it: CPython rejects it too: SyntaxError: "
    )
    assert line.endswith(
        "(shop/cart.py). No graph check or graph context covers them: the review reads them from their diff and text alone"
    )
    note = "Note: shop/cart.py will not be in the head graph: the Python parser could not read it: CPython rejects it too: "
    assert note in err
    [prompt] = model
    unseen = prompt.split("## Changed files code-intel could not graph", 1)[1]
    assert "### shop/cart.py (head, 6 lines)" in unseen and "    5  def total(items:" in unseen  # its text, numbered
    assert "NOT IN CODE-INTEL'S GRAPH" in prompt  # the model is told code-intel has nothing on that file
    # every other file keeps its graph context: count's caller in report.py reaches the prompt
    assert any(c["path"] == "shop/orders.py" for c in data["changed_symbols"])
    assert "shop/report.py" in prompt.split("## Code graph", 1)[1]
    assert data["stats"]["model_prompt"]["unseen_chars"] > 0 and data["stats"]["code_intel_context"]["injected"]


def test_a_file_the_graphs_will_lack_is_said_before_any_graph_is_built(two_files, monkeypatch):
    repo, base = two_files
    repo.write("shop/cart.py", TYPO)
    head = repo.commit("a typo")

    def unbuilt(*_a, **_k):
        raise RuntimeError("no graph built in this spec")

    monkeypatch.setattr(SnapshotBuilder, "pair", unbuilt)
    result = CliRunner().invoke(cli, ["review", "--no-model", f"{base}...{head}", "--repo", str(repo.path), "--no-cache"])
    assert result.exit_code == 2 and "Error: no graph built in this spec" in result.stderr
    assert "Note: shop/cart.py will not be in the head graph" in result.stderr  # said before the build failed


@pytest.mark.parametrize("head", [NEWER, GAP], ids=["syntax newer than the grammar", "a form the grammar lacks"])
def test_a_changed_python_file_the_parser_may_drop_is_reviewed_whatever_the_parser_does(two_files, model, head):
    repo, base = two_files
    repo.write("shop/cart.py", head)
    code, data, _ = reviewed(repo, base, repo.commit("new syntax"))
    assert code == 0 and data["problems"] == [] and data["summary"]["verdict"] != "incomplete"  # a review, whatever it found
    assert len(model) == 1  # reviewed once, by the model
    for line in data["not_in_graph"]:  # when the parser drops it, the line names CPython's verdict
        assert "shop/cart.py" in line and "CPython" in line


def test_the_rendered_review_shows_the_files_not_in_the_graph(two_files, model):
    repo, base = two_files
    repo.write("shop/cart.py", TYPO)
    result = CliRunner().invoke(
        cli, ["review", f"{base}...{repo.commit('a typo')}", "--repo", str(repo.path), "--no-cache", "--checker", "none", "--draws", "1"]
    )
    assert result.exit_code == 0
    assert "NOT IN THE GRAPH: 1 changed source file(s) not in the head graph" in result.stdout
    assert "text-only change" not in result.stdout  # its symbols are unknown, not absent


def test_a_changed_migration_the_parser_skips_as_generated_is_a_note(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("alembic/versions/0001_cart.py", "def upgrade():\n    pass\n")
    base = repo.commit("cart")
    repo.write("alembic/versions/0001_cart.py", "def upgrade():\n    return None\n")
    code, data, _ = review(repo, f"{base}...{repo.commit('migration')}")
    assert (code, data["problems"], data["not_in_graph"]) == (0, [], [])
    assert any("skips generated code by path" in n and n.endswith("(e.g. alembic/versions/0001_cart.py)") for n in data["notes"])
