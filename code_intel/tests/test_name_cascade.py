"""Name-keyed cascade helpers."""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.name_cascade import (
    changed_definition_names,
    files_mentioning,
    graph_definition_names,
    module_names,
    python_definition_names,
)


def test_python_definition_names() -> None:
    src = (
        "TAX_RATE = 0.2\n"
        "items: list = []\n"
        "class Cart:\n"
        "    def __init__(self):\n"
        "        self.x = 1\n"
        "    async def checkout(self):\n"
        "        return x == 1\n"
        "def total():\n"
        "    inner = 3\n"
    )
    assert python_definition_names(src) == {"TAX_RATE", "items", "Cart", "checkout", "total"}


def test_module_names() -> None:
    assert module_names("shop/invoice/render.py") == {"render"}
    assert module_names("shop/invoice/__init__.py") == {"invoice"}
    assert module_names("README.md") == set()


def test_changed_names_added_removed_and_modules(tmp_path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop/cart.py").write_text("def total():\n    pass\ndef discount():\n    pass\n")
    (tmp_path / "shop/reminders.py").write_text("def format_reminder_text():\n    pass\n")
    old = {"shop/cart.py": {"total", "add_item"}}
    names = changed_definition_names(
        old, tmp_path, present_files={"shop/cart.py", "shop/reminders.py"},
        added_or_gone_files={"shop/reminders.py"},
    )
    # add_item removed, discount added, format_reminder_text added, module "reminders" added.
    assert names == {"add_item", "discount", "format_reminder_text", "reminders"}


def test_body_only_change_has_no_changed_names(tmp_path) -> None:
    (tmp_path / "cart.py").write_text("def total():\n    return 2\n")
    assert changed_definition_names({"cart.py": {"total"}}, tmp_path, {"cart.py"}, set()) == set()


def test_graph_definition_names_short_and_no_dunders() -> None:
    g = KnowledgeGraph()
    g.add_node(Node(id="shop/cart.py:Cart:Class", name="Cart", kind=NodeKind.CLASS, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.add:Method", name="Cart.add", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.__init__:Method", name="Cart.__init__", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/x.py:y:Function", name="y", kind=NodeKind.FUNCTION, file_path="shop/x.py"))
    assert graph_definition_names(g, {"shop/cart.py"}) == {"shop/cart.py": {"Cart", "add"}}


def test_files_mentioning_whole_identifiers(tmp_path) -> None:
    (tmp_path / "a.py").write_text("from shop.invoice.render import render_invoice\n")
    (tmp_path / "b.py").write_text("x = prerender_invoice_x\n")
    (tmp_path / "c.py").write_text("print('render_invoice')\n")
    hits = files_mentioning(tmp_path, {"render_invoice"}, ["a.py", "b.py", "c.py", "missing.py"])
    assert hits == {"a.py", "c.py"}  # strings count (safe superset); substrings do not
    assert files_mentioning(tmp_path, set(), ["a.py"]) == set()
