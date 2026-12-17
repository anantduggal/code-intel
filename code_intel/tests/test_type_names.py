"""A base class and an annotation name the node call tracing resolves the same text to (pipeline.type_names).

``class Basket(stock.Cart)`` after ``import stock`` extends the class ``stock`` re-exports, not an ExternalModule named
``stock``; a dotted name on an outside module is that module; a first-party name that is no class gets no edge. A
base read through a re-export follows the re-export's move in an incremental build too.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.symbol_table import SymbolTable
from pipeline.type_analyzer import analyze_types

STOCK = {
    "stock/__init__.py": "from stock.core import Cart\n",
    "stock/core.py": "class Cart:\n    pass\n",
    "stock/other.py": "class Cart:\n    pass\n",
}
BASKET = "class Basket({base}):\n    pass\n"


def _targets(graph: KnowledgeGraph, source: str, edge_type: EdgeType) -> set[str]:
    return {e.target_id for e in graph.get_edges(edge_type=edge_type, source_id=source)}


def _bases(tmp_path: Path, shop: str) -> set[str]:
    graph = build_python_graph(tmp_path, {**STOCK, "shop.py": shop}, dead_code=False)
    return _targets(graph, "shop.py:Basket:Class", EdgeType.EXTENDS)


def test_a_dotted_base_on_a_first_party_package_is_the_class_it_re_exports(tmp_path: Path) -> None:
    assert _bases(tmp_path, "import stock\n\n\n" + BASKET.format(base="stock.Cart")) == {"stock/core.py:Cart:Class"}


def test_a_dotted_base_on_a_first_party_module_is_its_class(tmp_path: Path) -> None:
    shop = "import stock.other\n\n\n" + BASKET.format(base="stock.other.Cart")
    assert _bases(tmp_path, shop) == set()  # ``a.b.C``: call tracing names no class there either; unknown, no edge
    shop = "from stock import other\n\n\n" + BASKET.format(base="other.Cart")
    assert _bases(tmp_path / "from", shop) == {"stock/other.py:Cart:Class"}


def test_a_dotted_base_on_an_outside_module_is_that_module(tmp_path: Path) -> None:
    assert _bases(tmp_path, "import abc\n\n\n" + BASKET.format(base="abc.ABC")) == {"<external>:abc:ExternalModule"}


def test_a_first_party_name_that_is_no_class_gets_no_edge(tmp_path: Path) -> None:
    assert _bases(tmp_path, "import stock\n\n\n" + BASKET.format(base="stock.Missing")) == set()


def test_a_function_local_import_does_not_rebind_a_module_level_base(tmp_path: Path) -> None:
    shop = (
        "from stock.core import Cart\n\n\n"
        + BASKET.format(base="Cart")
        + "\n\ndef swap():\n    from stock.other import Cart\n    return Cart\n"
    )
    assert _bases(tmp_path, shop) == {"stock/core.py:Cart:Class"}


def test_an_annotation_on_a_first_party_package_uses_the_class(tmp_path: Path) -> None:
    shop = "import stock\n\n\ndef pay(cart: stock.Cart) -> None:\n    pass\n"
    graph = build_python_graph(tmp_path, {**STOCK, "shop.py": shop}, dead_code=False)
    graph = analyze_types(graph, SymbolTable(), tmp_path)
    assert _targets(graph, "shop.py:pay:Function", EdgeType.USES_TYPE) == {"stock/core.py:Cart:Class"}


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def test_a_base_read_through_a_re_export_follows_its_move(tmp_path: Path) -> None:
    base = {**STOCK, "shop.py": "import stock\n\n\n" + BASKET.format(base="stock.Cart")}
    edit = {"stock/__init__.py": "from stock.other import Cart\n"}
    steps = run_replay(tmp_path, [("base", _writer(base)), ("edit", _writer(edit))])
    last = steps[-1]
    assert last.incremental_path_taken
    for step in steps:
        heritage = {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "EXTENDS"}
        assert not heritage, (step.name, heritage)
    assert _targets(last.incremental, "shop.py:Basket:Class", EdgeType.EXTENDS) == {"stock/other.py:Cart:Class"}
