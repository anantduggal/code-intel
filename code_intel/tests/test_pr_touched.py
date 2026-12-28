"""Which symbols a diff touches, read from both sides of each changed file (``code-intel diff-impact`` end to end).

Each case is a two-commit repository with a real graph at its head, and asserts what the report says changed and what
it says depends on the change.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from code_intel.cli_graph.queries import merge_tiers
from code_intel.mcp.tools.impact import _TIER_ORDER
from code_intel.review import touched
from code_intel.review.checks import qual_of
from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_pr_report import _report
from pipeline import ts_parser, ts_shown

FILES = {
    "shop/__init__.py": "",
    "shop/cart.py": '''"""Cart."""


def total(items):
    subtotal = sum(items)
    log(subtotal)
    return subtotal


class Cart:
    currency = "USD"

    def add(self, item):
        self.items.append(item)

    def legacy_add(self, item):
        self.items.insert(0, item)

    def size(self):
        return len(self.items), self.currency


def log(value):
    print(value)


def legacy_log(value):
    print("legacy", value)
''',
    "shop/checkout.py": """from shop.cart import Cart, total


def checkout(items):
    return total(items)


def fill(items):
    cart = Cart()
    for item in items:
        cart.add(item)
    return cart.size()
""",
}


def _edited(old: str, new: str) -> dict[str, str]:
    """FILES with one edit to shop/cart.py; the text it replaces must be there once."""
    assert FILES["shop/cart.py"].count(old) == 1
    return {**FILES, "shop/cart.py": FILES["shop/cart.py"].replace(old, new)}


def _changed(report: dict) -> dict[str, str]:
    return {c["id"].split(":", 1)[1]: c["change"] for c in report["changed"]}


def _affected(report: dict) -> set[str]:
    return {row["name"] for rows in report["tiers"].values() for row in rows}


def test_deleting_a_function_does_not_change_the_one_before_it(tmp_path):
    report = _report(tmp_path, FILES, _edited('\n\ndef legacy_log(value):\n    print("legacy", value)\n', ""))
    assert _changed(report) == {}  # log ends on the line before the deletion
    assert _affected(report) == set()
    assert [r["name"] for r in report["removed"]] == ["legacy_log"]


def test_deleting_the_last_lines_of_a_function_changes_it(tmp_path):
    report = _report(tmp_path, FILES, _edited("    log(subtotal)\n    return subtotal\n", "    log(subtotal)\n"))
    assert _changed(report) == {"total:Function": "modified"}
    assert "checkout" in _affected(report)


def test_deleting_an_unused_method_changes_neither_its_neighbour_nor_its_class(tmp_path):
    gone = "    def legacy_add(self, item):\n        self.items.insert(0, item)\n\n"
    report = _report(tmp_path, FILES, _edited(gone, ""))
    assert _changed(report) == {}
    assert _affected(report) == set()
    assert [r["name"] for r in report["removed"]] == ["legacy_add"]


@pytest.mark.parametrize("new", ['    currency = "EUR"\n', ""], ids=["edited", "removed"])
def test_a_class_attribute_is_a_change_to_the_class(tmp_path, new):
    report = _report(tmp_path, FILES, _edited('    currency = "USD"\n', new))
    assert _changed(report) == {"Cart:Class": "modified"}
    assert "fill" in _affected(report)


def test_an_attribute_and_a_method_edited_in_one_hunk_are_both_listed(tmp_path):
    head = _edited('    currency = "USD"\n\n    def add(self, item):\n', '    currency = "EUR"\n    def add(self, item, n=1):\n')
    assert _changed(_report(tmp_path, FILES, head)) == {"Cart:Class": "modified", "Cart.add:Method": "modified"}


def test_a_new_method_is_added_and_its_class_is_unchanged(tmp_path):
    head = _edited("    def size(self):\n", "    def clear(self):\n        self.items = []\n\n    def size(self):\n")
    assert _changed(_report(tmp_path, FILES, head)) == {"Cart.clear:Method": "added"}


def test_a_decorator_changes_the_method_it_decorates_not_the_class(tmp_path):
    report = _report(tmp_path, FILES, _edited("    def size(self):\n", "    @property\n    def size(self):\n"))
    assert _changed(report) == {"Cart.size:Method": "modified"}


def test_a_renamed_file_lists_only_the_symbols_whose_lines_changed(tmp_path):
    base = {"shop/cart.py": FILES["shop/cart.py"]}
    head = {"shop/cart.py": None, "shop/basket.py": _edited("    return len(self.items)", "    return 0")["shop/cart.py"]}
    report = _report(tmp_path, base, head)
    assert [f["status"] for f in report["files"]] == ["renamed"]
    assert _changed(report) == {"Cart.size:Method": "modified"}


def test_every_symbol_of_a_new_file_is_added(tmp_path):
    report = _report(tmp_path, FILES, {**FILES, "shop/tax.py": "class Tax:\n    def of(self, x):\n        return x\n"})
    assert _changed(report) == {"Tax:Class": "added", "Tax.of:Method": "added"}


def test_a_file_that_did_not_parse_before_reports_its_touched_symbols_as_modified(tmp_path):
    base = {**FILES, "shop/old.py": "def show(x):\n    print x\n\n\ndef kept(x):\n    return x\n"}
    report = _report(tmp_path, base, {**base, "shop/old.py": "def show(x):\n    print(x)\n\n\ndef kept(x):\n    return x\n"})
    assert _changed(report) == {"show:Function": "modified"}


def test_a_rewritten_function_is_modified_not_added(tmp_path):
    head = _edited("def log(value):\n    print(value)\n", 'def log(value, end=""):\n    print(value, end=end)\n')
    assert _changed(_report(tmp_path, FILES, head)) == {"log:Function": "modified"}


# -- text and code ------------------------------------------------------------------------------------------------

DOCS = {
    "shop/__init__.py": "",
    "shop/pay.py": '''class Card:
    """A card."""

    # The issuer's limit.
    limit = 100

    def charge(self, amount):
        """Charge it."""
        # Cents.
        return amount * 100

    @property
    def owner(self):
        return self._owner

    @owner.setter
    def owner(self, name):
        self._owner = name


def pay(amount):
    """Pay."""
    query = """
    # not a comment
    """
    return Card().charge(amount), query
''',
    "shop/desk.py": '''from shop.pay import pay


def desk(amount):
    """The desk."""
    return pay(amount)


def till(amount):
    return desk(amount)
''',
    "tests/__init__.py": "",
    "tests/test_pay.py": "from shop.pay import pay\n\n\ndef test_pay():\n    assert pay(1)\n",
}


def _docs(*edits: tuple[str, str], path: str = "shop/pay.py") -> dict[str, str]:
    text = DOCS[path]
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return {**DOCS, path: text}


@pytest.mark.parametrize(
    ("old", "new", "name"),
    [
        ('"""Pay."""', '"""Pay the amount."""', "pay:Function"),
        ('    """Pay."""\n', "", "pay:Function"),
        ("# Cents.", "# In cents.", "Card.charge:Method"),
        ('"""A card."""', '"""A payment card."""', "Card:Class"),
        (
            "    return Card().charge(amount), query\n",
            "    return (\n        Card().charge(amount),\n        query,\n    )\n",
            "pay:Function",
        ),
    ],
    ids=["docstring", "docstring removed", "comment", "class docstring", "layout"],
)
def test_text_that_is_not_code_is_listed_and_breaks_nothing(tmp_path, old, new, name):
    report = _report(tmp_path, DOCS, _docs((old, new)))
    assert _changed(report) == {name: "text"}
    assert _affected(report) == set() and report["outside_callers"] == []


def test_a_docstring_still_selects_the_tests_that_reach_it(tmp_path):
    """A docstring can be output (click prints it as help), so its tests are worth running."""
    assert _report(tmp_path, DOCS, _docs(('"""Pay."""', '"""Pay up."""')))["tests"] == ["tests/test_pay.py"]


def test_code_changed_along_with_its_docstring_is_modified(tmp_path):
    report = _report(tmp_path, DOCS, _docs(('"""Charge it."""', '"""Charge."""'), ("amount * 100", "amount * 10")))
    assert _changed(report) == {"Card.charge:Method": "modified"}
    assert {"pay", "desk", "till", "test_pay"} <= _affected(report)


def test_a_line_that_looks_like_a_comment_inside_a_string_is_code(tmp_path):
    assert _changed(_report(tmp_path, DOCS, _docs(("# not a comment", "# still not one")))) == {"pay:Function": "modified"}


def test_a_class_docstring_beside_a_changed_method_does_not_change_the_class(tmp_path):
    report = _report(tmp_path, DOCS, _docs(('"""A card."""', '"""A payment card."""'), ("amount * 100", "amount * 10")))
    assert _changed(report) == {"Card:Class": "text", "Card.charge:Method": "modified"}


def test_a_property_setter_changes_the_property_not_the_class(tmp_path):
    report = _report(tmp_path, DOCS, _docs(("self._owner = name", "self._owner = name.strip()")))
    assert _changed(report) == {"Card.owner:Method": "modified"}


def test_a_caller_whose_docstring_changed_is_still_affected_by_the_code_it_calls(tmp_path):
    head = {**_docs(("amount * 100", "amount * 10")), "shop/desk.py": DOCS["shop/desk.py"].replace("The desk.", "A desk.")}
    report = _report(tmp_path, DOCS, head)
    assert _changed(report) == {"Card.charge:Method": "modified", "desk:Function": "text"}
    assert {"pay", "desk", "till"} <= _affected(report)


def test_a_docstring_in_a_hub_no_test_reaches_is_no_untested_hub(tmp_path):
    base = {
        "shop/__init__.py": "",
        "shop/price.py": 'def price(x):\n    """Price."""\n    return x\n',
        "shop/shelf.py": "from shop.price import price\n" + "".join(f"\n\ndef shelf_{i}(x):\n    return price(x)\n" for i in range(8)),
    }
    text = _report(tmp_path / "text", base, {**base, "shop/price.py": base["shop/price.py"].replace("Price.", "The price.")})
    code = _report(tmp_path / "code", base, {**base, "shop/price.py": base["shop/price.py"].replace("return x", "return x + 1")})
    assert (text["counts"]["untested_hubs"], code["counts"]["untested_hubs"]) == (0, 1)


def _touched(root: Path, base: dict[str, str], head: dict[str, str], *, commit: bool = True) -> dict[str, tuple[str, int]]:
    """What turning *base* into *head* touches, without a graph: {symbol: (change, lines)}."""
    write_repo(root, base)
    git(root, "commit", "-q", "-m", "base")
    for path, text in head.items():
        (root / path).write_text(text)
    if commit:
        git(root, "commit", "-q", "-am", "head")
    found = touched_symbols(root, range_diff(root, "HEAD~1..HEAD" if commit else None))
    return {s.node.id.split(":", 1)[1]: (s.change, s.lines) for s in found.symbols}


def test_comparison_skips_only_the_file_uses(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base = {
        ".code-intel.toml": '[exclude]\npatterns = ["generated/"]\n',
        "cart.ts": "export function total() { return 1 }\n",
        "generated/item.ts": "export function price() { return 1 }\n",
    }
    head = {name: text.replace("return 1", "return 2") for name, text in base.items() if name.endswith(".ts")}
    with (
        patch.object(ts_shown, "digest", wraps=ts_shown.digest) as shown,
        patch.object(ts_parser, "names_read", wraps=ts_parser.names_read) as reads,
        patch.object(ts_parser, "captures", wraps=ts_parser.captures) as searches,
    ):

        def searches_for_surface() -> list[bool]:
            # The second part of the combined query finds file surface statements.
            queries = [call.args[0] for call in searches.call_args_list]
            return [any(q.capture_name(i).startswith("p1.") for i in range(q.capture_count)) for q in queries]

        assert _touched(root, base, head) == {"total:Function": ("modified", 1), "price:Function": ("modified", 1)}
        assert (shown.call_count, reads.call_count) == (0, 0)
        assert searches_for_surface() == [False] * 4
        searches.reset_mock()
        # The ordinary reader still honors the repository exclusion and computes both facts.
        graph = touched.parsed_files(root, list(head))
        assert (shown.call_count, reads.call_count) == (1, 1)
        assert searches_for_surface() == [True]
        assert graph.get_node("cart.ts:total:Function") is not None
        assert graph.get_node("generated/item.ts:price:Function") is None


def test_comparison_preserves_other_file_facts_and_fields(tmp_path: Path) -> None:
    files = {
        "cart.ts": 'import { price } from "./item"\nexport default class Cart { cost = price() }\n',
        "item.ts": "export function price() { return 1 }\nconst broken = ;\n",
        "shop.py": "def total(): return 1\n",
    }
    root = write_repo(tmp_path / "repo", files)
    ordinary = touched.parsed_files(root, list(files))
    compared = touched.parsed_files(root, list(files), with_file_uses=False)
    cart = ordinary.get_node("cart.ts:cart.ts:File")
    item = ordinary.get_node("item.ts:item.ts:File")
    assert cart and cart.metadata and cart.metadata["imports"] and cart.metadata["gives_default"]
    assert item and item.metadata and item.metadata["parse_error"]
    expected = []
    for node in ordinary.iter_nodes():
        if node.kind == "File" and node.file_path.endswith(".ts"):
            assert node.metadata is not None
            node = replace(node, metadata={k: v for k, v in node.metadata.items() if k not in {"shown", "name_reads", "idle_lines"}})
        expected.append(node)
    assert list(compared.iter_nodes()) == expected
    assert list(compared.iter_edges()) == list(ordinary.iter_edges())


def test_lines_are_those_added_or_else_those_lost(tmp_path):
    base = {"a.py": "def f():\n    a()\n    b()\n    c()\n    d()\n\n\ndef g():\n    a()\n    b()\n    c()\n"}
    head = {"a.py": "def f():\n    a()\n    x()\n    y()\n    d()\n\n\ndef g():\n    a()\n"}
    assert _touched(tmp_path / "repo", base, head) == {"f:Function": ("modified", 2), "g:Function": ("modified", 2)}


def test_the_working_tree_is_read_as_it_is_on_disk(tmp_path):
    base = {"a.py": "def f():\n    return 1\n\n\ndef g():\n    return 1\n"}
    head = {"a.py": "def f():\n    return 1\n\n\ndef g():\n    return 2\n"}
    assert _touched(tmp_path / "repo", base, head, commit=False) == {"g:Function": ("modified", 1)}


TS = "export function first() {\n  one();\n  return two();\n}\nexport function second() {\n  return 2;\n}\n"
TS_CLASS = "export class Cart {\n  add() {\n    return 1;\n  }\n  old() {\n    return 2;\n  }\n  size() {\n    return 3;\n  }\n}\n"


@pytest.mark.parametrize(
    ("base", "gone", "touched"),
    [
        (TS, "export function second() {\n  return 2;\n}\n", {}),
        (TS, "  return two();\n", {"first:Function": ("modified", 1)}),
        (TS_CLASS, "  old() {\n    return 2;\n  }\n", {}),
    ],
    ids=["the function after", "its own last line", "the method after"],
)
def test_a_deletion_in_typescript(tmp_path, base, gone, touched):
    assert _touched(tmp_path / "repo", {"src/cart.ts": base}, {"src/cart.ts": base.replace(gone, "")}) == touched


TS_TEXT = "export class Cart {\n  #count = 0;\n  // How many.\n  size() {\n    /* the\n       count */\n    return `\n// ${this.#count}\n`;\n  }\n}\n"


@pytest.mark.parametrize(
    ("old", "new", "touched"),
    [
        ("// How many.", "// The size.", {"Cart:Class": ("text", 1)}),
        ("       count */", "       number */", {"Cart.size:Method": ("text", 1)}),
        ("#count = 0", "#count = 1", {"Cart:Class": ("modified", 1)}),
        ("// ${this", "// n ${this", {"Cart.size:Method": ("modified", 1)}),
    ],
    ids=["a line comment", "a block comment", "a private field", "a comment inside a template string"],
)
def test_comments_and_code_in_typescript(tmp_path, old, new, touched):
    assert TS_TEXT.count(old) == 1
    assert _touched(tmp_path / "repo", {"src/cart.ts": TS_TEXT}, {"src/cart.ts": TS_TEXT.replace(old, new)}) == touched


TSX = """import { useState } from "react";

