"""``code-intel docs``: extractive module pages built from the graph, checked against the fixture's source."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.synthesis.module_docs import DocsOptions, generate_docs, is_test_path
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.symbol_table import SymbolTable

_EVAL_DIR = Path(__file__).resolve().parents[2] / "eval"

SHOP = {
    "shop/__init__.py": '"""Shop: carts, orders and checkout."""\n',
    "shop/cart.py": '''"""Shopping cart."""


class Cart:
    """Items a customer intends to buy."""

    def __init__(self):
        self.items = []

    def add(self, item):
        """Put an item in the cart."""
        self.items.append(item)
''',
    "shop/checkout.py": '''"""Turn a cart into a paid order."""
from shop.cart import Cart


def compute_total(cart):
    """Sum the prices of the items."""
    return sum(i["price"] for i in cart.items)


def checkout(cart):
    """Charge the customer for the cart."""
    total = compute_total(cart)
    return {"total": total}


def new_cart():
    """An empty cart."""
    return Cart()


def unused_helper():
    return 1
''',
    "shop/orders.py": '''"""Order services."""


class BaseService:
    """Runs a handler."""

    def run(self):
        return self.handle()

    def handle(self):
        return None


class OrderService(BaseService):
    """Places orders."""

    def handle(self):
        return "placed"
''',
    "payments/gateway.py": '''"""Card payments."""
from shop.checkout import compute_total


def charge(cart):
    """Charge the cart's total to a card."""
    return compute_total(cart)
''',
    "tests/test_checkout.py": '''from shop.checkout import checkout
from shop.orders import BaseService


def test_checkout():
    assert checkout(type("C", (), {"items": []})())["total"] == 0


def test_service():
    BaseService().run()
''',
}


def _commit(root: Path) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Dana Shop", "GIT_AUTHOR_EMAIL": "dana@example.com",
           "GIT_COMMITTER_NAME": "Dana Shop", "GIT_COMMITTER_EMAIL": "dana@example.com",
           "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00", "GIT_COMMITTER_DATE": "2026-01-02T03:04:05+00:00"}
    subprocess.run(["git", "commit", "-q", "-m", "add the shop"], cwd=root, check=True, env=env)


@pytest.fixture
def shop(tmp_path: Path) -> tuple[Path, KnowledgeGraph]:
    root = tmp_path / "shop-repo"
    graph = build_python_graph(root, SHOP)
    _commit(root)
    return root, graph


def _facts_module():
    if str(_EVAL_DIR) not in sys.path:
        sys.path.insert(0, str(_EVAL_DIR))
    spec = importlib.util.spec_from_file_location("docs_facts", _EVAL_DIR / "docs_facts.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pages_index_and_manifest(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out)
    pages = {p.page for p in result.pages}
    assert pages == {"index.md", "modules/shop.md", "modules/payments.md"}  # tests/ has no page by default
    assert (out / "docs.json").is_file()
    manifest = json.loads((out / "docs.json").read_text())
    assert manifest["generator"] == "code-intel docs" and manifest["commit"]
    index = (out / "index.md").read_text()
    assert "[shop](modules/shop.md)" in index and "[payments](modules/payments.md)" in index
    assert "## Module map" in index and "```mermaid" in index


def test_module_page_content(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    page = (out / "modules/shop.md").read_text()
    assert "> Shop: carts, orders and checkout." in page  # the package docstring is the purpose
    assert "— module docstring, `shop/__init__.py`" in page
    assert "| `checkout.py` |" in page and "Turn a cart into a paid order." in page
    assert "`compute_total` | `shop/checkout.py:5`" in page  # most-called, cited at its def line
    assert "## Call map" in page and "```mermaid" in page and '["checkout()"]' in page
    assert "**Called from:** `tests` (2), [payments](payments.md) (1)" in page
    assert "`unused_helper` (`shop/checkout.py:21`)" in page  # dead code, with path:line
    assert "`tests/test_checkout.py`" in page  # the test file that calls into the module
    assert "Dana Shop (1 commits, last 2026-01-02)" in page
    assert "add the shop" in page
    payments = (out / "modules/payments.md").read_text()
    assert "**Calls into:** [shop](shop.md) (1)" in payments
    assert "- `charge` (`payments/gateway.py:5`)" in payments  # no test reaches it


def test_test_reach_follows_calls_classes_and_overrides(shop, tmp_path):
    from code_intel.synthesis.module_docs import _Index, _Sources

    root, graph = shop
    idx = _Index(graph, _Sources(root, None))
    reached = {graph.get_node(n).name for n in idx.reached_by_tests if graph.get_node(n)}
    assert {"checkout", "compute_total"} <= reached  # resolved calls
    assert "run" in reached and "handle" in reached  # methods of a class the test builds
    override = "shop/orders.py:OrderService.handle:Method"
    assert override in idx.reached_by_tests  # BaseService.handle reached -> the override is too
    assert "charge" not in reached and "new_cart" not in reached


def test_every_cited_line_matches_the_source(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out)
    facts = _facts_module()
    src = facts.Checkout(root)
    syms = [f for p in result.pages for f in p.facts if f["t"] == "sym"]
    assert syms
    for f in syms:
        ok, why = facts.check_sym(f, src)
        assert ok, (f, why)
    docs = [f for p in result.pages for f in p.facts if f["t"] == "doc"]
    assert docs and all(facts.check_doc(f, src)[0] for f in docs)


def test_output_is_deterministic_and_stale_pages_are_removed(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    first = {p: (out / p).read_bytes() for p in ("index.md", "modules/shop.md", "docs.json")}
    generate_docs(graph, root, out)
    assert first == {p: (out / p).read_bytes() for p in first}
    (out / "notes.md").write_text("mine")  # not ours: never touched
    result = generate_docs(graph, root, out, DocsOptions(only=("shop",)))
    assert result.removed == ["modules/payments.md"]
    assert not (out / "modules/payments.md").exists() and (out / "notes.md").read_text() == "mine"


def test_include_tests_and_no_git(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out, DocsOptions(include_tests=True, git=False))
    assert "modules/tests.md" in {p.page for p in result.pages}
    assert "Owners and recent changes" not in (out / "modules/shop.md").read_text()


def test_is_test_path():
    assert is_test_path("tests/test_x.py") and is_test_path("pkg/test_x.py") and is_test_path("a/b_test.go")
    assert is_test_path("web/src/app.spec.ts") and is_test_path("web/__tests__/x.js")
    assert not is_test_path("django/test/client.py")  # a library's test utilities are source


def test_cli_docs_json_and_missing_graph(shop, tmp_path):
    root, graph = shop
    db = root / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True)
    KnowledgeGraph.serialize(graph, SymbolTable(), db.parent / "graph.pickle")
    out = tmp_path / "cli-docs"
    res = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", str(out), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert [p["page"] for p in data["pages"]][:1] == ["index.md"]
    assert (out / "modules" / "shop.md").is_file()

    missing = CliRunner().invoke(cli, ["docs", "--repo", str(tmp_path / "nowhere")])
    assert missing.exit_code == 1
    assert "Build it first: code-intel build" in missing.output
