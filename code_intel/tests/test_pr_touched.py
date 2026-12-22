"""Which symbols a diff touches, read from both sides of each changed file (``code-intel diff-impact`` end to end).

Each case is a two-commit repository with a real graph at its head, and asserts what the report says changed and what
it says depends on the change.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_pr_report import _report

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
        return len(self.items)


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
