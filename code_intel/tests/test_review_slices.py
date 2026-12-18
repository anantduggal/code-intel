"""``code-intel review --reach-order facts``: the code outside the diff the model reads, the symbols the graph's
findings point at first (code_intel.review.slices), the default order unchanged."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend, slices
from code_intel.review.engine import review
from code_intel.review.reach import changed_symbols, reach_context, walk

CART = "def _add(items):\n    return sum(items)\n\n\ndef total(items):\n    return _add(items)\n"
CART_HEAD = (
    "def _add(items):\n    return sum(items)\n\n\ndef total(items):\n    if not items:\n        return None\n    return _add(items)\n"
)
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"


@pytest.fixture
def shop(git_repo):
    """``total`` now returns None: a contract change, whose at-risk caller ``checkout`` sits in another file. The walk
    reaches ``_add`` (a callee, one hop) and ``checkout`` (a caller, one hop); nearest first puts the callee first."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


def _headings(text: str) -> list[str]:
    return [line.split("`")[3] for line in text.splitlines() if line.startswith("#### hop ")]


def run(shop, *extra):
    res = CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--no-model", "--reach", "--format", "json", *extra]
    )
    assert res.exit_code == 0, res.stderr
    return json.loads(res.stdout)


def test_facts_order_shows_the_caller_a_contract_change_puts_at_risk_before_the_nearer_callee(shop):
    default, ranked = run(shop), run(shop, "--reach-order", "facts")
    graph = [f["rule"] for f in ranked["findings"] if not f["rule"].startswith("in-symbol-")]  # in-symbol: the body's own facts
    assert graph == ["contract-change"]  # its evidence: the caller at shop/api.py:5
    assert _headings(default["reach"]) == ["_add", "checkout"]  # nearest first: callees before callers
    assert _headings(ranked["reach"]) == ["checkout", "_add"]  # the caller the graph's finding names, first
    assert ranked["reach"].startswith("Code outside the diff, the symbols graph findings point at first, then nearest first")
    assert default["reach"].startswith("Code outside the diff, nearest first")  # the default is unchanged
    top = [{"symbol": "checkout", "hop": 1, "direction": "caller", "facts": ["contract-change"]}]  # why it came first
    assert ranked["stats"]["reach_order"] == {"order": "facts", "reached": 2, "with_facts": 1, "edge_order": [], "top": top}
    assert "reach_order" not in default["stats"]


def test_a_model_run_keeps_the_order_and_its_reasons_beside_the_facts_blocks_stats(shop, monkeypatch):
    """A model run packs the facts block after the reach text and writes stats.evidence; the order's own key stays."""
    prompts: list[str] = []

    def complete(prompt, _model):
        prompts.append(prompt)
        return json.dumps({"walk": [], "issues": []})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    res = CliRunner().invoke(
        cli,
        [
            "review",
            "HEAD~1..HEAD",
            "--repo",
            str(shop.path),
            "--no-cache",
            "--checker",
            "none",
            "--draws",
            "1",
            "--format",
            "json",
            "--reach-order",
            "facts",
        ],
    )
    assert res.exit_code == 0, res.stderr
    stats = json.loads(res.stdout)["stats"]
    assert stats["reach_order"]["top"][0]["symbol"] == "checkout" and "available" in stats["evidence"]
    assert prompts[0].index("`checkout`") < prompts[0].index("`_add`")  # the model reads the caller first


def test_the_facts_order_with_nothing_to_order_is_refused():
    res = CliRunner().invoke(cli, ["review", "--no-model", "--reach-order", "facts"])
    assert res.exit_code == 2 and "needs --reach or a model" in res.stderr


def test_the_edge_kind_a_symbol_was_reached_by_orders_it_after_the_graph_facts(shop):
    report = review(shop.path, "HEAD~1..HEAD")
    ix = report.context.hix
    reached = {r.sid.split(":")[1]: r for r in walk(ix, changed_symbols(report.context))}
    assert {name: slices.edge_kinds(ix, r) for name, r in reached.items()} == {"_add": {"call"}, "checkout": {"caller"}}
    by_kind = slices.fact_rank(report, edge_order=("call", "caller"))
    assert by_kind(reached["_add"]) == (0, 0) and by_kind(reached["checkout"]) == (-1, 1)  # facts outrank the kind
    report.findings = []  # no fact: the kind of edge decides, then the hop
    plain = slices.fact_rank(report, edge_order=("caller", "call"))
    assert _headings(reach_context(report.context, 8_000, rank=plain)) == ["checkout", "_add"]
    assert _headings(reach_context(report.context, 8_000, rank=slices.fact_rank(report))) == ["_add", "checkout"]


def test_a_finding_about_a_reached_symbol_counts_and_one_outside_the_fact_rules_does_not(shop):
    report = review(shop.path, "HEAD~1..HEAD")
    reached = {r.sid.split(":")[1]: r for r in walk(report.context.hix, changed_symbols(report.context))}
    finding = report.findings[0]
    finding.evidence, finding.symbol = [], reached["_add"].sid  # about _add, no site
    assert slices.fact_rank(report)(reached["_add"])[0] == -1
    finding.rule = "new-dead-code"  # not a rule about code the change can break
    assert slices.fact_rank(report)(reached["_add"])[0] == 0


def test_a_large_symbol_ranked_first_keeps_its_share_and_the_next_symbols_still_show(git_repo):
    """The fact-carrying caller is 400 lines long: it is cut after its share (reach.SYMBOL_TOKENS), so the budget still
    holds the callee after it."""
    repo = git_repo("shop")
    big = API.replace("    return total(items) + 1\n", "    n = total(items) + 1\n" + "    n += 1\n" * 400 + "    return n\n")
    for path, text in (("shop/__init__.py", ""), ("shop/cart.py", CART), ("shop/api.py", big)):
        repo.write(path, text)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    text = run(repo, "--reach-order", "facts")["reach"]
    assert _headings(text) == ["checkout", "_add"]
    assert "more lines, to shop/api.py:406" in text and "2 of 2 symbols" in text
