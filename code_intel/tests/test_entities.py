"""Entity linking: the names an issue or question mentions, linked to the definitions they name."""

from __future__ import annotations

import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.entities import (
    EntityLinker,
    is_natural_language,
    mentioned_names,
    mentioned_paths,
    traceback_frames,
    without_frames,
)
from search.symbols import SymbolIndex


def test_names_are_identifier_shaped_and_in_order_of_mention():
    text = (
        "OrderService.place() fails when the cart is empty. In `shop.orders.find_order` the lookup skips it.\n"
        "See shop/checkout.py; cart_total and is_dark_mode( too. Use `qty=2`. The Cart class. Then None.\n"
        "Django 3.0 is fine."
    )
    assert mentioned_names(text) == ["OrderService.place", "shop.orders.find_order", "cart_total", "is_dark_mode"]
    assert mentioned_paths(text) == ["shop/checkout.py"]


def test_plain_words_and_single_capitals_are_not_names():
    assert mentioned_names("The order is placed when the customer pays. Django and Python.") == []


def test_camel_case_and_sentence_final_names():
    assert mentioned_names("Raised by OrderService. Also apply_discount.") == ["OrderService", "apply_discount"]


@pytest.fixture()
def linker(tmp_path):
    _, index_dir, _ = build_shop_repo(tmp_path)
    return EntityLinker(SymbolIndex.load(index_dir / "symbols.json"))


def test_links_methods_dotted_paths_and_files(linker):
    text = "OrderService.place() fails. In `shop.orders.find_order` too; see shop/checkout.py and cart_total."
    assert linker.link(text) == [
        linker._files["shop/checkout.py"],
        "shop/orders.py:OrderService.place:Method",
        "shop/orders.py:find_order:Function",
        "shop/checkout.py:cart_total:Function",
    ]


def test_a_module_path_with_no_matching_definition_links_its_file(linker):
    assert linker.link("Importing shop.flags.FEATURE_THAT_IS_GONE breaks the build") == [linker._files["shop/flags.py"]]


def test_test_definitions_and_generic_names_are_not_linked(tmp_path):
    many = {f"shop/m{i}.py": "def handle_item(x):\n    return x\n" for i in range(5)}
    _, index_dir, _ = build_shop_repo(tmp_path, extra_files=many)
    linker = EntityLinker(SymbolIndex.load(index_dir / "symbols.json"))
    assert linker.link("handle_item is slow and test_checkout_places_order fails") == []  # 5 definitions; a test
    assert len(EntityLinker(linker.symbols, max_definitions=5).link("handle_item is slow")) == 5


def test_allowed_and_cap(linker):
    text = "cart_total, is_dark_mode, find_order"
    assert linker.link(text, allowed={"shop/orders.py:find_order:Function"}) == ["shop/orders.py:find_order:Function"]
    assert len(EntityLinker(linker.symbols, max_linked=2).link(text)) == 2


def test_natural_language_means_several_words():
    assert is_natural_language("why does checkout fail")
    assert not is_natural_language("OrderService.place")


# -- in the engine ---------------------------------------------------------------------------------------------

from search.engine import load_search_engine  # noqa: E402

ISSUE = (
    "Cancelling an order twice raises an error. When a customer cancels the same order a second time the service "
    "should ignore the request, but OrderService raises instead and the checkout page shows a server error to the "
    "customer who placed the order."
)


@pytest.fixture()
def engine(tmp_path):
    root, index_dir, _ = build_shop_repo(tmp_path)
    return load_search_engine(index_dir, root)


def test_an_issue_length_query_ranks_on_body_records_and_lists_tests_last(engine):
    results = engine.search(ISSUE, top_k=20)
    assert all("meta" not in r.sources for r in results)  # the metadata list is left out at this length
    tests = [i for i, r in enumerate(results) if engine.symbols.get(r.node_id).is_test]
    code = [i for i, r in enumerate(results) if not engine.symbols.get(r.node_id).is_test]
    assert code and (not tests or min(tests) > max(code))


def test_a_named_class_brings_its_methods(engine):
    results = engine.search(ISSUE, top_k=20)
    ids = [r.node_id for r in results]
    cancel = ids.index("shop/orders.py:OrderService.cancel:Method")
    assert "members" in results[cancel].sources and cancel < 5
    assert "entity" in results[ids.index("shop/orders.py:OrderService:Class")].sources


def test_a_short_question_naming_a_function_links_it(engine):
    results = engine.search("why does find_order miss orders", top_k=5)
    assert results[0].node_id == "shop/orders.py:find_order:Function" and "entity" in results[0].sources


def test_entity_linking_off_restores_the_old_ranking(engine):
    engine.entity_mode, engine.expand_members = "off", False
    results = engine.search("why does find_order miss orders", top_k=5)
    assert all("entity" not in r.sources and "members" not in r.sources for r in results)


