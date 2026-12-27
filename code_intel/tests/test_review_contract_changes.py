"""Contract changes checked where callers use them: None returns, generators and raised exceptions, across files."""

from __future__ import annotations

import pytest

from code_intel.review import flows, views
from code_intel.review.contract_changes import check_contracts
from code_intel.review.engine import review
from code_intel.review.model import Finding
from code_intel.review.start import altered, front

CATALOG = """def lookup_price(sku, prices):
    return prices[sku]


def charge(card):
    if not card:
        raise KeyError("card")
    return True


def skus(prices):
    return list(prices)


def tax(amount):
    return amount * 0.2


def summary(items):
    return {"count": len(items), "total": sum(items)}


def unused(prices):
    return list(prices)
"""
CART = """from shop.catalog import charge, lookup_price, skus, summary, tax


def line_total(sku, qty, prices):
    return lookup_price(sku, prices) * qty


def describe(sku, prices):
    price = lookup_price(sku, prices)
    if price is None:
        return "unknown"
    return f"{price:.2f}"


def pay(card):
    try:
        return charge(card)
    except KeyError:
        return False


def pay_any(card):
    try:
        return charge(card)
    except Exception:
        return False


def pay_lookup(card):
    try:
        return charge(card)
    except LookupError:
        return False


def first_sku(prices):
    return skus(prices)[0]


def all_skus(prices):
    return [s for s in skus(prices)]


def with_tax(amount):
    return amount + tax(amount)


def shown_total(items):
    s = summary(items)
    return s["total"]


def shown_count(items):
    return summary(items).get("count")
"""


def _contracts(git_repo, head: str) -> dict[str, Finding]:
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/catalog.py", CATALOG)
    repo.write("shop/cart.py", CART)
    repo.commit("base")
    repo.write("shop/catalog.py", head)
    repo.commit("change")
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "contract-change"]
    return {f.facts["contract"]: f for f in found}


def _at_risk(f: Finding) -> list[str]:
    return [f"{e.path}:{e.line} {e.note}" for e in f.evidence[1:]] if f.severity == "warning" else []


def test_a_new_none_return_flags_the_caller_in_another_file_that_uses_the_result_unchecked(git_repo):
    head = CATALOG.replace("    return prices[sku]", "    if sku not in prices:\n        return None\n    return prices[sku]")
    f = _contracts(git_repo, head)["returns None"]
    assert (f.severity, f.path, f.line) == ("warning", "shop/catalog.py", 3)
    assert _at_risk(f) == ["shop/cart.py:5 `line_total` does arithmetic on the result without a None check"]  # describe checks it
    assert f.evidence[0].snippet == "return None" and f.tags == ["cross-file"]
    assert f.title.startswith("`lookup_price` now returns None on a path where it returned a value before; `line_total`")


@pytest.mark.parametrize("case", ["already-raised-by-helper", "exception-variable", "already-raised-by-read-bytes"])
def test_a_new_raise_statement_has_no_claim_in_the_report_or_model_text(git_repo, case):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", "from shop.catalog import charge\n\ndef pay(card):\n    return charge(card)\n")
    if case == "already-raised-by-helper":
        helper = '\n\ndef _missing_card():\n    raise KeyError("card")\n'
        before = CATALOG.replace('raise KeyError("card")', "return _missing_card()") + helper
        after = CATALOG + helper
    elif case == "exception-variable":
        before = CATALOG.replace('raise KeyError("card")', "return False")
        after = CATALOG.replace('raise KeyError("card")', 'err = KeyError("card")\n        raise err')
    else:
        before = "from pathlib import Path\n\ndef charge(path: Path):\n    return path.read_bytes()\n"
        after = before.replace(
            "    return path.read_bytes()", "    if not path.exists():\n        raise FileNotFoundError(path)\n    return path.read_bytes()"
        )
    repo.write("shop/catalog.py", before)
    repo.commit("base")
    repo.write("shop/catalog.py", after)
    repo.commit("change")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        findings = [f.title for f in check_contracts(report.context) if f.facts["contract"] == "raises"]
        text = altered(report.context, front(report.context))
        assert (findings, "now raises" in text) == ([], False)
        charge = next(n for n in report.context.hix.by_file["shop/catalog.py"] if n.name == "charge")
        [view] = views.REGISTRY["contract"](report, report.context, charge.id)
        written = {"already-raised-by-helper": "KeyError", "exception-variable": "err", "already-raised-by-read-bytes": "FileNotFoundError"}
        assert f"raises {written[case]} (line " in view.split("head: ", 1)[1]