export interface Row {
  id: string;
}

export type Rows = Row[];

export enum Size {
  Small = 1,
}

export function useRow(first: Row) {
  return useState(first);
}

export function Label(props: Row) {
  return <b>{props.id}</b>;
}
"""


@pytest.mark.parametrize(
    ("old", "new", "touched"),
    [
        ("  id: string;", "  id: number;", {"Row:Interface": ("modified", 1)}),
        ("Rows = Row[]", "Rows = Row[][]", {"Rows:TypeAlias": ("modified", 1)}),
        ("Small = 1", "Small = 2", {"Size:Enum": ("modified", 1)}),
        ("useState(first)", "useState([first])", {"useRow:Hook": ("modified", 1)}),
        ("<b>{props.id}</b>", "<i>{props.id}</i>", {"Label:Component": ("modified", 1)}),
        ("<b>{props.id}</b>", "props.id", {"Label:Function": ("modified", 1)}),
    ],
    ids=["an interface", "a type alias", "an enum", "a hook", "a component", "a component no more"],
)
def test_every_kind_of_typescript_definition_is_named(tmp_path, old, new, touched):
    assert TSX.count(old) == 1
    assert _touched(tmp_path / "repo", {"src/row.tsx": TSX}, {"src/row.tsx": TSX.replace(old, new)}) == touched


# -- direct callers ------------------------------------------------------------------------------------------------


def _reached(depth: int, confidence: float) -> dict[str, list[dict]]:
    """One seed's traversal, which reaches ``caller`` once."""
    row = {"id": "caller", "depth": depth, "path_confidence": confidence, "via": "CALLS" if depth == 1 else "USES_TYPE"}
    return {tier: [row] if tier == "USE IT DIRECTLY" else [] for tier in _TIER_ORDER}


