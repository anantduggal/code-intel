"""Per-file symbol invalidation, and the table of a stored graph."""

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


def test_no_global_scan_even_after_merge():
    table = SymbolTable()
    first = SymbolTable()
    first.add(symbol("orders.py", "orders:total"))
    table.merge(first)
    second = SymbolTable()
    second.add(symbol("cart.py", "cart:total"))
    table.merge(second)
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
    assert table.get("cart:total") is original
    assert table.get_by_name("total") == [original]
    assert table.remove_for_files({"cart.py"}) == 1
    assert table.get_by_name("total") == []


def test_shadowed_file_can_be_removed_first():
    table = SymbolTable()
    original = symbol("cart.py", "cart:total")
    table.add(original)
    current = symbol("cart/__init__.py", "cart:total")
    table.add(current)
    assert table.remove_for_files({"cart.py"}) == 0
    assert table.get("cart:total") is current
    assert table.get_by_name("total") == [current]


def test_the_package_has_the_name_whichever_is_read_last():
    table = SymbolTable()
    package = symbol("cart/__init__.py", "cart:total")
    table.add(package)
    table.add(symbol("cart.py", "cart:total"))
    assert table.get("cart:total") is package


def test_the_table_of_a_graph_is_the_one_that_reading_its_files_makes() -> None:
    """In a file the last definition of a name has it, wherever the graph holds it; symbols without a qualified name and fields stay out."""
    first, last = symbol("cart.py", "cart:total"), symbol("cart.py", "cart:total")
    first.id, first.start_line, last.id, last.start_line = "b", 3, "a", 9
    package = symbol("cart/__init__.py", "cart:price")
    nameless = Node("cart.py:cart.py:File", "cart.py", NodeKind.FILE, "cart.py")
    held = Node("c", "total", NodeKind.FIELD, "cart.py", start_line=12, qualified_name="cart:total")  # a build registers no field
    table = SymbolTable.of([package, last, nameless, held, first, symbol("cart.py", "cart:price")])
    assert table.get("cart:total") is last and table.get("cart:price") is package and len(table) == 2
    assert table.get_by_name("total") == [first, last]


def test_every_overload_goes_with_its_file() -> None:
    table = SymbolTable()
    first = symbol("cart.py", "cart:total")
    second = symbol("cart.py", "cart:total")
    table.add(first)
    table.add(second)
    assert table.remove_for_files({"cart.py"}) == 1
    assert table.get_by_name("total") == []
