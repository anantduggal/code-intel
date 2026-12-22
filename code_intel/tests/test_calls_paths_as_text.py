"""A definition named by its dotted path in a string: ``monkeypatch.setattr("shop.cart.total", ...)``."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from code_intel.advanced.graphview import MemoryView
from code_intel.advanced.tests_for import select_tests
from code_intel.tests.differential import Repo, run_replay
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


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("shop.cart.total", "shop/cart.py:total:Function"),
        ("shop.cart.rate", "shop/tax.py:rate:Function"),
        ("shop.cart.LIMIT", "shop/cart.py:LIMIT:Constant"),
        ("shop.cart.Cart", "shop/cart.py:Cart:Class"),
        ("shop.cart.Cart.add", "shop/cart.py:Cart.add:Method"),
        ("shop.cart.Cart.close", "shop/cart.py:Base.close:Method"),
    ],
)
def test_a_path_in_text_may_name_the_definition(tmp_path, path, target):
    test = f'def test_it(monkeypatch):\n    monkeypatch.setattr("{path}", None)\n'
    assert _links(tmp_path / "repo", test) == {("test_it", "REFERENCES", target, 0.6)}


@pytest.mark.parametrize(
    "text", ['"shop.cart"', '"shop.cart.nothing"', '"see shop.cart.total"', 'f"shop.cart.{1}"', '"cart.total"', '"os.path.join"', '"total"']
)
def test_other_text_names_nothing(tmp_path, text):
    assert _links(tmp_path / "repo", f"def test_it():\n    print({text})\n") == set()


def test_a_package_under_src(tmp_path):
    shop = {f"src/{path}": text for path, text in SHOP.items()}
    test = 'def test_it(monkeypatch):\n    monkeypatch.setattr("shop.cart.total", None)\n'
    assert _links(tmp_path / "repo", test, shop) == {("test_it", "REFERENCES", "src/shop/cart.py:total:Function", 0.6)}


def test_the_test_that_replaces_a_function_is_one_of_its_tests(tmp_path):
    test = 'def test_a(monkeypatch):\n    monkeypatch.setattr("shop.cart.total", None)\n\n\ndef test_c(): ...\n'
    view = MemoryView(build_python_graph(tmp_path / "repo", {**SHOP, "tests/test_cart.py": test}))
    total = view.infos(["shop/cart.py:total:Function"])["shop/cart.py:total:Function"]
    assert [(h.node.name, h.depth) for h in select_tests(view, [total])] == [("test_a", 1)]


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that holds the text."""

    def write(files: dict[str, str]) -> Callable[[Repo], None]:
        def step(repo: Repo) -> None:
            for path, text in files.items():
                repo.write(path, text)

        return step

    test = 'def test_it(monkeypatch):\n    monkeypatch.setattr("store.cart.total", None)\n'
    total = "def total(): ...\n"
    steps = run_replay(
        tmp_path,
        [
            ("nothing has that path", write({"other.py": "x = 1\n", "tests/test_cart.py": test})),
            ("the package comes", write({"store/__init__.py": ""})),
            ("the module comes", write({"store/cart.py": "x = 1\n"})),
            ("the function comes", write({"store/cart.py": total})),
            ("it moves", write({"store/cart.py": "from store.sums import total\n", "store/sums.py": total})),
            ("a package takes the module's place", write({"store/cart/__init__.py": total})),
        ],
    )
    named = [{e.target_id for e in s.full.iter_edges() if e.type == "REFERENCES"} for s in steps]
    cart, sums, package = ({f"store/{path}:total:Function"} for path in ("cart.py", "sums.py", "cart/__init__.py"))
    assert named == [set(), set(), set(), cart, sums, package]