@pytest.mark.parametrize("deeper", [0.8, 0.95], ids=["equal confidence", "the longer path is more confident"])
@pytest.mark.parametrize("order", [("near", "far"), ("far", "near")], ids=["near first", "far first"])
def test_a_caller_two_seeds_reach_keeps_its_shortest_path_and_its_best_confidence(order, deeper):
    paths = {"near": _reached(1, 0.8), "far": _reached(2, deeper)}
    merged = merge_tiers({seed: paths[seed] for seed in order})["caller"]
    assert (merged["sym"]["depth"], merged["sym"]["via"], merged["sym"]["path_confidence"]) == (1, "CALLS", deeper)
    assert merged["roots"] == {"near", "far"}


def test_a_caller_of_two_changed_functions_that_call_each_other_is_outside_the_diff_once(tmp_path):
    base = {
        "shop/__init__.py": "",
        "shop/a.py": "def inner(x):\n    return x\n\n\ndef outer(x):\n    return inner(x)\n",
        "shop/b.py": "from shop.a import inner, outer\n\n\ndef both(x):\n    return inner(x) + outer(x)\n",
    }
    report = _report(
        tmp_path, base, {**base, "shop/a.py": base["shop/a.py"].replace("return x", "return x + 1").replace("inner(x)\n", "inner(x) + 1\n")}
    )
    assert [(r["name"], r["depth"], r["reaches"]) for r in report["outside_callers"]] == [("both", 1, ["inner", "outer"])]


