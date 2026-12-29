"""The graph checks of ``code-intel review`` / ``code-intel pr``: both sides of a diff, over a small shop repository."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from collections import Counter

import pytest
from click.testing import CliRunner

from code_intel.graph_diff import load_graph
from code_intel.review import removed_uses
from code_intel.review.bound_again import lines_bound_again
from code_intel.review.engine import parse_range, review, review_snapshots
from code_intel.review.linemap import diff_texts, parse_unified
from code_intel.review.model import ISSUES_SCHEMA, SCHEMA
from code_intel.review.py_names import own_nodes
from code_intel.review.signatures import CallSite, Signature, bind, breaking_changes
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, extract
from code_intel.tests.differential import build
from code_intel.tests.review_fixture import assert_none_answers_for_another

PYPROJECT = '[project]\nname = "shop"\nversion = "0.1"\n'

INIT = 'from shop.pricing import apply_discount\n\n__all__ = ["apply_discount"]\n'

PRICING = '''\
def apply_discount(total, percent):
    if percent > 0:
        return total * (100 - percent) / 100
    return total


def round_price(value):
    return round(value, 2)


class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        return round_price(sum(self.items))


class Checkout:
    def pay(self, cart, method):
        return method


class CardCheckout(Checkout):
    def pay(self, cart, method):
        return "card"
'''

ORDERS = '''\
from shop.pricing import Cart, apply_discount, round_price


def order_total(items, percent):
    return round_price(apply_discount(Cart(items).total(), percent))


def quote(items):
    return apply_discount(Cart(items).total(), 5)


def refund(items):
    return round_price(-Cart(items).total())
'''

TESTS = '''\
from shop.orders import order_total


def test_order_total():
    assert order_total([], 0) == 0
'''


@pytest.fixture
def shop(committed_repo):
    files = {
        "pyproject.toml": PYPROJECT,
        "shop/__init__.py": INIT,
        "shop/pricing.py": PRICING,
        "shop/orders.py": ORDERS,
        "tests/test_orders.py": TESTS,
    }
    return committed_repo("shop", ("shop", files))


def _change(repo, path: str, old: str, new: str) -> str:
    p = repo.path / path
    text = p.read_text()
    assert old in text, old
    p.write_text(text.replace(old, new, 1))
    return repo.commit(f"edit {path}")


def _by_rule(report, rule: str):
    return [f for f in report.findings if f.rule == rule]


@pytest.mark.parametrize("line", [*(f"# one {c} two" for c in "\f\v\x1c\x1d\x1e\x85\u2028\u2029"), "\f"])
def test_a_line_ends_where_git_and_the_parser_end_it(git_repo, line):
    """``str.splitlines`` breaks at each of these too: in a comment they are plain text, a form feed may also stand alone."""

    def found(name, first):
        repo = git_repo(name)
        for signature in ("a, b", "a, b, c"):
            repo.write("m.py", f"{first}\n\n\ndef one({signature}):\n    return a\n\n\ndef two():\n    return one(1, 2)\n")
            repo.commit(signature)
        return [(f.rule, f.path, f.line, f.evidence) for f in review(repo.path, "HEAD~1..HEAD").findings]

    plain = found("plain", "#")
    assert plain and plain[0][0] == "broken-call" and found("odd", line) == plain


def test_a_file_added_or_deleted_whole_is_changed_on_each_of_its_lines(shop):
    shop.write("shop/vendored.py", "def a():\n    return 1\n\n\ndef b():\n    return a()\n")
    shop.remove("shop/orders.py")
    shop.commit("vendor a module, drop orders")
    ctx = review(shop.path, "HEAD~1..HEAD").context
    assert ctx.added_by_file["shop/vendored.py"] == set(range(1, 7))
    assert ctx.removed_by_file["shop/orders.py"] == set(range(1, len(ORDERS.splitlines()) + 1))


def test_a_file_the_parser_drops_removes_none_of_its_symbols(shop):
    # `async` is a keyword since 3.7: the head pricing.py no longer parses, so the head graph has no symbols from it.
    _change(shop, "shop/pricing.py", "def round_price(value):", "from shop.async import x\n\n\ndef round_price(value):")
    report = review(shop.path, "HEAD~1..HEAD")
    assert not _by_rule(report, "removed-still-referenced") and not _by_rule(report, "public-api-break")
    assert any("not in the head graph" in p and "shop/pricing.py" in p for p in report.not_in_graph)


def test_a_file_the_parser_dropped_in_the_base_adds_none_of_its_symbols(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "from shop.async import x\n\n\ndef round_price(value):")
    _change(shop, "shop/pricing.py", "from shop.async import x\n\n\n", "")
    report = review(shop.path, "HEAD~1..HEAD")
    assert not [c for c in report.changed if c.path == "shop/pricing.py" and c.change == "added"]
    assert any("not in the base graph" in p and "shop/pricing.py" in p for p in report.not_in_graph)


# ── graph checks ──────────────────────────────────────────────────────────────


def test_a_hub_no_test_reaches_is_a_note_not_a_warning(git_repo):
    # Five modules call `fmt`, and the test selection finds no test for it. "No test found" is often wrong about a
    # single function (eval/review/untested_truth.py), so it is reported as a lead, never as a warning.
    repo = git_repo("hub")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "")
    repo.write("app/util.py", "def fmt(x):\n    return str(x)\n")
    for i in range(5):
        repo.write(f"app/m{i}.py", f"from app.util import fmt\n\n\ndef use{i}(v):\n    return fmt(v)\n")
    repo.commit("hub")
    _change(repo, "app/util.py", "    return str(x)", "    return repr(x)")
    [f] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "untested-hub-change")
    assert f.severity == "info" and f.confidence < 0.5
    assert "no test that code-intel can find" in f.title and "fixtures" in f.message



def test_a_text_file_in_another_encoding_does_not_stop_the_review(git_repo):
    # A Latin-1 byte (0xf6, "ö") in the diff used to raise UnicodeDecodeError out of review(): one such file in a change
    # lost the whole review (a public SWR-Bench matplotlib change did).
    repo = git_repo("latin1")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "")
    repo.write("app/names.py", "def author():\n    return 'M'\n")
    (repo.path / "AUTHORS").write_bytes("Möller\n".encode("latin-1"))
    repo.commit("base")
    repo.write("app/names.py", "def author():\n    return 'Möller'\n")
    (repo.path / "AUTHORS").write_bytes("Möller\nJörg\n".encode("latin-1"))
    repo.commit("head")
    report = review(repo.path, "HEAD~1..HEAD")
    assert {f["path"] for f in report.files} == {"app/names.py", "AUTHORS"}
    assert [(c.name, c.change) for c in report.changed] == [("author", "modified")]


def test_signature_change_flags_every_call_site_outside_the_diff(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "broken-call")
    assert f.severity == "error" and f.confidence >= 0.9
    assert f.path == "shop/pricing.py" and f.line == 7
    sites = {(e.path, e.line) for e in f.evidence}
    assert sites == {("shop/pricing.py", 16), ("shop/orders.py", 5), ("shop/orders.py", 13)}
    assert all("missing required argument 'digits'" in e.note for e in f.evidence)
    assert f.facts["sites_outside_diff"] == 2  # orders.py is not in the diff
    assert "tests/test_orders.py::test_order_total" in f.tests


def test_default_on_new_parameter_is_clean(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits=2):")
    report = review(shop.path, "HEAD~1..HEAD")
    assert not _by_rule(report, "broken-call")
    assert report.counts()["error"] == 0


def test_rename_without_updating_references(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_amount(value):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "removed-still-referenced")
    assert f.severity == "error"
    assert "renamed to `round_amount`" in f.title
    sites = {(e.path, e.line) for e in f.evidence}
    assert ("shop/orders.py", 1) in sites  # the import
    assert ("shop/orders.py", 5) in sites and ("shop/pricing.py", 16) in sites
    assert f.facts["sites_outside_diff"] >= 3


RATES = "def rate(x):\n    return x * 2\n\n\ndef other(x):\n    return x\n"
BILL = "from lib.rates import rate\n\n\ndef bill(x):\n    total = x + 1\n    tax = rate(total)\n    return total + tax\n"
WALK = "def walk(node):\n    seen = [node]\n    for child in node.children:\n        seen += walk(child)\n    return seen\n"
TREE = "class Tree:\n    def __init__(self, of):\n        self.of = of\n\n    def copy(self):\n        return Tree(self.of)\n"
CHANGED_CALLERS = {  # {path: text} before, after (None: gone), and where the removed name is still used
    "renamed": (
        {"app/bill.py": BILL},
        {"app/bill.py": BILL.replace("def bill", "def invoice")},
        "rate",
        {("app/bill.py", 1), ("app/bill.py", 6)},
    ),
    "moved": (
        {"app/bill.py": BILL + "\n\ndef stays():\n    return 1\n"},
        {"app/bill.py": "def stays():\n    return 1\n", "app/new.py": "# bills\n" + BILL},
        "rate",
        {("app/new.py", 7)},
    ),
    "moved and edited": (
        {"app/bill.py": BILL + "\n\ndef stays():\n    return 1\n"},
        {"app/bill.py": "def stays():\n    return 1\n", "app/new.py": BILL.replace("tax = rate(total)", "tax = rate(total, 1)")},
        "rate",
        {("app/new.py", 6)},
    ),
    "in a renamed file": (
        {"app/bill.py": BILL},
        {"app/bill.py": None, "app/bills.py": BILL},
        "rate",
        {("app/bills.py", 1), ("app/bills.py", 6)},
    ),
    "itself renamed": ({"app/walk.py": WALK}, {"app/walk.py": WALK.replace("def walk", "def visit")}, "walk", {("app/walk.py", 4)}),
    "a method of the renamed class": (
        {"app/tree.py": TREE},
        {"app/tree.py": TREE.replace("class Tree", "class Forest")},
        "Tree",
        {("app/tree.py", 6)},
    ),
}


@pytest.mark.parametrize("how", CHANGED_CALLERS)
def test_a_caller_that_changed_its_name_or_place_still_uses_what_is_gone(git_repo, how):
    before, after, name, wanted = CHANGED_CALLERS[how]
    repo = git_repo("callers")
    packages = {"pyproject.toml": PYPROJECT, "lib/__init__.py": "", "app/__init__.py": ""}
    for path, text in {**packages, "lib/rates.py": RATES, **before}.items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in {"lib/rates.py": RATES.split("\n\n\n")[1], **after}.items():
        repo.write(path, text) if text is not None else repo.remove(path)
    repo.commit("after")
    found = {f.symbol.split(":")[1]: f for f in _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")}
    assert list(found) == [name]
    assert wanted <= {(e.path, e.line) for e in found[name].evidence}
    assert found[name].severity == "error"
    for path, text in after.items():  # and with every use brought up to date nothing is told
        if text is not None:
            new = {"rate": "other", "walk": "visit", "Tree": "Forest"}[name]
            repo.write(path, re.sub(rf"\b{name}\b", new, text))
    repo.commit("all of it")
    assert not _by_rule(review(repo.path, "HEAD~2..HEAD"), "removed-still-referenced")


def test_a_line_is_asked_by_the_function_that_it_stands_in_now(git_repo):
    """``key`` becomes ``_key``, with the function inside of it, and a new one takes the old name."""
    repo = git_repo("web")
    repo.write("tsconfig.json", "{}\n")
    key = "export function key(c: () => number) {\n  function mapped() {\n    return c() + 1\n  }\n\n  return mapped()\n}\n"
    repo.write("src/key.ts", key)
    repo.commit("before")
    repo.write("src/key.ts", key.replace("function key", "function _key") + "\nexport function key(c: () => number) {\n  return _key(c)\n}\n")
    repo.commit("after")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")


LOADED_LATE = {
    "global": "rate = None\n\n\ndef show():\n    global rate\n    if rate is None:\n        from app import rate\n    return rate.OLD\n",
    "nonlocal": "def make():\n    rate = None\n\n    def show():\n        nonlocal rate\n        from app import rate\n\n        return rate.OLD\n\n    return show\n",
}


@pytest.mark.parametrize("load", LOADED_LATE.values(), ids=LOADED_LATE)
def test_a_module_that_is_loaded_when_it_is_first_needed_ends_no_review(git_repo, load):
    """The import gives the name to what is around the function. It is the module's, and that is still there: the function of its name is not."""
    repo = git_repo("late")
    for path, text in {"pyproject.toml": PYPROJECT, "app/__init__.py": "", "app/rate.py": "OLD = 1\n\n\ndef rate():\n    return 1\n"}.items():
        repo.write(path, text)
    repo.write("app/desk.py", load)
    repo.commit("before")
    repo.write("app/rate.py", "OLD = 1\n")
    repo.write("app/desk.py", load + "\n\nMORE = 1\n")
    repo.commit("after")
    assert not [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.severity == "error"]


MODULE_USED = {
    "something else of it": ("from app import rate\n\n\ndef show():\n    return rate.OLD, rate.other()\n", set()),
    "the function in it": ("from app import rate\n\n\ndef show():\n    return rate.rate()\n", {5}),
    "the function itself": ("from app.rate import rate\n\n\ndef show():\n    return rate()\n", {1, 5}),
}


@pytest.mark.parametrize("edited", ["", "\n\nMORE = 1\n"], ids=["as it was", "edited"])
@pytest.mark.parametrize(("use", "told"), MODULE_USED.values(), ids=MODULE_USED)
def test_an_import_of_a_module_is_no_use_of_the_function_of_its_name(git_repo, use, told, edited):
    repo = git_repo("rates")
    rate = "OLD = 1\n\n\ndef other():\n    return 2\n"
    for path, text in {"pyproject.toml": PYPROJECT, "app/__init__.py": "", "app/rate.py": rate + "\n\ndef rate():\n    return 1\n", "app/desk.py": use}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("app/rate.py", rate)
    repo.write("app/desk.py", use + edited)
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert {e.line for f in found for e in f.evidence if e.path == "app/desk.py"} == told


def test_a_function_that_is_imported_when_it_is_first_needed_is_told_when_it_went(git_repo):
    """The name of the file has two givers, ``None`` and the import, and the import fails."""
    repo = git_repo("late")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "OLD = 1\n\n\ndef rate():\n    return 1\n")
    repo.write("app/desk.py", LOADED_LATE["global"])
    repo.commit("before")
    repo.write("app/__init__.py", "OLD = 1\n")
    repo.write("app/desk.py", LOADED_LATE["global"] + "\n\nMORE = 1\n")
    repo.commit("after")
    [found] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert found.severity == "error" and ("app/desk.py", 7) in {(e.path, e.line) for e in found.evidence}


