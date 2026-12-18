"""The peers block (``code_intel.review.peers``): the contracts of the repository's functions a change calls, how other
code calls them, and the data it shares; in the whole-change reach context, the JSON, and each unit.

A synthetic shop. ``price`` returns None when an item has no list price, raises for a negative one, and falls off its
end without a tax; ``checkout`` checks its result for None, ``report`` falls back with ``or``, a test calls it too; a
job fills ``Video.thumbnail_url``. The change adds ``cart.total``, which sums ``price`` of every item, and
``cart.thumb``, which lowercases ``thumbnail_url``. Planted: ``price``'s contract (its guarded raise, its None return,
its fall off the end) and its other callers, code first; the job that writes ``thumbnail_url``. Negative controls: the
change's own call is not a sibling; a callee the change itself changes is not listed; each unit gets only its own
lines' peers; a contract claims no fall off the end for a procedure, a generator, ``__init__``, an ``if`` / ``else`` that
both return, a ``try`` or ``while True`` at the end, and no raise of a nested def; the arm without peers shows nothing
new and passes the prompt no part.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import graph_tools, peers, review_context, unit_pass
from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

PRICING = '''def price(item, *, tax=None):
    """The item's price with tax; None when the item has no list price."""
    if item.list_price is None:
        return None
    if item.list_price < 0:
        raise ValueError("negative price")
    if tax:
        return item.list_price * (1 + tax)
