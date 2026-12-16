"""tests_for: which tests exercise a symbol, a file or a diff -- graph reach, fixtures, names; with run commands."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.mcp import register_advanced_tools
from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import (
    SelectedTest,
    changed_ranges,
    format_tests_for,
    is_test_case,
    run_commands,
)
from code_intel.advanced.tests_for import (
    tests_for as select_for,  # not collected as a test
)
from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph

CART = (
    "class Cart:\n"
    "    def __init__(self):\n"
    "        self.items = []\n"
    "\n"
    "    def add_item(self, sku):\n"
    "        self.items.append(sku)\n"
    "\n"
    "    def total(self):\n"
    "        return len(self.items) * 10\n"
    "\n\n"
    "def price_of(sku):\n"
    "    return 10\n"
)
SHOP = {
    "shop/__init__.py": "",
    "shop/cart.py": CART,
    "shop/client.py": (
        "from shop.cart import Cart\n"
        "\n\n"
        "class ShopClient:\n"
        "    def checkout(self, cart: Cart):\n"
        "        return cart.total()\n"
        "\n"
        "    def ping(self):\n"
        "        return 'pong'\n"
    ),
    "tests/__init__.py": "",
    "tests/conftest.py": (
        "import pytest\n"
        "\n"
        "from shop.cart import Cart\n"
        "from shop.client import ShopClient\n"
        "\n\n"
        "@pytest.fixture\n"
        "def client():\n"
        "    return ShopClient()\n"
        "\n\n"
        "@pytest.fixture\n"
        "def full_cart():\n"
        "    cart = Cart()\n"
        "    cart.add_item('sku-1')\n"
        "    return cart\n"
    ),
    "tests/test_cart.py": (
        "from shop.cart import Cart\n"
        "\n\n"
        "def test_total_of_empty_cart():\n"
        "    cart = Cart()\n"
        "    assert cart.total() == 0\n"
        "\n\n"
        "def test_uses_full_cart(full_cart):\n"
        "    assert full_cart.items\n"
    ),
    "tests/test_client.py": (
        "from shop.cart import Cart\n"
        "\n\n"
        "def test_checkout(client):\n"
        "    assert client.checkout(Cart()) == 0\n"
        "\n\n"
        "def test_ping(client):\n"
        "    assert client.ping() == 'pong'\n"
    ),
    "tests/test_prices.py": "def test_price_of_rounding():\n    assert True\n",
    "shop/audit.py": "def write_log(line):\n    return line\n",
}
_GIT = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture()
def shop(tmp_path) -> tuple[KuzuAdapter, Path, Path]:
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, SHOP)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"], cwd=repo, check=True, env=_GIT)
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = KuzuAdapter(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, repo, db


def _ids(result) -> dict[str, str]:
    return {h.node_id: h.reason for h in result.hits}


def test_graph_reach_fixture_receivers_fixtures_and_names(shop) -> None:
    adapter, repo, _ = shop
    got = _ids(select_for(adapter, "Cart.total", roots={"": repo}))
    assert got["tests/test_cart.py::test_total_of_empty_cart"] == "calls"
    # ``client`` is a fixture that builds a ShopClient, so client.checkout(...) reaches Cart.total
    assert got["tests/test_client.py::test_checkout"] == "fixture call"
    # ping does not reach Cart.total, but the ``client`` fixture builds a ShopClient, and checkout (another method of
    # it) does: an object of the class may run it. Kept, marked as such, and ranked below every direct path.
    result = select_for(adapter, "Cart.total", roots={"": repo})
    ping = next(h for h in result.hits if h.node_id == "tests/test_client.py::test_ping")
    assert ping.may and all(h.may for h in result.hits[result.hits.index(ping) :] if h.depth is not None)
    add = _ids(select_for(adapter, "Cart.add_item", roots={"": repo}))
    assert add["tests/test_cart.py::test_uses_full_cart"] == "fixture"  # full_cart calls add_item
    price = _ids(select_for(adapter, "price_of", roots={"": repo}))
    assert price["tests/test_prices.py::test_price_of_rounding"] == "name"
    # no test calls price_of; a test file named after its module is not a guess any more (right for 4% on click)
    assert not any(t.startswith("tests/test_cart.py::") for t in price)


def test_without_source_roots_fixture_receivers_are_skipped(shop) -> None:
    adapter, _, _ = shop
    got = _ids(select_for(adapter, "Cart.total"))
    # without the source, no test is selected by reading a fixture's receiver; test_checkout builds a Cart itself
    assert "fixture call" not in got.values()
    assert "tests/test_cart.py::test_total_of_empty_cart" in got


def test_graph_hits_rank_above_name_guesses(shop) -> None:
    adapter, repo, _ = shop
    hits = select_for(adapter, "shop/cart.py", roots={"": repo}).hits
    reasons = [h.reason for h in hits]
    assert reasons and reasons[0] in ("calls", "fixture call", "fixture")
    first_guess = next((i for i, r in enumerate(reasons) if r in ("name", "file", "imports")), len(reasons))
    assert all(r in ("name", "file", "imports") for r in reasons[first_guess:])


def test_run_command_uses_pytest_node_ids(shop) -> None:
    adapter, repo, _ = shop
    result = select_for(adapter, "Cart.total", roots={"": repo})
    assert result.commands[0].startswith("pytest ")
    assert "tests/test_cart.py::test_total_of_empty_cart" in result.commands[0]
    text = format_tests_for(result)
    assert "Run:" in text and estimate_tokens(text) <= 1500


def test_diff_mode_selects_for_the_changed_symbols(shop) -> None:
    adapter, repo, _ = shop
    (repo / "shop" / "cart.py").write_text(CART.replace("return len(self.items) * 10", "return len(self.items) * 11"))
    result = select_for(adapter, diff="HEAD", repo=repo, roots={"": repo})
    assert [t.id for t in result.targets] == ["shop/cart.py:Cart.total:Method"]
    assert "tests/test_cart.py::test_total_of_empty_cart" in _ids(result)
    assert "touches 1 symbol: Cart.total" in format_tests_for(result)


def test_refs_that_look_like_options_or_do_not_exist_are_refused(shop) -> None:
    """A ref goes through review's checks (resolve_ref): never passed to git as an option, never run unverified."""
    adapter, repo, _ = shop
    assert "refusing" in select_for(adapter, diff="--output=/tmp/x", repo=repo).error
    for bad in ("main; rm -rf /", "a b", "no-such-branch"):
        assert "unknown git ref" in select_for(adapter, diff=bad, repo=repo).error
    assert changed_ranges(repo, None) == []  # a clean tree changes nothing


