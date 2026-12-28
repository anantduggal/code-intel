"""tests_for: which tests exercise a symbol, a file or a diff -- graph reach, fixtures, names; with run commands."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from click.testing import CliRunner

from code_intel.advanced import graphview
from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.graphview import FIELDS, GraphView, MemoryView, StoreView
from code_intel.advanced.mcp import register_advanced_tools
from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import (
    SelectedTest,
    Selector,
    Source,
    _Mentions,
    dependents,
    format_tests_for,
    is_test_case,
    run_commands,
    select_tests,
)
from code_intel.advanced.tests_for import (
    tests_for as select_for,  # not collected as a test
)
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review.checks import Index
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.graph_fixture import build_python_graph
from code_intel.tests.hermetic_git import GIT_SETTINGS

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
_GIT = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture()
def shop(tmp_path) -> tuple[GraphStore, Path, Path]:
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, SHOP)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"], cwd=repo, check=True, env=_GIT)
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = GraphStore(db)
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
    (command,) = result.commands
    assert command.startswith("pytest ") and "tests/test_cart.py::test_total_of_empty_cart" in command
    text = format_tests_for(result)
    assert "Run:" in text and estimate_tokens(text) <= 1500


def test_diff_mode_selects_for_the_changed_symbols(shop) -> None:
    adapter, repo, _ = shop
    (repo / "shop" / "cart.py").write_text(CART.replace("return len(self.items) * 10", "return len(self.items) * 11"))
    result = select_for(adapter, diff="HEAD", repo=repo, roots={"": repo})
    assert [t.id for t in result.targets] == ["shop/cart.py:Cart.total:Method"]
    assert "tests/test_cart.py::test_total_of_empty_cart" in _ids(result)
    assert "touches 1 symbol: Cart.total" in format_tests_for(result)


def test_a_large_diff_leaves_no_changed_symbol_out(tmp_path) -> None:
    """The changed symbol is the last by file, its test is one step away, and most other tests are named after a changed
    module and farther away."""
    n = 80
    files = {f"lib/m{i:03}.py": f"def f{i}():\n    return {i}\n\n\ndef over{i}():\n    return f{i}()\n" for i in range(n)}
    files |= {f"tests/test_m{i:03}.py": f"from lib.m{i:03} import over{i}\n\n\ndef test_{i}():\n    over{i}()\n" for i in range(n)}
    files |= {
        "lib/zz_last.py": "def last():\n    return 1\n",
        "tests/test_other.py": "from lib.zz_last import last\n\n\ndef test_it():\n    last()\n",
    }
    files |= {"lib/__init__.py": "", "tests/__init__.py": ""}
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, files)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"], cwd=repo, check=True, env=_GIT)
    for path in [*(f"lib/m{i:03}.py" for i in range(n)), "lib/zz_last.py"]:
        text = (repo / path).read_text()
        (repo / path).write_text(text.replace("return ", "return 10 + ", 1))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    result = select_for(adapter, diff="HEAD", repo=repo, roots={"": repo})
    assert len(result.targets) == n + 1
    assert not result.error
    assert result.hits[0].node_id == "tests/test_other.py::test_it"
    assert result.hits[0].via == "last"
    assert "tests/test_other.py" in next(iter(result.closest_commands))


def test_each_changed_symbol_has_its_nearest_test_before_any_has_two(tmp_path) -> None:
    tests = "\n\n".join(f"def test_{i}():\n    many()\n" for i in range(40))
    files = {
        "lib.py": "def many():\n    return 1\n\n\ndef one():\n    return 1\n",
        "tests/test_lib.py": f"from lib import many\n\n\n{tests}",
        "tests/test_rest.py": "from lib import one\n\n\ndef test_one():\n    one()\n",
    }
    view = MemoryView(build_python_graph(tmp_path / "repo", files))
    targets = [view.infos([i])[i] for i in ("lib.py:many:Function", "lib.py:one:Function")]
    names = [h.node.name for h in select_tests(view, targets)]
    assert names.index("test_one") <= 1
    assert len(names) == 41


def test_refs_that_look_like_options_or_do_not_exist_are_refused(shop) -> None:
    """A ref goes through review's checks (resolve_ref): never passed to git as an option, never run unverified."""
    adapter, repo, _ = shop
    assert "refusing" in select_for(adapter, diff="--output=/tmp/x", repo=repo).error
    for bad in ("main; rm -rf /", "a b", "no-such-branch"):
        assert "unknown git ref" in select_for(adapter, diff=bad, repo=repo).error
    assert select_for(adapter, diff="HEAD", repo=repo).targets == []  # a clean tree changes nothing


