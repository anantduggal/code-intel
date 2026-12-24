"""``from m import Y``, where Y is a name m defines without a node (what a call gave, a number), binds nothing to m's File.

The import resolver still points such an import at m's File, so the file keeps its dependency on m. But that edge
used to bind m's own name in the importing file, as ``from pkg import m`` does, so a builtin of the same name became a
call of the module: rich's ``repr(self)``, next to ``from .repr import Result``, was a ``CALLS`` edge to
``rich/repr.py``. An alias of Y was bound to the File the same way.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_python_graph

FORMAT = "stock/format.py:format.py:File"
MONEY = "stock/format.py:money:Function"
SHOP = {
    "stock/__init__.py": "",
    "stock/format.py": "from functools import partial\n\nprice = partial(round, ndigits=2)\n\n\ndef money(value):\n    return value\n",
}


def _graph(tmp_path: Path, show: str) -> KnowledgeGraph:
    return build_python_graph(tmp_path, {**SHOP, "stock/show.py": show}, dead_code=False)


def _callees(graph: KnowledgeGraph) -> set[str]:
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "stock/show.py:show:Function"}


def test_a_builtin_named_like_the_module_a_name_comes_from_is_the_builtin(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from .format import price\n\n\ndef show(value):\n    return format(price(value), '.2f')\n")
    assert _callees(graph) == set()


def test_the_import_still_records_the_dependency_on_the_module(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from .format import price\n\n\ndef show(value):\n    return format(price(value), '.2f')\n")
    imports = {e.target_id for e in graph.get_edges(edge_type=EdgeType.IMPORTS) if e.source_id.startswith("stock/show.py:")}
    assert FORMAT in imports


def test_an_alias_of_a_name_without_a_node_does_not_call_the_module(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from .format import price as P\n\n\ndef show(value):\n    return P(value)\n")
    assert _callees(graph) == set()


def test_a_module_imported_by_name_is_still_the_module(tmp_path: Path) -> None:
    """Also when the same file imports a name without a node from it: each import binds what it names."""
    show = "from . import format\nfrom .format import price\n\n\ndef show(value):\n    return format.money(price(value))\n"
    assert _callees(_graph(tmp_path, show)) == {MONEY}