def test_runner_commands_for_go_and_js() -> None:
    go = NodeInfo("pkg/cart/cart_test.go:TestTotal:Function", "TestTotal", "Function", "pkg/cart/cart_test.go", 5, 9, True)
    ts = NodeInfo("web/cart.test.ts:cart.test.ts:File", "cart.test.ts", "File", "web/cart.test.ts", None, None, True)
    assert is_test_case(go) and is_test_case(ts)
    cmds = run_commands([SelectedTest(go, 1.0, "calls"), SelectedTest(ts, 1.0, "calls")])
    assert "go test ./pkg/cart -run '^(TestTotal)$'" in cmds
    assert any(c.startswith("npx vitest run web/cart.test.ts") for c in cmds)


def test_unknown_target_and_untested_code(shop) -> None:
    adapter, repo, _ = shop
    assert "No symbol matches target `nope`" in format_tests_for(select_for(adapter, "nope", roots={"": repo}))
    assert "No test reaches it" in format_tests_for(select_for(adapter, "write_log", roots={"": repo}))


def test_mcp_and_cli(shop) -> None:
    from mcp.server.fastmcp import FastMCP

    from code_intel.cli import cli

    adapter, repo, db = shop
    mcp = FastMCP(name="t")
    register_advanced_tools(mcp, adapter, repo_path=str(repo), enabled=["tests_for"], db_path=db)
    out = asyncio.run(mcp.call_tool("tests_for", {"target": "Cart.total"}))
    text = "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))
    assert "tests/test_client.py::test_checkout" in text

    runner = CliRunner()
    res = runner.invoke(cli, ["tests-for", "Cart.total", "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert "tests/test_cart.py::test_total_of_empty_cart" in res.output
    cmd = runner.invoke(cli, ["tests-for", "Cart.total", "--db", str(db), "--command"])
    assert cmd.output.startswith("pytest ") and "test_checkout" in cmd.output
    data = json.loads(runner.invoke(cli, ["tests-for", "Cart.total", "--db", str(db), "--json"]).output)
    assert {t["run_id"] for t in data["tests"]} >= {"tests/test_client.py::test_checkout"}
    assert runner.invoke(cli, ["tests-for", "--db", str(db)]).exit_code != 0  # neither target nor --diff


NATIVE = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": (
        "pub fn total(n: u32) -> u32 {\n"
        "    n * 2\n"
        "}\n"
        "\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n"
        "\n"
        "    fn two() -> u32 {\n"
        "        total(1)\n"
        "    }\n"
        "\n"
        "    #[test]\n"
        "    fn doubles() {\n"
        "        assert_eq!(total(2), two() * 2);\n"
        "    }\n"
        "}\n"
    ),
    "tests/checkout.rs": ("use shop::total;\n\n#[test]\nfn checkout_total() {\n    assert_eq!(total(3), 6);\n}\n"),
    "go.mod": "module example.com/shop\n\ngo 1.22\n",
    "cart/cart.go": "package cart\n\nfunc Total(n int) int {\n\treturn n * 2\n}\n",
    "cart/cart_test.go": (
        "package cart\n"
        "\n"
        'import "testing"\n'
        "\n"
        "func helper() int {\n"
        "\treturn Total(1)\n"
        "}\n"
        "\n"
        "func TestTotal(t *testing.T) {\n"
        "\tif Total(2) != helper()*2 {\n"
        '\t\tt.Fatal("total")\n'
        "\t}\n"
        "}\n"
    ),
}