def test_runner_commands_for_go_and_js() -> None:
    go = NodeInfo("pkg/cart/cart_test.go:TestTotal:Function", "TestTotal", "Function", "pkg/cart/cart_test.go", 5, 9, True)
    ts = NodeInfo("web/cart.test.ts:cart.test.ts:File", "cart.test.ts", "File", "web/cart.test.ts", None, None, True)
    assert is_test_case(go) and is_test_case(ts)
    cmds = run_commands([SelectedTest(go, 1.0, "calls"), SelectedTest(ts, 1.0, "calls")])
    assert "go test ./pkg/cart -run '^(TestTotal)$'" in cmds
    assert any(c.startswith("npx vitest run web/cart.test.ts") for c in cmds)


def test_a_go_module_in_a_folder_is_entered_and_what_rust_tests_share_is_no_target() -> None:
    files = {"server/go.mod": "module shop", "Cargo.toml": "[package]", "tests/pay/main.rs": "mod more;"}
    asked = [("TestTotal", "server/pay/pay_test.go"), ("adds", "tests/common/mod.rs"), ("sums", "tests/pay/more.rs")]
    hits = [SelectedTest(NodeInfo(name, name, "Function", path, 5, 9, True), 1.0, "calls") for name, path in asked]
    assert [*run_commands(hits, read_text=files.get)] == [
        "(cd server && go test ./pay -run '^(TestTotal)$')",
        "cargo test -- adds",
        "cargo test --test pay -- sums",
    ]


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
def native(tmp_path_factory) -> tuple[GraphStore, Path]:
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
    adapter = GraphStore(db)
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


# ---------------------------------------------------------------------------
# One selection over both stores: the stored graph and the one in memory review builds
# ---------------------------------------------------------------------------


# The two hops trace adds to stored edges, which the shop alone does not have: a self-call a subclass overrides (a
# stored CALLS edge of tier override_dispatch, which trace labels a dispatch hop), and a def nested in another (trace's
# nested hop: the owner reaches it). Each view must walk and label them alike.
WIDGETS = {
    "shop/widgets.py": (
        "class Widget:\n"
        "    def render(self):\n"
        "        return 1\n"
        "\n"
        "    def show(self):\n"
        "        return self.render()\n"
        "\n\n"
        "class FancyWidget(Widget):\n"
        "    def render(self):\n"
        "        return 2\n"
        "\n\n"
        "def make_pricer(rate):\n"
        "    def price(total):\n"
        "        return round(total * rate)\n"
        "\n"
        "    return price\n"
    ),
    "tests/test_widgets.py": (
        "from shop.widgets import FancyWidget, make_pricer\n"
        "\n\n"
        "def test_fancy_show():\n"
        "    assert FancyWidget().show() == 2\n"
        "\n\n"
        "def test_pricer():\n"
        "    assert make_pricer(2)(3) == 6\n"
    ),
}