def test_a_typescript_caller_that_was_renamed_with_its_file(git_repo):
    repo = git_repo("web")
    rates = "export function rate(x: number) {\n  return x * 2\n}\n"
    bill = 'import { rate } from "./rates"\n\nexport function bill(x: number) {\n  const total = x + 1\n  return total + rate(total)\n}\n'
    for path, text in {
        "package.json": '{"name": "web"}\n',
        "tsconfig.json": "{}\n",
        "src/rates.ts": rates + "export const one = 1\n",
        "src/bill.ts": bill,
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("src/rates.ts", "export const one = 1\n")
    repo.remove("src/bill.ts")
    repo.write("src/invoice.ts", bill)
    repo.commit("after")
    [found] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert found.severity == "error"
    assert ("src/invoice.ts", 5) in {(e.path, e.line) for e in found.evidence}


@pytest.mark.parametrize(
    ("call", "told"),
    [("web.shut(2)", False), ("till.shut(2)", True), ("till.shut(1)", True)],
    ids=["on another object", "edited", "as it was"],
)
def test_a_function_of_the_same_name_in_another_file_is_the_old_one_only_with_the_same_object(git_repo, call, told):
    repo = git_repo("web")
    repo.write("tsconfig.json", "{}\n")
    till = "export class Till {\n  shut(n: number) { return n }\n  open() { return 1 }\n}\n"
    repo.write("src/till.ts", till)
    repo.write("src/old.ts", "import { Till } from './till'\nexport function close(till: Till) {\n  return till.shut(1)\n}\n")
    repo.commit("before")
    repo.write("src/till.ts", till.replace("  shut(n: number) { return n }\n", ""))
    repo.remove("src/old.ts")
    on = call.partition(".")[0]
    repo.write("src/new.ts", f"export function close({on}: any) {{\n  const more = 1\n  const less = more - 1\n  return less + {call}\n}}\n")
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert [(e.path, e.line) for f in found for e in f.evidence] == ([("src/new.ts", 4)] if told else [])


SHOP = {
    ".py": "def rate(x):\n    return x * 2\n\n\ndef other(x):\n    return x\n",
    ".ts": "export function rate(x: number) {\n  return x * 2\n}\n\nexport function other(x: number) {\n  return x\n}\n",
    ".go": "package app\n\nfunc rate(x int) int { return x * 2 }\n\nfunc other(x int) int { return x }\n",
    ".java": "class Shop {\n  static int rate(int x) { return x * 2; }\n  static int other(int x) { return x; }\n}\n",
    ".rs": "pub fn rate(x: i32) -> i32 {\n    x * 2\n}\n\npub fn other(x: i32) -> i32 {\n    x\n}\n",
    ".c": "int rate(int x) {\n  return x * 2;\n}\n\nint other(int x) {\n  return x;\n}\n",
}
BILLS = {  # NAME: of the caller, HERE: the line that is edited
    ".py": "from app.shop import other, rate\n\n\ndef NAME(total, x):\n    HERE\n    first = total + 1\n    second = first * 3\n    third = second - total\n    fourth = third % 7\n    fifth = fourth or 2\n    return tax + fifth\n",
    ".ts": 'import { other, rate } from "./shop"\n\nexport function NAME(total: number, x: any) {\n  HERE\n  const first = total + 1\n  const second = first * 3\n'
    "  const third = second - total\n  return tax + third\n}\n",
    ".go": "package app\n\nfunc NAME(total int, x T) int {\n\tHERE\n\tfirst := total + 1\n\tsecond := first * 3\n\tthird := second - total\n\treturn tax + third\n}\n",
    ".java": "class Bill {\n  static int NAME(int total, T x) {\n    HERE\n    int first = total + 1;\n    int second = first * 3;\n    int third = second - total;\n"
    "    return tax + third;\n  }\n}\n",
    ".rs": "use crate::shop::{other, rate};\n\npub fn NAME(total: i32, x: T) -> i32 {\n    HERE\n    let first = total + 1;\n    let second = first * 3;\n"
    "    let third = second - total;\n    tax + third\n}\n",
    ".c": "int rate(int x);\nint other(int x);\n\nint NAME(int total) {\n  HERE\n  int first = total + 1;\n  int second = first * 3;\n  int third = second - total;\n"
    "  return tax + third;\n}\n",
}
CALL = {
    ".py": "tax = rate(total)",
    ".ts": "const tax = rate(total)",
    ".go": "tax := rate(total)",
    ".java": "int tax = Shop.rate(total);",
    ".rs": "let tax = rate(total);",
    ".c": "int tax = rate(total);",
}
EDITED = {  # what the line became, and whether it still uses the removed `rate`
    "a comment": {
        ".py": "tax = other(total)  # was rate(total)",
        ".ts": "const tax = other(total) // was rate(total)",
        ".go": "tax := other(total) // was rate(total)",
        ".java": "int tax = Shop.other(total); // was Shop.rate(total)",
        ".rs": "let tax = other(total); // was rate(total)",
        ".c": "int tax = other(total); /* was rate(total) */",
    },
    "a text": {
        ".py": 'tax = other(total, "rate(total)", "rate")',
        ".ts": 'const tax = other(total, "rate(total)", "rate")',
        ".go": 'tax := other(total, "rate(total)", `rate`)',
        ".java": 'int tax = Shop.other(total, "rate(total)", "rate");',
        ".rs": 'let tax = other(total, "rate(total)", "rate");',
        ".c": 'int tax = other(total, "rate(total)", "rate");',
    },
    "another object's": {
        ".py": "tax = other(x.rate(total))",
        ".ts": "const tax = other(x.rate(total))",
        ".go": "tax := other(x.rate(total))",
    },
    "a name of its own": {
        ".py": "rate = other; tax = rate(total)",
        ".ts": "const rate = other, tax = rate(total)",
        ".go": "rate := other; tax := rate(total)",
    },
}


@pytest.mark.parametrize("caller", ["bill", "invoice"])
@pytest.mark.parametrize(("ext", "what"), [(ext, what) for what, texts in EDITED.items() for ext in texts])
def test_what_an_edited_line_says_beside_its_code_is_no_use(committed_repo, ext, what, caller):
    folder = "app" if ext != ".rs" else "src"
    build = {
        ".go": {"go.mod": "module app\n\ngo 1.24\n"},
        ".py": {"pyproject.toml": PYPROJECT, "app/__init__.py": ""},
        ".ts": {"tsconfig.json": "{}\n"},
    }
    names = {".java": ("Shop", "Bill")}.get(ext, ("shop", "bill"))
    shop, bill = (f"{folder}/{name}{ext}" for name in names)
    crate = {"Cargo.toml": '[package]\nname = "app"\nversion = "1.0.0"\n', "src/lib.rs": "mod shop;\nmod bill;\n"} if ext == ".rs" else {}
    text = BILLS[ext].replace("NAME", "bill")
    files = {**build.get(ext, {}), **crate, shop: SHOP[ext], bill: text.replace("HERE", CALL[ext])}
    repo = committed_repo("edited", ("before", files))
    start = SHOP[ext].index(
        {
            ".py": "def other",
            ".ts": "export function other",
            ".go": "func other",
            ".java": "  static int other",
            ".rs": "pub fn other",
            ".c": "int other",
        }[ext]
    )
    repo.write(shop, {".go": "package app\n\n", ".java": "class Shop {\n"}.get(ext, "") + SHOP[ext][start:])
    now = BILLS[ext].replace("NAME", caller).replace("other, rate", "other").replace("int rate(int x);\n", "")
    repo.write(bill, now.replace("HERE", EDITED[what][ext]))
    repo.commit("after")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    indent = now.split("HERE")[0].rpartition("\n")[2]
    repo.write(bill, now.replace("HERE", f"{EDITED['a comment'][ext]}\n{indent}{CALL[ext].replace('tax', 'more')}"))
    repo.commit("the comment, and under it a use")
    [found] = _by_rule(review(repo.path, "HEAD~2..HEAD"), "removed-still-referenced")
    line = now.split("HERE")[0].count("\n") + 2
    assert found.severity == "error" and line in {e.line for e in found.evidence if e.path == bill}


IN_TS = "{0}\n\nexport async function {1}(x: any) {{\n  const total = x + 1\n  {2}\n  return total\n}}\n"
IN_PY = "{0}\n\n\ndef {1}(x):\n    total = x + 1\n    {2}\n    return total\n"
_FROM_SHOP, _SHOP = 'import { rate } from "./shop"', 'import * as shop from "./shop"'
#: How a file got `rate` from app/shop and used it, how it gets the name now, and whether that is still the removed one. X: another argument in the line or none.
TAKEN_OVER = {
    "a package has it": (".py", "from app.shop import rate", "tax = rate(totalX)", "from taxes import rate", False),
    "a package, and a function behind it": (
        ".py",
        "from app.shop import rate",
        "tax = rate(totalX)",
        "try:\n    from taxes import rate\nexcept ImportError:\n\n    def rate(x, more=1):\n        return x",
        False,
    ),
    "a package, and nothing behind it": (
        ".py",
        "from app.shop import rate",
        "tax = rate(totalX)",
        "try:\n    from taxes import rate\nexcept ImportError:\n    pass",
        True,
    ),
    "another file has it": (".py", "from app.shop import rate", "tax = rate(totalX)", "from app.vat import rate", False),
    "a package as the object": (".py", "from app import shop", "tax = shop.rate(totalX)", "import taxes as shop", False),
    "the same import": (".py", "from app.shop import rate", "tax = rate(totalX)", "from app.shop import rate", True),
    "a package's": (".ts", _FROM_SHOP, "const tax = rate(totalX)", 'import { rate } from "taxes"', False),
    "what a package is": (".ts", _FROM_SHOP, "const tax = rate(totalX)", 'import rate from "taxes"', False),
    "another file's": (".ts", _FROM_SHOP, "const tax = rate(totalX)", 'import { rate } from "./vat"', False),
    "a package is the object": (".ts", _SHOP, "const tax = shop.rate(totalX)", 'import * as shop from "taxes"', False),
    "another file is the object": (".ts", _SHOP, "const tax = shop.rate(totalX)", 'import * as shop from "./vat"', False),
    "another file, required": (
        ".ts",
        'const { rate } = require("./shop")',
        "const tax = rate(totalX)",
        'const { rate } = require("./vat")',
        False,
    ),
    "the import as it was": (".ts", _FROM_SHOP, "const tax = rate(totalX)", _FROM_SHOP, True),
    "the object as it was": (".ts", _SHOP, "const tax = shop.rate(totalX)", _SHOP, True),
    "where the object may be none": (".ts", _SHOP, "const tax = shop?.rate(totalX)", _SHOP, True),
    "required in the function": (".ts", "", 'const { rate } = require("./shop"); rate(totalX)', "", True),
    "the module required in the function": (".ts", "", 'const shop = require("./shop"); shop.rate(totalX)', "", True),
    "what an import promises": (".ts", "", 'await import("./shop").then((m) => m.rate(totalX))', "", True),
    "taken out of what it promises": (".ts", "", 'await import("./shop").then(({ rate }) => rate(totalX))', "", True),
    "what a function promises that has a word for it": (
        ".ts",
        "",
        'await import("./shop").then(function (m) { return m.rate(totalX) })',
        "",
        True,
    ),
    "a parameter in another function": (
        ".ts",
        "const own = (rate: any) => rate(1)",
        'const { rate } = require("./shop"); rate(totalX)',
        "const own = (rate: any) => rate(2)",
        True,
    ),
}


@pytest.mark.parametrize("caller", ["bill", "invoice"])
@pytest.mark.parametrize("more", ["", ", 1"], ids=["as it was", "edited"])
@pytest.mark.parametrize("what", TAKEN_OVER)
def test_a_name_that_another_thing_has_now_is_not_the_removed_one(committed_repo, what, more, caller):
    ext, head, line, now, told = TAKEN_OVER[what]
    form = {".py": IN_PY, ".ts": IN_TS}[ext]
    files = {
        "pyproject.toml": PYPROJECT,
        "package.json": '{"name": "web", "dependencies": {"taxes": "1"}}\n',
        "tsconfig.json": "{}\n",
        "app/__init__.py": "",
        f"app/shop{ext}": SHOP[ext],
        **({f"app/vat{ext}": SHOP[ext]} if "vat" in now else {}),
        f"app/bill{ext}": form.format(head, "bill", line.replace("X", "")),
    }
    repo = committed_repo("taken", ("before", files))
    repo.write(f"app/shop{ext}", SHOP[ext][SHOP[ext].index({".py": "def other", ".ts": "export function other"}[ext]) :])
    text = form.format(now, caller, line.replace("X", more))
    repo.write(f"app/bill{ext}", text)
    repo.commit("after")
    at = (f"app/bill{ext}", text[: text.rindex("rate(")].count("\n") + 1)
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert [at in {(e.path, e.line) for e in f.evidence} for f in found] == [True] * told


INNER = {  # a function with one inside, what is inside, and the line that uses it
    ".py": ("def bill(shop, x):\n", "    def rate(y):\n        return y * 2\n\n", "    total = x + 1\n    return LINE\n"),
    ".ts": (
        "export function bill(shop: any, x: number) {\n",
        "  function rate(y: number, more = 1) {\n    return y * 2\n  }\n",
        "  const total = x + 1\n  return LINE\n}\n",
    ),
}


@pytest.mark.parametrize("ext", INNER)
@pytest.mark.parametrize(
    ("line", "told"),
    [("shop.rate(total)", False), ("shop.rate.get(total)", False), ("rate(total)", True), ("rate(total, 1)", True), ("[rate(total)]", True), ("[total].map(rate)", True), ("shop.map(shop.rate)", False)],
)
def test_a_function_inside_another_is_used_by_its_bare_name_alone(git_repo, ext, line, told):
    head, inner, rest = INNER[ext]
    repo = git_repo("inner")
    for path, text in {"pyproject.toml": PYPROJECT, "tsconfig.json": "{}\n", f"app/bill{ext}": head + inner + rest.replace("LINE", "rate(total)")}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write(f"app/bill{ext}", head + rest.replace("LINE", line))
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert [{(e.path, e.line) for e in f.evidence} for f in found] == [{(f"app/bill{ext}", 3)}] * told


#: What gives `rate` in the function once the one inside it is gone: what comes before it, in it before and after, and whether the use is lost.
CALLED = "where it is called"
INNER_GIVEN: dict[str, tuple[str, str, str, bool | str]] = {
    "nothing": ("", "", "", True),
    "a new import of a package": ("from taxes import rate\n\n\n", "", "", False),
    "a new import of the project": ("from app.shop import rate\n\n\n", "", "", False),
    "an import that it hid": ("IMPORT", "", "", False),
    "a new variable": ("", "", "    rate = int\n", False),
    "a variable that was beside it": ("", "    rate = None\n", "    rate = None\n", CALLED),
    "a variable that came after it": ("", "INNER    rate = int\n", "    rate = int\n", False),  # the function never gave it there
    "a new variable of the file": ("rate = int\n\n\n", "", "", False),
    "a new name for nothing": ("", "", "    rate = None\n", CALLED),
    "a new name for a number": ("from app import more\n\n\n", "", "    rate = more.LIMIT\n", CALLED),
    "an import of a number": ("from app.more import LIMIT as rate\n\n\n", "", "", CALLED),
    "a number in one of two": ("", "", "    rate = 1\n    if x:\n        rate = int\n", CALLED),
}


def _lost_inside(committed_repo, what: str, use: str, more: str = "", name: str = "bill", to: str = "app/bill.py") -> tuple[list, list]:
    """The places told when the function in ``bill`` goes, which is called *name* afterwards and stands in *to*; and those that are lost."""
    top, was, now, lost = INNER_GIVEN[what]
    hid = top == "IMPORT"
    top = "from taxes import rate\n\n\n" if hid else top
    head, inner, rest = INNER[".py"]
    long = "".join(f"    shop.add({n}, x)\n" for n in range(12))  # so that it is still the same one by its lines
    body = long + rest.replace("LINE", use)
    inner = was.replace("INNER", inner) if "INNER" in was else was + inner
    beside = {"app/bill.py": "\n\ndef first(x):\n    return [x, x + 1]\n", "app/other.py": "\n\ndef second(x):\n    return {x: x - 1}\n"}
    files = {"pyproject.toml": PYPROJECT, "app/__init__.py": "", "app/shop.py": SHOP[".py"], "app/more.py": "LIMIT = 3\n", **beside, "app/bill.py": top * hid + head + inner + body + beside["app/bill.py"]}
    repo = committed_repo("given", ("before", files))
    if to == "app/other.py":
        repo.write("app/bill.py", beside["app/bill.py"].lstrip())
    elif to != "app/bill.py":
        repo.git("mv", "app/bill.py", to)
    text = top + head.replace("bill", name) + now + (body.replace("\n", more + "\n") if more else body)
    repo.write(to, text + beside.get(to, beside["app/bill.py"]))
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    at = (to, text[: text.rindex("rate")].count("\n") + 1)
    return [{(e.path, e.line) for e in f.evidence} for f in found], [{at}] * (use == "rate(total)" if lost == CALLED else bool(lost))


@pytest.mark.parametrize("use", ["rate(total)", "list(map(rate, [total]))"])
@pytest.mark.parametrize("more", ["", "  # yes"], ids=["as it was", "edited"])
@pytest.mark.parametrize("what", INNER_GIVEN)
def test_a_function_inside_another_is_gone_only_where_nothing_new_gives_its_name(committed_repo, what, more, use):
    told, lost = _lost_inside(committed_repo, what, use, more)
    assert told == lost


@pytest.mark.parametrize(
    ("name", "to"),
    [("invoice", "app/bill.py"), ("bill", "app/other.py"), ("bill", "app/invoice.py"), ("invoice", "app/invoice.py")],
    ids=["renamed", "moved to another file", "its file renamed", "both renamed"],
)
@pytest.mark.parametrize("what", INNER_GIVEN)
def test_so_it_is_where_the_function_around_it_goes_elsewhere(committed_repo, what, name, to):
    told, lost = _lost_inside(committed_repo, what, "rate(total)", name=name, to=to)
    assert told == lost


@pytest.mark.parametrize("many", [3, 6])
def test_what_gives_the_name_now_is_asked_once_for_each_function(git_repo, monkeypatch, many):
    """Each of the functions of a file loses a helper of the same name: as many questions as functions, and not its square."""
    asked = []
    monkeypatch.setattr(removed_uses, "lines_bound_again", lambda module, around, *more: asked.append(around) or lines_bound_again(module, around, *more))
    before = "".join(f"def deco{n}(f):\n    def wrapper(*a):\n        return f(*a)\n\n    return wrapper\n\n\n" for n in range(many))
    repo = git_repo("many")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/deco.py", before)
    repo.commit("before")
    repo.write("app/deco.py", before.replace("    def wrapper(*a):\n        return f(*a)\n\n", "    wrapper = partial(f)\n").replace("def deco0", "from functools import partial\n\n\ndef deco0"))
    repo.commit("after")
    assert _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced") == []
    assert sorted(asked) == [f"deco{n}" for n in range(many)]


DEEP = {  # GONE: what only `inner` can use, which is in what is renamed
    ".py": ("def bill(x):\n    def inner(z):\nGONE        return rate(z)\n\nLONG    return inner(x)\n", "        def rate(y):\n            return y * 2\n\n"),
    ".ts": ("export function bill(x: any) {\n  function inner(z: any) {\nGONE    return rate(z)\n  }\nLONG  return inner(x)\n}\n", "    function rate(y: any) {\n      return y * 2\n    }\n"),
}


@pytest.mark.parametrize("name", ["bill", "invoice"], ids=["as it was", "renamed"])
@pytest.mark.parametrize("ext", DEEP)
def test_a_user_inside_of_a_function_that_was_renamed_is_told(git_repo, ext, name):
    text, gone = DEEP[ext]
    text = text.replace("LONG", "".join(f"  {'  ' * (ext == '.py')}x.add({n})\n" for n in range(12)))
    repo = git_repo("deep")
    for path, what in {"pyproject.toml": PYPROJECT, "tsconfig.json": "{}\n", f"app/bill{ext}": text.replace("GONE", gone)}.items():
        repo.write(path, what)
    repo.commit("before")
    repo.write(f"app/bill{ext}", text.replace("GONE", "").replace("bill", name))
    repo.commit("after")
    (found,) = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert {(e.path, e.line) for e in found.evidence} == {(f"app/bill{ext}", 3)}


HOOK = "export function useShop() {\n  const items: number[] = []\n  function other(x: number) { items.push(x) }\n  REMOVED\n  return { other, rate }\n}\n"
CLASS = "export class Shop {\n  other(x: number) { return x }\n  rate(x: number) { return x * 2 }\n}\n"
_GONE_CLASS = CLASS.replace("  rate(x: number) { return x * 2 }\n", "")


def _hook(function: str) -> tuple[str, str]:
    return HOOK.replace("REMOVED", function), HOOK.replace("  REMOVED\n", "").replace("other, rate", "other")


MEMO = """export function useShop() {
  function other(x: number) { return x }
  function rate(x: number) { return x }
  return useMemo(() => ({ other, rate }), [])
}
"""


def _context(function: str) -> tuple[str, str]:
    provider = """import { createContext } from "react"

export const ShopContext = createContext<any>(null)

export function ShopProvider({ children }: any) {
  function other(x: number) { return x }
REMOVED  return <ShopContext.Provider value={{ other, rate }}>{children}</ShopContext.Provider>
}
"""
    return provider.replace("REMOVED", function), provider.replace("REMOVED", "").replace("other, rate", "other")


#: What hands `rate` out, before and after, and how another file uses it: the line of the use, `X` where it is edited, comes last.
HANDED_OUT = {
    "a hook's function, taken apart": (
        _hook("function rate(x: number) { return x }"),
        'import { useShop } from "./shop"\n\nexport function Page() {\n  const { other, rate } = useShop()\n  other(1)\n  return rate(1X)\n}\n',
    ),
    "a hook's arrow function, with a dot": (
        _hook("const rate = (x: number) => x * 2"),
        'import { useShop } from "./shop"\n\nexport function Page() {\n  const shop = useShop()\n  return shop.rate(1X)\n}\n',
    ),
    "taken apart for the whole file": (
        _hook("function rate(x: number) { return x }"),
        'import { useShop } from "./shop"\n\nconst { rate } = useShop()\n\nexport const page = () => rate(1X)\n',
    ),
    "a context, taken apart": (
        _context("  function rate(x: number) { return x }\n"),
        'import { useContext } from "react"\nimport { ShopContext } from "./shop"\n\nexport function Page() {\n  const { other, rate } = useContext(ShopContext)\n  other(1)\n  return rate(1X)\n}\n',
    ),
    "a context, with a dot": (
        _context("  const rate = (x: number) => x * 2\n"),
        'import { useContext } from "react"\nimport { ShopContext } from "./shop"\n\nexport function Page() {\n  const shop = useContext(ShopContext)\n  return shop.rate(1X)\n}\n',
    ),
    "a hook's function, handed out by useMemo": (
        (
            'import { useMemo } from "react"\n' + MEMO,
            'import { useMemo } from "react"\n' + MEMO.replace("  function rate(x: number) { return x }\n", "").replace("other, rate", "other"),
        ),
        'import { useShop } from "./shop"\n\nexport function Page() {\n  const { other, rate } = useShop()\n  other(1)\n  return rate(1X)\n}\n',
    ),
    "a method, taken out of its object": (
        (CLASS, _GONE_CLASS),
        'import { Shop } from "./shop"\n\nexport function page(shop: Shop) {\n  const { rate } = shop\n  return rate(1X)\n}\n',
    ),
    "a method, taken out in the parameter": (
        (CLASS, _GONE_CLASS),
        'import { Shop } from "./shop"\n\nexport function page({ rate }: Shop) {\n  return rate(1X)\n}\n',
    ),
}


@pytest.mark.parametrize("touched", ["", "// a page\n"], ids=["the file as it was", "another line of it edited"])
@pytest.mark.parametrize("more", ["", " + 1"], ids=["as it was", "edited"])
@pytest.mark.parametrize("what", HANDED_OUT)
def test_what_an_object_hands_out_is_told_when_it_is_gone(committed_repo, what, more, touched):
    (before, after), page = HANDED_OUT[what]
    files = {"tsconfig.json": "{}\n", "app/shop.tsx": before, "app/page.tsx": page.replace("X", "")}
    repo = committed_repo("web", ("before", files))
    repo.write("app/shop.tsx", after)
    text = page.replace("X", more) + touched
    repo.write("app/page.tsx", text)
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    assert ("app/page.tsx", text[: text.rindex("rate(")].count("\n") + 1) in {(e.path, e.line) for f in found for e in f.evidence}


#: What gives `rate` in the caller's file now, for a call that nobody touched, and whether that is certainly another thing.
GIVEN_ANEW = {
    "a parameter": ("export function bill(total: number, rate: any) {\n  return rate(total)\n}\n", True),
    "a variable": ("export function bill(total: number) {\n  const rate = Math.abs\n  return rate(total)\n}\n", True),
    "a number, which nobody can call": ("export function bill(total: number) {\n  const rate = 4\n  return rate(total)\n}\n", False),
    "a function of the file": ("const rate = (x: number) => x\n\nexport function bill(total: number) {\n  return rate(total)\n}\n", True),
    "one more name in the import": ('import { other, rate } from "./shop"\n\nexport function bill(total: number) {\n  return rate(total)\n}\n', False),
    "nothing": ("export function bill(total: number) {\n  return rate(total)\n}\n", False),
}


@pytest.mark.parametrize("what", GIVEN_ANEW)
def test_a_call_that_nobody_touched_means_another_thing_only_where_something_new_gives_the_name(git_repo, what):
    now, anothers = GIVEN_ANEW[what]
    repo = git_repo("web")
    was = 'import { rate } from "./shop"\n\nexport function bill(total: number) {\n  return rate(total)\n}\n'
    for path, text in {"tsconfig.json": "{}\n", "app/shop.ts": SHOP[".ts"], "app/bill.ts": was}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("app/shop.ts", SHOP[".ts"][SHOP[".ts"].index("export function other") :])
    repo.write("app/bill.ts", now)
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    line = now[: now.index("return rate")].count("\n") + 1
    assert (("app/bill.ts", line) in {(e.path, e.line) for f in found for e in f.evidence}) is not anothers


#: What a TypeScript file had and has now, where shop.ts loses `rate`, and whether the edited line can still mean it.
TS_EDITS = {
    "recursion that an import takes": (
        "export function rate(n: any): any {\n  return n.map(rate)\n}\n",
        'import { rate } from "a-tree"\n\nexport function visit(n: any): any {\n  return n.map(rate, 1)\n}\n',
        False,
    ),
    "recursion under the old name": (
        "export function rate(n: any): any {\n  return n.map((c: any) => rate(c))\n}\n",
        "export function visit(n: any): any {\n  return n.map((c: any) => rate(c))\n}\n",
        True,
    ),
    "the same name in another function": (
        'import { rate } from "./shop"\n\nconst own = (rate: any) => rate(1)\n\nexport const bill = (n: number) => rate(n)\n',
        'import { rate } from "./shop"\n\nconst own = (rate: any) => rate(1)\n\nexport const bill = (n: number) => rate(n + 1)\n',
        True,
    ),
    "a module as one name": (
        'import * as shop from "./shop"\n\nexport const bill = (n: number) => shop.rate(n)\n',
        'import * as shop from "./shop"\n\nexport const bill = (n: number) => shop.rate(n + 1)\n',
        True,
    ),
}


@pytest.mark.parametrize("what", TS_EDITS)
def test_a_typescript_name_is_what_its_scope_makes_it(git_repo, what):
    before, after, told = TS_EDITS[what]
    repo = git_repo("web")
    own = "export function rate" in before
    for path, text in {
        "tsconfig.json": "{}\n",
        "src/shop.ts": SHOP[".ts"] if not own else "export const one = 1\n",
        "src/bill.ts": before,
    }.items():
        repo.write(path, text)
    repo.commit("before")
    if not own:
        repo.write("src/shop.ts", SHOP[".ts"][SHOP[".ts"].index("export function other") :])
    repo.write("src/bill.ts", after)
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    line = after[: after.rindex("rate")].count("\n") + 1
    assert [("src/bill.ts", line) in {(e.path, e.line) for e in f.evidence} for f in found] == [True] * told


MODEL = {
    ".py": "class Rate:\n    def total(self):\n        return 1\n\n\nclass Other:\n    def total(self):\n        return 2\n",
    ".ts": "export class Rate {\n  total(): number {\n    return 1\n  }\n  other(): number {\n    return 2\n  }\n}\n",
}
STILL = {  # what is removed, a line that uses it, what that line became, which uses it as well
    "a type in quotes": (".py", "Rate", "def bill(rate: Rate): return rate", 'def bill(rate: "Rate", more=1): return rate'),
    "in quotes in a list": (".py", "Rate", "def bill() -> list[Rate]: return []", 'def bill(more=1) -> "list[Rate]": return []'),
    "as a value": (".py", "Rate", "def bill(): return Rate()", "def bill(): return map(Rate, [1])"),
    "taken out of an object": (
        ".ts",
        "total",
        "export const bill = (rate: Rate) => rate.total()",
        "export const bill = (rate: Rate) => { const { total } = rate; return 1 }",
    ),
    "under another name": (
        ".ts",
        "total",
        "export const bill = (rate: Rate) => rate.total()",
        "export const bill = (rate: Rate) => { const { total: sum } = rate; return sum() }",
    ),
    "by a text": (
        ".ts",
        "total",
        "export const bill = (rate: Rate) => rate.total()",
        'export const bill = (rate: Rate) => rate["total"]()',
    ),
    "as a value there": (".ts", "Rate", "export const bill = () => new Rate()", "export const bill = () => [Rate]"),
}


@pytest.mark.parametrize("how", STILL)
def test_an_edited_line_that_uses_it_in_another_way_is_told(git_repo, how):
    ext, name, before, after = STILL[how]
    take = {".py": "from app.model import Rate\n\n\n", ".ts": 'import { Rate } from "./model"\n\n'}[ext]
    model = MODEL[ext]
    without = (
        model[model.index("class Other") :]
        if ext == ".py"
        else model.replace("  total(): number {\n    return 1\n  }\n", "")
        if name == "total"
        else "export const one = 1\n"
    )
    repo = git_repo("still")
    for path, text in {
        "tsconfig.json": "{}\n",
        "pyproject.toml": PYPROJECT,
        "app/__init__.py": "",
        f"app/model{ext}": model,
        f"app/bill{ext}": f"{take}{before}\n",
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write(f"app/model{ext}", without)
    repo.write(f"app/bill{ext}", f"{take}{after}\n")
    repo.commit("after")
    lines = {(e.path, e.line) for f in _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced") for e in f.evidence}
    assert (f"app/bill{ext}", take.count("\n") + 1) in lines


SCANNER = {
    ".py": "class Scanner:\n    def untracked(self, root):\n        return {root}\n\n    def tracked(self, root):\n        return {root}\n",
    ".ts": "export class Scanner {\n  untracked(root: string) {\n    return [root]\n  }\n\n  tracked(root: string) {\n    return [root]\n  }\n}\n",
}
USERS = {  # HERE: the lines that are edited
    ".py": "from app.scan import Scanner\n\n\ndef prints(root, ignored):\n    scanner = Scanner()\n    HERE\n    return sorted(found)\n",
    ".ts": 'import { Scanner } from "./scan"\n\nexport function prints(root: string, ignored: string[]) {\n  const scanner = new Scanner()\n  HERE\n  return found\n}\n',
}
OF_ITS_OWN = {  # what the line `found = scanner.untracked(root)` became, and whether the method is still asked for
    "a variable of that name": {
        ".py": ("untracked = ignored | {root}\n    untracked |= scanner.tracked(root)\n    found = untracked", False),
        ".ts": ("let untracked = [...ignored, root]\n  untracked = scanner.tracked(root)\n  const found = untracked", False),
    },
    "the method after it": {
        ".py": ("untracked = ignored | {root}\n    found = untracked | scanner.untracked(root)", True),
        ".ts": ("const untracked = [...ignored, root]\n  const found = [...untracked, ...scanner.untracked(root)]", True),
    },
}


@pytest.mark.parametrize("ext", SCANNER)
@pytest.mark.parametrize("what", OF_ITS_OWN)
def test_a_variable_with_the_name_of_a_removed_method_is_no_use_of_it(git_repo, what, ext):
    now, told = OF_ITS_OWN[what][ext]
    call = {".py": "found = scanner.untracked(root)", ".ts": "const found = scanner.untracked(root)"}[ext]
    repo = git_repo("prints")
    for path, text in {
        "pyproject.toml": PYPROJECT,
        "tsconfig.json": "{}\n",
        "app/__init__.py": "",
        f"app/scan{ext}": SCANNER[ext],
        f"app/prints{ext}": USERS[ext].replace("HERE", call),
    }.items():
        repo.write(path, text)
    repo.commit("before")
    gone = SCANNER[ext].index("  tracked" if ext == ".ts" else "    def tracked")
    repo.write(f"app/scan{ext}", SCANNER[ext][: SCANNER[ext].index("\n") + 1] + SCANNER[ext][gone:])
    repo.write(f"app/prints{ext}", USERS[ext].replace("HERE", now))
    repo.commit("after")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")
    last = USERS[ext].split("HERE")[0].count("\n") + now.count("\n") + 1
    assert [{(e.path, e.line) for e in f.evidence} for f in found] == ([{(f"app/prints{ext}", last)}] if told else [])


def test_a_function_that_moves_takes_its_calls_of_itself_along(git_repo):
    repo = git_repo("walk")
    for path, text in {
        "pyproject.toml": PYPROJECT,
        "app/__init__.py": "",
        "app/walk.py": WALK + "\n\n" + TREE,
        "app/new.py": "x = 1\n",
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("app/walk.py", "y = 1\n")
    repo.write("app/new.py", "x = 1\n\n\n" + WALK + "\n\n" + TREE)
    repo.commit("moved")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")


def test_rename_with_references_updated_is_clean(shop):
    (shop.path / "shop/pricing.py").write_text(PRICING.replace("round_price", "round_amount"))
    (shop.path / "shop/orders.py").write_text(ORDERS.replace("round_price", "round_amount"))
    shop.commit("rename everywhere")
    report = review(shop.path, "HEAD~1..HEAD")
    assert report.counts()["error"] == 0, [f.title for f in report.findings]


#: file -> its text before and after. ``price`` leaves run.py; the numbers are the lines that no longer find it.
MOVES = {
    "py: gone from inside a method, and another thing has its name": (
        {
            "shop/goods.py": (
                "class Goods:\n    def sign(self, package):\n        def kinds(x):\n            return x\n\n        return kinds(package.kinds)\n\n    def all(self, package):\n        return package.kinds\n",
                "class Goods:\n    def sign(self, package):\n        return package.kinds\n\n    def all(self, package):\n        return package.kinds\n",
            ),
            "shop/use.py": ("import shop.goods\n\n\ndef use(package):\n    return shop.goods.Goods().sign(package), package.kinds\n",) * 2,
        },
        set(),
    ),
    "py: gone from inside a function that still uses it": (
        {
            "shop/goods.py": (
                "def sign(x):\n    def kinds(y):\n        return y\n\n    return kinds(x)\n\n\ndef other(package):\n    return package.kinds\n",
                "def sign(x):\n    return kinds(x)\n\n\ndef other(package):\n    return package.kinds\n",
            ),
        },
        {("shop/goods.py", 2)},
    ),
    "py: moved, and the old file imports it back": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\ndef run(x):\n    return price(x)\n",
                            "from shop.prices import price\n\n\ndef run(x):\n    return price(x)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("import shop.run as run\nfrom shop.run import price\n\n\ndef use(x):\n    return run.price(x) + price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved without a way back": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\ndef run(x):\n    return price(x)\n", "def run(x):\n    return price(x)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("import shop.run as run\nfrom shop.run import price\n\n\ndef use(x):\n    return run.price(x) + price(x)\n",) * 2,
        },
        {("shop/run.py", 2), ("shop/use.py", 2), ("shop/use.py", 6)},
    ),
    "py: moved under a new name, and imported as the old one": (
        {
            "shop/run.py": ("def _price(x):\n    return x * 2\n\n\ndef run(x):\n    return _price(x)\n",
                            "from shop.prices import price as _price\n\n\ndef run(x):\n    return _price(x)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("from shop.run import _price\n\n\ndef use(x):\n    return _price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved under a new name, and imported as that one": (
        {
            "shop/run.py": ("def _price(x):\n    return x * 2\n\n\ndef run(x):\n    return _price(x)\n",
                            "from shop.prices import price\n\n\ndef run(x):\n    return _price(x) or price(x)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("from shop.run import _price\n\n\ndef use(x):\n    return _price(x)\n",) * 2,
        },
        {("shop/run.py", 5), ("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: the package gives it from its new place": (
        {
            "shop/__init__.py": ("from .run import price\n", "from .prices import price\n"),
            "shop/run.py": ("def price(x):\n    return x * 2\n", "X = 1\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": ("import shop\nfrom shop import price\n\n\ndef use(x):\n    return shop.price(x) + price(x)\n",) * 2,
        },
        set(),
    ),
    "py: the package gives it no more": (
        {
            "shop/__init__.py": ("from .run import price\n", ""),
            "shop/run.py": ("def price(x):\n    return x * 2\n", "X = 1\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": ("import shop\nfrom shop import price\n\n\ndef use(x):\n    return shop.price(x) + price(x)\n",) * 2,
        },
        {("app.py", 2), ("app.py", 6)},
    ),
    "ts: moved without a way back": (
        {
            "src/run.ts": ("export function price(x: number) {\n  return x * 2;\n}\n", "export const X = 1;\n"),
            "src/prices.ts": ("export const Y = 1;\n", "export function price(x: number) {\n  return x * 2;\n}\n"),
            "src/use.ts": ("import { price } from './run';\n\nexport function use(x: number) {\n  return price(x);\n}\n",) * 2,
        },
        {("src/use.ts", 1), ("src/use.ts", 4)},
    ),
    "py: the star import that should give it back leaves it out": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__ = ['OTHER']\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: a star import gives back what __all__ names": (
        {
            "shop/run.py": ("def _price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": ("", "def _price(x):\n    return x * 2\n\n\n__all__ = ['_price']\n"),
            "shop/use.py": ("from shop.run import _price\n\n\ndef use(x):\n    return _price(x)\n",) * 2,
        },
        set(),
    ),
    "py: gone from the package, and a module of that name stands there": (
        {
            "shop/__init__.py": ("def price(x):\n    return x * 2\n", ""),
            "shop/price.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": ("import shop\nfrom shop import price\n\n\ndef use(x):\n    return price(x)\n\n\ndef other(x):\n    return shop.price(x)\n",) * 2,
        },
        {("app.py", 6), ("app.py", 10)},  # the import itself runs: it gives the module
    ),
    "py: the package takes it back from the module of that name": (
        {
            "shop/__init__.py": ("def price(x):\n    return x * 2\n", "from shop.price import price\n"),
            "shop/price.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": ("import shop\nfrom shop import price\n\n\ndef use(x):\n    return price(x)\n\n\ndef other(x):\n    return shop.price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved into a module of that name, and its user follows": (
        {
            "shop/__init__.py": ("def price(x):\n    return x * 2\n", ""),
            "shop/price.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": (
                "from shop import price\n\n\ndef use(x):\n    return price(x)\n",
                "from shop import price\n\n\ndef use(x):\n    return price.price(x)\n",
            ),
        },
        set(),
    ),
    "py: gone, and only an annotation of it is left": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "price: object\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: gone, and only an error has the name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "try:\n    X = 1\nexcept ValueError as price:\n    X = 2\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: gone, and the old file sets it to None": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "price = None\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: gone, and it is imported from a file that is not there": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import price\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/run.py", 1), ("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: gone, and another module has the name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import json as price\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: gone, and a library that may not be there has the name": (
        {
            "shop/run.py": (
                "def price():\n    return 4\n\n\ndef total():\n    return price()\n",
                "try:\n    from extlib import price\nexcept ImportError:\n    pass\n\n\ndef total():\n    return price()\n",
            ),
        },
        {("shop/run.py", 8)},
    ),
    "py: gone, and one whose absence alone is caught has the name": (
        {
            "shop/run.py": (
                "def price():\n    return 4\n\n\ndef total():\n    return price()\n",
                "try:\n    from extlib import price\nexcept ModuleNotFoundError:\n    pass\n\n\ndef total():\n    return price()\n",
            ),
        },
        {("shop/run.py", 8)},
    ),
    "py: a library's takes over, with a function of the file's own behind it": (
        {
            "shop/run.py": (
                "def price():\n    return 4\n\n\ndef total():\n    return price()\n",
                "try:\n    from extlib import price\nexcept ImportError:\n    def price():\n        return 4\n\n\ndef total():\n    return price()\n",
            ),
        },
        set(),
    ),
    "py: moved, and imported back for type checkers only": (
        {
            "shop/run.py": (
                "def price(x):\n    return x * 2\n",
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\n",
            ),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and imported back for type checkers and for the program": (
        {
            "shop/run.py": (
                "def price(x):\n    return x * 2\n",
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nelse:\n    from shop.quick import price\n",
            ),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/quick.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its user takes it for type checkers only": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import price\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": (
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.run import price\n\n\ndef use(x: 'price'):\n    return x\n",
            )
            * 2,
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, in a function's annotations": (
        {
            "shop/run.py": (
                "from __future__ import annotations\n\nclass Till:\n    def add(self, x):\n        return x\n\n\ndef go(t: Till) -> Till:\n    return t\n",
                "from __future__ import annotations\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go(t: Till) -> Till:\n    return t\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, in the annotation of an attribute": (
        {
            "shop/run.py": (
                "from __future__ import annotations\n\nclass Till:\n    def add(self, x):\n        return x\n\n\nclass Desk:\n    till: Till\n",
                "from __future__ import annotations\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\nclass Desk:\n    till: Till\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, inside a list and a choice": (
        {
            "shop/run.py": (
                "from __future__ import annotations\n\nclass Till:\n    def add(self, x):\n        return x\n\n\ndef go(t: list[Till] | None = None):\n    return t\n",
                "from __future__ import annotations\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go(t: list[Till] | None = None):\n    return t\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, on a variable of a function, which Python never reads": (
        {
            "shop/run.py": (
                "class Till:\n    def add(self, x):\n        return x\n\n\ndef go(t):\n    x: Till = t\n    return x\n",
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go(t):\n    x: Till = t\n    return x\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, and the function that runs it imports it itself": (
        {
            "shop/run.py": (
                "class Till:\n    def add(self, x):\n        return x\n\n\ndef go():\n    return Till()\n",
                "from __future__ import annotations\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go() -> Till:\n    from shop.prices import Till\n\n    return Till()\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        set(),
    ),
    "py: moved, and taken back for type checkers, and a call runs it": (
        {
            "shop/run.py": (
                "class Till:\n    def add(self, x):\n        return x\n\n\ndef go():\n    return Till()\n",
                "from __future__ import annotations\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go() -> Till:\n    return Till()\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        {("shop/run.py", 10)},
    ),
    "py: moved, and taken back for type checkers, in an annotation that Python reads": (
        {
            "shop/run.py": (
                "class Till:\n    def add(self, x):\n        return x\n\n\ndef go(t: Till = None):\n    return t\n",
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import Till\n\n\ndef go(t: Till = None):\n    return t\n",
            ),
            "shop/prices.py": ("", "class Till:\n    def add(self, x):\n        return x\n"),
        },
        {("shop/run.py", 7)},
    ),
    "py: moved, and its module puts another one in its place": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nelse:\n    import sys\n\n    from shop.lazy import Lazy\n\n    sys.modules[__name__] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module gives itself another class": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from sys import modules as loaded\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nloaded[__name__].__class__ = Lazy\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module puts another one in its place by its full name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from sys import modules as loaded\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nloaded['shop.run'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module takes itself by a variable": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nthis = sys.modules[__name__]\nthis.__class__ = Lazy\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module writes its names from outside": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nfor name in ('price',):\n    setattr(sys.modules[__name__], name, len)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module fills its own namespace": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[__name__].__dict__.update(price=len)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module puts another one in its place among several": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules.update({__name__: Lazy(__name__)})\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module puts another one in its place by its spec": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[__spec__.name] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module adds one below itself by a written name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[f'{__name__}.old'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and its module puts another one in its place by its package and its name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[__package__ + '.run'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module puts another one in its place by its package and its name in one text": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[f'{__package__}.run'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module adds one below itself by a sum": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules[__name__ + '.old'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and its module adds another one by its name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nsys.modules['shop.old'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and its module asks for another one that is loaded": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import sys\n\nfrom shop.lazy import Lazy\n\nfast = name in sys.modules if (name := 'numpy') else None\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and back for type checkers by one part of a condition": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING and True:\n    from shop.prices import price\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and back for type checkers in the other branch": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from typing import TYPE_CHECKING\n\nif not TYPE_CHECKING:\n    pass\nelse:\n    from shop.prices import price\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and back where a program runs": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from typing import TYPE_CHECKING\n\nif not TYPE_CHECKING:\n    from shop.prices import price\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and back for type checkers or where something else says so": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "import os\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING or os.name:\n    from shop.prices import price\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: moved, and its module gives another module a second name": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from sys import modules as loaded\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nloaded['shop.old_prices'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: moved, and its module adds a module below itself": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from sys import modules as loaded\n\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.prices import price\nfrom shop.lazy import Lazy\n\nloaded[__name__ + '.old'] = Lazy(__name__)\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/lazy.py": ("import importlib\nimport types\n\n\nclass Lazy(types.ModuleType):\n    def __getattr__(self, name):\n        return getattr(importlib.import_module('shop.prices'), name)\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: a library's takes over": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from extlib import price\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: gone, and a builtin of that name takes the call": (
        {
            "shop/run.py": (
                "def filter(x):\n    return x * 2\n\n\ndef use(x):\n    return filter(x)\n",
                "def use(x):\n    return filter(x)\n",
            ),
        },
        {("shop/run.py", 2)},
    ),
    "py: gone, and the edited line calls something else by an alias": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\nX = 1\n", "X = 1\n"),
            "shop/tax.py": ("def tax(x):\n    return x + 1\n",) * 2,
            "shop/use.py": (
                "import shop.run as run\nfrom shop.tax import tax as levy\n\n\ndef use(x):\n    return run.price(x)\n",
                "import shop.run as run\nfrom shop.tax import tax as levy\n\n\ndef use(x):\n    return run.price(levy(x))\n",
            ),
        },
        {("shop/use.py", 6)},
    ),
    "rust: gone, and the edited line calls something else by an alias": (
        {
            "Cargo.toml": ('[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',) * 2,
            "src/lib.rs": ("pub mod run;\npub mod tax;\npub mod user;\n",) * 2,
            "src/run.rs": ("pub fn price(x: i32) -> i32 {\n    x * 2\n}\npub const X: i32 = 1;\n", "pub const X: i32 = 1;\n"),
            "src/tax.rs": ("pub fn tax(x: i32) -> i32 {\n    x + 1\n}\n",) * 2,
            "src/user.rs": (
                "use crate::tax::tax as levy;\n\npub fn go(x: i32) -> i32 {\n    crate::run::price(x)\n}\n",
                "use crate::tax::tax as levy;\n\npub fn go(x: i32) -> i32 {\n    crate::run::price(levy(x))\n}\n",
            ),
        },
        {("src/user.rs", 4)},
    ),
    "ts: gone, and the edited line calls something else by an alias": (
        {
            "src/run.ts": ("export function price(x) {\n  return x * 2;\n}\nexport const X = 1;\n", "export const X = 1;\n"),
            "src/tax.ts": ("export function tax(x) {\n  return x + 1;\n}\n",) * 2,
            "src/use.ts": (
                "import * as shop from './run.ts';\nimport { tax as levy } from './tax.ts';\nexport function use(x) {\n  return shop.price(x);\n}\n",
                "import * as shop from './run.ts';\nimport { tax as levy } from './tax.ts';\n"
                "export function use(x) {\n  return shop.price(levy(x));\n}\n",
            ),
        },
        {("src/use.ts", 4)},
    ),
    "js: gone, and the edited line calls something else by an alias": (
        {
            "src/run.js": ("export function price(x) {\n  return x * 2;\n}\nexport const X = 1;\n", "export const X = 1;\n"),
            "src/tax.js": ("export function tax(x) {\n  return x + 1;\n}\n",) * 2,
            "src/use.js": (
                "import * as shop from './run.js';\nimport { tax as levy } from './tax.js';\nexport function use(x) {\n  return shop.price(x);\n}\n",
                "import * as shop from './run.js';\nimport { tax as levy } from './tax.js';\n"
                "export function use(x) {\n  return shop.price(levy(x));\n}\n",
            ),
        },
        {("src/use.js", 4)},
    ),
    "js: gone, and still required": (
        {
            "package.json": ('{"name":"shop"}\n',) * 2,
            "src/run.js": ("function price(x) {\n  return x * 2;\n}\nmodule.exports = { price };\n", "module.exports = {};\n"),
            "src/use.js": ("const run = require('./run');\nfunction use(x) {\n  return run.price(x);\n}\nmodule.exports = { use };\n",) * 2,
        },
        {("src/use.js", 3)},
    ),
    "go: gone, beside a function of the same name that stays": (
        {
            "go.mod": ("module shop\n\ngo 1.22\n",) * 2,
            "a/a.go": ("package a\n\nfunc Price(x int) int { return x }\n", "package a\n\nconst X = 1\n"),
            "b/b.go": ("package b\n\nfunc Price(x int) int { return x }\n",) * 2,
            "use/use.go": (
                'package use\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nfunc Use() int {\n\treturn a.Price(1) + b.Price(2)\n}\n',
            )
            * 2,
        },
        {("use/use.go", 9)},
    ),
    "py: gone, and out of __all__, behind a star import": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\nX = 1\n__all__ = ['price', 'X']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/use.py": ("from shop.run import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 5)},
    ),
    "py: moved and imported back, but out of __all__": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\nX = 1\n__all__ = ['price', 'X']\n",
                            "from shop.prices import price\n\nX = price(1)\n__all__ = ['X']\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "shop/use.py": ("from shop.run import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
            "shop/named.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 5)},
    ),
    "py: gone, and out of the __all__ of a package that gave all of its module": (
        {
            "shop/__init__.py": ("from .run import *\n\n__all__ = ['price', 'X']\n", "from .run import *\n\n__all__ = ['X']\n"),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\nX = 1\n", "X = 1\n"),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "py: gone, and never in __all__": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\nX = 1\n__all__ = ['X']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/use.py": ("from shop.run import *\nfrom math import *\n\n\ndef use(price):\n    return price(X)\n",) * 2,
        },
        set(),
    ),
    "py: the star leaves it out, by a list with a type": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "def price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__: list[str] = ['OTHER']\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: the star leaves it out, by a list in parts": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "def price(x):\n    return x * 2\n\n\nOTHER = 1\nX = Y = 1\n__all__ = ['OTHER']\n__all__ += ['X']\n__all__.append('Y')\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: the star leaves it out, by a list with another module's": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "from shop import more\nfrom shop.more import *\n\n\ndef price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__ = ['OTHER'] + more.__all__\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: the star leaves it out, by a list that code makes": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "def price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__ = [n for n in ('OTHER', 'price') if n.isupper()]\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "py: a list in parts gives it back": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "def price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__ = ['OTHER']\n__all__.extend(['price'])\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: a list with another module's gives it back": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": (
                "",
                "from shop import more\nfrom shop.more import *\n\n\ndef price(x):\n    return x * 2\n\n\nOTHER = 1\n__all__ = [*more.__all__, 'price']\n",
            ),
            "shop/more.py": ("def tax(x):\n    return x\n\n\n__all__ = ['tax']\n",) * 2,
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: gone from a part whose list the package takes in": (
        {
            "shop/__init__.py": ('from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n', 'from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n'),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/other.py": ("Y = 1\n__all__ = ['Y']\n",) * 2,
            "shop/prices.py": ("", ""),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "py: gone from a part whose list the package adds": (
        {
            "shop/__init__.py": ("from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = ['Z']\nZ = 1\n__all__ += run.__all__\n", "from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = ['Z']\nZ = 1\n__all__ += run.__all__\n"),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/other.py": ("Y = 1\n__all__ = ['Y']\n",) * 2,
            "shop/prices.py": ("", ""),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "py: moved to a file that the package does not take in": (
        {
            "shop/__init__.py": ('from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n', 'from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n'),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/other.py": ("Y = 1\n__all__ = ['Y']\n",) * 2,
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n"),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "py: gone with the part that the package took in": (
        {
            "shop/__init__.py": ('from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n', 'from . import other\nfrom .other import *\n\n__all__ = [*other.__all__]\n'),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/other.py": ("Y = 1\n__all__ = ['Y']\n",) * 2,
            "shop/prices.py": ("", ""),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "py: moved to another part whose list the package takes in": (
        {
            "shop/__init__.py": ('from . import other, run\nfrom .other import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__]\n', 'from . import other, prices, run\nfrom .other import *\nfrom .prices import *\nfrom .run import *\n\n__all__ = [*run.__all__, *other.__all__, *prices.__all__]\n'),
            "shop/run.py": ("def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n", "X = 1\n__all__ = ['X']\n"),
            "shop/other.py": ("Y = 1\n__all__ = ['Y']\n",) * 2,
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n\n\n__all__ = ['price']\n"),
            "app.py": ("from shop import *\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        set(),
    ),
    "py: the star leaves it out, by a list that is written over": (
        {
            "shop/run.py": ("def price(x):\n    return x * 2\n", "from shop.prices import *\n"),
            "shop/prices.py": ("", "def price(x):\n    return x * 2\n\n\nY = 1\n__all__ = ['price']\n__all__[:] = ['Y']\n"),
            "shop/use.py": ("from shop.run import price\n\n\ndef use(x):\n    return price(x)\n",) * 2,
        },
        {("shop/use.py", 1), ("shop/use.py", 5)},
    ),
    "go: gone, and a library's of that name leaves the line": (
        {
            "go.mod": ("module shop\n\ngo 1.22\n\nrequire example.com/ext v1.0.0\n",) * 2,
            "a/a.go": ("package a\n\nfunc Price(x int) int { return x }\n", "package a\n\nconst X = 1\n"),
            "use/use.go": tuple(
                'package use\n\nimport (\n\t"example.com/ext"\n\t"shop/a"\n)\n\nvar _ = ext.Tax\n\n'
                f"func Use() int {{\n\treturn a.Price({arg})\n}}\n"
                for arg in ("ext.Price(1)", "1")
            ),
        },
        {("use/use.go", 11)},
    ),
    "go: gone, and another one of that name comes to the line": (
        {
            "go.mod": ("module shop\n\ngo 1.22\n",) * 2,
            "a/a.go": ("package a\n\nfunc Price(x int) int { return x }\n", "package a\n\nconst X = 1\n"),
            "b/b.go": ("package b\n\nfunc Price(x int) int { return x }\n",) * 2,
            "use/use.go": ('package use\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nvar _ = b.Price\n\nfunc Use() int {\n\treturn a.Price(1)\n}\n', 'package use\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nvar _ = b.Price\n\nfunc Use() int {\n\treturn a.Price(b.Price(1))\n}\n'),
        },
        {("use/use.go", 11)},
    ),
    "go: gone, and the one beside it moved": (
        {
            "go.mod": ("module shop\n\ngo 1.22\n",) * 2,
            "a/a.go": ("package a\n\nfunc Price(x int) int { return x }\n", "package a\n\nconst X = 1\n"),
            "b/b.go": ("package b\n\nfunc Price(x int) int { return x }\n", "package b\n\nconst X = 1\n"),
            "b/new.go": ("package b\n\nconst Y = 1\n", "package b\n\nconst Y = 1\n\nfunc Price(x int) int { return x }\n"),
            "use/use.go": ('package use\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nvar _ = b.Price\n\nfunc Use() int {\n\treturn a.Price(1) + b.Price(2)\n}\n',) * 2,
        },
        {("use/use.go", 11)},
    ),
    "rust: moved without a way back": (
        {
            "Cargo.toml": ('[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',) * 2,
            "src/lib.rs": ("pub mod run;\npub mod prices;\npub mod user;\n",) * 2,
            "src/run.rs": ("pub fn price(x: i32) -> i32 {\n    x * 2\n}\n", "pub const X: i32 = 1;\n"),
            "src/prices.rs": ("pub const Y: i32 = 1;\n", "pub fn price(x: i32) -> i32 {\n    x * 2\n}\n"),
            "src/user.rs": ("use crate::run::price;\n\npub fn go(x: i32) -> i32 {\n    price(x)\n}\n",) * 2,
        },
        {("src/user.rs", 4)},
    ),
    "go: moved to another package": (
        {
            "go.mod": ("module shop\n\ngo 1.22\n",) * 2,
            "run/run.go": ("package run\n\nfunc Price(x int) int { return x * 2 }\n", "package run\n\nconst X = 1\n"),
            "prices/prices.go": ("package prices\n\nconst Y = 1\n", "package prices\n\nfunc Price(x int) int { return x * 2 }\n"),
            "use/use.go": ('package use\n\nimport "shop/run"\n\nfunc Go(x int) int { return run.Price(x) }\n',) * 2,
        },
        {("use/use.go", 5)},
    ),
}


#: The names that cases have in common: what stands at the top of a repository, and what goes. A case's number behind it makes a name its own.
SHARED = re.compile(r"\b(shop|app|Base|Till|add|kinds|_?[pP]rice)\b")


def _side_by_side(git_repo, cases: dict, rule: str) -> dict[str, set[tuple[str, int | None]]]:
    """The places that *rule* names in each of *cases* (files before and after), reviewed as one change of one repository,
    whose graph the review takes further from that of the base."""
    repo, of, sides = git_repo("cases"), {}, {shape: ({}, {}) for shape in cases}
    repo.write("pyproject.toml", PYPROJECT)
    for side in (0, 1):
        for n, (shape, (files, _)) in enumerate(cases.items()):
            python = any(path.endswith(".py") for path in files)  # its packages stand at the top; any other language gets a project of its own
            for path, texts in (({"shop/__init__.py": ("", "")} if python else {}) | files).items():
                own = SHARED.sub(rf"\g<1>{n}", path) if python else f"case{n}/{path}"
                of[own] = shape, path
                sides[shape][side][own] = SHARED.sub(rf"\g<1>{n}", texts[side])
                repo.write(own, sides[shape][side][own])
        repo.commit(f"side {side}")
    assert_none_answers_for_another(sides)
    found: dict[str, set[tuple[str, int | None]]] = {shape: set() for shape in cases}
    log: list[str] = []
    for f in _by_rule(review(repo.path, "HEAD~1..HEAD", log=log.append), rule):
        for e in f.evidence:
            shape, path = of[e.path]
            found[shape].add((path, e.line))
    assert any(line.startswith("Review graph refreshed") for line in log), log
    return found


def test_a_removed_name_is_told_only_where_it_leads_to_nothing(git_repo):
    assert _side_by_side(git_repo, MOVES, "removed-still-referenced") == {shape: broken for shape, (_, broken) in MOVES.items()}


def test_a_name_that_only_an_annotation_uses_is_no_break_where_python_does_not_read_annotations(git_repo):
    """From 3.14 on an annotation runs only when something asks for it (PEP 649), and the project says that it needs 3.14."""
    shape = "py: moved, and taken back for type checkers, in an annotation that Python reads"
    repo = git_repo("lazy")
    repo.write("pyproject.toml", PYPROJECT + 'requires-python = ">=3.14"\n')
    repo.write("shop/__init__.py", "")
    for side in (0, 1):
        for path, texts in MOVES[shape][0].items():
            repo.write(path, texts[side])
        repo.commit(f"side {side}")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "removed-still-referenced")


def test_a_name_removed_in_a_folder_that_is_no_commit_is_told(git_repo):
    files, broken = MOVES["py: moved without a way back"]
    repo = git_repo("moves")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    for path, (before, _) in files.items():
        repo.write(path, before)
    repo.commit("before")
    with SnapshotBuilder(repo.path) as builder:
        base = builder.at("HEAD")
        root = builder.scratch() / "copy"
        shutil.copytree(base.root, root)
        for path, (_, after) in files.items():
            (root / path).write_text(after)
        report = review_snapshots(base, builder.from_dir(root, base.files, label="copy"), diff_texts(files))
    assert {(e.path, e.line) for f in _by_rule(report, "removed-still-referenced") for e in f.evidence} == broken


def test_removed_public_function_still_imported(shop):
    text = PRICING.split("\n\n\ndef round_price")[1]
    (shop.path / "shop/pricing.py").write_text("def round_price" + text)
    shop.commit("drop apply_discount")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "removed-still-referenced")
    assert f.symbol == "shop/pricing.py:apply_discount:Function"
    paths = {e.path for e in f.evidence}
    assert {"shop/__init__.py", "shop/orders.py"} <= paths
    assert "public-api" in f.tags  # folded in, not a second finding
    assert not _by_rule(report, "public-api-break")


LIB = '[project]\nname = "lib"\nversion = "0"\n'
TZ = "class UTC:\n    def utcoffset(self, dt):\n        return 0\n\n    def tzname(self, dt):\n        return 'UTC'\n\n\ndef now():\n    return 1\n"
PAY = """class Base:
    def pay(self, cart, method):
        return method


class Card(Base):
    def pay(self, cart, method):
        return "card"


class Visa(Card):
    def pay(self, cart, method):
        return "visa"


class Cash(Base):
    def pay(self, cart, method):
        return "cash"
"""


def test_a_removed_public_class_is_one_break_with_its_members(git_repo):
    repo = git_repo("lib")
    repo.write("pyproject.toml", LIB)
    repo.write("lib/__init__.py", "")
    repo.write("lib/tz.py", TZ)
    repo.commit("lib")
    _change(repo, "lib/tz.py", TZ.split("def now")[0], "")
    [f] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")
    assert f.title == "public `UTC` was removed"
    assert f.facts["members"] == 2 and "Its 2 public member(s) go with it." in f.message


GO_NOTES = "package notes\n\n// Get reads a note.\nfunc Get(id int) int { return id }\n\n// Keep stays.\nfunc Keep() int { return 1 }\n"


@pytest.mark.parametrize(
    ("tag", "folder", "told", "noted"),
    [
        ("v1.2.0", "notes", True, False),
        ("v0.6.2", "notes", False, False),  # nothing is promised before v1
        ("server-v2.1.0", "notes", False, False),  # no release of the module
        ("v1.2.0", "internal/notes", False, False),  # nobody outside can import it
        (None, "notes", False, True),
        (None, "internal/notes", False, False),
    ],
)
def test_a_removed_go_function_is_a_break_only_where_a_release_promised_it(git_repo, tag, folder, told, noted):
    repo = git_repo("shop")
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write(f"{folder}/notes.go", GO_NOTES)
    repo.commit("notes")
    if tag:
        repo.git("tag", tag)
    repo.write(f"{folder}/notes.go", GO_NOTES.replace("// Get reads a note.\nfunc Get(id int) int { return id }\n\n", ""))
    repo.commit("without Get")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [f.title for f in _by_rule(report, "public-api-break")] == (["public `Get` was removed"] if told else [])
    assert any("git fetch --tags" in note for note in report.notes) == noted


def test_a_change_that_gives_a_go_module_its_next_major_version_breaks_nobody(git_repo):
    """Others keep the old path, and its releases, until they choose the new one (go.dev/ref/mod, "Major version suffixes")."""
    repo = git_repo("shop")
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write("notes/notes.go", GO_NOTES)
    repo.commit("notes")
    repo.git("tag", "v1.2.0")
    repo.write("go.mod", "module example.com/shop/v2\n\ngo 1.24\n")
    repo.write("notes/notes.go", GO_NOTES.replace("// Get reads a note.\nfunc Get(id int) int { return id }\n\n", ""))
    repo.commit("version 2 without Get")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")


def test_a_go_function_that_a_release_only_mentions_is_no_break(git_repo):
    repo = git_repo("shop")
    till = "package shop\n\n// Total is there; Tax will come later.\nfunc Total() int { return 1 }\n"
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write("till.go", till)
    repo.write("till_test.go", "package shop\n\nfunc Helper() {}\n")
    repo.commit("till")
    repo.git("tag", "v1.0.0")
    repo.write("more.go", "package shop\n\nfunc Tax() {}\n\nfunc Assist() {}\n")
    repo.commit("more")
    repo.write("till.go", "package shop\n")
    repo.write("more.go", "package shop\n")
    repo.commit("without them")
    found = _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")
    assert [f.title for f in found] == ["public `Total` was removed"]


@pytest.mark.parametrize(
    "bound",
    ["//go:linkname nanotime runtime.nanotime\nfunc nanotime() int64\n\n", "//export noteDone\nfunc noteDone(id C.int) {}\n\n"],
    ids=["one of the runtime", "a callback for C"],
)
def test_a_go_function_that_no_importer_can_name_was_promised_to_nobody(git_repo, bound):
    """Go spec, "Exported identifiers": only a name with an upper case first letter can be used from another package."""
    repo = git_repo("shop")
    notes = 'package notes\n\nimport (\n\t"C"\n\t_ "unsafe"\n)\n\n%sfunc Keep() int { return 1 }\n'
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write("notes/notes.go", notes % bound)
    repo.commit("notes")
    repo.git("tag", "v1.0.0")
    repo.write("notes/notes.go", notes % "")
    repo.commit("without it")
    assert not _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")


@pytest.mark.parametrize(
    ("after", "titles"),
    [
        ({"notes/more.go": "package notes\n\nfunc Get(id int) int { return id }\n"}, []),
        ({"notes/get_linux.go": "package notes\n\nfunc Get(id int) int { return id }\n",
          "notes/get_windows.go": "package notes\n\nfunc Get(id int) int { return -id }\n",
          "notes/get_other.go": "//go:build !linux && !windows\n\npackage notes\n\nfunc Get(id int) int { return 0 }\n"}, []),
        ({"memo/memo.go": "package memo\n\nfunc Get(id int) int { return id }\n",
          "notes/more.go": 'package notes\n\nimport "example.com/shop/memo"\n\nvar Get = memo.Get\n'}, []),
        ({"memo/memo.go": "package memo\n\nfunc Get(id int) int { return id }\n"},
         ["public `Get` was removed from its package"]),
        ({"notes/more_test.go": "package notes\n\nfunc Get(id int) int { return id }\n"},
         ["public `Get` was removed from its package"]),
    ],
    ids=["another file", "a file for each system", "an alias stays", "another package", "a test"],
)
def test_a_go_function_is_named_by_its_package(git_repo, after, titles):
    repo = git_repo("shop")
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write("notes/notes.go", GO_NOTES)
    repo.commit("notes")
    repo.git("tag", "v1.2.0")
    repo.write("notes/notes.go", GO_NOTES.replace("// Get reads a note.\nfunc Get(id int) int { return id }\n\n", ""))
    for path, text in after.items():
        repo.write(path, text)
    repo.commit("Get elsewhere")
    assert [f.title for f in _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")] == titles


def test_overrides_that_break_like_their_base_are_one_break(git_repo):
    repo = git_repo("lib")
    repo.write("pyproject.toml", LIB)
    repo.write("lib/__init__.py", "")
    repo.write("lib/pay.py", PAY)
    repo.commit("lib")
    (repo.path / "lib/pay.py").write_text(PAY.replace("(self, cart, method)", "(self, cart)").replace("return method", "return cart"))
    repo.commit("drop method")
    [f] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")
    assert f.symbol == "lib/pay.py:Base.pay:Method"
    assert sorted(f.facts["overrides"]) == ["lib/pay.py:Card.pay:Method", "lib/pay.py:Cash.pay:Method",
                                            "lib/pay.py:Visa.pay:Method"]
    assert "3 override(s) change the same way" in f.message


def test_an_override_that_breaks_differently_keeps_its_own_finding(git_repo):
    repo = git_repo("lib")
    repo.write("pyproject.toml", LIB)
    repo.write("lib/__init__.py", "")
    repo.write("lib/pay.py", PAY)
    repo.commit("lib")
    new = PAY.replace("(self, cart, method)", "(self, cart)").replace("return method", "return cart")
    (repo.path / "lib/pay.py").write_text(new.replace("class Cash(Base):\n    def pay(self, cart)", "class Cash(Base):\n    def pay(self)"))
    repo.commit("drop method, and cart from Cash.pay")
    found = {f.symbol: f for f in _by_rule(review(repo.path, "HEAD~1..HEAD"), "public-api-break")}
    assert sorted(found) == ["lib/pay.py:Base.pay:Method", "lib/pay.py:Cash.pay:Method"]
    assert sorted(found["lib/pay.py:Base.pay:Method"].facts["overrides"]) == ["lib/pay.py:Card.pay:Method",
                                                                               "lib/pay.py:Visa.pay:Method"]


TZ_LIB = "class UTC:\n    def localize(self, dt):\n        return dt\n\n    def utcoffset(self, dt):\n        return 0\n\n\n"
TZ_KEEP = "def stamp(zone, dt):\n    return zone.localize(dt)\n"  # `zone.localize` is some other object's method


def _tz_repo(git_repo, use: str):
    repo = git_repo("tz")
    repo.write("pyproject.toml", '[project]\nname = "tz"\nversion = "0"\n')
    repo.write("tz/__init__.py", "")
    repo.write("tz/utc.py", TZ_LIB + TZ_KEEP)
    repo.write("tz/use.py", use)
    repo.commit("tz")
    repo.write("tz/utc.py", TZ_KEEP)
    repo.commit("drop UTC")
    return review(repo.path, "HEAD~1..HEAD")


def test_a_removed_class_does_not_flag_its_methods_names_used_on_other_objects(git_repo):
    report = _tz_repo(git_repo, "from tz.utc import stamp\n\n\ndef now(zone):\n    return stamp(zone, 0)\n")
    assert not _by_rule(report, "removed-still-referenced")


def test_a_removed_class_still_used_is_one_finding_on_the_class(git_repo):
    report = _tz_repo(git_repo, "from tz.utc import UTC\n\n\ndef stamp(dt):\n    return UTC().localize(dt)\n")
    assert [f.symbol for f in _by_rule(report, "removed-still-referenced")] == ["tz/utc.py:UTC:Class"]


@pytest.mark.parametrize(
    ("was", "now", "told"),
    [
        ("Card.ts", "Card.ts", [5, 6, 7]),
        ("Card.ts", None, [1, 2, 4, 5, 6, 7]),
        ("Card/index.ts", None, [1, 2, 4, 5, 6, 7]),
        ("Card.ts", "Card/index.ts", [5, 6, 7]),
    ],
    ids=["the file stays", "the file goes", "an index goes", "a folder takes its place"],
)
def test_the_name_of_a_file_in_an_import_is_no_use_of_the_function_with_that_name(git_repo, was, now, told):
    """``Card`` goes from Card.ts. Who takes something else from there, or from a file with that name in its own, uses nothing of it. Where the
    file goes with it, whatever is taken from there fails."""
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    size = "export const size = 1\n"
    repo.write(f"src/{was}", size + "export function Card(n: number) { return n }\n")
    repo.write("src/Tile.Card.ts", "export const tile = 1\n")
    use = "import { size } from './Card'\nimport * as all from './Card'\nimport { tile } from './Tile.Card'\nexport const far = import('./Card')\n"
    repo.write("src/use.ts", use + "import { Card } from './Card'\nexport const one = Card(size + tile)\nexport const two = all.Card(2)\n")
    repo.commit("start")
    repo.remove(f"src/{was}")
    if now:
        repo.write(f"src/{now}", size)
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    constants = [f for f in findings if f.symbol == f"src/{was}:size:Constant"]
    assert sorted(e.line or 0 for f in constants for e in f.evidence) == ([1, 6] if now is None else [])
    assert sorted(e.line or 0 for f in findings if f not in constants for e in f.evidence) == told


@pytest.mark.parametrize("first, second", [("known", "_price"), ("_price", "known")])
def test_a_sure_call_and_a_guess_from_the_same_caller_in_either_order(git_repo, tmp_path, first, second):
    repo = git_repo("shop")
    repo.write("shop.py", "TAX = 1\n")
    repo.commit("base")
    repo.write("shop.py", "def _price(x): return x + 2\ndef _guess(x): return x\ndef _unused(): return 0\n")
    repo.write(
        "app.py",
        "import shop\nfrom shop import _price as known\n"
        "globals().update({k: v for k, v in vars(shop).items() if not k.startswith('__')})\n\n"
        "def main():\n"
        f"    total = {first}(1)\n"
        f"    total += {second}(1)\n"
        "    return total + _guess(1)\n\n"
        "if __name__ == '__main__':\n    main()\n",
    )
    repo.commit("add three functions")
    report = review(repo.path, "HEAD~1..HEAD")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    expected = {"shop.py:_price:Function": "alive", "shop.py:_guess:Function": "suspected", "shop.py:_unused:Function": "dead"}
    assert report.context is not None
    for graph in (load_graph(db), report.context.hix.snap.graph):
        assert {n.id: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.id in expected} == expected
    assert {(f.symbol, f.severity) for f in _by_rule(report, "new-dead-code")} == {
        ("shop.py:_guess:Function", "info"),
        ("shop.py:_unused:Function", "warning"),
    }


def test_a_new_unreached_class_is_one_dead_code_finding_with_its_methods(shop):
    _change(shop, "shop/orders.py", "def refund(items):",
            "class _Ledger:\n    def send(self, x):\n        return x\n\n    def receive(self):\n        return 1\n\n\n"
            "def refund(items):")
    [f] = _by_rule(review(shop.path, "HEAD~1..HEAD"), "new-dead-code")
    assert f.symbol == "shop/orders.py:_Ledger:Class" and f.facts["members"] == 2


@pytest.mark.parametrize(
    ("field", "stays"),
    [
        ("create = this.define", True),
        ("create = made", True),
        ("create = this.more", False),
        ("create = this.text", False),
        ("private create = this.define", False),
        ("create = 1", False),
        ("create = [this.define]", False),
    ],
)
def test_a_method_whose_class_still_gives_the_name_by_a_field_that_can_be_called_is_not_gone(git_repo, field, stays):
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    make = "interface Make {\n  (n: number): Shop\n  <T extends Shop>(n: T): Shop\n  <T extends Shop, U = T>(n: T, ...m: U[]): Shop\n}\n"  # no semicolons
    shop = make + "export function made(n: number) { return n }\nexport class Shop {\n  create(n: number) { return n }\n  more(n: number, m: number) { return n + m }\n  text(n: number): string { return `${n}` }\n}\n"
    repo.write("src/shop.ts", shop)
    repo.write("src/use.ts", "import { Shop } from './shop'\nexport const one = (shop: Shop) => shop.create(1)\n")
    repo.commit("start")
    repo.write("src/shop.ts", shop.replace("  create(n: number) { return n }\n", f"  define(n: number) {{ return n }}\n  {field}\n"))
    findings = [f for f in review(repo.path).findings if f.rule in ("removed-still-referenced", "member-became-value")]
    assert [e.line for f in findings for e in f.evidence] == ([] if stays else [2])


@pytest.mark.parametrize(("above", "stays"), [("", True), ("@property\n    ", False)], ids=["a method", "a property, which is not called"])
def test_in_python_a_method_can_stay_as_another_name_of_a_method(git_repo, above, stays):
    repo = git_repo("shop")
    shop = "class Shop:\n    def create(self):\n        return 1\n\n    def all(self):\n        return 2\n"
    repo.write("shop.py", shop)
    repo.write("use.py", "from shop import Shop\n\n\ndef one(shop: Shop):\n    return shop.create()\n")
    repo.commit("start")
    repo.write("shop.py", shop.replace("def create(self)", f"{above}def define(self)").replace("    def all", "    create = define\n\n    def all"))
    findings = [f for f in review(repo.path).findings if f.rule in ("removed-still-referenced", "member-became-value")]
    assert [e.line for f in findings for e in f.evidence] == ([] if stays else [5])


@pytest.mark.parametrize(
    ("before", "value", "stays"),
    [
        ("@staticmethod\n    def ready(server)", "staticmethod(when_ready)", True),
        ("@classmethod\n    def ready(server)", "classmethod(when_ready)", True),
        ("@staticmethod\n    def ready(server)", "staticmethod(others)", False),
        ("def ready(server)", "staticmethod(when_ready)", False),
    ],
    ids=["static", "of the class", "another function, called otherwise", "a method of an object before"],
)
def test_in_python_a_name_that_staticmethod_gives_is_there(git_repo, before, value, stays):
    """gunicorn's settings: ``@staticmethod def default(server)`` became ``default = staticmethod(on_starting)``, fifteen times."""
    repo = git_repo("hooks")
    hooks = f"def others(a, b):\n    return a, b\n\n\nclass Hooks:\n    {before}:\n        return server\n"
    repo.write("hooks.py", hooks)
    repo.write("use.py", "from hooks import Hooks\n\n\ndef one():\n    return Hooks.ready(1)\n")
    repo.commit("start")
    repo.write("hooks.py", hooks.replace(before, "def when_ready(server)") + f"    ready = {value}\n")
    findings = [f for f in review(repo.path).findings if f.rule in ("removed-still-referenced", "public-api-break", "member-became-value")]
    assert [e.line for f in findings for e in f.evidence] == ([] if stays else [5]) and bool(findings) != stays


def test_removed_override_of_an_external_base_is_not_flagged(git_repo):
    repo = git_repo("wrap")
    repo.write("wrap.py", "import textwrap\n\n\nclass Wrapper(textwrap.TextWrapper):\n"
               "    def _split(self, text):\n        return [text]\n\n    def lines(self, text):\n"
               "        return self._split(text)\n")
    repo.commit("wrap")
    _change(repo, "wrap.py", "    def _split(self, text):\n        return [text]\n\n", "")
    report = review(repo.path, "HEAD~1..HEAD")
    assert not _by_rule(report, "removed-still-referenced")


def test_new_unreachable_function_is_dead_code(shop):
    _change(shop, "shop/orders.py", "def refund(items):", "def _legacy_rate():\n    return 1\n\n\ndef refund(items):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "new-dead-code")
    assert f.symbol == "shop/orders.py:_legacy_rate:Function" and f.severity == "warning"


def test_override_drift_across_the_class_hierarchy(shop):
    _change(shop, "shop/pricing.py", "class Checkout:\n    def pay(self, cart, method):",
            "class Checkout:\n    def pay(self, cart, method, currency):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "override-drift")
    assert f.symbol == "shop/pricing.py:Checkout.pay:Method"
    assert [e.path for e in f.evidence] == ["shop/pricing.py"] and "CardCheckout.pay" in f.evidence[0].note


def test_inverted_condition_in_used_function(shop):
    _change(shop, "shop/pricing.py", "    if percent > 0:", "    if percent <= 0:")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "logic-flip")
    assert f.line == 2 and f.facts["callers"] == 2
    assert f.severity == "warning"


def test_body_only_change_has_no_blocking_findings(shop):
    _change(shop, "shop/orders.py", "    return apply_discount(Cart(items).total(), 5)",
            "    base = Cart(items).total()\n    return apply_discount(base, 5)")
    report = review(shop.path, "HEAD~1..HEAD")
    assert report.counts()["error"] == 0 and report.counts()["warning"] == 0, [f.title for f in report.findings]
    [quote] = [c for c in report.changed if c.name == "quote"]
    assert quote.change == "modified"


def test_class_level_change_lists_the_class_and_its_tests(shop):
    # Only a class attribute changes: no method of Cart is touched, so the class itself is the changed symbol.
    _change(shop, "shop/pricing.py", "class Cart:\n", "class Cart:\n    currency = \"EUR\"\n\n")
    report = review(shop.path, "HEAD~1..HEAD")
    [cart] = [c for c in report.changed if c.name == "Cart"]
    assert cart.change == "modified" and cart.kind == "Class"
    assert "tests/test_orders.py::test_order_total" in report.tests_to_run


def test_method_change_lists_the_method_not_its_class(shop):
    _change(shop, "shop/pricing.py", "        return round_price(sum(self.items))", "        return round_price(sum(self.items), )")
    report = review(shop.path, "HEAD~1..HEAD")
    assert [c.name for c in report.changed if c.path == "shop/pricing.py"] == ["total"]


def test_new_method_lists_the_method_not_its_class(shop):
    # The blank line and comment between methods sit outside every member, but they change nothing in the class.
    _change(shop, "shop/pricing.py", "        return round_price(sum(self.items))\n",
            "        return round_price(sum(self.items))\n\n    # sizes\n    def size(self):\n        return len(self.items)\n")
    report = review(shop.path, "HEAD~1..HEAD")
    assert [(c.name, c.change) for c in report.changed if c.path == "shop/pricing.py"] == [("size", "added")]


def test_decorator_change_lists_the_function(git_repo):
    # Only the decorator's argument changes; the def line and body are untouched.
    repo = git_repo("deco")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "")
    repo.write("app/cache.py", "import functools\n\n\n@functools.lru_cache(maxsize=8)\ndef rate(x):\n    return x * 2\n")
    repo.write("app/use.py", "from app.cache import rate\n\n\ndef total(x):\n    return rate(x) + 1\n")
    repo.commit("deco")
    _change(repo, "app/cache.py", "maxsize=8", "maxsize=None")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [(c.name, c.change) for c in report.changed] == [("rate", "modified")]


def test_class_decorator_change_lists_the_class(git_repo):
    repo = git_repo("dc")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "")
    repo.write("app/state.py", "import dataclasses\n\n\n@dataclasses.dataclass\nclass State:\n    n: int = 0\n\n"
               "    def reset(self):\n        self.n = 0\n")
    repo.commit("dc")
    _change(repo, "app/state.py", "@dataclasses.dataclass\n", "@dataclasses.dataclass(slots=True)\n")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [(c.name, c.change) for c in report.changed] == [("State", "modified")]


def test_blast_radius_counts_every_selected_test_not_the_five_it_lists(shop):
    # The changed symbol lists the first 5 tests to run; its count is every test the selection finds.
    tests = "".join(f"\n\ndef test_quote_{i}():\n    assert quote([{i}]) >= 0\n" for i in range(7))
    shop.write("tests/test_quotes.py", "from shop.orders import quote" + tests)
    shop.commit("quote tests")
    _change(shop, "shop/orders.py", "    return apply_discount(Cart(items).total(), 5)",
            "    return apply_discount(Cart(items).total(), 10)")
    report = review(shop.path, "HEAD~1..HEAD")
    [quote] = [c for c in report.changed if c.name == "quote"]
    assert len(quote.tests) == 5 and quote.tests_selected == 7


def test_constructor_signature_change(shop):
    _change(shop, "shop/pricing.py", "    def __init__(self, items):", "    def __init__(self, items, currency):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "broken-call")
    assert f.symbol == "shop/pricing.py:Cart:Class"
    assert {e.line for e in f.evidence} == {5, 9, 13}


TILL = '''\
from dataclasses import dataclass


class Till:
    def add(self, price):
        return price

    def ring_up(self, price):
        return price

    @staticmethod
    def tax(price):
        return price

    @classmethod
    def opened(cls, price):
        return cls()


class Fast(Till):
    def add(self, price, count):
        return super().add(price, count)


def once(cls):
    return cls()


@once
class Bell:
    def ring(self, price):
        return price


@dataclass(frozen=True)
class Slot:
    def drop(self, price):
        return price
'''

#: One call a line; those that raise TypeError once ``count`` is a parameter of each method say so.
TILL_USERS = '''\
import shop.till as tills
from shop.till import Bell as Chime
from shop.till import Slot as Drawer
from shop.till import Till
from shop.till import Till as Desk


class Plain(Till):
    @classmethod
    def twice(cls, one):
        cls.add(one, 1, 2)
        cls.add(one, 1)  # TypeError


def test_every_way(monkeypatch, one: Till):
    add = Till.add
    add(one, 1, 2)
    add(one, 1)  # TypeError

    def spy(self, price, count):
        return add(self, price, count)

    monkeypatch.setattr(Till, "add", spy)
    Till.add(one, 1, 2)
    Desk.add(one, 1, 2)
    Desk.add(one, 1)  # TypeError
    tills.Till.add(one, 1, 2)
    Plain.add(one, 1, 2)


def test_from_an_object():
    one = Till()
    add = one.add
    add(1, 2)
    add(1)  # TypeError
    one.add(1, 2)
    one.add(1)  # TypeError
    one.add(one, 1, 2)  # TypeError
    ring_up: object = one.ring_up
    ring_up(1, 2)
    ring_up(1, 2, 3)  # TypeError


def test_the_two_that_take_no_object():
    tax = Till.tax
    tax(1, 2)
    opened = Till.opened
    opened(1, 2)


def test_a_decorator_of_the_project_can_put_an_object_in_the_place_of_the_class(slot):
    tills.Bell.ring(1, 2)
    Chime.ring(1, 2)
    Chime.ring(1)  # TypeError
    Drawer.drop(slot, 1, 2)
    Drawer.drop(slot, 1)  # TypeError


def test_set_twice_to_the_same(one):
    add = Till.add
    add(one, 1, 2)
    add = Till.add
    add(one, 1)  # TypeError


def test_not_said(either):
    add = Till.add if either else Till().add
    add(1, 2)
    add(either, 1, 2)
'''


@pytest.mark.parametrize("uncommitted", [False, True])
def test_self_is_an_argument_where_the_method_is_taken_from_its_class(shop, uncommitted):
    """``add = Till.add`` and then ``add(one, 1, 2)``, as a test wraps a method: every argument is written there."""
    shop.write("shop/till.py", TILL)
    shop.write("tests/test_till.py", TILL_USERS)
    shop.commit("till")
    text = TILL.replace("price):", "price, count):")
    (shop.path / "shop/till.py").write_text(text)
    if not uncommitted:
        shop.commit("count")
    report = review(shop.path, None if uncommitted else "HEAD~1..HEAD")
    told = {(e.path, e.line) for f in _by_rule(report, "broken-call") for e in f.evidence}
    assert told == {("tests/test_till.py", n) for n, line in enumerate(TILL_USERS.splitlines(), 1) if "# TypeError" in line}


def test_a_name_that_is_the_class_in_one_of_its_bindings_is_not_taken_for_an_object(shop):
    slot = "class Slot:\n    def drop(self, price):\n        return price\n"
    arms = "import sys\n\nif sys.platform == 'win32':\n" + "".join(f"    {x}".rstrip() + "\n" for x in slot.splitlines()) + "else:\n"
    shop.write("shop/slot.py", slot)
    shop.write("shop/arms.py", arms + "".join(f"    {x}\n" for x in slot.splitlines()))
    uses = "try:\n    from shop.slot import Slot as K\nexcept ImportError:\n    K = None\nfrom shop.arms import Slot as A\nfrom shop import arms\n\n\n"
    shop.write("shop/uses.py", uses + "def use(one):\n    K.drop(one, 1, 2)\n    A.drop(one, 1, 2)\n    arms.Slot.drop(one, 1, 2)\n    K.drop()\n")
    shop.commit("slot")
    for path in ("shop/slot.py", "shop/arms.py"):
        (shop.path / path).write_text((shop.path / path).read_text().replace("price):", "price, count):"))
    shop.commit("count")
    assert {e.line for f in _by_rule(review(shop.path, "HEAD~1..HEAD"), "broken-call") for e in f.evidence} <= {13}


#: What a receiver is stands where its name is bound: here, in another file, in the body of a class. ``add`` gets a second argument.
RECEIVERS = '''\
import shop.held as held
import shop.slot as slots
from shop.loop import ring
from shop.slot import Slot


class Box:
    kind = Slot
    one = Slot()
    both = Slot

    def go(self, one):
        self.kind.add(one, 1, 2)
        self.kind.add()  # TypeError
        self.one.add(1, 2)
        self.both.add(one, 1, 2)
        self.both.add(1, 2)


class Written(Box):
    kind: type[Slot] = Slot
    other: object = Slot
    held: Slot | None = None
    of: "type[Slot]"

    def said(self, one, given: type[Slot], till: Slot):
        self.kind.add(one, 1, 2)
        self.other.add(one, 1, 2)
        self.held.add(1, 2)
        self.held.add(1)  # TypeError
        self.of.add(one, 1, 2)
        given.add(one, 1, 2)
        given.add(1, 2)  # TypeError
        till.add(1, 2)
        till.add(1)  # TypeError
        local: type[Slot] = Slot
        local.add(one, 1, 2)
        local.add(1, 2)  # TypeError


class Named:
    kind = Slot
    typed: type[Slot] = Slot
    one = Slot()
    Slot: type[Slot] = Slot
    after = Slot

    def go(self, one):
        self.kind.add(one, 1, 2)
        self.typed.add(one, 1, 2)
        self.Slot.add(one, 1, 2)
        self.after.add(one, 1, 2)
        self.one.add(1, 2)
        self.one.add(1)  # TypeError


class Around:
    first: "Inner"
    second: type["Inner"]

    class Inner(Slot):
        pass

    def go(self, one):
        self.first.add(1, 2)
        self.second.add(one, 1, 2)


class Renamed:
    kind = Slot
    Slot = Slot()
    after = Slot

    def go(self, one):
        self.kind.add(one, 1, 2)
        self.Slot.add(1, 2)
        self.Slot.add(1)  # TypeError
        self.after.add(1, 2)
        self.after.add(1)  # TypeError


class Small(Box):
    both = Slot()

    def again(self, one):
        self.kind.add(one, 1, 2)


def elsewhere(one):
    held.K.add(one, 1, 2)
    held.K.add()  # TypeError
    held.one.add(1, 2)
    held.one.add(1)  # TypeError
    held.one.add(one, 1, 2)  # TypeError


def called_like_the_class():
    Slot = slots.Slot()
    Slot.add(1, 2)
    Slot.add(1)  # TypeError
    Slot.add(Slot, 1, 2)  # TypeError


def either(flag, one):
    if flag:
        it = Slot
    else:
        it = Slot()
    it.add(one, 1, 2)
    it.add(1, 2)
    it.add()  # TypeError


def in_a_circle(one):
    ring.add(1, 2)
    ring.add(one, 1, 2)


class Sub(Slot):
    @classmethod
    def twice(cls):
        super().add(cls(), 1, 2)
        super().add(1, 2)  # TypeError

    @staticmethod
    def thrice(one):
        super(Sub, Sub).add(one, 1, 2)

    def add(self, price, count):
        return super().add(price, count)
'''


def test_a_receiver_is_what_its_name_is_bound_to(shop):
    slot = "class Slot:\n    def add(self, price):\n        return price\n"
    shop.write("shop/slot.py", slot)
    shop.write("shop/held.py", "try:\n    from shop.slot import Slot as K\nexcept ImportError:\n    K = None\nfrom shop.slot import Slot\n\none = Slot()\n")
    shop.write("shop/loop.py", "from shop.pool import ring\n")
    shop.write("shop/pool.py", "from shop.loop import ring\n")
    shop.write("shop/uses.py", RECEIVERS)
    shop.commit("slot")
    shop.write("shop/slot.py", slot.replace("price):", "price, count):"))
    shop.commit("count")
    told = {(e.path, e.line) for f in _by_rule(review(shop.path, "HEAD~1..HEAD"), "broken-call") for e in f.evidence}
    assert told == {("shop/uses.py", n) for n, line in enumerate(RECEIVERS.splitlines(), 1) if "# TypeError" in line}


BASE_TILL = "class Base:\n    def price(self{}):\n        return 1\n\n\nclass Till(Base):\n"
OWN = "    def price(self, x):\n        return x\n"
TILL_USER = "from shop.till import Till\n\n\ndef use():\n    return Till().price(5)\n"
#: What the change does -> the files before and after, and the lines whose call no longer fits what it reaches now.
HANDED_OVER = {
    "a method goes, and the base has one with other arguments": (
        {"shop/till.py": (BASE_TILL.format("") + OWN, BASE_TILL.format("") + "    pass\n"), "shop/use.py": (TILL_USER,) * 2},
        {("shop/use.py", 5)},
    ),
    "a method goes, and the base has one that fits": (
        {"shop/till.py": (BASE_TILL.format(", y") + OWN, BASE_TILL.format(", y") + "    pass\n"), "shop/use.py": (TILL_USER,) * 2},
        set(),
    ),
    "a class comes between, with a method that takes more": (
        {
            "shop/till.py": (
                BASE_TILL.format(", y") + "    pass\n",
                BASE_TILL.format(", y").replace("Till(Base)", "Middle(Base)")
                + "    def price(self, a, b):\n        return a\n\n\nclass Till(Middle):\n    pass\n",
            ),
            "shop/use.py": (TILL_USER,) * 2,
        },
        {("shop/use.py", 5)},
    ),
    "the import leads to another function": (
        {
            "shop/a.py": ("def price(x):\n    return x\n",) * 2,
            "shop/b.py": ("def price(x, y):\n    return x + y\n",) * 2,
            "shop/use.py": tuple(f"from shop.{m} import price\n\n\ndef use():\n    return price(5)\n" for m in "ab"),
        },
        {("shop/use.py", 5)},
    ),
    "the package gives another function": (
        {
            "shop/__init__.py": ("from shop.a import price\n", "from shop.b import price\n"),
            "shop/a.py": ("def price(x):\n    return x\n",) * 2,
            "shop/b.py": ("def price(x, y):\n    return x + y\n",) * 2,
            "app.py": ("from shop import price\n\n\ndef use():\n    return price(5)\n",) * 2,
        },
        {("app.py", 5)},
    ),
    "two calls of one name on one line, and both imports lead to others that fit": (
        {
            "shop/old.py": (
                "class Goods:\n    def price(self, x):\n        return x\n\n\nclass Shipping:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/new.py": (
                "class Goods:\n    def price(self, x):\n        return x\n\n\nclass Shipping:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/use.py": (
                "from shop.old import Goods\nfrom shop.old import Shipping\n\n\ndef use(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n",
                "from shop.new import Goods\nfrom shop.new import Shipping\n\n\ndef use(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n",
            ),
        },
        set(),
    ),
    "two calls of one name on one line, and one import leads to another that takes more": (
        {
            "shop/old.py": (
                "class Goods:\n    def price(self, x):\n        return x\n\n\nclass Shipping:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/new.py": (
                "class Goods:\n    def price(self, x, currency):\n        return x\n\n\nclass Shipping:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/use.py": (
                "from shop.old import Goods\nfrom shop.old import Shipping\n\n\ndef use(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n",
                "from shop.new import Goods\nfrom shop.old import Shipping\n\n\ndef use(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n",
            ),
        },
        {("shop/use.py", 6)},
    ),
    "two objects on one line, and one import for both leads to the same elsewhere": (
        {
            "shop/a.py": (
                "class Small:\n    def price(self, x):\n        return x\n\n\nclass Big:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/b.py": (
                "class Small:\n    def price(self, x):\n        return x\n\n\nclass Big:\n    def price(self, x, y):\n        return x + y\n",
            )
            * 2,
            "shop/use.py": (
                "from shop.a import Small, Big\n\n\ndef use():\n    return Small().price(1) + Big().price(1, 2)\n",
                "from shop.b import Small, Big\n\n\ndef use():\n    return Small().price(1) + Big().price(1, 2)\n",
            ),
        },
        set(),
    ),
    "a function and a method of one name on one line, and the function leads elsewhere": (
        {
            "shop/a.py": ("class Small:\n    def price(self, x):\n        return x\n\n\ndef price(x):\n    return x\n",) * 2,
            "shop/b.py": ("def price(x, y):\n    return x + y\n",) * 2,
            "shop/use.py": (
                "from shop.a import Small\nfrom shop.a import price\n\n\ndef use():\n    return Small().price(1) + price(1)\n",
                "from shop.a import Small\nfrom shop.b import price\n\n\ndef use():\n    return Small().price(1) + price(1)\n",
            ),
        },
        {("shop/use.py", 6)},
    ),
    "one name for two functions of other names": (
        {
            "shop/a.py": ("def sell(x):\n    return x\n",) * 2,
            "shop/b.py": ("def charge(x, y):\n    return x + y\n",) * 2,
            "shop/use.py": (
                "from shop.a import sell as pick\n\n\ndef use():\n    return pick(1)\n",
                "from shop.b import charge as pick\n\n\ndef use():\n    return pick(1)\n",
            ),
        },
        {("shop/use.py", 5)},
    ),
    "a call that fitted neither before nor now": (
        {
            "shop/a.py": ("def fee(x, y):\n    return x + y\n",) * 2,
            "shop/b.py": ("def fee(x, y):\n    return x + y\n",) * 2,
            "shop/use.py": (
                "from shop.a import fee\n\n\ndef use():\n    return fee(1)\n",
                "from shop.b import fee\n\n\ndef use():\n    return fee(1)\n",
            ),
        },
        set(),
    ),
    "a call that did not fit before is not this change's": (
        {"shop/till.py": (BASE_TILL.format("") + "    pass\n", BASE_TILL.format("") + "    x = 1\n"), "shop/use.py": (TILL_USER,) * 2},
        set(),
    ),
}


def test_a_call_that_reaches_another_definition_now_is_held_against_it(git_repo):
    assert _side_by_side(git_repo, HANDED_OVER, "broken-call") == {shape: broken for shape, (_, broken) in HANDED_OVER.items()}


def test_a_decorator_that_leads_through_very_much_code_stays_unread(shop):
    """300 functions that call each other, and 16 that each call the next one twice: neither ends the review nor holds it up."""
    chain = "\n".join(f"def a{i}(c):\n    return a{i + 1}(c)\n" for i in range(300)) + "\ndef a300(c):\n    return c\n"
    wide = "\n".join(f"def b{i}(c):\n    return b{i + 1}(c) or b{i + 1}(c)\n" for i in range(16)) + "\ndef b16(c):\n    return c\n"
    source = chain + wide + "\n".join(f"\n@{d}\nclass {n}:\n    def drop(self, price):\n        return price\n" for d, n in (("a0", "A"), ("b0", "B")))
    shop.write("shop/slot.py", source)
    shop.write("shop/uses.py", "import shop.slot as s\n\n\ndef use(one):\n    s.A.drop(one, 1, 2)\n    s.B.drop(one, 1, 2)\n")
    shop.commit("slot")
    shop.write("shop/slot.py", source.replace("price):", "price, count):"))
    shop.commit("count")
    began = time.monotonic()
    assert not _by_rule(review(shop.path, "HEAD~1..HEAD"), "broken-call")
    assert time.monotonic() - began < 20


def test_a_folder_that_is_no_commit_is_reviewed_by_its_own_files(shop):
    """An evaluation changes a copy of the tree and reviews that: git knows neither the copy nor its text."""
    shop.write("shop/till.py", TILL)
    shop.write("tests/test_till.py", TILL_USERS)
    shop.commit("till")
    text = TILL.replace("price):", "price, count):")
    with SnapshotBuilder(shop.path) as builder:
        base = builder.at("HEAD")
        root = builder.scratch() / "copy"
        shutil.copytree(base.root, root)
        (root / "shop/till.py").write_text(text)
        report = review_snapshots(base, builder.from_dir(root, base.files, label="copy"), diff_texts({"shop/till.py": (TILL, text)}))
    told = {(e.path, e.line) for f in _by_rule(report, "broken-call") for e in f.evidence}
    assert told == {("tests/test_till.py", n) for n, line in enumerate(TILL_USERS.splitlines(), 1) if "# TypeError" in line}


DECORATORS = '''\
import functools
from dataclasses import dataclass
from typing import overload

ALL = {}


def register(cls):
    ALL[cls.__name__] = cls
    return cls


def named(name):
    def keep(cls):
        return ALL.setdefault(name, cls)

    return keep


@overload
def either(cls: type) -> type: ...
@overload
def either(cls: None = None, *, name: str) -> object: ...
def either(cls=None, *, name=""):
    if cls is None:
        return functools.partial(either, name=name)
    cls = dataclass(cls)
    return cls


def later(cls=None, **options):
    return (lambda c: later(c, **options)) if cls is None else register(cls)


def longer(cls):
    class Longer(cls):
        pass

    return functools.wraps(cls, updated=())(Longer)


class Registry:
    def add(self, name):
        def keep(cls):
            self.last = cls
            return cls

        return keep

    @classmethod
    def plain(cls, given):
        return given

    def __call__(self, cls):
        return cls


registry = Registry()


def once(cls):
    return cls()


def cached(cls):
    made = cls()
    return made
'''


@pytest.mark.parametrize(
    ("decorator", "leaves"),
    [
        ("register", "class"),
        ("named('slot')", "class"),
        ("either", "class"),
        ("either(name='slot')", "class"),
        ("later", "class"),
        ("later(name='slot')", "class"),
        ("longer", "class"),
        ("registry.add('slot')", "class"),
        ("Registry.plain", "class"),
        ("registry", "class"),
        ("register\n@dataclass(frozen=True)", "class"),
        ("once", "object"),
        ("cached", "object"),
        ("once\n@register", "object"),
    ],
)
def test_a_decorator_is_read_for_what_it_leaves_under_the_name(shop, decorator, leaves):
    """``@register`` leaves the class, so ``till.Slot.drop(slot, 1, 2)`` is right; ``@once`` leaves an object of it."""
    shop.write("shop/deco.py", DECORATORS)
    source = f"from dataclasses import dataclass\n\nfrom shop.deco import *\n\n\n@{decorator}\nclass Slot:\n    def drop(self, price):\n        return price\n"
    shop.write("shop/slot.py", source)
    calls = ["slots.Slot.drop(one, 1, 2)", "slots.Slot.drop(1, 2)", "Other.drop(one, 1, 2)", "Other.drop(1, 2)"]
    shop.write("shop/uses.py", "\n".join(["import shop.slot as slots", "from shop.slot import Slot as Other", "", "", "def use(one):", *(f"    {c}" for c in calls)]) + "\n")
    shop.commit("slot")
    shop.write("shop/slot.py", source.replace("price):", "price, count):"))
    shop.commit("count")
    told = {e.line for f in _by_rule(review(shop.path, "HEAD~1..HEAD"), "broken-call") for e in f.evidence}
    assert told == ({7, 9} if leaves == "class" else {6, 8})


def test_worktree_review_and_untracked_files(shop):
    (shop.path / "shop/promo.py").write_text("from shop.pricing import round_price\n\n\ndef promo(v):\n    return round_price(v, 1)\n")
    report = review(shop.path, None, cache_dir=shop.path / ".code-intel" / "review-cache")
    report = review(shop.path, None, cache_dir=shop.path / ".code-intel" / "review-cache")  # cache now on disk
    assert report.head == WORKTREE
    assert not any(f["path"].startswith(".code-intel/") for f in report.files)
    [f] = _by_rule(report, "broken-call")
    assert f.evidence[0].path == "shop/promo.py" and "takes 1 positional argument(s) but 2 were given" in f.evidence[0].note


def test_report_json_schema_and_stable_ids(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    a = review(shop.path, "HEAD~1..HEAD").to_dict()
    b = review(shop.path, "HEAD~1..HEAD").to_dict()
    assert a["schema"] == SCHEMA
    assert a["summary"]["verdict"] == "changes-requested"
    assert [f["id"] for f in a["findings"]] == [f["id"] for f in b["findings"]]
    f = a["findings"][0]
    for key in ("id", "rule", "severity", "confidence", "title", "path", "line", "side", "evidence", "suggestion"):
        assert key in f
    json.dumps(a)


def test_review_command_json_markdown_and_fail_on(shop):
    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    runner = CliRunner()
    res = runner.invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--format", "json", "--no-cache"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["schema"] == ISSUES_SCHEMA and data["summary"]["by_severity"]["error"] == 1
    md = runner.invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--format", "markdown", "--no-cache"])
    assert "broken-call" in md.output and "`shop/orders.py:5`" in md.output
    res = runner.invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--fail-on", "error", "--no-cache"])
    assert res.exit_code == 1 and "broken-call" in res.output


FAKE_GIT = """\
import io, os, sys, tarfile, time
if "ls-tree" in sys.argv:
    os.write(1, b"100644 blob " + b"0" * 40 + b"\\ta.py\\0")
    sys.exit()
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
    info = tarfile.TarInfo("a.py")
    info.size = 6
    tar.addfile(info, io.BytesIO(b"x = 1\\n"))
try:
    os.write(1, buf.getvalue())
    time.sleep(0.3)
    os.write(1, bytes(10240))
except BrokenPipeError:
    sys.exit(141)
"""


def test_a_long_decorator_is_walked_once_however_often_it_names_its_class(git_repo, monkeypatch):
    """Each mention of a name asks what gives it; and so does each use of the class."""
    repo = git_repo("shop")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/deco.py", "def keep(cls):\n" + "".join(f"    if cls is {n}:\n        return cls\n" for n in range(150)) + "    return cls\n")
    cart = "from shop.deco import keep\n\n\n@keep\nclass Cart:\n    def total(self, x):\n        return x\n"
    repo.write("shop/cart.py", cart)
    uses = "".join(f"\n\ndef use{n}(c):\n    return Cart.total(c, 1)\n" for n in range(5))
    repo.write("shop/desk.py", f"from shop.cart import Cart\n{uses}")
    repo.commit("shop")
    repo.write("shop/cart.py", cart.replace("self, x", "self, x, y"))
    repo.commit("a second argument")
    walked: Counter[str] = Counter()

    def counted(scope):
        walked[getattr(scope, "name", "")] += 1
        return own_nodes(scope)

    monkeypatch.setattr("code_intel.review.decorated.own_nodes", counted)
    [broken] = _by_rule(review(repo.path, "HEAD~1..HEAD"), "broken-call")
    assert len(broken.evidence) >= 5 and walked["keep"] <= 7  # once for its names, and for its returns at each use


def test_extract_reads_the_archive_to_its_end(tmp_path, monkeypatch):
    # git writes another record after tar's end marker; a reader that stops at the marker breaks git's pipe.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_git.py").write_text(FAKE_GIT)
    (bin_dir / "git").write_text(f"#!/bin/sh\nexec {sys.executable} {bin_dir / 'fake_git.py'} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    extract(tmp_path, "0" * 40, tmp_path / "out")
    assert (tmp_path / "out" / "a.py").read_text() == "x = 1\n"


def test_snapshot_cache_is_reused(shop, tmp_path):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    cache = tmp_path / "cache"
    review(shop.path, "HEAD~1..HEAD", cache_dir=cache)
    assert len(list(cache.glob("*.pickle"))) == 2
    again = review(shop.path, "HEAD~1..HEAD", cache_dir=cache)
    assert len(_by_rule(again, "broken-call")) == 1


# ── building blocks ───────────────────────────────────────────────────────────


def test_parse_range(shop):
    assert parse_range(shop.path, None) == ("HEAD", WORKTREE)
    assert parse_range(shop.path, "main") == ("main", WORKTREE)
    assert parse_range(shop.path, "HEAD~0..HEAD") == ("HEAD~0", "HEAD")
    base, head = parse_range(shop.path, "main...HEAD")
    assert head == "HEAD" and len(base) == 40
    with pytest.raises(ValueError):
        parse_range(shop.path, "--output=x")


def test_diff_line_map():
    d = parse_unified(
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -2,0 +3,2 @@\n+a\n+b\n"
        "@@ -5,2 +7 @@\n-c\n-d\n+e\n"
        "@@ -9 +10,0 @@\n-f\n"
    )
    [fd] = d.files
    assert fd.status == "modified"
    assert [fd.map_line(n) for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)] == [1, 2, 5, 6, None, None, 8, 9, None, 10]
    assert fd.added_lines == {3, 4, 7} and fd.removed_lines == {5, 6, 9}


def test_diff_added_and_deleted_files():
    d = parse_unified(
        "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+x\n"
        "diff --git a/o.py b/o.py\ndeleted file mode 100644\n--- a/o.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-y\n"
    )
    assert [(f.status, f.old_path, f.new_path) for f in d.files] == [("added", None, "n.py"), ("deleted", "o.py", None)]


@pytest.mark.parametrize(
    "params,call,problems",
    [
        ("(a, b)", CallSite(1, (), False, False, 1), ["missing required argument 'b'"]),
        ("(a, b=1)", CallSite(1, (), False, False, 1), []),
        ("(a)", CallSite(2, (), False, False, 1), ["takes 1 positional argument(s) but 2 were given"]),
        ("(a, *rest)", CallSite(5, (), False, False, 1), []),
        ("(a, *, key)", CallSite(1, (), False, False, 1), ["missing required keyword-only argument 'key'"]),
        ("(a)", CallSite(1, ("zz",), False, False, 1), ["got an unexpected keyword argument 'zz'"]),
        ("(a, **kw)", CallSite(1, ("zz",), False, False, 1), []),
        ("(a, /, b)", CallSite(0, ("a", "b"), False, False, 1), ["positional-only argument 'a' passed by keyword",
                                                                 "missing required argument 'a'"]),
        ("(a, b)", CallSite(0, (), True, False, 1), []),  # f(*args): cannot tell
        ("(a, b)", CallSite(1, ("a",), False, False, 1), ["got multiple values for argument 'a'",
                                                           "missing required argument 'b'"]),
    ],
)
def test_bind(params, call, problems):
    assert bind(Signature.parse(params), call) == problems


def test_breaking_changes():
    old, new = Signature.parse("(a, b=1, *, c=2)"), Signature.parse("(b, a, d, *, c)")
    out = breaking_changes(old, new)
    assert "parameter 'b' lost its default" in out
    assert "parameter 'c' lost its default" in out
    assert "new required parameter 'd'" in out
    assert "positional parameters reordered" in out
    assert breaking_changes(Signature.parse("(a)"), Signature.parse("(a, b=None)")) == []


def test_code_uses_skips_strings_comments_and_definitions():
    from code_intel.review.checks import code_uses

    lines = [
        "from shop.pricing import (",
        "    Cart,",
        "    round_price,",
        ")",
        "# round_price(x) in a comment",
        'DOC = "call round_price(x)"',
        "def round_price(v):",
        "    return pricing.round_price(v) + round_price(v)",
        "round_price = None",
    ]
    assert code_uses(lines, "round_price", python=True) == [3, 8]
    assert code_uses(["// round_price()", "x = api.round_price(1)"], "round_price", python=False) == [2]
    defined = ["func round_price(n int) int { return n }", "func (c Cart) round_price() int {", "func tax(n int) int { return round_price(n) }"]
    assert code_uses(defined, "round_price", python=False) == [3]


@pytest.mark.parametrize(
    "old,new,flip",
    [
        ("    if x:", "    if not x:", True),
        ("    if a and b:", "    if not (a and b):", True),
        ("    if not (a or b):", "    if a or b:", True),
        ("    if a is None:", "    if a is not None:", True),
        ("    while n < 3:", "    while n >= 3:", True),
        ("    return a == b", "    return a != b", True),
        ("    if (a and b):", "    if a and b:", False),  # formatting only
        ("    if a:", "    if b:", False),
        ("    x = 1", "    x = 2", False),
    ],
)
def test_is_flip(old, new, flip):
    from code_intel.review.checks import _is_flip

    assert _is_flip(old, new) is flip


def test_renamed_override_falls_back_to_the_base(shop):
    _change(shop, "shop/pricing.py", "class CardCheckout(Checkout):\n    def pay(self, cart, method):",
            "class CardCheckout(Checkout):\n    def pay_card(self, cart, method):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "override-drift")
    assert f.symbol == "shop/pricing.py:CardCheckout.pay:Method"
    assert "no longer overrides `Checkout.pay`" in f.title
    assert not _by_rule(report, "removed-still-referenced")  # pay still resolves (to the base): not "broken"


def test_override_renamed_together_with_its_base_is_a_note(shop):
    path = shop.path / "shop/pricing.py"
    src = path.read_text().replace("    def pay(self, cart, method):\n        return method",
                                   "    def pay(self, cart, method):\n        return self._pay(cart, method)\n\n"
                                   "    def _pay(self, cart, method):\n        return method")
    path.write_text(src.replace("    def pay(self, cart, method):\n        return \"card\"",
                                "    def _pay(self, cart, method):\n        return \"card\""))
    shop.commit("pay is a shim over _pay; the override moves to _pay")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "override-drift")
    assert f.severity == "info" and "now overrides `Checkout._pay`" in f.title


def test_new_public_function_without_callers_or_tests(shop):
    _change(shop, "shop/orders.py", "def refund(items):", "def gift_wrap(items):\n    return items\n\n\ndef refund(items):")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = _by_rule(report, "new-dead-code")
    assert f.symbol == "shop/orders.py:gift_wrap:Function" and f.severity == "warning"


def test_units_group_symbols_that_call_each_other(shop):
    (shop.path / "shop/pricing.py").write_text(PRICING.replace("round(value, 2)", "round(value, 3)")
                                               .replace("return method", "return str(method)"))
    (shop.path / "shop/orders.py").write_text(ORDERS.replace("return round_price(-Cart", "return -round_price(Cart"))
    shop.commit("touch both files")
    report = review(shop.path, "HEAD~1..HEAD")
    units = report.to_dict()["units"]
    assert len(units) == 1  # refund calls round_price, and pricing's two changes share a file
    assert set(units[0]["files"]) == {"shop/orders.py", "shop/pricing.py"}


def test_report_context_outlives_the_scratch_folder(shop):
    from code_intel.review.pack import pack_context

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    report = review(shop.path, "HEAD~1..HEAD")  # the scratch trees are gone once this returns
    text = pack_context(report, report.context)
    assert "shop/orders.py:5 in order_total [outside diff]: return round_price(" in text


# ── inside `code-intel prepush` / `code-intel pr` (the diff report of code_intel.pr.report) ─────────────────


@pytest.fixture(scope="module")
def cart_pr(tmp_path_factory):
    """feat-pr's shop repo, where the pull request adds a required parameter to ``cart_total``: the dependency
    report lists its callers; only the graph checks can say that those calls now raise TypeError."""
    from code_intel.db import GraphStore
    from code_intel.tests.graph_fixture import build_python_graph, write_repo
    from code_intel.tests.review_fixture import BASE_FILES, CART_BASE
    from code_intel.tests.review_fixture import git as g

    root = tmp_path_factory.mktemp("cartpr")
    write_repo(root, BASE_FILES)
    g(root, "commit", "-q", "-m", "base")
    g(root, "branch", "-q", "-M", "main")
    g(root, "checkout", "-q", "-b", "feature")
    head = {**BASE_FILES, "shop/cart.py": CART_BASE.replace("def cart_total(items):", "def cart_total(items, currency):")}
    graph = build_python_graph(root, head)
    g(root, "commit", "-q", "-am", "feature: totals per currency")
    db = tmp_path_factory.mktemp("cartdb") / "graph.db"
    adapter = GraphStore(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    del adapter
    return root, db


def test_prepush_reports_graph_checks(cart_pr):
    from code_intel.cli import cli

    root, db = cart_pr
    args = ["prepush", "--db", str(db), "--repo", str(root), "--committed"]
    data = json.loads(CliRunner().invoke(cli, [*args, "--json"], catch_exceptions=False).stdout)
    assert data["checks"]["schema"] == SCHEMA and data["counts"]["check_errors"] == 1
    f = data["findings"][0]
    assert f["rule"] == "broken-call" and f["path"] == "shop/cart.py"
    assert {(e["path"], e["line"]) for e in f["evidence"]} == {("shop/checkout.py", 5), ("tests/test_cart.py", 5)}
    text = CliRunner().invoke(cli, args, catch_exceptions=False).output
    assert text.index("broken-call") < text.index("shop/checkout.py:5")
    md = CliRunner().invoke(cli, [*args, "--markdown"], catch_exceptions=False).output
    assert "#### Graph checks" in md and md.index("#### Graph checks") < md.index("#### Changed symbols")
    gate = CliRunner().invoke(cli, [*args, "--fail-on", "error"])
    assert gate.exit_code == 1 and "1 graph-check error(s)" in gate.output
    off = json.loads(CliRunner().invoke(cli, [*args, "--json", "--no-checks"], catch_exceptions=False).output)
    assert "findings" not in off and "check_errors" not in off["counts"]


def test_pr_comment_carries_the_graph_checks(cart_pr):
    from code_intel.cli import cli

    root, db = cart_pr
    res = CliRunner().invoke(cli, ["pr", "--base", "main", "--head", "feature", "--db", str(db), "--repo", str(root)],
                             catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert "#### Graph checks" in res.output and "broken-call" in res.output


def test_checks_never_break_the_report(tmp_path):
    from code_intel.review.findings import attach, failures, markdown_lines

    report = {"counts": {}, "removed": []}
    attach(report, tmp_path, "HEAD~1..HEAD", cache=False)  # not a git repository
    assert "findings" not in report and "error" in report["checks"]
    assert any("did not run" in x for x in failures(report, ("error",)))
    assert "did not run" in "\n".join(markdown_lines(report, lambda p, n: f"{p}:{n}"))


def test_only_the_printed_use_of_the_same_removed_symbol_is_subsumed():
    from code_intel.pr.comment_evidence import joined_evidence

    symbol = "shop/pricing.py:round_price:Function"
    where = {"file_path": "shop/read.py", "lines": [3, 6]}
    report = {
        "findings": [{"severity": "error", "rule": "removed-still-referenced", "symbol": symbol,
                      "path": "shop/pricing.py", "line": 2, "side": "LEFT",
                      "evidence": [{"path": "shop/read.py", "line": 3, "side": "RIGHT"}]}],
        "removed": [{"id": symbol, "old_line": 2, "file_path": "shop/pricing.py", "referenced_by": [where]},
                    {"id": "shop/other.py:round_price:Function", "referenced_by": [where]}],
    }
    displayed = joined_evidence(report, 15)
    assert [row["referenced_by"][0]["lines"] for row in displayed["removed"]] == [[6], [3, 6]]
    assert [row["referenced_by"][0]["lines"] for row in report["removed"]] == [[3, 6], [3, 6]]



def test_the_snapshot_cache_key_follows_the_graph_code_not_the_review_logic_nor_file_times(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    from code_intel.review import snapshot

    root = Path(snapshot.__file__).resolve().parents[2]
    copy = tmp_path / "copy"
    for sub in (*snapshot._GRAPH_CODE, "code_intel/review/sources.py", "code_intel/review/llm.py"):
        src, dst = root / sub, copy / sub
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copytree if src.is_dir() else shutil.copy)(src, dst)  # a second checkout: same contents, new file times
    monkeypatch.setattr(snapshot, "__file__", str(copy / "code_intel/review/snapshot.py"))
    key = snapshot._code_version()
    (copy / "code_intel/review/llm.py").write_text("# the review's prompt changed\n")
    assert snapshot._code_version() == key  # the review's logic is not graph code
    (copy / "code_intel/review/sources.py").write_text("# read evidence through another Git process\n")
    assert snapshot._code_version() == key
    monkeypatch.setattr(snapshot, "__file__", str(root / "code_intel/review/snapshot.py"))
    assert snapshot._code_version() == key  # same contents in another checkout: the same key
    monkeypatch.setattr(snapshot, "__file__", str(copy / "code_intel/review/snapshot.py"))
    (copy / "code_intel/graph.py").write_text((copy / "code_intel/graph.py").read_text() + "\n# changed\n")
    assert snapshot._code_version() != key  # the graph's own code: a new key


SHIM = "import io\n\ntry:\n    any = any\nexcept NameError:\n    def any(vals):\n        return bool([v for v in vals if v])\n\n\ndef reader(rows):\n    return any(rows)\n"
VENDORED = "def any(seq):\n    return bool(seq)\n\n\ndef parse(text):\n    return any(text)\n"


def _shim_repo(git_repo, basic: str):
    """A package's ``any`` shim is removed; an unrelated vendored module defines its own ``any``."""
    repo = git_repo("shim")
    ui = "from . import basic\nfrom .core import io, any\n\n\ndef guess(rows):\n    return any(rows)\n"
    files = {"pkg/__init__.py": "", "ext/__init__.py": "", "ext/configobj.py": VENDORED, "pkg/core.py": SHIM, "pkg/basic.py": basic, "pkg/ui.py": ui}
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/core.py", "import io\n\n\ndef reader(rows):\n    return any(rows)\n")
    repo.commit("drop the any shim")
    return review(repo.path, "HEAD~1..HEAD")


def test_a_removed_name_still_imported_is_reported_though_another_module_has_one_of_that_name(git_repo):
    basic = "from .core import io, any\n\n\ndef ok(rows):\n    return any(rows)\n"
    [f] = _by_rule(_shim_repo(git_repo, basic), "removed-still-referenced")
    assert {("pkg/basic.py", 1), ("pkg/basic.py", 5)} <= {(e.path, e.line) for e in f.evidence}  # the import and the call
    assert ("pkg/ui.py", 2) in {(e.path, e.line) for e in f.evidence}  # though it imports basic, whose stale import binds `any`
    [imp] = [e for e in f.evidence if e.path == "pkg/basic.py" and e.line == 1]
    assert imp.note == "ImportError: `.core` no longer defines `any`" and f.confidence >= 0.95  # a definite break


def test_a_file_that_imports_the_other_module_has_its_name_from_there(git_repo):
    basic = "from ext.configobj import any\n\n\ndef ok(rows):\n    return any(rows)\n"
    found = _by_rule(_shim_repo(git_repo, basic), "removed-still-referenced")
    assert not any(e.path == "pkg/basic.py" for f in found for e in f.evidence)  # its `any` comes from ext.configobj


def test_in_rust_what_stands_behind_a_dot_is_no_removed_function_and_a_field_no_removed_method(git_repo):
    repo = git_repo("shop")
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\n')
    repo.write("src/lib.rs", "pub mod names;\npub mod show;\n")
    names = "pub struct Names { pub first: u8 }\n\nimpl Names {\n    pub fn new() -> Names { Names { first: 1 } }\n"
    repo.write("src/names.rs", f"pub fn listed() -> Vec<u8> {{ vec![1] }}\n\n{names}    pub fn sorted(&self) -> u8 {{ 1 }}\n}}\n")
    show = "use crate::names;\n\npub struct Row { sorted: u8, listed: u8 }\n\npub fn show(row: &Row, all: &names::Names) -> u8 {\n"
    repo.write("src/show.rs", f"{show}    let first = names::listed();\n    first[0] + all.sorted() + row.sorted\n}}\n")
    repo.commit("start")
    repo.write("src/names.rs", f"{names}}}\n")
    repo.write("src/show.rs", f"{show}    let first = [row.listed];\n    first[0] + all.sorted()\n        + row.sorted\n}}\n")
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert [e.snippet.strip() for f in findings for e in f.evidence] == ["first[0] + all.sorted()"]


#: A method goes with its last call, and the line that called it sets a variable of its own by that name. By language: the file of the class
#: with the method and without it, and the file that used it: as it was, with the variable alone, and with the variable and a call left over.
NAMED_ALIKE = {
    "py": (
        "class Scanner:\n    def files(self):\n        return []\n\n    def untracked(self):\n        return []\n",
        "class Scanner:\n    def files(self):\n        return []\n",
        "from shop.scan import Scanner\n\n\ndef states(scanner: Scanner):\n    seen = scanner.untracked()\n    return seen\n",
        "    untracked = scanner.files() + [1]\n    untracked += [2]\n    return untracked",
        "    untracked = scanner.files() + [1]\n    return untracked + scanner.untracked()",
    ),
    "ts": (
        "export class Scanner {\n  files() { return [0]; }\n  untracked() { return [1]; }\n}\n",
        "export class Scanner {\n  files() { return [0]; }\n}\n",
        "import { Scanner } from './scan';\n\nexport function states(scanner: Scanner) {\n  const seen = scanner.untracked();\n  return seen;\n}\n",
        "  const untracked = scanner.files();\n  return untracked;",
        "  const untracked = scanner.files();\n  return untracked.concat(scanner.untracked());",
    ),
    "go": (
        "package shop\n\ntype Scanner struct{}\n\nfunc (s Scanner) Files() int { return 0 }\n\nfunc (s Scanner) untracked() int { return 1 }\n",
        "package shop\n\ntype Scanner struct{}\n\nfunc (s Scanner) Files() int { return 0 }\n",
        "package shop\n\nfunc states(scanner Scanner) int {\n\tseen := scanner.untracked()\n\treturn seen\n}\n",
        "\tuntracked := scanner.Files()\n\treturn untracked",
        "\tuntracked := scanner.Files()\n\treturn untracked + scanner.untracked()",
    ),
    "rs": (
        "pub struct Scanner;\n\nimpl Scanner {\n    pub fn files(&self) -> i32 { 0 }\n    pub fn untracked(&self) -> i32 { 1 }\n}\n",
        "pub struct Scanner;\n\nimpl Scanner {\n    pub fn files(&self) -> i32 { 0 }\n}\n",
        "use crate::scan::Scanner;\n\npub fn states(scanner: &Scanner) -> i32 {\n    let seen = scanner.untracked();\n    return seen;\n}\n",
        "    let untracked = scanner.files();\n    return untracked;",
        "    let untracked = scanner.files();\n    return untracked + scanner.untracked();",
    ),
}
SEEN = {"py": "    seen = scanner.untracked()\n    return seen", "ts": "  const seen = scanner.untracked();\n  return seen;",
        "go": "\tseen := scanner.untracked()\n\treturn seen", "rs": "    let seen = scanner.untracked();\n    return seen;"}  # fmt: skip


@pytest.mark.parametrize("language", NAMED_ALIKE)
def test_a_variable_that_is_named_like_a_removed_method_is_no_use_of_it(git_repo, language):
    had, lost, used, variable, left_over = NAMED_ALIKE[language]
    folder, at = ("src", "src/lib.rs") if language == "rs" else ("shop", "")
    repo = git_repo("shop")
    if at:
        repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\n')
        repo.write(at, "pub mod scan;\npub mod states;\n")
    if language == "go":
        repo.write("go.mod", "module example.com/shop\n\ngo 1.22\n")
    if language == "ts":
        repo.write("package.json", '{"name": "shop"}\n')
    repo.write(f"{folder}/scan.{language}", had)
    repo.write(f"{folder}/states.{language}", used)
    repo.commit("start")
    told = []
    for now in (variable, left_over):
        repo.write(f"{folder}/scan.{language}", lost)
        repo.write(f"{folder}/states.{language}", used.replace(SEEN[language], now))
        findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
        told.append([(e.path, e.snippet.strip()) for f in findings for e in f.evidence])
    last = left_over.splitlines()[-1].strip()
    assert told == [[], [(f"{folder}/states.{language}", last)]]


CARD = "function Card(n: number) {\n  return n\n}\n"


@pytest.mark.parametrize(
    ("now", "stays"),
    [
        ("const Card = observer((n: number) => n)\n\nexport default Card\n", True),
        (CARD.replace("Card", "Tile") + "\nexport default Tile\n", True),
        ("export default (n: number) => n\n", True),
        ("export { default } from './other'\n", True),
        ("export const all = []\n", False),
        ("const Card = { a: 1 }\n\nexport default Card\n", False),
        ("export const all = []\n\nexport default Card\n", False),
    ],
    ids=["wrapped", "renamed", "without a name", "from another file", "gone", "an object", "its line alone"],
)
def test_who_imports_the_default_of_a_file_has_what_is_the_default_there_now(git_repo, now, stays):
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    repo.write("src/card.ts", f"{CARD}\nexport default Card\n")
    repo.write("src/other.ts", "export default function (n: number) {\n  return n\n}\n")
    repo.write("src/use.ts", "import Card from './card'\nexport const one = Card(1)\n")
    repo.commit("start")
    repo.write("src/card.ts", now)
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert {e.line for f in findings for e in f.evidence} == (set() if stays else {1, 2})


@pytest.mark.parametrize(
    ("was", "now", "told"),
    [
        ("export default function tile(n: number) {}\n", "export function tile(n: number) {}\n", "imports, calls"),
        ("function tile(n: number) {}\nexport default tile\n", "function tile(n: number) {}\n", "imports, calls"),
        ("function tile(n: number) {}\nexport { tile as default }\n", "export function tile(n: number) {}\n", "imports, calls"),
        ("export default function tile(n: number) {}\n", "export const all = []\n", "imports, calls"),
        ("export default function tile(n: number) {}\n", "export default { a: 1 }\n", "calls"),
        ("function tile(n: number) {}\nexport default tile\n", "function tile(n: number) {}\nexport default { tile }\n", "calls"),
        ("export default function tile(n: number) {}\n", "function tile(n: number) {}\nexport { tile as default }\n", ""),
        ("export default function tile(n: number) {}\n", "function tile(n: number) {}\nexport = tile\n", ""),
    ],
    ids=[
        "the word",
        "the line",
        "as default",
        "with its function",
        "an object is it",
        "an object beside it",
        "another form",
        "the whole file is it",
    ],
)
def test_who_imports_a_default_that_is_no_more_is_told_under_whatever_name(git_repo, was, now, told):
    """Each reference once, also where the function that was the default is still there and nothing was removed. Who only imports what is an object
    now is not told: that works."""
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    repo.write("src/card/index.ts", was)
    repo.write(
        "src/use.ts",
        "import run from './card'\nimport * as all from './card'\nexport const one = run(1)\nexport const two = all.default(2)\n",
    )
    repo.write("src/front.ts", "export { default as Card } from './card'\n")
    repo.write("src/card/own.ts", "import run from '.'\nexport const three = run(3)\n")
    repo.write("src/later.ts", "export const four = () => import('./card').then((m) => m.default(4))\n")
    repo.write("src/taken.ts", "export async function five() {\n  const { default: run } = await import('./card')\n  return run(5)\n}\n")
    repo.write("src/else.ts", "const card = { default: (n: number) => n }\nexport const six = card.default(6)\n")
    repo.write("src/old.js", "const run = require('./card').default\nexports.seven = () => run(7)\n")
    repo.write("src/ui/index.ts", "export { default } from '../card'\nexport * from '../front'\n")
    repo.write("src/page.tsx", "import Shown, { Card } from './ui'\nexport const eight = <Shown />\nexport const nine = Card(9)\n")
    repo.write("src/lazy.ts", "export const ten = lazy(() => import('./card'))\n")
    repo.write("src/read.ts", "export const eleven = retry(() => import('./card')).then((m) => m.all)\n")
    repo.commit("start")
    repo.write("src/card/index.ts", now)
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    imports = [("src/card/own.ts", 1), ("src/front.ts", 1), ("src/old.js", 1), ("src/page.tsx", 1), ("src/taken.ts", 2), ("src/ui/index.ts", 1)]
    imports += [("src/use.ts", 1)]
    calls = [("src/card/own.ts", 2), ("src/later.ts", 1), ("src/lazy.ts", 1), ("src/page.tsx", 2), ("src/page.tsx", 3)]
    calls += [("src/use.ts", 3), ("src/use.ts", 4)]
    wanted = sorted((imports if "imports" in told else []) + (calls if "calls" in told else []))
    assert sorted((e.path, e.line or 0) for f in findings for e in f.evidence) == wanted
    assert len(findings) == bool(wanted)


_OPTIONS, _SETUP = "<script lang=\"ts\">\nexport default { name: 'Tile' }\n</script>\n", '<script setup lang="ts">\nconst size = 1\n</script>\n'
_NAMED = '<script lang="ts">\nconst Tile = { size: 1 }\nexport default Tile\n</script>\n'
_CLASS = '<script lang="ts">\nexport default class Tile {}\n</script>\n'
_COMPONENTS = {  # what the file was and is now (None: it is gone), and whether its user breaks: who imports the default, or `rate` (`rate_...`)
    "setup": ("card.vue", _OPTIONS, _SETUP, False),
    "two_steps": ("card.vue", _NAMED, _SETUP, False),
    "class": ("card.vue", _CLASS, _SETUP, False),
    "back": ("card.vue", _SETUP, _OPTIONS, False),
    "bare": ("card.vue", _OPTIONS, "<template><p>1</p></template>\n", False),
    "svelte": ("card.svelte", "<script>\n  export default {}\n</script>\n", "<script>\n  let size = 1\n</script>\n", False),
    "deleted": ("card.vue", _OPTIONS, None, True),
    "setup_deleted": ("card.vue", _SETUP, None, True),
    "svelte_deleted": ("card.svelte", "<script>\n  let size = 1\n</script>\n", None, True),
    "module": ("card.ts", "export default { size: 1 }\n", "export * as default from './all'\n", False),
    "other_module": ("card.ts", "export default { size: 1 }\n", "export * as card from './all'\n", True),
    "rate_module": ("card.ts", "export { rate } from './all'\n", "export * as rate from './all'\n", False),
}


def test_a_component_is_the_default_of_its_file_whatever_its_script_says(git_repo):
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    for name, (file, was, _, _) in _COMPONENTS.items():
        repo.write(f"{name}/{file}", was)
        repo.write(f"{name}/all.ts", "export const rate = 1\n")
        use = "import Shown from './card'\nexport const all = [Shown]\n".replace("./card", f"./{file.removesuffix('.ts')}")
        repo.write(f"{name}/use.ts", use.replace("import Shown", "import { rate }").replace("[Shown]", "[rate]") if name.startswith("rate") else use)
    repo.commit("start")
    for name, (file, _, now, _) in _COMPONENTS.items():
        repo.write(f"{name}/{file}", now) if now is not None else (repo.path / name / file).unlink()
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    wanted = [(f"{name}/use.ts", line) for name, (*_, breaks) in _COMPONENTS.items() if breaks for line in (1, 2)]
    assert sorted((e.path, e.line) for f in findings for e in f.evidence) == sorted(wanted)


@pytest.mark.parametrize("now", ["function Card", "function Tile"], ids=["moved", "moved, with another name"])
def test_a_function_that_only_moved_is_not_what_the_users_of_a_lost_default_miss(git_repo, now):
    """They import from the new place already: what they miss is the default."""
    repo = git_repo("shop")
    sizes = "".join(f"export const size{n} = {n}\n" for n in range(9))
    repo.write("card.ts", sizes + CARD.replace("function", "export default function"))
    repo.write("use.ts", "import Shown from './card'\nexport const one = Shown(1)\n")
    repo.commit("start")
    repo.move("card.ts", "lib/card.ts")
    repo.write("lib/card.ts", sizes + CARD.replace("function Card", f"export {now}"))
    repo.write("use.ts", "import Shown from './lib/card'\nexport const one = Shown(1)\n")
    [finding] = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert "has no default export any more" in finding.title and [e.line for e in finding.evidence] == [1, 2]


@pytest.mark.parametrize(("beside", "told"), [("", [1, 2]), ("export const loader = 1\n", [1])], ids=["the default alone", "names, too"])
def test_a_module_that_is_only_handed_on_can_miss_its_default(git_repo, beside, told):
    """The file does not say that somebody reads it: a warning, no error. A router can read other names of a page, where it has some."""
    repo = git_repo("shop")
    repo.write("card.tsx", beside + CARD.replace("function", "export default function"))
    page = "export const shown = lazy(() => import('./card'))\nexport const page = { lazy: () => import('./card') }\n"
    read = "export const load = () => import('./card')\nexport const both = Promise.all([import('./card')])\n"
    repo.write("use.tsx", page + read + "export const link = <a onFocus={() => import('./card')} />\n")
    repo.commit("start")
    repo.write("card.tsx", beside + CARD.replace("function", "export function"))
    [finding] = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert (finding.severity, [(e.path, e.line) for e in finding.evidence]) == ("warning", [("use.tsx", line) for line in told])


def test_the_default_of_a_file_says_nothing_of_another_function_that_it_lost(git_repo):
    """``helper`` was never the default, and ``Page(helper(1))`` breaks."""
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    page = "export default function Page(n: number) {\n  return n\n}\n"
    repo.write("src/page.ts", f"{page}export function helper(n: number) {{\n  return n\n}}\n")
    use = "import Page from './page'\nexport async function run() {\n  const { helper } = await import('./page')\n  return Page(helper(1))\n}\n"
    repo.write("src/use.ts", use)
    repo.commit("start")
    repo.write("src/page.ts", page)
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert 4 in {e.line for f in findings for e in f.evidence}


SCAN = (
    "class Scanner:\n    def ignored(self, root):\n        return set()\n\n    def untracked(self, root):\n        return []\n\n\nscanner = Scanner()\n"
)
#: What stands where ``scan.scanner.untracked(root)`` was called, and the lines of it that still use the removed method.
LEFT = {
    "set, and added to": ("    untracked = scan.scanner.ignored(root) | {1}\n    untracked |= {2}\n    return untracked\n", []),
    "a parameter and an argument": ("    def inner(untracked=None):\n        return untracked\n\n    return inner(untracked=1)\n", []),
    "a field of another class": (
        "    class State:\n        untracked = 1\n\n        def all(self):\n            return self.untracked\n\n    return State().all()\n",
        [],
    ),
    "set, and called later": ("    untracked = 1\n    return untracked, scan.scanner.untracked(root)\n", ["return untracked, scan.scanner.untracked(root)"]),
    "asked for by a function that is made": (
        "    from operator import methodcaller\n\n    return methodcaller('untracked', root)(scan.scanner)\n",
        ["return methodcaller('untracked', root)(scan.scanner)"],
    ),
    "asked for by a pattern": (
        "    match scan.scanner:\n        case scan.Scanner(untracked=found):\n            return found(root)\n",
        ["case scan.Scanner(untracked=found):"],
    ),
    "asked for by its name": ("    return getattr(scan.scanner, 'untracked')(root)\n", ["return getattr(scan.scanner, 'untracked')(root)"]),
}


@pytest.mark.parametrize("left", LEFT)
def test_what_stays_where_a_removed_method_was_called(git_repo, left):
    now, told = LEFT[left]
    repo = git_repo("shop")
    repo.write("scan.py", SCAN)
    repo.write("states.py", "import scan\n\n\ndef states(root):\n    return scan.scanner.untracked(root)\n")
    repo.commit("start")
    repo.write("scan.py", SCAN.replace("    def untracked(self, root):\n        return []\n\n", ""))
    repo.write("states.py", f"import scan\n\n\ndef states(root):\n{now}")
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert [e.snippet.strip() for f in findings for e in f.evidence] == told


CLASS = "export class Scanner {\n  files() { return [0]; }\n  untracked() { return [1]; }\n}\n"
KEPT = "import { Scanner } from './scan';\n\nexport function states(scanner: Scanner) {\n  return scanner.untracked();\n}\n"
#: What stands there afterwards, and the lines that still use the method, which it takes out of its object.
TAKEN_OUT = {
    "by its name": (
        "scanner: Scanner",
        "const { untracked } = scanner;\n  return untracked();",
        "const { untracked } = scanner;\nreturn untracked();",
    ),
    "by another name": ("scanner: Scanner", "const { untracked: read } = scanner;\n  return read();", "const { untracked: read } = scanner;"),
    "in the parameter": (
        "{ untracked }: Scanner",
        "return untracked();",
        "export function states({ untracked }: Scanner) {\nreturn untracked();",
    ),
    "by a text in brackets": (
        "scanner: Scanner",
        'const { ["untracked"]: read } = scanner;\n  return read();',
        'const { ["untracked"]: read } = scanner;',
    ),
    "by a text that says it is one": ("scanner: Scanner", 'return scanner["untracked" as const]();', 'return scanner["untracked" as const]();'),
    "in brackets": ("scanner: Scanner", 'return scanner[("untracked")]();', 'return scanner[("untracked")]();'),
    "in a way that nobody taught it": ("scanner: Scanner", 'return call(scanner, ["untracked"][0]);', 'return call(scanner, ["untracked"][0]);'),
    "another one, for this name": ("scanner: Scanner", "const { files: untracked } = scanner;\n  return untracked();", ""),
}


@pytest.mark.parametrize("way", TAKEN_OUT)
def test_a_removed_method_that_is_taken_out_of_its_object_is_told(git_repo, way):
    given, now, told = TAKEN_OUT[way]
    repo = git_repo("shop")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("shop/scan.ts", CLASS)
    repo.write("shop/states.ts", KEPT)
    repo.commit("start")
    repo.write("shop/scan.ts", CLASS.replace("  untracked() { return [1]; }\n", ""))
    repo.write("shop/states.ts", KEPT.replace("scanner: Scanner", given).replace("return scanner.untracked();", now))
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert [e.snippet.strip() for f in findings for e in f.evidence] == told.splitlines()


@pytest.mark.parametrize(
    ("given", "body"),
    [("scanner: Scanner", "const { untracked } = scanner;\n  return untracked();"), ("{ untracked }: Scanner", "return untracked();")],
    ids=["in a line of its own", "in the parameter"],
)
def test_a_removed_method_that_a_file_took_out_of_its_object_before_is_told(git_repo, given, body):
    """The change does not touch that file."""
    repo = git_repo("shop")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("shop/scan.ts", CLASS)
    repo.write("shop/states.ts", KEPT.replace("scanner: Scanner", given).replace("return scanner.untracked();", body))
    repo.commit("start")
    repo.write("shop/scan.ts", CLASS.replace("  untracked() { return [1]; }\n", ""))
    [found] = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert "return untracked();" in [e.snippet.strip() for e in found.evidence]


def test_a_removed_method_that_another_file_has_from_a_pattern_is_told(git_repo):
    repo = git_repo("shop")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("shop/scan.ts", f"{CLASS}export const {{ files, untracked }} = new Scanner();\n")
    repo.write("shop/states.ts", "import { untracked } from './scan';\n\nexport function states() {\n  return untracked();\n}\n")
    repo.commit("start")
    repo.write("shop/scan.ts", f"{CLASS.replace('  untracked() { return [1]; }', '')}export const {{ files }} = new Scanner();\n")
    [found] = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert "shop/states.ts" in {e.path for e in found.evidence}


def test_a_line_that_the_graph_linked_to_another_definition_of_the_name_is_no_use_of_the_removed_one(git_repo):
    """A class loses its method ``middleware``. The function of that name beside it stays, by an alias, and so does who calls it."""
    repo = git_repo("shop")
    repo.write("tsconfig.json", "{}\n")
    factory = "export class Factory {\n  middleware(n: number) { return n }\n  app() { return 1 }\n}\n"
    repo.write("src/factory.ts", f"{factory}export function middleware(n: number) {{ return n }}\n")
    uses = "export const one = middleware(1)\nexport const two = (of: any) => of.middleware(2)\nexport const both = (of: any) => of.middleware(middleware(3))\n"
    uses += "export function run(of: any) {\n  of.middleware(4)\n  return [middleware]\n}\n"  # it hands the function on, below
    repo.write("src/use.ts", f"import {{ Factory, middleware }} from './factory'\nexport const app = new Factory().app()\n{uses}")
    repo.commit("start")
    repo.write("src/factory.ts", factory.replace("  middleware(n: number) { return n }\n", "") + "import { made } from './made'\nexport const middleware = made\n")
    repo.write("src/made.ts", "export function made(n: number) { return n }\n")
    found = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    of_the_method = [f for f in found if f.symbol == "src/factory.ts:Factory.middleware:Method"]
    assert {(e.path, e.line) for f in of_the_method for e in f.evidence} == {("src/use.ts", line) for line in (4, 5, 7)}  # on what has no type


def test_a_removed_function_that_is_required_and_handed_on_is_told(git_repo):
    repo = git_repo("shop")
    repo.write("package.json", '{"name": "shop"}\n')
    files = "function files() { return 2; }\n"
    repo.write("shop/scan.js", f"{files}function untracked() {{ return 1; }}\nmodule.exports = {{ files, untracked }};\n")
    repo.write("shop/index.js", "const { untracked } = require('./scan');\nmodule.exports = { untracked };\n")
    repo.commit("start")
    repo.write("shop/scan.js", f"{files}module.exports = {{ files }};\n")
    [found] = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert "const { untracked } = require('./scan');" in [e.snippet.strip() for e in found.evidence]
