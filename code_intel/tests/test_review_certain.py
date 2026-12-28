"""What the graph is certain of is an issue without any model, and nothing else that the checks find is."""

from __future__ import annotations

import pytest

from code_intel.review import certain as certainty
from code_intel.review.certain import certain
from code_intel.review.checks import ALL_CHECKS, Context, Index, run_checks
from code_intel.review.engine import examined, review
from code_intel.review.flows import graphs
from code_intel.review.issues import Issue


def _of_every_check(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> list[Issue]:
    """What would be certain if no check was left out. One that is left out finds no error."""
    left_out = [check for check in ALL_CHECKS if check not in certainty._CHECKS]
    assert not [found for found in run_checks(ctx, left_out) if found.severity == "error"]
    with monkeypatch.context() as patch:
        patch.setattr(certainty, "_CHECKS", (*ALL_CHECKS, *(check for check in certainty._CHECKS if check not in ALL_CHECKS)))
        return certain(ctx)


def test_what_only_somebody_has_to_look_at_is_not_looked_for(git_repo, monkeypatch) -> None:
    """The tests that reach each changed function were searched for, more than half of the work, and what came of it was thrown away."""
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "1"\n')
    repo.write("shop/__init__.py", 'from shop.cart import rate, total\n\n__all__ = ["rate", "total"]\n')
    desk = (
        "class Desk:\n    def pay(self, cart):\n        return 1\n\n\nclass Card(Desk):\n    def pay(self, cart):\n        return 2\n\n\n"
    )
    cart = "def rate(cart):\n    if cart:\n        return 1\n    return 2\n\n\ndef total(cart):\n    return 3\n"
    repo.write("shop/cart.py", desk + cart)
    repo.write(
        "shop/pay.py",
        "from shop.cart import rate, total\n\n\ndef pay(cart):\n    return total(cart) + rate(cart)\n\n\ndef ask(cart):\n    return rate(cart)\n",
    )
    repo.commit("a shop")
    altered = desk.replace("    def pay(self, cart):\n        return 2", "    def pay(self, cart, tip):\n        return 2")
    repo.write(
        "shop/cart.py", altered + cart.replace("if cart:", "if not cart:").partition("def total")[0] + "def alone():\n    return 4\n"
    )
    repo.commit("another shop")
    ctx = review(repo.path, "HEAD~1..HEAD", checks=()).context
    of = {(found.rule, (found.symbol or "").split(":")[-2]) for found in run_checks(ctx)}
    assert {("logic-flip", "rate"), ("new-dead-code", "alone"), ("override-drift", "Card.pay")} <= of, of
    assert {("public-api-break", "total"), ("removed-still-referenced", "total")} <= of, (
        of
    )  # both speak of what is gone, and one finds an error
    searched, search = list[str](), Index.selected_tests
    monkeypatch.setattr(Index, "selected_tests", lambda ix, sid: (searched.append(sid) if ix is ctx.hix else None, search(ix, sid))[1])
    found = certain(ctx)
    assert not searched and [issue.symbol for issue in found] == ["total"]
    assert found == _of_every_check(ctx, monkeypatch) and searched


def test_a_call_that_no_longer_fits_and_a_name_that_is_gone_are_certain(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", "def pay(cart):\n    return 1\n\n\ndef tax(cart):\n    return 2\n\n\ndef ship(cart):\n    return 3\n")
    repo.write(
        "web/api.py", "from shop.cart import pay, ship, tax\n\n\ndef checkout(cart):\n    ship(cart)\n    return pay(cart) + tax(cart)\n"
    )
    repo.commit("a shop")
    repo.write("shop/cart.py", "def pay(cart, currency):\n    return 1\n\n\ndef ship(cart):\n    return 4\n")
    repo.commit("a currency, and no tax")
    issues = certain(review(repo.path, "HEAD~1..HEAD", checks=()).context)
    assert {(i.symbol, i.severity, i.source) for i in issues} == {("pay", "high", "graph"), ("tax", "high", "graph")}
    assert all(("web/api.py", 6) in {(c.path, c.line) for c in i.evidence} for i in issues), issues


def test_a_removed_value_is_told_once_in_agent_leads_and_once_in_findings(git_repo, tmp_path):
    repo = git_repo("shop")
    before = {
        "go.mod": "module shop\n\ngo 1.22\n",
        "limit_linux.go": "package shop\n\nconst Limit = 40\n",
        "limit_other.go": "//go:build !linux\n\npackage shop\n\nconst Limit = 40\n",
        "py_rate.py": "RATE = 40\n",
        "ts_rate.ts": "export const Rate = 40;\n",
    }
    references = {
        "Limit": ["cart.go", "payment.go"],
        "RATE": ["py_cart.py", "py_payment.py"],
        "Rate": ["ts_cart.ts", "ts_payment.ts"],
    }
    for path, text in before.items():
        repo.write(path, text)
    for path in references["Limit"]:
        repo.write(path, f"package shop\n\nfunc {path[:-3].title()}() int {{ return Limit }}\n")
    for path in references["RATE"]:
        repo.write(path, "from py_rate import RATE\n\ndef total():\n    return RATE\n")
    for path in references["Rate"]:
        repo.write(path, 'import { Rate } from "./ts_rate";\nexport const total = () => Rate;\n')
    base = repo.commit("three values with two readers each")
    for path, remaining in {
        "limit_linux.go": "package shop\n",
        "limit_other.go": "//go:build !linux\n\npackage shop\n",
        "py_rate.py": "OTHER = 1\n",
        "ts_rate.ts": "export const other = 1;\n",
    }.items():
        repo.write(path, remaining)
    head = repo.commit("remove all three values")

    def findings(report):
        return [row for row in examined(report)["findings"] if row["rule"] == "removed-still-referenced"]

    cache = tmp_path / "cache"
    with graphs(repo.path, base, head, cache) as (report, _):
        alone = findings(report)
    with graphs(repo.path, base, head, cache) as (report, _):
        leads = certain(report.context)
        after = findings(report)

    assert sorted(issue.symbol for issue in leads) == sorted(references)
    assert len(alone) == len(references)
    assert {row["symbol"].split(":")[1]: sorted({place["path"] for place in row["evidence"]}) for row in alone} == references
    assert after == alone


GO = {"go.mod": "module shop\n\ngo 1.22\n"}
BOX = "package card\n\ntype Box struct{ n uint64 }\n\nfunc (c *Box) Uint64(name string) uint64 { return c.n }\n\nfunc (c *Box) Stay() {}\n"
NO_BOX = {"card/box.go": BOX.replace("func (c *Box) Uint64(name string) uint64 { return c.n }\n\n", "")}
FLAGS = 'package card\n\nimport "flag"\n\nfunc use(c *Box) {{\n\tset := flag.NewFlagSet("x", 0)\n\tset.Uint64("a", 1, "")\n\t{}\n}}\n'
SOURCE = "class Source:\n    async def take(self): ...\n\n    async def stay(self): ...\n"
NO_SOURCE = {"shop/source.py": SOURCE.replace("    async def take(self): ...\n\n", "")}
DISK = "from shop.source import Source\n\n\nclass Disk(Source):\n    async def take(self):\n        return 1\n\n\ndef make(kind): ...\n"
LINK = "from urllib.parse import urlsplit\n\n\nclass Link:\n    def __init__(self, text):\n        self._val = urlsplit(text)\n\n    @property\n    def path(self):\n        return self._val.path\n\n    def stay(self):\n        return self._val.path\n"
LINKS = {"shop/link.py": LINK}
NO_LINKS = {"shop/link.py": LINK.replace("    def path(self)", "    def path_text(self)")}
USES_LINK = "from shop.link import Link\n\n\ndef test_it(client):\n    link = Link('http://x/path/to')\n    assert {} == '/path/to'\n    client.get('/path/to')\n"
CRATE = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod ast;\npub mod kit;\npub mod run;\n",
    "src/ast.rs": "pub struct Group { pub n: i32 }\n", "src/kit.rs": "pub struct Group { pub m: i32 }\n\npub fn stay() -> i32 { 1 }\n",
}  # fmt: skip
NO_KIT = {"src/kit.rs": CRATE["src/kit.rs"].replace("Group", "Bundle")}
KIT = "pub struct Kit { pub n: usize }\n\nimpl Kit {\n    pub fn stay(&self) -> usize { self.n }\n}\n"
OF_TEXT = "\nimpl From<&str> for Kit {\n    fn from(s: &str) -> Self { Kit { n: s.len() } }\n}\n"
OF_BYTES = "\nimpl From<&[u8]> for Kit {\n    fn from(s: &[u8]) -> Self { Kit { n: s.len() } }\n}\n"
OF_LISTS = "\nimpl<'a, const N: usize> From<&'a [u8; N]> for Kit {\n    fn from(s: &'a [u8; N]) -> Self { Kit { n: s.len() } }\n}\n"
MADE = "use crate::kit::Kit;\n\npub fn go(s: &str) -> usize {\n    Kit::from(s).stay()\n}\n"
RUN = "use crate::ast;\nuse crate::kit;\n\npub fn f(g: &ast::Group) -> i32 {\n    let made = %s { m: g.n };\n    made.m\n}\n"
BOTH = "".join(f"export class {name} {{\n  total() {{ return 1; }}\n  stay() {{ return 1; }}\n}}\n" for name in ("Cart", "Basket"))
EITHER = "import { Basket, Cart } from './shop';\nexport function go(x: Cart | Basket) {\n  return x.total();\n}\n"
ONE = "import { Cart } from './shop';\nexport function go(x: Cart) {\n  return x.total();\n}\n"
TOTAL = "total() { return 1; }\n"
BELOW = "export class Cart {\n  stay() { return 1; }\n  %s}\nexport class Child extends Cart {\n  own() { return 2; }\n  %s}\n"
TAKES_GO = 'package card\n\nfunc use(c *Box) uint64 {\n\treturn c.Uint64("a")\n}\n'
#: The files before, those that change, and the lines that are certain. Each has a line that the word alone takes for the use that went.
MEANS_IT = {
    "a flag set of the library": (
        GO | {"card/box.go": BOX, "card/use.go": FLAGS.format('c.Uint64("b")')}, NO_BOX | {"card/use.go": FLAGS.format("c.Stay()")}, set(),
    ),
    "and a call of the box": (
        GO | {"card/box.go": BOX, "card/use.go": FLAGS.format('c.Uint64("b")')}, NO_BOX, {("card/use.go", 8)},
    ),
    "an object of a class below that has it": (
        {"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": "from shop.source import Source\n\n\nasync def go(src: Source):\n    return await src.take()\n"},
        NO_SOURCE, set(),
    ),
    "no class below has it": (
        {"shop/source.py": SOURCE, "shop/run.py": "from shop.source import Source\n\n\nasync def go(src: Source):\n    return await src.take()\n"}, NO_SOURCE, {("shop/run.py", 5)},
    ),
    "a field of the library and a word in a text": (LINKS | {"tests/test_link.py": USES_LINK.format("link.path")}, NO_LINKS | {"tests/test_link.py": USES_LINK.format("link.path_text")}, set()),
    "and a use of the property": (LINKS | {"tests/test_link.py": USES_LINK.format("link.path")}, NO_LINKS, {("tests/test_link.py", 6)}),
    "one of several of a trait, by what is given": (CRATE | {"src/kit.rs": KIT + OF_BYTES + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT + OF_BYTES}, {("src/run.rs", 4)}),
    "and one that is left takes lists of any length": (CRATE | {"src/kit.rs": KIT + OF_LISTS + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT + OF_LISTS}, {("src/run.rs", 4)}),
    "another type's in the line that was edited": (CRATE | {"src/kit.rs": KIT + OF_BYTES + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT + OF_BYTES, "src/run.rs": MADE.replace("Kit::from(s)", "Kit::of(String::from(s))")}, set()),
    "each type that the object can have": ({"shop.ts": BOTH, "run.ts": EITHER}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", "")}, {("run.ts", 3)}),
    "one that moved to the class below, and an object of the upper one": (
        {"shop.ts": BELOW % (TOTAL, ""), "run.ts": ONE}, {"shop.ts": BELOW % ("", TOTAL)}, {("run.ts", 3)},
    ),
    "an object with another name now, in Go": (GO | {"card/box.go": BOX, "card/use.go": TAKES_GO}, NO_BOX | {"card/use.go": TAKES_GO.replace("c *Box", "d *Box").replace("c.Uint64(", "1 + d.Uint64(")}, {("card/use.go", 4)}),
    "an object with another name now, in TypeScript": ({"shop.ts": BOTH, "run.ts": ONE}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", ""), "run.ts": ONE.replace("x: Cart", "y: Cart").replace("x.total()", "1 + y.total()")}, {("run.ts", 3)}),
    "and a list of them": ({"shop.ts": BOTH, "run.ts": ONE}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", ""), "run.ts": ONE.replace("x: Cart", "y: Cart[]").replace("x.total()", "1 + y.total()")}, set()),
    "the only one of a trait": (CRATE | {"src/kit.rs": KIT + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT}, {("src/run.rs", 4)}),
    "another type of that name": (CRATE | {"src/run.rs": RUN % "kit::Group"}, NO_KIT | {"src/run.rs": RUN % "kit::Bundle"}, set()),
    "and one of the type": (CRATE | {"src/run.rs": RUN % "kit::Group"}, NO_KIT, {("src/run.rs", 5)}),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "lines"), MEANS_IT.values(), ids=MEANS_IT)
def test_a_name_that_went_is_an_error_only_where_the_line_means_it(git_repo, monkeypatch, old, new, lines):
    repo = git_repo("shop")
    for path, text in old.items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in new.items():
        repo.write(path, text)
    repo.commit("after")
    ctx = review(repo.path, "HEAD~1..HEAD", checks=()).context
    found = certain(ctx)
    assert found == _of_every_check(ctx, monkeypatch)
    assert {(c.path, c.line) for i in found for c in i.evidence} == lines


def test_a_line_whose_link_was_only_possible_is_an_error_and_not_certain(git_repo):
    """``cart or Cart()`` can be another object: who asks for a stop gets one, and the list that nobody looks at does not have it."""
    repo = git_repo("shop")
    cart = "class Cart:\n    def stay(self):\n        return 1\n"
    repo.write("shop/cart.py", f"{cart}\n    def pay(self):\n        return 2\n")
    desk = "class Desk:\n    def __init__(self, cart=None):\n        self.cart = cart or Cart()\n\n    def go(self):\n        return self.cart.pay()\n"
    repo.write("shop/run.py", f"from shop.cart import Cart\n\n\ndef sure(c: Cart):\n    return c.pay()\n\n\n{desk}")
    repo.commit("before")
    repo.write("shop/cart.py", cart)
    repo.commit("after")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    (issue,) = certain(report.context)
    assert [(c.path, c.line) for c in issue.evidence] == [("shop/run.py", 5)]
    assert "1 reference(s)" in issue.what
    (found,) = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]
    assert (found.severity, {e.line for e in found.evidence}) == ("error", {5, 13})