@pytest.fixture()
def shop_both(tmp_path):
    """The shop graph with its widgets, held in memory and loaded into the store: the same graph through both views."""
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, SHOP | WIDGETS)
    db = tmp_path / "graph.db"
    adapter = GraphStore(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    return StoreView(adapter), MemoryView(graph), graph, repo


def _key(hits) -> list[tuple]:
    return [(h.node_id, h.reason, h.depth, h.may, h.named, h.via, round(h.score, 9)) for h in hits]


def test_every_read_is_the_same_from_the_store_and_from_memory(shop_both) -> None:
    stored, mem, graph, _ = shop_both
    ids = sorted(n.id for n in graph.iter_nodes())
    files = sorted({n.file_path for n in graph.iter_nodes()})
    assert stored.infos(ids) == mem.infos(ids)
    for name in FIELDS:
        assert stored.field(ids, name) == mem.field(ids, name), name
    kinds = ("Function", "Method", "Class", "File")
    assert sorted(stored.in_files(files, kinds)) == sorted(mem.in_files(files, kinds))
    assert sorted(stored.test_candidates()) == sorted(mem.test_candidates())
    assert stored.rust_attrs() == mem.rust_attrs()
    assert stored.test_side_params() == mem.test_side_params()
    assert sorted(stored.fixture_constructs()) == sorted(mem.fixture_constructs()) != []
    assert sorted(stored.defines_from(ids)) == sorted(mem.defines_from(ids)) != []
    assert sorted(stored.defines_from(ids, ["Method"])) == sorted(mem.defines_from(ids, ["Method"]))
    assert sorted(stored.defines_into(ids, ["Class"])) == sorted(mem.defines_into(ids, ["Class"]))
    assert sorted(stored.bases(ids)) == sorted(mem.bases(ids))
    assert sorted(stored.importers(ids)) == sorted(mem.importers(ids)) != []
    k_kinds: dict[str, str] = {}
    m_kinds: dict[str, str] = {}
    types = ("CALLS", "EXTENDS", "IMPLEMENTS", "IMPORTS", "USES_TYPE")
    k_edges = sorted((s, d, i.type, i.confidence, i.called_at or []) for s, d, i in stored.reverse_edges(ids, types, k_kinds))
    m_edges = sorted((s, d, i.type, i.confidence, i.called_at or []) for s, d, i in mem.reverse_edges(ids, types, m_kinds))
    assert k_edges == m_edges != []
    assert {"nested", "dispatch"} <= {etype for _, _, etype, _, _ in k_edges}  # the fixture has both hops
    assert k_kinds == m_kinds


def test_the_selection_is_the_same_from_the_store_and_from_memory(shop_both) -> None:
    """Every symbol of the shop, with the source from a folder, from a reader, and with none."""
    stored, mem, graph, repo = shop_both
    targets = sorted(
        (
            n
            for n in stored.infos(n.id for n in graph.iter_nodes()).values()
            if n.kind in ("Function", "Method", "Class", "File") and n.file_path.startswith("shop/")
        ),
        key=lambda n: n.id,
    )
    assert len(targets) >= 8

    def read(path: str) -> str | None:
        f = repo / path
        return f.read_text() if f.is_file() else None

    for t in targets:
        assert _key(select_tests(stored, [t], roots={"": repo})) == _key(select_tests(mem, [t], read_text=read)), t.id
        assert _key(select_tests(stored, [t])) == _key(select_tests(mem, [t])), t.id
        assert dependents(stored, {t.id}, 6) == dependents(mem, {t.id}, 6), t.id
    total = next(t for t in targets if t.qualified == "Cart.total")
    assert "tests/test_client.py::test_checkout" in {h.node_id for h in select_tests(mem, [total], read_text=read)}


def _shop_targets(view: GraphView, graph) -> list[NodeInfo]:
    """Every function, method, class and file of the shop's code, in id order."""
    kinds = ("Function", "Method", "Class", "File")
    nodes = view.infos(n.id for n in graph.iter_nodes()).values()
    return sorted((n for n in nodes if n.kind in kinds and n.file_path.startswith("shop/")), key=lambda n: n.id)


def test_one_selector_answers_every_target_as_select_tests_does(shop_both) -> None:
    """A selector keeps what it read between targets; every answer is still the one-off selection's."""
    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)

    def read(path: str) -> str | None:
        f = repo / path
        return f.read_text() if f.is_file() else None

    for roots, read_text in (({"": repo}, None), (None, read), (None, None)):
        selector = Selector(mem, roots=roots, read_text=read_text)
        for t in targets:
            assert _key(selector.select([t])) == _key(select_tests(mem, [t], roots=roots, read_text=read_text)), (t.id, roots)