def test_code_that_builds_an_object_is_a_direct_caller_of_a_changed_constructor(tmp_path):
    base = {
        "shop/__init__.py": "",
        "shop/cart.py": "class Cart:\n    def __init__(self, items):\n        self.items = items\n\n    def size(self):\n        return 0\n\n\nclass Basket(Cart):\n    pass\n",
        "shop/desk.py": "from shop.cart import Basket, Cart\n\n\ndef build():\n    return Cart([])\n\n\ndef build_basket():\n    return Basket([])\n\n\n"
        "def show(cart: Cart):\n    return cart.size()\n",
    }
    report = _report(tmp_path, base, {**base, "shop/cart.py": base["shop/cart.py"].replace("= items", "= list(items)")})
    assert _changed(report) == {"Cart.__init__:Method": "modified"}
    assert {"build", "build_basket"} <= {r["name"] for r in report["outside_callers"]}
    assert "show" not in {r["name"] for r in report["outside_callers"]}


PARAMS = """class Param:
    def text(self):
        return ""


class Named(Param):
    pass


class Option(Named):
    def text(self):
        return "option"


def show(params: list[Param]):
    for p in params:
        p.text()
"""


def test_a_call_to_a_base_method_is_a_likely_direct_caller_of_a_changed_override(tmp_path):
    report = _report(tmp_path, {"app.py": PARAMS}, {"app.py": PARAMS.replace('"option"', '"an option"')})
    assert [c["name"] for c in report["changed"]] == ["text"]
    assert [(r["name"], r["depth"], r["via"], r["tier"]) for r in report["outside_callers"]] == [("show", 1, "CALLS", "likely_affected")]