'''
CHECKOUT = """from shop.pricing import price


def checkout(items):
    total = 0
    for item in items:
        p = price(item)
        if p is not None:
            total += p
    return total
"""
REPORT = "from shop.pricing import price\n\n\ndef line(item):\n    return f\"{item.name}: {price(item, tax=0.2) or 'n/a'}\"\n"
MODELS = "from dataclasses import dataclass\n\n\n@dataclass\nclass Video:\n    thumbnail_url: str | None = None\n"
JOBS = "def fill(video, store):\n    video.thumbnail_url = store.upload(video)\n"
TEST = "from shop.pricing import price\n\n\ndef test_price():\n    assert price(object()) is None\n"
CART = "def count(items):\n    return len(items)\n"
CART_HEAD = """from shop.pricing import price


def count(items):
    return len(items)


def total(items):
    return sum(price(item) for item in items)


def thumb(video):
    return video.thumbnail_url.lower()
"""


def _line(text: str, fragment: str) -> int:
    return next(n for n, line in enumerate(text.splitlines(), 1) if fragment in line)


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    files = {
        "pyproject.toml": '[project]\nname = "shop"\nversion = "0.1"\n',
        "shop/__init__.py": "",
        "shop/pricing.py": PRICING,
        "shop/checkout.py": CHECKOUT,
        "shop/report.py": REPORT,
        "shop/models.py": MODELS,
        "shop/jobs.py": JOBS,
        "shop/cart.py": CART,
        "tests/test_pricing.py": TEST,
    }
    for path, text in files.items():
        repo.write(path, text)
    base = repo.commit("base")
    repo.write("shop/cart.py", CART_HEAD)
    return repo, base, repo.commit("head")


def _review(repo, base: str, head: str):
    return review(repo.path, f"{base}..{head}", cache_dir=None)


def test_the_block_gives_each_called_functions_contract_and_how_other_code_calls_it(shop):
    repo, base, head = shop
    ctx = _review(repo, base, head).context
    [c] = peers.callees(ctx)
    assert (c.name, c.path, c.calls, c.notable) == ("price", "shop/pricing.py", [("shop/cart.py", _line(CART_HEAD, "sum(price"))], True)
    assert c.contract == [
        "def price(item, *, tax=None):",
        "doc: The item's price with tax; None when the item has no list price.",
        f'raises at {_line(PRICING, "raise")}: if item.list_price < 0: raise ValueError("negative price")',
        f"returns at {_line(PRICING, 'return None')}: None (a value elsewhere)",
        "may fall off the end: returns None",
    ]
    # code before tests; the change's own call (cart.py) is not a sibling
    assert [(p, n) for _, p, n in c.siblings] == [
        ("shop/checkout.py", _line(CHECKOUT, "price(item)")),
        ("shop/report.py", _line(REPORT, "price(item")),
        ("tests/test_pricing.py", _line(TEST, "assert price(")),
    ]
    text, files = peers.section(ctx)
    assert text.startswith(peers.HEADING)
    assert (
        f"\n    also shop/checkout.py:{_line(CHECKOUT, 'price(item)')} in checkout calls price:  p = price(item)\n        if p is not None:\n"
        in text
    )
    assert "Other code that reads or writes the same names as the change" in text and "shop/jobs.py:2 in fill writes .thumbnail_url" in text
    assert {"shop/pricing.py", "shop/checkout.py", "shop/report.py", "shop/jobs.py"} <= files


def test_a_callee_the_change_also_changes_is_in_the_diff_not_the_block(shop):
    repo, _, head = shop
    repo.write("shop/pricing.py", PRICING.replace("raise ValueError", "raise TypeError"))
    repo.write("shop/cart.py", CART_HEAD.replace("sum(price(item)", "sum(price(item, tax=0)"))
    assert peers.callees(_review(repo, head, repo.commit("both")).context) == []


def _contract(source: str, name: str) -> tuple[list[str], bool]:
    snap: Any = SimpleNamespace(lines=lambda _p: source.splitlines(), line=lambda _p, n: source.splitlines()[n - 1])
    a = _line(source, f" {name}")
    node: Any = SimpleNamespace(name=name, file_path="m.py", start_line=a, end_line=len(source.splitlines()))
    import ast

    return peers.contract(snap, node, ast.parse(source))


@pytest.mark.parametrize(
    ("source", "name", "falls"),
    [
        ("def f(x):\n    if x:\n        return 1\n    print(x)\n", "f", True),  # a value, then the end
        ("def f(x):\n    print(x)\n", "f", False),  # a procedure
        ("def f(x):\n    if x:\n        return 1\n    yield 2\n", "f", False),  # a generator
        ("def f(x):\n    if x:\n        return 1\n    else:\n        return 2\n", "f", False),
        ("def f(x):\n    if x:\n        return 1\n    try:\n        g()\n    except E:\n        raise\n", "f", False),  # never claimed
        ("def f(x):\n    if x:\n        return 1\n    while True:\n        g()\n", "f", False),
        ("def f(x):\n    if x:\n        return 1\n    while True:\n        if g():\n            break\n", "f", True),  # a break ends it
        ("def f(x):\n    if x:\n        return 1\n    while True:\n        for y in x:\n            break\n", "f", False),  # not its own
        ("class C:\n    def __init__(self, x):\n        if x:\n            return\n        self.x = x\n", "__init__", False),
    ],
)
def test_a_contract_says_it_may_fall_off_the_end_only_when_the_code_shows_it(source: str, name: str, falls: bool):
    rows, _ = _contract(source, name)
    assert ("may fall off the end: returns None" in rows) is falls


def test_a_contract_lists_raises_and_asserts_of_its_own_body_and_reads_a_class_through_init():
    source = '''class Account:
    """A customer's account."""

    def __init__(self, owner, limit=0):
        assert owner
        if limit < 0:
            raise ValueError("limit")

        def check():
            raise RuntimeError("nested")

        self.limit = limit