@pytest.fixture(scope="module")
def native(tmp_path_factory) -> tuple[KuzuAdapter, Path]:
    pytest.importorskip("tree_sitter_rust")
    pytest.importorskip("tree_sitter_go")
    from code_intel.cli import cli

    repo = tmp_path_factory.mktemp("native") / "shop"
    for rel, src in NATIVE.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(src)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=_GIT)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=_GIT)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"], cwd=repo, check=True, env=_GIT)
    db = repo / ".code-intel" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)], env=_GIT)
    assert res.exit_code == 0, res.output
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    return adapter, repo


def test_rust_tests_are_the_functions_with_a_test_attribute(native) -> None:
    adapter, repo = native
    result = select_for(adapter, "total", roots={"": repo})
    rust = {h.node.name: h for h in result.hits if h.node.file_path.endswith(".rs")}
    assert set(rust) == {"doubles", "checkout_total"}  # `two` is in #[cfg(test)] but is not a test
    assert rust["doubles"].depth == 1  # direct calls rank by hop distance
    assert "cargo test --test checkout -- checkout_total" in result.commands
    assert "cargo test -- doubles" in result.commands


def test_go_tests_are_test_functions_in_test_files(native) -> None:
    adapter, repo = native
    result = select_for(adapter, "Total", roots={"": repo})
    go = [h for h in result.hits if h.node.file_path.endswith(".go")]
    assert [h.node.name for h in go] == ["TestTotal"]  # helper() is in a _test.go file but is not a test
    assert "go test ./cart -run '^(TestTotal)$'" in result.commands
