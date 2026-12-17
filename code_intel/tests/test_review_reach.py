"""`code-intel review --reach`: the code the diff does not show, callers 1 hop up and callees 2 hops down."""

from __future__ import annotations

import json

import pytest

from code_intel.review.engine import review
from code_intel.review.reach import changed_symbols, reach_context, walk

DB = """def run_query(sql):
    return sql


def vacuum():
    return run_query("vacuum")
"""

PRICING = """from shop.db import run_query


def price(item):
    return run_query("select price from items where id = " + item)
"""

CART = """from shop.pricing import price


def total(items):
    return sum(price(i) for i in items)
"""

API = """from shop.cart import total


def checkout(items):
    return total(items)


def admin_checkout(items):
    return checkout(items)
"""

TEST = """from shop.cart import total


def test_total():
    assert total([]) == 0
"""


@pytest.fixture
def shop(git_repo):
    """`total` changes; it calls `price`, which calls `run_query`; `checkout` calls it, `admin_checkout` calls that."""
    repo = git_repo("shop")
    for path, text in {
        "shop/__init__.py": "",
        "shop/db.py": DB,
        "shop/pricing.py": PRICING,
        "shop/cart.py": CART,
        "shop/api.py": API,
        "tests/test_cart.py": TEST,
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    repo.write("shop/cart.py", CART.replace("sum(price(i) for i in items)", "sum(price(i) for i in items if i)"))
    repo.commit("skip empty items")
    return repo


def _names(found):
    return [(r.sid.split(":")[1], r.hop, r.direction) for r in found]


def test_the_walk_goes_one_hop_up_and_two_down_nearest_first_without_tests(shop):
    ctx = review(shop.path, "HEAD~1..HEAD").context
    found = walk(ctx.hix, changed_symbols(ctx))
    assert _names(found) == [("price", 1, "callee"), ("checkout", 1, "caller"), ("run_query", 2, "callee")]


def test_a_changed_test_is_not_a_starting_point(shop):
    shop.write("tests/test_cart.py", TEST.replace("total([]) == 0", "total([None]) == 0"))
    shop.commit("test an empty item")
    ctx = review(shop.path, "HEAD~1..HEAD").context
    assert changed_symbols(ctx) == set() and reach_context(ctx, max_tokens=4000) == ""


def test_the_text_holds_each_reached_symbol_once_with_its_numbered_code(shop):
    text = reach_context(review(shop.path, "HEAD~1..HEAD").context, max_tokens=4000)
    assert text.startswith("Code outside the diff, nearest first: callers 1 hop up, callees 2 hops down. 3 of 3 symbols")
    order = [text.index(f"`{name}`") for name in ("price", "checkout", "run_query")]
    assert order == sorted(order)
    assert "at shop/db.py:1-2\n    1 | def run_query(sql):\n    2 |     return sql\n" in text
    assert "admin_checkout" not in text and "test_total" not in text and "vacuum" not in text


def _with_a_long_sink(shop, lines: int):
    """`run_query` (shop/db.py:1-2) grows to *lines* + 2 lines; then `total` changes again. Returns the context."""
    shop.write("shop/db.py", DB.replace("    return sql\n", "    return sql\n" + "    total = 0\n" * lines, 1))
    shop.commit("a long sink")
    shop.write("shop/cart.py", CART.replace("for i in items", "for i in items if i is not None"))
    shop.commit("skip missing items")
    return review(shop.path, "HEAD~1..HEAD").context


def test_what_does_not_fit_the_budget_is_left_out_farthest_first(shop):
    text = reach_context(_with_a_long_sink(shop, 120), max_tokens=200)
    assert "`price`" in text and "`checkout`" in text and "`run_query`" not in text
    assert "2 of 3 symbols" in text and text.splitlines()[0].endswith("did not fit the 200-token budget.")


def test_a_large_symbol_is_cut_and_its_heading_names_only_the_lines_shown(shop):
    text = reach_context(_with_a_long_sink(shop, 400), max_tokens=8000)
    heading = next(line for line in text.splitlines() if "`run_query`" in line)
    last = int(heading.rsplit("-", 1)[1])
    assert heading.endswith(f"at shop/db.py:1-{last}") and 50 < last < 402
    assert f"      … {402 - last} more lines, to shop/db.py:402" in text


def test_a_smaller_budget_shows_a_prefix_of_what_a_larger_one_shows(shop):
    ctx = _with_a_long_sink(shop, 120)
    small, large = (reach_context(ctx, max_tokens=n).partition("\n\n")[2] for n in (200, 4000))
    assert small and large.startswith(small) and "`run_query`" in large[len(small) :]


def test_the_cli_prints_it_only_when_asked(shop):
    from click.testing import CliRunner

    from code_intel.cli import cli

    run = CliRunner().invoke
    asked = json.loads(
        run(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--format", "json", "--reach", "--no-cache"]).output
    )
    plain = json.loads(
        run(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--format", "json", "--no-cache"]).output
    )
    assert "shop/db.py:1-2" in asked["reach"]
    assert "reach" not in plain


def test_the_llm_pass_is_given_the_reach_after_the_graph_context(shop):
    from code_intel.review.llm import llm_pass

    report = review(shop.path, "HEAD~1..HEAD")
    prompts = []
    llm_pass(shop.path, report, reach="REACH TEXT", complete=lambda p, _m: prompts.append(p) or '{"findings": []}')
    assert prompts[0].index("## Code graph") < prompts[0].index("## Code outside the diff") < prompts[0].index("REACH TEXT")
