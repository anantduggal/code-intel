"""The reviewer's graph evidence, checked against planted changes in a small Python package."""

import json
import logging

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review.engine import review
from code_intel.review.llm import llm_pass
from code_intel.review.model import Evidence, Finding
from code_intel.review.pack import pack_context

CHECKOUT = """import shop.tax as rates


def total(price):
    return rates.rate(price) + fee(price)


def fee(price):
    return 1
"""


@pytest.fixture
def shop(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/tax.py", "def rate(amount):\n    return amount * 2\n")
    repo.write("shop/checkout.py", CHECKOUT)
    repo.write("shop/orders.py", "from shop.checkout import total\n\ndef quote(price):\n    return total(price)\n")
    repo.write("shop/other.py", "def unused():\n    return 0\n")
    repo.write("tests/test_orders.py", "from shop.orders import quote\n\ndef test_quote():\n    assert quote(2) == 5\n")
    repo.commit("base")
    repo.write("shop/checkout.py", CHECKOUT.replace("rates.rate(price)", "rates.rate(price + 1)"))
    repo.commit("adjust total")
    return repo


def _review(repo):
    return review(repo.path, "HEAD~1..HEAD", checks=())


def _fact_count(text):
    return sum(line.startswith(("  - caller:", "  - callee", "  - override:", "  - test")) for line in text.splitlines())


def test_prompt_carries_an_aliased_callee_calling_line_and_reaching_test(shop):
    report = _review(shop)
    prompts = []

    def fake(prompt, model):
        prompts.append(prompt)
        return '{"findings": []}'

    llm_pass(shop.path, report, complete=fake)
    [prompt] = prompts
    assert "callee from line 5: shop/tax.py:1 rate [outside diff]: def rate(amount)" in prompt
    assert "shop/orders.py:4 in quote [outside diff]: return total(price)" in prompt
    assert "test: tests/test_orders.py::test_quote" in prompt
    assert "shop/other.py" not in prompt
    assert not report.findings


def test_cli_counts_the_facts_in_the_actual_context(shop):
    args = ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-model", "--context", "--format", "json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    counts = data["stats"]["evidence"]
    assert counts["available"] == counts["shown"] == _fact_count(data["context"]) == 4
    assert counts["cross_file"] == {"available": 3, "shown": 3, "dropped": {}}
    assert counts["by_kind"]["callee"]["shown"] == 2


def test_budget_keeps_cross_file_sites_before_local_facts_and_records_each_drop(shop, caplog):
    report = _review(shop)
    with caplog.at_level(logging.DEBUG, logger="code_intel.review.evidence"):
        text = pack_context(report, report.context, max_chars=165)
    counts = report.stats["evidence"]
    assert len(text) <= 165
    assert "shop/tax.py:1 rate" in text and "checkout.py:8 fee" not in text
    assert counts["shown"] == counts["cross_file"]["shown"] == 1
    assert counts["dropped"] == {"character_budget": 3}
    assert "1/4 graph facts shown" in text
    assert "shop/orders.py" in caplog.text and "character_budget" in caplog.text


def test_tiny_budgets_never_overflow_and_repacking_replaces_prior_counts(shop):
    report = _review(shop)
    full = pack_context(report, report.context)
    for cap in (0, 1, 30, 85, 121, 200, 240, 512):
        text = pack_context(report, report.context, max_chars=cap)
        assert len(text) <= cap
        counts = report.stats["evidence"]
        assert counts["shown"] == _fact_count(text)
        assert counts["shown"] + sum(counts["dropped"].values()) == counts["available"]
    assert pack_context(report, report.context) == full
    assert report.stats["evidence"]["dropped"] == {}


def test_explicit_caller_limit_never_disables_callees_or_tests(shop):
    report = _review(shop)
    text = pack_context(report, report.context, callers_per_symbol=0)
    assert "  - caller:" not in text
    assert "shop/tax.py:1 rate" in text and "test_quote" in text
    assert report.stats["evidence"]["dropped"] == {"caller_limit": 1}


def test_every_test_and_call_site_can_reach_the_pack_beyond_the_summary_limits(shop):
    calls = [f"def test_total_{i}():\n    assert total({i})" for i in range(10)]
    shop.write("tests/test_totals.py", "from shop.checkout import total\n\n" + "\n\n".join(calls))
    shop.commit("more tests")
    shop.write("shop/checkout.py", CHECKOUT)
    shop.commit("restore total")
    report = _review(shop)
    [symbol] = report.changed
    assert len(symbol.tests) == 5
    text = pack_context(report, report.context)
    for i in range(10):
        assert f"tests/test_totals.py::test_total_{i}" in text
        assert f"tests/test_totals.py:{4 + 3 * i} in test_total_{i}" in text
    assert report.stats["evidence"]["by_kind"]["caller"]["shown"] == 11


def test_overrides_include_both_directions_and_exclude_an_unrelated_method(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/base.py", "class Base:\n    def price(self):\n        return 1\n")
    middle = "from shop.base import Base\n\nclass Sale(Base):\n    def price(self):\n        return 2\n"
    repo.write("shop/sale.py", middle)
    repo.write("shop/rush.py", "from shop.sale import Sale\n\nclass Rush(Sale):\n    def price(self):\n        return 3\n")
    repo.write("shop/unrelated.py", "class Other:\n    def price(self):\n        return 4\n")
    repo.commit("pricing")
    repo.write("shop/sale.py", middle.replace("return 2", "return 5"))
    repo.commit("edit method body")
    report = _review(repo)
    text = pack_context(report, report.context)
    assert "shop/base.py:2 overrides Base.price" in text
    assert "shop/rush.py:4 overridden by Rush.price" in text
    assert "Other.price" not in text
    assert report.stats["evidence"]["by_kind"]["override"]["shown"] == 2


def test_removed_symbol_uses_base_source_even_if_caller_was_deleted(shop):
    shop.write("shop/checkout.py", "def fee(price):\n    return 1\n")
    shop.write("shop/orders.py", "")
    shop.commit("remove order flow")
    report = _review(shop)
    text = pack_context(report, report.context)
    assert "shop/checkout.py:4 [base]" in text
    assert "shop/orders.py:4 in quote: return total(price)" in text
    assert "shop/tax.py:1 rate" in text


def test_no_edges_produce_no_relationships_or_omissions(git_repo):
    repo = git_repo()
    repo.write("solo.py", "def answer():\n    return 1\n")
    repo.commit("one")
    repo.write("solo.py", "def answer():\n    return 2\n")
    repo.commit("two")
    report = _review(repo)
    text = pack_context(report, report.context)
    assert _fact_count(text) == 0 and "graph facts shown" not in text
    assert report.stats["evidence"]["available"] == 0


def test_oversized_hunk_cannot_hide_another_symbols_callee(shop):
    shop.write("shop/other.py", "def unused():\n    return " + "1" * 600 + "\n")
    shop.write("shop/checkout.py", CHECKOUT)
    shop.commit("two edits")
    report = _review(shop)
    report.changed.reverse()
    text = pack_context(report, report.context, max_chars=300)
    assert len(text) <= 300
    assert "shop/tax.py:1 rate" in text
    assert "1" * 600 not in text


def test_name_match_is_a_hint_and_never_claims_a_path(shop):
    shop.write("tests/test_unrelated.py", "def test_total():\n    assert True\n")
    shop.commit("unrelated name")
    shop.write("shop/checkout.py", CHECKOUT)
    shop.commit("restore total")
    report = _review(shop)
    text = pack_context(report, report.context)
    assert "test hint: tests/test_unrelated.py::test_total (name)" in text
    assert "test: tests/test_unrelated.py" not in text
    assert report.stats["evidence"]["by_kind"]["test hint"]["shown"] == 1


def test_repeated_graph_edge_counts_once_but_distinct_call_lines_survive(shop):
    shop.write("shop/orders.py", "from shop.checkout import total\n\ndef quote(price):\n    total(price)\n    return total(price)\n")
    shop.commit("another call")
    shop.write("shop/checkout.py", CHECKOUT)
    shop.commit("restore total")
    report = _review(shop)
    [symbol] = report.changed
    ix = report.context.hix
    ix.incoming[symbol.id].append(ix.callers(symbol.id)[0])
    text = pack_context(report, report.context)
    assert text.count("shop/orders.py:4 in quote") == 1
    assert text.count("shop/orders.py:5 in quote") == 1
    assert report.stats["evidence"]["by_kind"]["caller"]["available"] == 2


@pytest.mark.parametrize("listed", [True, False])
def test_graph_finding_includes_its_first_three_evidence_lines_even_without_a_symbol(shop, listed):
    report = _review(shop)
    finding = Finding("broken-call", "warning", 0.9, "check caller", "", "shop/checkout.py", 5)
    finding.symbol = report.changed[0].id if listed else ""
    finding.evidence = [Evidence("src.py", n, "reads value", f"read({n})") for n in range(1, 5)]
    report.findings = [finding]
    text = pack_context(report, report.context)
    assert text.count("check caller") == 1
    assert "src.py:1 reads value | read(1)" in text
    assert "src.py:3 reads value | read(3)" in text and "src.py:4" not in text
    assert len(pack_context(report, report.context, max_chars=165)) <= 165
