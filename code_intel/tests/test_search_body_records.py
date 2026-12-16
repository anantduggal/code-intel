"""Body records: a second BM25 index over graph header + metadata + source, fused with the metadata index."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.build import BODY_INDEX_FILE
from search.engine import load_search_engine
from search.text_repr import BODY_MAX_CHARS, generate_body_representations, resolve_source_path


@pytest.fixture()
def shop(tmp_path):
    return build_shop_repo(tmp_path)


def test_build_writes_the_body_index(shop):
    _, index_dir, _ = shop
    assert (index_dir / BODY_INDEX_FILE).exists()


def test_body_record_has_header_metadata_and_source(shop):
    repo, _, graph = shop
    records = generate_body_representations(graph, {"": repo})
    rec = records["shop/checkout.py:checkout:Function"]
    header, *rest = rec.split("\n")
    assert header.startswith("file shop/checkout.py")
    assert "def checkout(cart, customer_id, code)" in header
    assert "calls " in header and "place" in header
    assert "called by test_checkout_places_order" in header
    assert 'order["total"] = apply_discount(cart_total(cart), code)' in rec


def test_method_header_names_its_class(shop):
    repo, _, graph = shop
    rec = generate_body_representations(graph, {"": repo})["shop/orders.py:OrderService.place:Method"]
    assert "class OrderService" in rec.split("\n")[0]


def test_class_record_skips_its_method_bodies(shop):
    repo, _, graph = shop
    rec = generate_body_representations(graph, {"": repo})["shop/cart.py:Cart:Class"]
    assert "class Cart:" in rec
    assert "positive number of units" not in rec  # that line belongs to Cart.add_item's record


def test_nodes_without_a_body_keep_their_metadata_text(shop):
    repo, _, graph = shop
    rec = generate_body_representations(graph, {"": repo})["shop/flags.py:DARK_MODE_FLAG:Constant"]
    assert rec.startswith("DARK_MODE_FLAG shop/flags.py")


def test_body_is_capped(tmp_path):
    big = "def huge():\n" + "".join(f"    x_{i} = {i}\n" for i in range(2000))
    repo, _, graph = build_shop_repo(tmp_path, extra_files={"shop/huge.py": big})
    rec = generate_body_representations(graph, {"": repo})["shop/huge.py:huge:Function"]
    header_and_meta = rec.index("def huge():")
    assert len(rec) - header_and_meta <= BODY_MAX_CHARS


def test_missing_source_file_gives_an_empty_body(shop):
    repo, _, graph = shop
    (repo / "shop/cart.py").unlink()
    rec = generate_body_representations(graph, {"": repo})["shop/cart.py:apply_discount:Function"]
    assert "WELCOME10" not in rec


def test_source_path_uses_the_longest_prefix(tmp_path):
    roots = {"": tmp_path / "be", "frontend/": tmp_path / "fe"}
    assert resolve_source_path("frontend/src/cart.tsx", roots) == tmp_path / "fe" / "src/cart.tsx"
    assert resolve_source_path("shop/cart.py", roots) == tmp_path / "be" / "shop/cart.py"
    assert resolve_source_path("x.py", {"frontend/": Path("/fe")}) is None


def test_words_only_in_the_body_find_the_symbol(shop):
    repo, index_dir, _ = shop
    results = load_search_engine(index_dir, repo).search("positive number", top_k=3)
    assert results[0].node_id == "shop/cart.py:Cart.add_item:Method"
    assert "body" in results[0].sources and "meta" not in results[0].sources


def test_exact_name_still_wins_with_bodies_mentioning_it(shop):
    repo, index_dir, _ = shop
    assert load_search_engine(index_dir, repo).search("cart_total")[0].node_id == "shop/checkout.py:cart_total:Function"
