"""Name-keyed cascade helpers."""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.name_cascade import (
    changed_definition_names,
    files_mentioning,
    graph_definition_names,
    module_names,
    parsed_definition_names,
)

CART = (
    "TAX_RATE = 0.2\n"
    "items: list = []\n"
    "console = Console()\n\n\n"
    "class Cart:\n"
    '    """Use it as:\n\ndef helper():\n    pass\n"""\n\n'
    "    def __init__(self):\n        self.x = 1\n\n"
    "    async def checkout(self):\n        return 1\n\n\n"
    "def total():\n    inner = 3\n"
)


def test_parsed_definition_names_are_what_a_build_puts_in_the_graph(tmp_path) -> None:
    """The parser's own view: a module-level name that is no constant (``items``, ``console``) and a ``def`` line in a
    docstring are no definitions, and a file the build skips (a parse error, a missing file) has none. A method
    (``checkout``) binds no name another file can import or call bare, so it is none either."""
    files = {"shop/__init__.py": "", "shop/cart.py": CART, "shop/broken.py": "def total(:\n"}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    assert parsed_definition_names(tmp_path, "shop/cart.py") == {"TAX_RATE", "Cart", "total"}
    for path in ("shop/cart.py", "shop/broken.py"):
        assert graph_definition_names(graph, {path}) == {path: parsed_definition_names(tmp_path, path)}
    assert parsed_definition_names(tmp_path, "shop/missing.py") == set()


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


def test_an_edit_that_leaves_definitions_alone_changes_no_name(tmp_path) -> None:
    """Though the file binds module-level names that are no symbols: a regex over the source saw ``console`` as new on
    every edit of such a file, and re-did every file that mentions it."""
    (tmp_path / "cart.py").write_text("console = Console()\n\n\ndef total():\n    return 2\n")
    assert changed_definition_names({"cart.py": {"total"}}, tmp_path, {"cart.py"}, set()) == set()


def test_graph_definition_names_are_module_scope_and_no_dunders() -> None:
    g = KnowledgeGraph()
    g.add_node(Node(id="shop/cart.py:Cart:Class", name="Cart", kind=NodeKind.CLASS, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.add:Method", name="Cart.add", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.__init__:Method", name="Cart.__init__", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.TAX:Constant", name="Cart.TAX", kind=NodeKind.CONSTANT,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:total:Function", name="total", kind=NodeKind.FUNCTION, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:total.inner:Function", name="inner", kind=NodeKind.FUNCTION,
                    file_path="shop/cart.py", metadata={"nested_in": "shop/cart.py:total:Function"}))
    g.add_node(Node(id="shop/x.py:y:Function", name="y", kind=NodeKind.FUNCTION, file_path="shop/x.py"))
    # a method, a class attribute and a def nested in a def bind no name outside their file
    assert graph_definition_names(g, {"shop/cart.py"}) == {"shop/cart.py": {"Cart", "total"}}


def test_a_method_added_or_removed_changes_no_name(tmp_path) -> None:
    """A method is reached through its class, never by its bare name: the files that can call it already have an
    edge into the changed file (subclasses, importers of the class), so the name cascade leaves ``get`` alone."""
    (tmp_path / "cart.py").write_text("class Cart:\n    def get(self):\n        return 1\n\n\ndef total():\n    return 2\n")
    assert changed_definition_names({"cart.py": {"Cart", "total"}}, tmp_path, {"cart.py"}, set()) == set()
    (tmp_path / "cart.py").write_text("class Cart:\n    pass\n\n\ndef total():\n    return 2\n\n\ndef get():\n    return 3\n")
    assert changed_definition_names({"cart.py": {"Cart", "total"}}, tmp_path, {"cart.py"}, set()) == {"get"}


def test_files_mentioning_whole_identifiers(tmp_path) -> None:
    (tmp_path / "a.py").write_text("from shop.invoice.render import render_invoice\n")
    (tmp_path / "b.py").write_text("x = prerender_invoice_x\n")
    (tmp_path / "c.py").write_text("print('render_invoice')\n")
    hits = files_mentioning(tmp_path, {"render_invoice"}, ["a.py", "b.py", "c.py", "missing.py"])
    assert hits == {"a.py", "c.py"}  # strings count (safe superset); substrings do not
    assert files_mentioning(tmp_path, set(), ["a.py"]) == set()


CART_CLASS = "class Cart:\n    def total(self):\n        return 1\n"
REACHED = {
    "shop/core/__init__.py": "",
    "shop/core/cart.py": CART_CLASS,
    # an unchanged subclass, and a file whose only edge goes to it: the inherited method reaches x.py through a.py
    "shop/a.py": "from shop.core.cart import Cart\n\n\nclass Basket(Cart):\n    pass\n",
    "shop/x.py": "from shop.a import Basket\n\n\ndef x():\n    return Basket().get()\n",
    # a return type declared in a third file
    "shop/make.py": "from shop.core.cart import Cart\n\n\ndef make_cart() -> Cart:\n    return Cart()\n",
    "shop/c.py": "from shop.make import make_cart\n\n\ndef go():\n    return make_cart().get()\n",
}


def test_a_method_added_or_removed_reaches_its_callers_without_the_name_cascade(tmp_path) -> None:
    """The name cascade leaves methods alone, so files that reach a new or removed method only through a type (a
    subclass another unchanged file declares, a return type declared in a third file) are re-resolved by the
    type-source cascade alone: each step must equal a full build."""

    def seed(repo: Repo) -> None:
        for path, text in REACHED.items():
            repo.write(path, text)

    def cart(text: str):
        return lambda repo: repo.write("shop/core/cart.py", text)

    with_get = CART_CLASS + "\n    def get(self):\n        return 2\n"
    steps = [("seed", seed), ("add_get", cart(with_get)), ("drop_get", cart(CART_CLASS))]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict
        assert not step.db_diff
