"""A name that a reviewer hands to the graph's tools is found as the server and the terminal find it."""

from __future__ import annotations

import pytest

from code_intel.cli_graph import resolve as terminal
from code_intel.db import GraphStore
from code_intel.mcp.resolve import resolve_symbol
from code_intel.mcp.serving import ServingGraph
from code_intel.review import code_of, graph_tools
from code_intel.review.engine import review
from code_intel.tests.graph_fixture import store
from search.symbols import SymbolIndex

CART = "class Cart:\n    def total(self):\n        return 1\n\n\ndef tax(price):\n    return price\n\n\ndef total(items):\n    return sum(items)\n"
FILES = {
    "shop/cart.py": CART,
    "shop/basket.py": "from shop.cart import tax\n\n\ndef pay(price):\n    return tax(price)\n",
    "shop/order.py": "def total(order):\n    return order\n\n\ndef close(order):\n    return total(order)\n",
    "cart/cart.py": "def fee():\n    return 0\n",
}
TOOLS = (code_of.callers, code_of.context, graph_tools.impact)


@pytest.fixture
def ix(git_repo):
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("a shop")
    repo.write("shop/cart.py", CART + "X = 1\n")
    repo.commit("one value more")
    return review(repo.path, "HEAD~1..HEAD").context.hix


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        ("shop/cart.py:total", "shop/cart.py:total:Function"),
        ("shop/order.py:total", "shop/order.py:total:Function"),
        ("shop/cart.py:Cart.total", "shop/cart.py:Cart.total:Method"),
        ("Cart.total", "shop/cart.py:Cart.total:Method"),
        ("basket.py:pay", "shop/basket.py:pay:Function"),
        ("cart/cart.py:fee", "cart/cart.py:fee:Function"),
        ("shop.cart.tax", "shop/cart.py:tax:Function"),
        ("shop/cart.py:11", "shop/cart.py:total:Function"),
    ],
)
def test_a_file_and_a_name_find_the_definition_in_that_file(ix, asked, found):
    for tool in TOOLS if not asked.endswith(":11") else TOOLS[::2]:
        assert tool(ix, asked).startswith(f"{found}  ("), (tool, tool(ix, asked))


def test_the_terminal_finds_the_same_and_so_does_the_server_where_it_is_sure(ix, tmp_path):
    store(ix.snap.graph, tmp_path / "graph.db")
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        served, symbols = ServingGraph(db), SymbolIndex.from_graph(ix.snap.graph)
        for asked in (
            "shop/cart.py:total",
            "shop/order.py:total",
            "shop/cart.py:Cart.total",
            "Cart.total",
            "basket.py:pay",
            "shop.cart.tax",
        ):
            here = graph_tools.resolve(ix, asked)[0]
            assert here and terminal.resolve(db, asked).node_id == here, asked
            assert resolve_symbol(asked, served, symbols).node_id in (here, None), asked


def test_a_file_that_does_not_define_the_name_is_told_with_the_file_that_does(ix):
    for tool in TOOLS:
        for path in ("shop/basket.py", "shop/nowhere.py"):
            said = tool(ix, f"{path}:tax")
            assert said == f"`{path}` has no `tax`. It is in `shop/cart.py:tax:Function`.", said


def test_the_lines_of_a_file_are_read_before_a_name(ix):
    assert code_of.context(ix, "shop/cart.py:6-7") == "The lines at shop/cart.py:6-7\n    6 | def tax(price):\n    7 |     return price"
    assert code_of.context(ix, "order.py:1") == (
        "The lines at shop/order.py:1-2, of total, lines 1-2 in all\n    1 | def total(order):\n    2 |     return order"
    )


def test_no_name_is_said_to_stand_nowhere_that_a_search_finds(ix):
    assert "`price` stands in 4 lines" in code_of.callers(ix, "shop/cart.py:price")
    assert "stands in no line" in code_of.callers(ix, "shop/cart.py:nothing_like_it")


@pytest.fixture
def index(git_repo):
    def of(files: dict[str, str]):
        repo = git_repo("other")
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("a shop")
        repo.write("more.py", "X = 1\n")
        repo.commit("one file more")
        return review(repo.path, "HEAD~1..HEAD").context.hix

    return of


def test_a_field_is_found_with_its_file_in_front(index):
    ix = index({"shop/config.py": "class Config:\n    limit: int = 3\n\n\ndef most(config: Config):\n    return config.limit\n"})
    for asked in ("Config.limit", "shop/config.py:Config.limit", "shop/config.py:Config.limit:Field"):
        assert "    2 |     limit: int = 3" in code_of.context(ix, asked), asked
        assert "shop/config.py:most:Function  (shop/config.py:5)  reads it\n    6 |     return config.limit" in code_of.callers(
            ix, asked
        ), asked