def test_neighbours_round_trip_and_expand_a_named_function(tmp_path):
    from search.neighbours import NEIGHBOURS_FILE, load_neighbours

    root, index_dir, graph = build_shop_repo(tmp_path)
    symbols = SymbolIndex.load(index_dir / "symbols.json")
    near = load_neighbours(index_dir / NEIGHBOURS_FILE, list(symbols.entries))
    assert near is not None
    assert "shop/checkout.py:checkout:Function" in near("shop/cart.py:apply_discount:Function")  # its caller
    assert load_neighbours(index_dir / NEIGHBOURS_FILE, list(symbols.entries)[:-1]) is None  # another symbol list
    engine = load_search_engine(index_dir, root)
    results = engine.search("the discount in apply_discount is applied twice at checkout", top_k=10)
    caller = next(r for r in results if r.node_id == "shop/checkout.py:checkout:Function")
    assert "neighbours" in caller.sources


def test_a_pasted_code_line_is_answered_by_the_literal_list_alone(engine):
    results = engine.search('raise ValueError("quantity must be a positive number of units")', top_k=5)
    assert results[0].node_id == "shop/cart.py:Cart.add_item:Method"
    assert all(not {"entity", "members", "neighbours"} & set(r.sources) for r in results)


def test_a_module_path_links_its_file_and_case_must_match(tmp_path):
    extra = {"shop/settings.py": '"""Shop settings."""\n\nCART = "cart"\n\n\ndef load_settings():\n    return {}\n'}
    root, index_dir, _ = build_shop_repo(tmp_path, extra)
    linker = EntityLinker(SymbolIndex.load(index_dir / "symbols.json"))
    cart_file = linker._files["shop/cart.py"]
    # the whole dotted path is a module, also with a sentence-initial capital
    assert linker.link("See shop.cart for the details of totals") == [cart_file]
    assert linker.link("Shop.cart rounds the total down") == [cart_file]
    # a lower-case word is not the CART constant: exact pinning is case-insensitive, linking is not
    assert "shop/settings.py:CART:Constant" not in linker.link("the code in settings.cart is not used at all")
    assert linker.link("we call load_settings twice on startup") == ["shop/settings.py:load_settings:Function"]


_TRACEBACK = """Placing an order from the command line crashes:
Traceback (most recent call last):
  File "/srv/venv/lib/python3.12/site-packages/shop/checkout.py", line 3, in checkout
    total = cart_total(cart)
  File "/srv/venv/lib/python3.12/site-packages/shop/orders.py", line 10, in place
    raise ValueError("cannot place an order for an empty cart")
  File "/usr/lib/python3.12/json/__init__.py", line 231, in dumps
    return _default_encoder.encode(obj)
ValueError: cannot place an order for an empty cart
"""


def test_traceback_frames_are_innermost_first():
    frames = traceback_frames(_TRACEBACK + "\nshop/cart.py:7: in add\n")
    assert [name for _, _, name in frames] == ["add", "dumps", "place", "checkout"]
    assert "cart_total" not in without_frames(_TRACEBACK)  # the frame's source line goes with it


def test_a_traceback_links_its_frames_exactly_and_innermost_first(tmp_path):
    root, index_dir, _ = build_shop_repo(tmp_path)
    linker = EntityLinker(SymbolIndex.load(index_dir / "symbols.json"))
    linked = linker.link(_TRACEBACK)
    # place is a generic name with no link of its own; the frame's file makes it one method. json is not in the repo.
    assert linked[:2] == ["shop/orders.py:OrderService.place:Method", "shop/checkout.py:checkout:Function"]
    assert "shop/orders.py:OrderService.place:Method" not in linker.link(_TRACEBACK, traceback=False)


def test_key_terms_rank_the_body_on_the_rarest_words_of_a_long_query(tmp_path):
    from search.tokenizer import tokenize

    root, index_dir, _ = build_shop_repo(tmp_path)
    engine = load_search_engine(index_dir, root)
    assert engine.body is not None
    assert engine.body.document_frequency("zzzunseen") == 0
    query = "when the cart is involved the whole thing goes wrong for every user of the shop and nothing in the logs says why"
    assert not any("key_terms" in r.sources for r in engine.search(query, top_k=50))
    indexed = [t for t in dict.fromkeys(tokenize(query)) if engine.body.document_frequency(t) > 0]
    rarest = min(indexed, key=engine.body.document_frequency)  # ties: the first mentioned
    engine.key_terms = 1
    results = engine.search(query, top_k=50)
    listed = {d for d, _ in engine.body.search_tokens([rarest], top_k=100)}
    assert listed
    assert {r.node_id for r in results if "key_terms" in r.sources} == listed & {r.node_id for r in results}