def test_a_call_to_a_base_constructor_does_not_reach_a_subclass_constructor(tmp_path):
    base = PARAMS.replace("def text(self):", "def __init__(self):").replace("return", "self.x =").replace("p.text()", "Param()")
    report = _report(tmp_path, {"app.py": base}, {"app.py": base.replace('"option"', '"an option"')})
    assert "show" not in [r["name"] for r in report["outside_callers"]]


def test_the_work_grows_with_the_definitions_of_a_file_and_not_with_their_square(tmp_path, monkeypatch):
    """Each symbol asked every other one whether it is a member of it: 4,000 functions took 8 s."""
    asked = {}
    for n in (50, 100):
        code = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(n))
        calls = []
        monkeypatch.setattr(touched, "qual_of", lambda node_id, calls=calls: calls.append(node_id) or qual_of(node_id))
        _touched(tmp_path / str(n), {"a.py": code}, {"a.py": code.replace("return 5\n", "return 6\n")})
        asked[n] = len(calls)
    assert asked[100] <= 2 * asked[50]


SAVED = {
    "a.ts": (
        "export const LIMIT = 1\n",
        "// one\n// two\nexport const LIMIT = [\n  2,\n]\nexport function f(x: number) {\n  // three\n  return x\n}\n",
    ),
    "a.go": (
        "package c\n\nconst Limit = 1\n",
        "package c\n\n// one\n// two\nconst Limit = 2\n\nfunc F(x int) int {\n\t// three\n\treturn x\n}\n",
    ),
    "a.py": ("LIMIT = 1\n", "# one\n# two\nLIMIT = [\n    2,\n]\n\n\ndef f(x):\n    # three\n    return x\n"),
}


@pytest.mark.parametrize("saved", ["shorter", "longer"])
@pytest.mark.parametrize("path", SAVED)
def test_a_file_that_is_saved_while_it_is_looked_at_is_seen_as_it_was_at_one_moment(
    git_repo, monkeypatch: pytest.MonkeyPatch, path: str, saved: str
) -> None:
    before, edited = SAVED[path]
    other, real, reads = before if saved == "shorter" else "\n" * 40 + edited, Path.read_bytes, [0, 0]
    repo = git_repo("saved")
    repo.write(path, before)
    repo.commit("one")

    def read_bytes(self: Path) -> bytes:
        got = real(self)
        if self.name == path:
            reads[0] += 1
            if reads[0] == reads[1]:
                self.write_text(other)
        return got

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    while reads[1] <= reads[0]:  # saved after the first reading, then after the second, ..
        reads[:] = [0, reads[1] + 1]
        repo.write(path, edited)
        touched_symbols(repo.path, range_diff(repo.path, "HEAD"))
    assert reads[1] > 1
