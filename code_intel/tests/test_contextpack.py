"""The first-turn caller map, exercised through the public CLI and an on-disk graph."""

from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from code_intel.advanced.budget import estimate_tokens
from code_intel.cli import cli
from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("pack")
    files = {
        "shop.py": (
            "def price(): return 1\n"
            "def tax(): return price()\n"
            "def fees(): return price() + price()\n"
            "def total(): return tax() + fees()\n"
            "def order(): return total()\n"
            "class Cart:\n"
            "    def add(self): return order()\n"
            "def cycle(): return loop()\n"
            "def loop(): return cycle()\n"
            "def sale(): return 2\n"
        ),
        "other.py": "def sale(): return 3\n",
        "tests/test_shop.py": "from shop import price\ndef test_price(): assert price()\n",
        "orders.py": "def create(): return 0\n" + "".join(f"def submit_{n}(): return create()\n" for n in range(60)),
    }
    graph = build_python_graph(root / "repo", files)
    db = root / "graph.db"
    with KuzuAdapter(db) as adapter:
        adapter.init_db()
        adapter.bulk_load(graph)
    return db


def invoke(database: Path, *args: str) -> Result:
    """Run the registered command against the shared fixture."""
    return CliRunner().invoke(cli, ["pack", *args, "--db", str(database), "--repo", str(database.parent)], catch_exceptions=False)


def test_one_witness_per_caller_even_with_diamonds_and_duplicate_calls(database: Path):
    result = invoke(database, "shop.py:price")
    assert result.exit_code == 0, result.output
    assert "#1 shop.py:tax def=2 calls #0 at 2" in result.output
    assert "#2 shop.py:fees def=3 calls #0 at 3" in result.output
    assert "#3 shop.py:total def=4 calls #1 at 4" in result.output
    assert "#4" not in result.output
    assert "test_price" not in result.output
    assert result.output == invoke(database, "price").output


def test_depth_one_excludes_transitive_calls(database: Path):
    assert "shop.py:total" not in invoke(database, "price", "--depth", "1").output


def test_method_names_are_qualified(database: Path):
    assert "shop.py:Cart.add" in invoke(database, "order").output


def test_cycle_never_lists_seed_as_its_own_caller(database: Path):
    result = invoke(database, "cycle", "--depth", "4")
    assert result.output.count("shop.py:cycle") == 1
    assert "shop.py:loop" in result.output


def test_overflow_exposes_the_gap_and_preserves_whole_rows(database: Path):
    result = invoke(database, "create", "--budget", "200")
    assert estimate_tokens(result.output) <= 200
    assert "Truncated at hop 1" in result.output
    assert "grep for missing callers" in result.output
    count = result.output.count("calls #0")
    assert 0 < count < 60
    assert f"{60 - count} more" in result.output


def test_no_edges_warns_against_a_negative_claim(database: Path):
    assert "does not establish" in invoke(database, "Cart.add").output


@pytest.mark.parametrize("symbol", ["sale", "Other.add", "Cart", "missing"])
def test_ambiguous_nearest_class_and_missing_seeds_fail_closed(database: Path, symbol: str):
    result = invoke(database, symbol)
    assert result.exit_code == 2
    assert "#0 " not in result.output


def test_oracle_scores_only_visible_rows(database: Path):
    from eval.contextpack.benchmark import compare

    question = "If `create` (defined in `orders.py`) changed, which functions call it within two levels?"
    with KuzuAdapter(database) as adapter:
        adapter.init_db(read_only=True)
        record = compare(adapter, question, ["orders.py:submit_59"], 60)
    assert record["impact"]["tp"] == 1
    assert record["pack"]["tp"] == 0
    assert "Truncated" in record["text"]
