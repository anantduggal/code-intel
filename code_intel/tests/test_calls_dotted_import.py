"""``import pkg.sub`` binds the name ``pkg`` to the package, and makes ``pkg.sub`` the submodule, as Python does.

So after ``import shop.util``, a call ``shop.add_item()`` reaches what ``shop/__init__.py`` exports, exactly as it
does after ``import shop``, and ``shop.util.fmt()`` reaches ``shop/util.py``. Before, the tracer bound nothing for a
dotted import, and every ``pkg.f()`` in such a file went unresolved (click's own tests import ``click._termui_impl``
and call ``click.confirm`` etc.); then ``pkg.sub.f()`` still did (``click.utils.make_default_short_help``).
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "from .cart import add_item\n",
    "shop/cart.py": "def add_item(sku):\n    return sku\n",
    "shop/util.py": "def fmt(value):\n    return value\n",
    "shop/tax/__init__.py": "def rate(region):\n    return 0\n",
    "shop/tax/rules.py": "def apply(price):\n    return price\n",
}
ADD_ITEM = "shop/cart.py:add_item:Function"
FMT = "shop/util.py:fmt:Function"


def _callees(tmp_path: Path, app: str) -> set[str]:
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:checkout:Function"}


def test_a_dotted_import_binds_the_package_name_for_its_attribute_calls(tmp_path: Path) -> None:
    app = 'import shop.util\n\n\ndef checkout():\n    return shop.add_item("a")\n'
    assert ADD_ITEM in _callees(tmp_path, app)


def test_a_dotted_import_resolves_like_the_plain_import_of_its_package(tmp_path: Path) -> None:
    plain = 'import shop\n\n\ndef checkout():\n    return shop.add_item("a")\n'
    dotted = 'import shop.util\n\n\ndef checkout():\n    return shop.add_item("a")\n'
    assert _callees(tmp_path / "plain", plain) == _callees(tmp_path / "dotted", dotted) == {ADD_ITEM}


def test_an_aliased_dotted_import_binds_only_its_alias(tmp_path: Path) -> None:
    # ``import shop.util as u`` binds ``u`` (the submodule), never ``shop``
    app = 'import shop.util as u\n\n\ndef checkout():\n    return shop.add_item("a")\n'
    assert ADD_ITEM not in _callees(tmp_path, app)


def test_a_dotted_import_of_a_namespace_package_binds_no_package_name(tmp_path: Path) -> None:
    # no ``__init__.py``: there is no package node to bind ``store`` to, so nothing is guessed
    files = {
        "store/cart.py": "def add_item(sku):\n    return sku\n",
        "app.py": 'import store.cart\n\n\ndef checkout():\n    return store.add_item("a")\n',
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:checkout:Function"}
    assert "store/cart.py:add_item:Function" not in calls


def test_a_dotted_import_makes_its_path_the_submodule(tmp_path: Path) -> None:
    app = "import shop.util\n\n\ndef checkout():\n    return shop.util.fmt(1)\n"
    assert _callees(tmp_path, app) == {FMT}


def test_each_dotted_import_binds_its_own_submodule(tmp_path: Path) -> None:
    app = 'import shop.cart\nimport shop.util\n\n\ndef checkout():\n    shop.cart.add_item("a")\n    return shop.util.fmt(1)\n'
    assert _callees(tmp_path, app) == {ADD_ITEM, FMT}


def test_a_dotted_import_binds_the_packages_on_its_path(tmp_path: Path) -> None:
    # ``import shop.tax.rules`` makes ``shop.tax`` the package ``shop/tax/__init__.py`` as well as ``shop.tax.rules``
    app = "import shop.tax.rules\n\n\ndef checkout():\n    shop.tax.rate(1)\n    return shop.tax.rules.apply(2)\n"
    assert _callees(tmp_path, app) == {"shop/tax/__init__.py:rate:Function", "shop/tax/rules.py:apply:Function"}


def test_a_dotted_import_of_a_namespace_package_still_binds_its_module(tmp_path: Path) -> None:
    files = {
        "store/cart.py": "def add_item(sku):\n    return sku\n",
        "app.py": 'import store.cart\n\n\ndef checkout():\n    return store.cart.add_item("a")\n',
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:checkout:Function"}
    assert calls == {"store/cart.py:add_item:Function"}


def test_a_submodule_is_not_assumed_from_a_plain_package_import(tmp_path: Path) -> None:
    # ``import shop`` alone does not import shop.util (shop/__init__.py never does): nothing is guessed
    app = "import shop\n\n\ndef checkout():\n    return shop.util.fmt(1)\n"
    assert FMT not in _callees(tmp_path, app)


def test_an_aliased_dotted_import_does_not_bind_its_path(tmp_path: Path) -> None:
    app = "import shop.util as u\n\n\ndef checkout():\n    return shop.util.fmt(1)\n"
    assert FMT not in _callees(tmp_path, app)


def test_a_local_name_hides_the_dotted_import(tmp_path: Path) -> None:
    # ``shop`` is the parameter here, not the package
    app = "import shop.util\n\n\ndef checkout(shop):\n    return shop.util.fmt(1)\n"
    assert FMT not in _callees(tmp_path, app)
