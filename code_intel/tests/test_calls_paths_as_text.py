"""A definition named by its path in a string: ``monkeypatch.setattr("shop.cart.total", ...)``, ``serve("shop.cart:total")``."""

from __future__ import annotations

from code_intel.advanced.graphview import MemoryView
from code_intel.advanced.tests_for import select_tests
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/tax.py": "def rate(): ...\n",
    "shop/cart.py": (
        "from shop.tax import rate\n\nLIMIT = 3\n\n\ndef total(): ...\n\n\n"
        "class Base:\n    def close(self): ...\n\n\nclass Cart(Base):\n    class Line: ...\n\n    def add(self): ...\n"
    ),
}


def _links(root, test: str, shop: dict[str, str] = SHOP) -> set[tuple[str, str, str, float]]:
    graph = build_python_graph(root, {**shop, "tests/test_cart.py": test}, dead_code=False)
    return {
        (e.source_id.split(":")[1], e.type.value, e.target_id, e.confidence)
        for e in graph.iter_edges()
        if e.source_id.startswith("tests/") and e.type.value in ("CALLS", "REFERENCES")
    }


def _named_by(root, texts: list[str], shop: dict[str, str] = SHOP) -> dict[str, set[tuple[str, str, float]]]:
    """What each of *texts* links to, written in a function of its own; all of them in one repository."""
    links = _links(root, "\n\n".join(f"def test_{n}(load):\n    load({text})\n" for n, text in enumerate(texts)), shop)
    return {text: {link[1:] for link in links if link[0] == f"test_{n}"} for n, text in enumerate(texts)}


def test_a_path_in_text_may_name_the_definition(tmp_path):
    named = {
        '"shop.cart.total"': "shop/cart.py:total:Function",
        '"shop.cart.rate"': "shop/tax.py:rate:Function",
        '"shop.cart.LIMIT"': "shop/cart.py:LIMIT:Constant",
        '"shop.cart.Cart"': "shop/cart.py:Cart:Class",
        '"shop.cart.Cart.add"': "shop/cart.py:Cart.add:Method",
        '"shop.cart.Cart.close"': "shop/cart.py:Base.close:Method",
        # the other form that pkgutil.resolve_name reads, as entry points and server commands write it
        '"shop.cart:total"': "shop/cart.py:total:Function",
        '"shop.cart:rate"': "shop/tax.py:rate:Function",
        '"shop.cart:LIMIT"': "shop/cart.py:LIMIT:Constant",
        '"shop.cart:Cart.close"': "shop/cart.py:Base.close:Method",
    }
    assert _named_by(tmp_path / "repo", list(named)) == {text: {("REFERENCES", target, 0.6)} for text, target in named.items()}


def test_other_text_names_nothing(tmp_path):
    texts = [
        '"shop.cart"',
        '"shop.cart.nothing"',
        '"see shop.cart.total"',
        'f"shop.cart.{1}"',
        '"cart.total"',
        '"os.path.join"',
        '"total"',
        '"shop.cart:nothing"',
        '"shop.cart:"',
        '":total"',
        '"shop.cart.Cart:add"',
        '"shop:cart.total"',
        '"shop:cart:total"',
        '"cart:total"',
        '"os.path:join"',
        '"localhost:8000"',
        '"key:value"',
    ]
    assert _named_by(tmp_path / "repo", texts) == {text: set() for text in texts}


def test_a_factory_named_for_a_server(tmp_path):
    """A module at the top, and a name that it imports."""
    app = {"main.py": "from factory import create_app\n", "factory.py": "def create_app(): ...\n"}
    test = 'def test_it(serve):\n    serve("main:create_app", factory=True)\n'
    assert _links(tmp_path / "repo", test, app) == {("test_it", "REFERENCES", "factory.py:create_app:Function", 0.6)}


WEB = {
    "web/__init__.py": "from web.tool import Cli as cli\n",
    "web/tool.py": "class Cli:\n    def main(self): ...\n",
    "web/cli.py": "def main(): ...\n",
}


def test_the_colon_says_where_the_module_ends(tmp_path):
    """``web`` binds the name ``cli``, and there is a module ``web.cli`` too."""
    assert _named_by(tmp_path / "repo", ['"web:cli.main"', '"web.cli:main"'], WEB) == {
        '"web:cli.main"': {("REFERENCES", "web/tool.py:Cli.main:Method", 0.6)},
        '"web.cli:main"': {("REFERENCES", "web/cli.py:main:Function", 0.6)},
    }


def test_a_package_under_src(tmp_path):
    shop = {f"src/{path}": text for path, text in SHOP.items()}
    test = 'def test_it(monkeypatch):\n    monkeypatch.setattr("shop.cart.total", None)\n'
    assert _links(tmp_path / "repo", test, shop) == {("test_it", "REFERENCES", "src/shop/cart.py:total:Function", 0.6)}


def test_the_test_that_replaces_a_function_is_one_of_its_tests(tmp_path):
    test = 'def test_a(monkeypatch):\n    monkeypatch.setattr("shop.cart.total", None)\n\n\ndef test_c(): ...\n'
    view = MemoryView(build_python_graph(tmp_path / "repo", {**SHOP, "tests/test_cart.py": test}))
    total = view.infos(["shop/cart.py:total:Function"])["shop/cart.py:total:Function"]
    assert [(h.node.name, h.depth) for h in select_tests(view, [total])] == [("test_a", 1)]