def test_a_name_in_another_case_is_another_name(index):
    ix = index(
        {"shop/wrap.py": "class Request:\n    pass\n", "shop/current.py": "def of(app):\n    request = app.now()\n    return request\n"}
    )
    said = code_of.context(ix, "request")
    assert said.startswith("No symbol named `request`") and "`request` stands in 2 lines" in said and "wrap.py" not in said


def test_a_name_in_several_files_of_one_ending_is_told_with_all_of_them(index):
    ix = index({"shop/views.py": "class Shop:\n    def index(self):\n        return 1\n", "lib/views.py": "def index():\n    return 2\n"})
    said = code_of.context(ix, "views.py:index")
    assert (
        said.startswith("`views.py:index` names 2 symbols")
        and "shop/views.py:Shop.index:Method" in said
        and "lib/views.py:index:Function" in said
    )


def test_a_place_can_be_in_any_file_and_have_a_column(index):
    ix = index(
        {
            "README.md": "# Shop\n\nHow it sells.\n",
            "shop/cart.py": "def total():\n    return 1\n",
            "bin/deploy": "#!/bin/sh\necho deploy\n",
            "ops.py": "def deploy():\n    return 2\n",
        }
    )
    assert code_of.context(ix, "README.md:3") == "The lines at README.md:3-3\n    3 | How it sells."
    assert code_of.context(ix, "shop/cart.py:2:5") == "The lines at shop/cart.py:2-2\n    2 |     return 1"
    assert code_of.context(ix, "deploy").startswith("ops.py:deploy:Function") and "    2 | echo deploy" in code_of.context(
        ix, "bin/deploy:1-2"
    )
    assert code_of.context(ix, "../etc/hosts:1").startswith("No symbol") and code_of.context(ix, ".git/config:1").startswith("No symbol")


def test_who_renders_a_component_is_a_caller_and_a_subclass_comes_with_its_line(index):
    page = "import { Btn } from './btn';\n\nexport function Page() {\n  return <Btn />;\n}\n"
    ix = index(
        {
            "btn.tsx": "export function Btn() {\n  return <b />;\n}\n",
            "page.tsx": page,
            "base.py": "class Base:\n    pass\n\n\nclass Big(Base):\n    pass\n",
        }
    )
    assert ": 1 callers\npage.tsx:Page:Component  (page.tsx:3)  renders it\n    4 |   return <Btn />;" in code_of.callers(ix, "Btn")
    assert "used by base.py:Big:Class  (base.py:5): class Big(Base):" in code_of.context(ix, "Base")


def test_a_name_that_a_rust_module_gives_out_leads_to_what_it_is(git_repo):
    """``shop::Price`` is ``shop::inner::Price``; and a variant leads to its enum. The server's rules, on the graph of a review."""
    repo = git_repo("shop")
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("src/lib.rs", "pub mod inner;\npub use inner::Price;\n")
    price = "pub struct Price;\n\nimpl Price {\n    pub fn rate(&self) -> u32 {\n        1\n    }\n}\n\npub enum Kind {\n    Cash,\n    Card,\n}\n"
    repo.write("src/inner.rs", price)
    repo.commit("a shop")
    repo.write("src/inner.rs", price.replace("        1\n", "        2\n"))
    repo.commit("another rate")
    ix = review(repo.path, "HEAD~1..HEAD").context.hix
    assert ix.names.find("shop::Price::rate")[0] == ix.names.find("shop::inner::Price::rate")[0] == ["src/inner.rs:Price.rate:Method"]
    assert ix.names.find("Kind::Cash")[0] == ["src/inner.rs:Kind:Enum"]


def test_each_version_that_a_rust_file_has_of_a_name_is_found(git_repo):
    """``pick`` stands twice, under a ``cfg`` and under its opposite: a path, a file and the bare name find both, and a number finds one."""
    repo = git_repo("shop")
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    lib = "#[cfg(unix)]\npub fn pick() -> u8 { 1 }\n#[cfg(windows)]\npub fn pick() -> u8 { 2 }\npub fn once() -> u8 { pick() }\n"
    repo.write("src/lib.rs", lib)
    repo.commit("a shop")
    repo.write("src/lib.rs", lib.replace("{ 2 }", "{ 3 }"))
    repo.commit("another pick")
    names = review(repo.path, "HEAD~1..HEAD").context.hix.names
    both = ["src/lib.rs:pick#2:Function", "src/lib.rs:pick:Function"]
    for asked in ("crate::pick", "shop::pick", "src/lib.rs:pick", "pick"):
        assert sorted(names.find(asked)[0]) == both, asked
    assert names.find("src/lib.rs:pick#2")[0] == both[:1] and names.find("crate::once")[0] == ["src/lib.rs:once:Function"]