'''
    rows, notable = _contract(source, "Account")
    assert (
        rows
        == [
            "def __init__(self, owner, limit=0):",
            "doc: A customer's account.",
            "raises at 5: assert owner",
            'raises at 7: if limit < 0: raise ValueError("limit")',
        ]
        and notable
    )  # not the nested def's RuntimeError
    for source in (
        "def g(x):\n    return [x]\n",
        "def g(x):\n    if x:\n        return True\n    return False\n",
        "def g(x):\n    if x:\n        return\n    h(x)\n",
    ):
        assert _contract(source, "g") == (["def g(x):"], False)  # a value, a predicate's True / False, a procedure's return
    rows, _ = _contract("def g(x):\n    if not x:\n        return []\n    return [h(x)]\n", "g")
    assert rows[1:] == ["returns at 3: [] (a value elsewhere)"]  # an empty value where a computed one is the rule


def test_the_review_command_shows_the_block_and_its_json_and_the_off_arm_shows_what_it_showed_before(shop):
    repo, base, head = shop

    def run(*extra: str) -> dict:
        args = ["review", f"{base}..{head}", "--repo", str(repo.path), "--no-cache", "--no-model", "--format", "json", *extra]
        res = CliRunner().invoke(cli, args)
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    on, off, quiet = run("--reach", "--peers"), run("--reach"), run("--peers")
    assert on["stats"]["peers"] is True and off["stats"]["peers"] is False  # off until an A/B measures it
    explicit = run("--reach", "--no-peers")
    assert {k: v for k, v in explicit.items() if k != "stats"} == {k: v for k, v in off.items() if k != "stats"}  # timings differ
    assert on["peers"].startswith(peers.HEADING) and on["peers"] in on["reach"] and "Before the code: peers." in on["reach"]
    assert on["stats"]["context_sections"]["files"]["shop/checkout.py"] == "peers"
    assert "peers" not in off and peers.HEADING not in off["reach"] and "context_sections" not in off["stats"]
    assert "peers" not in quiet and "reach" not in quiet  # asked only with --reach


def test_review_context_shows_the_block_with_peers_and_by_default_shows_what_it_showed_before(shop):
    """The answer an agent reads (its skill and setup rule run ``code-intel review-context``) carries the block too, off
    by default as in review. Its markdown writes each row's place as every other site, so a relay keeps it."""
    repo, base, head = shop

    def run(*extra: str) -> str:
        res = CliRunner().invoke(cli, ["review-context", f"{base}..{head}", "--repo", str(repo.path), "--no-cache", *extra])
        assert res.exit_code == 0, res.output
        return res.output

    on, off, default = json.loads(run("--peers")), json.loads(run("--no-peers")), json.loads(run())
    md_on, md_off = run("--format", "markdown", "--peers"), run("--format", "markdown")
    full = json.loads(run("--all", "--peers"))
    heading, _, rows = on["peers"].partition("\n")
    sites = {(path, int(line)) for path, line, _ in graph_tools._SITE.findall(md_on)}  # pyright: ignore[reportPrivateUsage]

    assert on["peers"].startswith(peers.HEADING) and "shop/jobs.py:2 in fill writes .thumbnail_url" in rows
    assert "peers" not in off and _without(on, "peers", "timings") == _without(off, "timings") == _without(default, "timings")
    assert md_on.startswith(md_off.rstrip("\n") + "\n\n## " + heading.lstrip("#").strip() + "\n") and heading not in md_on
    assert "- (shop/jobs.py:2) in fill writes" in md_on and "also (shop/checkout.py:7) in checkout calls price" in md_on
    assert {("shop/jobs.py", 2), ("shop/checkout.py", 7), ("tests/test_pricing.py", 5)} <= sites
    assert "peers" not in json.loads(run("--flag", "no-such-flag", "--peers"))
    assert review_context.answer_from(full)["peers"] == on["peers"] and "peers" not in review_context.answer_from(full, flag="x")


def test_the_markdown_writes_each_rows_place_as_a_site_and_leaves_quoted_code_as_it_is():
    """A sibling's lines after its call are quoted code, 8 spaces in. One that begins with a slice reads like a
    place (``self.data[start.x:10``): rewritten, it would corrupt the code and give a relay a site the reply never
    showed. Rows sit at most 4 spaces in: the contract head at 0, a field site at 2, an ``also`` at 4."""
    code = "        self.data[start.x:10 + n],"
    block = (
        f"{peers.HEADING}- price (shop/pricing.py:1), called at shop/cart.py:9:\n"
        f"    also shop/checkout.py:7 in checkout calls price:  total = price(\n{code}\n        tax)\n"
        "- `.status`, which the change writes (`video.status = 'ready'`); elsewhere:\n"
        "  - shop/jobs.py:2 in fill writes .status:  video.status = 'done'\n"
    )
    md = review_context.markdown({"flags": [], "omitted": {"flags": 0}, "peers": block})
    sites = {path for path, _, _ in graph_tools._SITE.findall(md)}  # pyright: ignore[reportPrivateUsage]

    assert "\n    also (shop/checkout.py:7) in checkout" in md and "\n  - (shop/jobs.py:2) in fill writes" in md
    assert f"\n{code}\n" in md
    assert sites == {"shop/pricing.py", "shop/checkout.py", "shop/jobs.py"}


def _without(answer: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in answer.items() if k not in keys}


def test_each_unit_gets_its_own_lines_peers_and_the_runner_passes_them_only_to_a_prompt_that_takes_them(shop, monkeypatch):
    repo, base, head = shop
    report = _review(repo, base, head)
    units = {u.symbol: u for u in review_units(report, peers=True)}
    total, thumb = units["total"].fields(), units["thumb"].fields()
    assert total["callee_contracts"] and total["callee_contracts"].startswith("price (shop/pricing.py:1), called at shop/cart.py:")
    assert total["siblings"] and total["siblings"].startswith("shop/checkout.py:") and total["fields"] == ""
    assert thumb["fields"] and "shop/jobs.py:2 in fill writes .thumbnail_url" in thumb["fields"]
    assert thumb["callee_contracts"] == "" and thumb["siblings"] == ""  # thumb calls nothing of the repository
    assert ("shop/pricing.py", 1, 1, "contract") in units["total"].spans()

    seen: list[dict[str, Any]] = []
    module = SimpleNamespace(
        unit_prompt=lambda *, unit, diff, body, description, callers, callees, tests, linked, fields=None, siblings=None: seen.append(
            {"fields": fields, "siblings": siblings}
        )
        or "prompt"
    )
    monkeypatch.setattr(unit_pass, "_prompt_module", lambda: module)
    unit_pass.render_unit(units["total"], graph=True)
    unit_pass.render_unit(units["total"], graph=False)
    off = {u.symbol: u for u in review_units(report)}  # the default: off
    unit_pass.render_unit(off["total"], graph=True)
    assert seen == [{"fields": "", "siblings": total["siblings"]}, {"fields": None, "siblings": None}, {"fields": None, "siblings": None}]
    assert all(off["total"].fields()[k] is None for k in ("callee_contracts", "fields", "siblings"))

    said: list[str] = []
    report.stats["unit_parts_not_shown"] = ["contracts"]  # another part's check ran first: its entry stays
    unit_pass._parts_not_shown(report, said.append, True, True)  # this module takes fields and siblings only
    assert report.stats["unit_parts_not_shown"] == ["contracts", "callee_contracts"] and "callee_contracts" in said[0]
    report.stats.pop("unit_parts_not_shown")
    unit_pass._parts_not_shown(report, said.append, True, False)  # the arm without peers: nothing to warn about
    assert "unit_parts_not_shown" not in report.stats and len(said) == 1

    issue: Any = SimpleNamespace(path="shop/cart.py", line=_line(CART_HEAD, "sum(price"), side="RIGHT")
    evidence = unit_pass.evidence(report, units["total"], issue, graph=True) or ""  # the verify call sees them too
    assert "CONTRACTS OF THE REPOSITORY'S FUNCTIONS IT CALLS" in evidence and "may fall off the end" in evidence