@pytest.mark.parametrize("move_to_helper", [True, False], ids=["moved", "dropped"])
def test_a_disappearing_raise_has_no_claim_in_the_report_or_model_text(git_repo, move_to_helper):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/catalog.py", CATALOG)
    repo.write("shop/cart.py", CART)
    repo.commit("base")
    if move_to_helper:
        head = CATALOG.replace('raise KeyError("card")', "return _missing_card()")
        head += '\n\ndef _missing_card():\n    raise KeyError("card")\n'
    else:
        head = CATALOG.replace('raise KeyError("card")', "return False")
    repo.write("shop/catalog.py", head)
    repo.commit("change")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        assert not [f for f in check_contracts(report.context) if f.facts["contract"] == "raises"]
        text = altered(report.context, front(report.context))
        assert "no longer raises" not in text and "catches KeyError around the call" not in text


def test_a_function_that_became_a_generator_flags_indexing_its_result_but_not_iterating_it(git_repo):
    head = CATALOG.replace("    return list(prices)", "    for sku in prices:\n        yield sku")
    f = _contracts(git_repo, head)["generator"]
    assert _at_risk(f) == ["shop/cart.py:37 `first_sku` indexes the result"]


def test_a_body_change_that_keeps_the_contract_is_no_finding(git_repo):
    assert _contracts(git_repo, CATALOG.replace("amount * 0.2", "amount * 0.25")) == {}


def test_a_contract_change_no_caller_relies_on_is_info_with_the_callers_as_evidence(git_repo):
    head = CATALOG.replace(
        "    return True\n",
        '    if card == "test":\n        return None\n    return True\n',
    )
    f = _contracts(git_repo, head)["returns None"]
    assert (f.severity, f.facts["at_risk"]) == ("info", 0)
    assert {e.note for e in f.evidence[1:]} == {"caller `pay`", "caller `pay_any`", "caller `pay_lookup`"}


def test_a_key_the_result_no_longer_has_flags_the_caller_that_reads_it(git_repo):
    f = _contracts(git_repo, CATALOG.replace('"total": sum(items)', '"sum": sum(items)'))["keys"]
    assert "no longer returns the key(s) 'total' in its result" in f.title
    assert _at_risk(f) == ["shop/cart.py:49 `shown_total` reads the key 'total' of the result"]  # "count" is still there


def test_a_contract_change_of_a_function_no_one_calls_is_no_finding(git_repo):
    head = CATALOG.replace("def unused(prices):\n    return list(prices)", "def unused(prices):\n    yield from prices")
    assert _contracts(git_repo, head) == {}


def test_rules_off_drops_a_rules_findings_before_anything_reads_them(git_repo):
    import json

    from click.testing import CliRunner

    from code_intel.cli import cli

    head = CATALOG.replace("    return prices[sku]", "    if sku not in prices:\n        return None\n    return prices[sku]")
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/catalog.py", CATALOG)
    repo.write("shop/cart.py", CART)
    repo.commit("base")
    repo.write("shop/catalog.py", head)
    repo.commit("change")
    argv = ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--format", "json"]
    rules = [
        {f["rule"] for f in json.loads(CliRunner().invoke(cli, argv + extra).stdout)["findings"]}
        for extra in ([], ["--rules-off", "contract-change"])
    ]
    assert "contract-change" in rules[0] and "contract-change" not in rules[1]
