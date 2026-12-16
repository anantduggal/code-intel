"""Per-file symbol invalidation, including tables persisted by older builds."""

import pickle

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.symbol_table import SymbolTable


def symbol(path: str, qualified: str) -> Node:
    name = qualified.rsplit(":", 1)[-1]
    return Node(f"{path}:{name}:Function", name, NodeKind.FUNCTION, path, qualified_name=qualified)


class NoScan(dict):
    def items(self):
        raise AssertionError("visited all definitions")

    def __iter__(self):
        raise AssertionError("visited all keys")

    def values(self):
        raise AssertionError("visited all values")


def test_no_global_scan_even_after_merge_and_pickle():
    table = SymbolTable()
    first = SymbolTable()
    first.add(symbol("orders.py", "orders:total"))
    table.merge(first)
    second = SymbolTable()
    second.add(symbol("cart.py", "cart:total"))
    table.merge(second)
    table = pickle.loads(pickle.dumps(table))
    table._symbols = NoScan(table._symbols)
    assert table.remove_for_files({"cart.py", "gone.py"}) == 1
    assert table.remove_for_files({"cart.py"}) == 0
    assert table.get_by_name("total") == [table.get("orders:total")]
    assert table.get("cart:total") is None


def test_repeated_definitions_and_colliding_qualified_names():
    table = SymbolTable()
    original = symbol("cart.py", "cart:total")
    replacement = symbol("cart/__init__.py", "cart:total")
    table.add(original)
    table.add(replacement)
    table.add(replacement)
    assert table.remove_for_files({replacement.file_path}) == 1
    assert table.get("cart:total") is None
    assert table.get_by_name("total") == [original]
    assert table.remove_for_files({"cart.py"}) == 0
    assert table.get_by_name("total") == [original]


def test_shadowed_file_can_be_removed_first():
    table = SymbolTable()
    original = symbol("cart.py", "cart:total")
    table.add(original)
    current = symbol("cart/__init__.py", "cart:total")
    table.add(current)
    assert table.remove_for_files({"cart.py"}) == 0
    assert table.get("cart:total") is current
    assert table.get_by_name("total") == [original, current]


def test_legacy_pickle_builds_index_once():
    table = SymbolTable()
    table.add(symbol("cart.py", "cart:price"))
    del table._by_file
    table = pickle.loads(pickle.dumps(table))
    table.add(symbol("orders.py", "orders:price"))
    table._symbols = NoScan(table._symbols)
    assert table.remove_for_files({"cart.py"}) == 1
    assert table.get_by_name("price") == [table.get("orders:price")]


def test_equal_overloads_are_distinguished_by_identity() -> None:
    table = SymbolTable()
    first = symbol("cart.py", "cart:total")
    second = symbol("cart.py", "cart:total")
    table.add(first)
    table.add(second)
    assert table.remove_for_files({"cart.py"}) == 1
    remaining = table.get_by_name("total")
    assert len(remaining) == 1 and remaining[0] is first