def test_one_target_does_not_track_origins_for_the_walk(shop_both, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.advanced import tests_for as tf

    _, view, graph, repo = shop_both
    targets = _shop_targets(view, graph)
    cart = next(target for target in targets if target.kind == "Class" and target.name == "Cart")
    origins = tf._note_origins
    calls = 0

    def counted(*args, **kwargs) -> None:
        nonlocal calls
        calls += 1
        origins(*args, **kwargs)

    monkeypatch.setattr(tf, "_note_origins", counted)
    selector = Selector(view, roots={"": repo})
    hits = selector.select([cart])
    assert hits and {hit.target for hit in hits} == {cart.id}
    assert calls == 0
    assert selector.select(targets)
    assert calls > 0


def test_a_selector_normalizes_each_test_name_once_across_targets(shop_both, monkeypatch) -> None:
    from code_intel.advanced import tests_for

    _, mem, graph, _ = shop_both
    targets = {t.qualified: t for t in _shop_targets(mem, graph) if t.kind == "Function"}
    snake = tests_for._snake
    calls = []

    def counted(name: str) -> str:
        if name == "test_price_of_rounding":
            calls.append(name)
        return snake(name)

    monkeypatch.setattr(tests_for, "_snake", counted)
    selector = Selector(mem)
    selector.select([targets["write_log"]])
    hits = selector.select([targets["price_of"]])
    assert any(h.node.name == "test_price_of_rounding" and h.reason == "name" for h in hits)
    assert len(calls) == 1


def test_a_selector_reads_each_file_once_for_all_its_targets(shop_both) -> None:
    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    reads: list[str] = []

    def read(path: str) -> str | None:
        reads.append(path)
        f = repo / path
        return f.read_text() if f.is_file() else None

    for t in targets:
        select_tests(mem, [t], read_text=read)
    one_off = len(reads)
    reads.clear()
    selector = Selector(mem, read_text=read)
    for t in targets:
        selector.select([t])
    assert sorted(reads) == sorted(set(reads))  # no file twice
    assert 0 < len(reads) < one_off


def test_class_names_kept_from_an_earlier_read_are_what_a_fresh_read_finds(shop_both) -> None:
    """The kept referrers of the classes read first, and the new ones read with them later, are a fresh read's."""
    _, mem, graph, repo = shop_both
    classes = [n for n in _shop_targets(mem, graph) if n.kind == "Class"]
    assert len(classes) >= 2
    kept = _Mentions(mem, Source({"": repo}))
    first = kept.referrers_of(classes[:1])
    assert first  # the first class is named somewhere, so the test can see a lost answer
    later = kept.referrers_of(classes)
    assert sorted(later) == sorted(_Mentions(mem, Source({"": repo})).referrers(classes))
    assert sorted(kept.referrers_of(classes[:1])) == sorted(first)


def test_each_hit_carries_its_tier_in_stable_fields(shop_both) -> None:
    """The fields the PR report and review build on: depth (hops), may, reason, run_id."""
    stored, _, _, repo = shop_both
    total = next(n for n in stored.infos(stored.in_files(["shop/cart.py"], ["Method"])).values() if n.name == "total")
    hits = select_tests(stored, [total], roots={"": repo})
    rows = [h.as_dict() for h in hits]
    assert rows and all({"run_id", "depth", "may", "reason", "score", "via"} <= r.keys() for r in rows)
    assert all(r["reason"] in {"is the test", "calls", "fixture", "fixture call", "imports", "name"} for r in rows)
    assert all((r["depth"] is None) == (r["reason"] == "name") for r in rows)
    assert [h.rank() for h in hits] == sorted(h.rank() for h in hits)
    # every path through an object (may) after every other hit; "direct" = a path with no such hop
    first_may = next(i for i, h in enumerate(hits) if h.may)
    assert all(not h.may for h in hits[:first_may]) and all(h.may for h in hits[first_may:])
    assert any(h.depth is not None and not h.may for h in hits)


def test_a_view_leaves_the_graph_as_it_was(shop_both) -> None:
    """Review pickles its snapshot graphs into a cache that a change here does not invalidate, so a view keeps its
    indexes to itself: the graph pickles to the same bytes after a view is built and a selection is run."""
    import pickle

    _, _, graph, repo = shop_both
    before = pickle.dumps(graph)
    view = MemoryView(graph)
    total = next(n for n in view.infos(view.in_files(["shop/cart.py"], ["Method"])).values() if n.name == "total")
    assert select_tests(view, [total], roots={"": repo})
    assert pickle.dumps(graph) == before


def _reversed(view: GraphView) -> GraphView:
    """``view`` with every read's rows reversed (it forwards each read through ``__getattr__``)."""
    return cast("GraphView", _Reversed(view))


class _Reversed:
    """A view whose every read returns its rows in reverse order: a store is free to return rows in any order."""

    def __init__(self, view) -> None:
        self.view = view

    def __getattr__(self, name):
        read = getattr(self.view, name)

        def reversed_read(*args, **kwargs):
            rows = read(*args, **kwargs)
            if isinstance(rows, dict):
                return dict(reversed(list(rows.items())))
            return list(reversed(rows)) if isinstance(rows, list) else rows

        return reversed_read


def test_a_better_path_found_mid_level_does_not_depend_on_row_order() -> None:
    """``a`` is reached at hop 1 by a weak call (0.5), and again at hop 2 along a full-confidence path through ``b``.
    The test that calls ``a`` is reached in that same level. Its score must not depend on whether the store returns
    the edge into ``b`` before or after the edge into ``a``."""
    from code_intel.constants import EdgeType, NodeKind
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Edge, Node

    g = KnowledgeGraph()
    for nid, name, path, line in (
        ("src/m.py:s:Function", "s", "src/m.py", 1),
        ("src/m.py:a:Function", "a", "src/m.py", 4),
        ("src/m.py:b:Function", "b", "src/m.py", 7),
        ("tests/test_m.py:test_a:Function", "test_a", "tests/test_m.py", 1),
    ):
        g.add_node(
            Node(
                id=nid,
                name=name,
                kind=NodeKind.FUNCTION,
                file_path=path,
                start_line=line,
                end_line=line + 1,
                is_test=path.startswith("tests/"),
            )
        )
    for src, dst, conf in (("a", "s", 0.5), ("b", "s", 1.0), ("a", "b", 1.0), ("test_a", "a", 1.0)):
        sid = f"tests/test_m.py:{src}:Function" if src.startswith("test") else f"src/m.py:{src}:Function"
        g.add_edge(Edge(source_id=sid, target_id=f"src/m.py:{dst}:Function", type=EdgeType.CALLS, confidence=conf))
    view = MemoryView(g)
    seeds = {"src/m.py:s:Function"}
    assert dependents(view, seeds, 6) == dependents(_reversed(view), seeds, 6)
    target = view.infos(seeds)["src/m.py:s:Function"]
    assert _key(select_tests(view, [target])) == _key(select_tests(_reversed(view), [target]))


def test_the_selection_does_not_depend_on_the_order_rows_arrive_in(shop_both) -> None:
    """The store and the graph in memory return rows in different orders; on click's review graph that once changed the
    scores, and so the order, of 149 of 365 selections. Same graph, rows reversed: the same hits, scores and order."""
    _, mem, graph, repo = shop_both
    flipped = _reversed(mem)
    targets = [
        n
        for n in mem.infos(n.id for n in graph.iter_nodes()).values()
        if n.kind in ("Function", "Method", "Class") and n.file_path.startswith("shop/")
    ]
    for t in targets:
        assert _key(select_tests(mem, [t], roots={"": repo})) == _key(select_tests(flipped, [t], roots={"": repo})), t.id
        assert dependents(mem, {t.id}, 6) == dependents(flipped, {t.id}, 6), t.id


def _fixture_calls_before(self, reach, starts, hits) -> None:
    """The selector's fixture-call pass as it was before it read each test body once but for the target it notes: the reference."""
    import re

    from code_intel.advanced import tests_for as tf

    for t in self._tests:
        names = set(tf._PARAM_NAME.findall(self._params.get(t.id) or "")) & self._typed.keys()
        if names and t.start_line:
            body = "\n".join(self.source.lines(t.file_path)[t.start_line - 1 : t.end_line or t.start_line])
            for pname in names:
                for fixture, class_ids in self._typed[pname]:
                    if not tf._in_scope(t, fixture):
                        continue
                    for called in set(re.findall(rf"\b{re.escape(pname)}\s*\.\s*([A-Za-z_]\w*)\s*\(", body)):
                        for cid in class_ids:
                            mid = self._methods.get(cid, {}).get(called)
                            if mid and mid in reach:
                                depth, conf, _, may = reach[mid]
                                score = conf * tf._FIXTURE_FACTOR * tf._HOP_DECAY**depth
                                hits.offer(SelectedTest(t, score, "fixture call", depth + 1, f"{pname}.{called}", may, target=starts[mid]))


def test_reading_each_test_body_once_selects_the_same_tests_for_every_target(shop_both, monkeypatch) -> None:
    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    got = [_key(Selector(mem, roots={"": repo}).select([t])) for t in targets]
    shared = Selector(mem, roots={"": repo})
    assert [_key(shared.select([t])) for t in targets] == got
    monkeypatch.setattr(Selector, "_fixture_calls", _fixture_calls_before)
    before = Selector(mem, roots={"": repo})
    assert [_key(before.select([t])) for t in targets] == got
    assert any(hit[1] == "fixture call" for key in got for hit in key)


def test_the_record_of_a_test_file_is_decoded_once_however_many_of_its_tests_have_a_decorator(tmp_path, monkeypatch) -> None:
    """It holds all that the build noted of the file. And a fixture is no test, whatever its name begins with."""
    from code_intel.advanced import tests_for as tf

    tests = "".join(f"@pytest.mark.slow\ndef test_{n}():\n    total()\n\n\n" for n in range(5))
    files = {
        "shop.py": "def total(): ...\n",
        "tests/test_shop.py": f"import pytest\n\nfrom shop import total\n\n\n{tests}@pytest.fixture\ndef test_data():\n    return total()\n",
    }
    store = GraphStore(tmp_path / "graph.db")
    store.init_db()
    store.bulk_load(build_python_graph(tmp_path / "repo", files))
    decoded = []

    def counted(text: str):
        decoded.append(text)
        return json.loads(text)

    monkeypatch.setattr(tf, "json", SimpleNamespace(loads=counted))
    hits = select_for(store, "total").hits
    assert sorted(hit.node.name for hit in hits) == [f"test_{n}" for n in range(5)]
    assert len([text for text in decoded if "py_imports" in text]) == 1


def test_a_selector_matches_tests_to_fixtures_once_however_many_targets_it_answers(shop_both, monkeypatch) -> None:
    from code_intel.advanced import tests_for as tf

    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    calls = [0]
    real = tf._in_scope

    def spy(test, fixture) -> bool:
        calls[0] += 1
        return real(test, fixture)

    monkeypatch.setattr(tf, "_in_scope", spy)
    selector = Selector(mem, roots={"": repo})
    selector.select([targets[0]])
    once = calls[0]
    for target in targets:
        selector.select([target])
    assert len(targets) > 3 and 0 < once == calls[0]


_NAMES = [
    "test_total",
    "test_cart_total_rounds",
    "test_total_of_empty_cart",
    "test_subtotal",
    "test_totals",
    "test__cart__total",
    "test_cart_total",
    "cart_total",
    "test_add_item_twice",
    "test_item_2_add_item",
    "test_price_of_rounding",
    "test_v2_price_of",
    "test_item_2_add_item_item",
    "test_api-v2_route",
    "test_tot",
]


def test_the_word_index_finds_exactly_the_names_the_word_pattern_matches() -> None:
    from code_intel.advanced import tests_for as tf

    selector = Selector.__new__(Selector)
    selector.__dict__["_normalized_names"] = _NAMES
    leaves = ["total", "Cart.total", "cart_total", "CartTotal", "add_item", "item_2", "price_of", "v2_price", "of_empty_cart"]
    # an internal "__", a word twice in one name, a regex metacharacter, a leaf under 4 characters
    for name in [*leaves, "cart__total", "item", "api-v2", "tot"]:
        leaf = tf._name_leaf(name)
        pattern = tf._name_pattern(name)
        assert (leaf is None) == (pattern is None)
        if pattern is not None and leaf is not None:
            assert selector._named_after(leaf) == [k for k, n in enumerate(_NAMES) if pattern.search(n)], name


def _name_guesses_before(self, targets, hits) -> None:
    """The name pass as it was before the word index but for the target it notes: the reference."""
    from code_intel.advanced import tests_for as tf

    for target in targets:
        pattern = tf._name_pattern(target.qualified if target.kind != "File" else tf._module_stem(target.file_path))
        if pattern is None:
            continue
        for t, name in zip(self._tests, self._normalized_names, strict=True):
            if t.id not in hits.best and pattern.search(name):
                hits.offer(SelectedTest(t, tf._NAME_SCORE, "name", None, target.qualified, target=target.id))


def test_the_word_index_selects_the_same_tests_for_every_target_and_scans_no_name(shop_both, monkeypatch) -> None:
    from code_intel.advanced import tests_for as tf

    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    scans = [0]
    real = tf._name_pattern

    def counted(name: str):
        scans[0] += 1
        return real(name)

    monkeypatch.setattr(tf, "_name_pattern", counted)
    shared = Selector(mem, roots={"": repo})
    got = [_key(shared.select([t])) for t in targets]
    assert scans[0] == 0  # no per-target pattern scanned over every test name
    monkeypatch.setattr(Selector, "_name_guesses", _name_guesses_before)
    before = Selector(mem, roots={"": repo})
    assert [_key(before.select([t])) for t in targets] == got
    assert any(hit[1] == "name" for key in got for hit in key)


def test_a_selector_reads_the_test_side_parameters_once_however_many_targets_it_answers(shop_both, monkeypatch) -> None:
    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    expected = [_key(select_tests(mem, [t], roots={"": repo})) for t in targets]
    reads = [0]
    real = mem.test_side_params

    def counted() -> dict[str, str]:
        reads[0] += 1
        return real()

    monkeypatch.setattr(mem, "test_side_params", counted)
    selector = Selector(mem, roots={"": repo})
    assert [_key(selector.select([t])) for t in targets] == expected
    assert reads[0] == 1 and any(hit[1] == "fixture" for key in expected for hit in key)


def _fixture_users_before(view, fixtures):
    """``_fixture_users`` as it was before the test-side parameters were read once but for the target it notes: the reference."""
    from code_intel.advanced import tests_for as tf

    if not fixtures:
        return []
    names = {f.name for f, _, _, _ in fixtures.values()}
    params = {nid: ps for nid, text in view.test_side_params().items() if (ps := set(tf._PARAM_NAME.findall(text or ""))) & names}
    infos = view.infos(params)
    out = []
    for fixture, score, depth, may in fixtures.values():
        scope = os.path.dirname(fixture.file_path)
        same_file_only = os.path.basename(fixture.file_path) != "conftest.py"
        for nid, ps in params.items():
            info = infos.get(nid)
            if info is None or fixture.name not in ps or info.id == fixture.id:
                continue
            in_scope = (info.file_path == fixture.file_path) if same_file_only else (not scope or info.file_path.startswith(scope + "/"))
            if in_scope:
                out.append((info, fixture, score, depth, may))
    return out


def test_reading_the_test_side_parameters_once_selects_what_the_former_pass_selected(shop_both, monkeypatch) -> None:
    from code_intel.advanced import tests_for as tf

    _, mem, graph, repo = shop_both
    targets = _shop_targets(mem, graph)
    shared = Selector(mem, roots={"": repo})
    got = [_key(shared.select([t])) for t in targets]
    monkeypatch.setattr(tf, "_fixture_users", lambda view, fixtures, _side=None: _fixture_users_before(view, fixtures))
    before = Selector(mem, roots={"": repo})
    assert [_key(before.select([t])) for t in targets] == got
    assert any(hit[1] == "fixture" for key in got for hit in key)


def test_a_test_behind_the_last_of_many_thousands_is_found():
    """20,001 functions call the target, and only the last of them is tested."""
    graph = KnowledgeGraph()
    target = Node("shop.py:tax:Function", "tax", NodeKind.FUNCTION, "shop.py", start_line=1)
    callers = [Node(f"shop.py:use{n:05d}:Function", f"use{n:05d}", NodeKind.FUNCTION, "shop.py", start_line=n + 2) for n in range(20_001)]
    test = Node("tests/test_shop.py:test_it:Function", "test_it", NodeKind.FUNCTION, "tests/test_shop.py", start_line=1, is_test=True)
    for node in [target, *callers, test]:
        graph.add_node(node)
    for caller in callers:
        graph.add_edge(Edge(caller.id, target.id, EdgeType.CALLS, 1.0))
    graph.add_edge(Edge(test.id, callers[-1].id, EdgeType.CALLS, 1.0))
    view = MemoryView(graph)
    found = Selector(view).select([view.infos([target.id])[target.id]])
    assert [hit.node.id for hit in found] == [test.id]


def test_a_review_of_several_changed_symbols_reads_each_link_once(git_repo, monkeypatch) -> None:
    """Four changed prices with the same callers: each was searched back from on its own, through the same links. A later commit is a graph of
    its own, and what it adds is seen."""
    prices = [f"price{n}" for n in range(4)]
    shop = "".join(f"def {name}():\n    return {{}}\n\n\n" for name in prices)
    shop += f"def total():\n    return {' + '.join(f'{name}()' for name in prices)}\n\n\ndef bill():\n    return total()\n"
    repo = git_repo("shop")
    repo.write("shop.py", shop.format(*range(4)))
    repo.write("tests/test_shop.py", "from shop import bill\n\n\ndef test_bill():\n    assert bill()\n")
    repo.commit("the shop")
    repo.write("shop.py", shop.format(*range(1, 5)))
    changed = repo.commit("each price is new")
    read = Counter[int]()
    places = graphview.places_at
    monkeypatch.setattr(graphview, "places_at", lambda sure, link: (read.update([id(link)]), places(sure, link))[1])
    with SnapshotBuilder(repo.path) as sides:
        index = Index.of(sides.at(changed))
        assert [index.tests_reaching(f"shop.py:{name}:Function") for name in prices] == [["tests/test_shop.py::test_bill"]] * 4
        assert len(read) >= 6 and set(read.values()) == {1}
        repo.write("tests/test_total.py", "from shop import total\n\n\ndef test_total():\n    assert total()\n")
        later = Index.of(sides.at(repo.commit("a test of the total")))
        assert later.tests_reaching("shop.py:price0:Function") == ["tests/test_total.py::test_total", "tests/test_shop.py::test_bill"]


def test_mention_groups_scan_the_words_of_a_file_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = KnowledgeGraph()
    path = "client.ts"
    file = Node(f"{path}:{path}:File", path, NodeKind.FILE, path)
    caller = Node(f"{path}:update:Function", "update", NodeKind.FUNCTION, path, start_line=1, end_line=8)
    graph.add_node(file)
    graph.add_node(caller)
    classes = [Node(f"{name}.ts:{name}:Class", name, NodeKind.CLASS, f"{name}.ts") for name in ("Counter", "Café", "$Counter")]
    for cls in classes:
        graph.add_node(cls)
        graph.add_edge(Edge(file.id, cls.id, EdgeType.IMPORTS))
    text = "\nfunction update() {\n  // Café\n  from Counter\n  const value = $Counter;\n  Café(); Café();\n}"
    source = Source(read_text=lambda requested: text if requested == path else None)
    scans: Counter[str] = Counter()
    lines = source.lines

    def counted(requested: str) -> list[str]:
        scans[requested] += 1
        return lines(requested)

    monkeypatch.setattr(source, "lines", counted)
    view = MemoryView(graph)
    counter, cafe, dollar = view.infos(cls.id for cls in classes).values()
    mentions = _Mentions(view, source)
    assert mentions.referrers_of([counter]) == [(caller.id, counter.id)]
    assert mentions.referrers_of([cafe]) == [(caller.id, cafe.id)]
    assert scans[path] == 1
    assert set(mentions._words[path]) == {"Counter", "Café"}
    # The longer signed name consumes the shorter ordinary name when both are in the same group.
    assert _Mentions(view, source).referrers([counter, dollar]) == [(caller.id, dollar.id)]


def test_memory_view_constructs_each_node_info_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = KnowledgeGraph()
    root = Node("shop.py:shop.py:File", "shop.py", NodeKind.FILE, "shop.py")
    graph.add_node(root)
    constructed: Counter[str] = Counter()

    def counted(**fields) -> NodeInfo:
        constructed[fields["id"]] += 1
        return NodeInfo(**fields)

    monkeypatch.setattr(graphview, "NodeInfo", counted)
    view = MemoryView(graph)
    saved = view.infos([root.id])
    expected = saved.pop(root.id)
    assert view.infos([root.id, "missing", root.id]) == {root.id: expected}
    assert constructed == {root.id: 1}


def test_links_that_are_kept_are_given_as_they_were_found(shop_both) -> None:
    """With the kinds of who calls, in the order of the first answer, and whatever was done to that one."""
    _, view, graph, _ = shop_both
    ids, types = [n.id for n in graph.iter_nodes()], ("CALLS", "IMPORTS", "EXTENDS", "DEFINES")
    kinds: dict[str, str] = {}
    first = view.reverse_edges(ids, types, kinds)
    as_found = list(first)
    first.clear()
    again: dict[str, str] = {}
    assert view.reverse_edges(ids, types, again) == as_found and again == kinds
    assert {info.type for _, _, info in as_found} >= {"CALLS", "override", "nested", "constructs"}
