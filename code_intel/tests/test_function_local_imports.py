"""Imports inside function bodies and conditional module-level imports resolve calls at the import tier."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

TAX = "def rate(region):\n    return 0.2\n"


def test_call_through_a_function_local_import_resolves_at_the_import_tier(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/tax.py": TAX,
            "shop/checkout.py": "def total(order):\n    from shop.tax import rate\n    return order * rate('eu')\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/checkout.py:total:Function", "shop/tax.py:rate:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"
    assert edge.confidence == 1.0
    imports = graph.get_edges(edge_type=EdgeType.IMPORTS, source_id="shop/checkout.py:checkout.py:File")
    assert any(e.target_id == "shop/tax.py:rate:Function" and e.metadata.get("deferred") for e in imports)


def test_a_function_that_imports_its_own_name_calls_the_imported_one(tmp_path: Path) -> None:
    """A public wrapper of an inner function: its call was taken for recursion. Beside it a real one, and one that is both."""
    files = {
        "shop/__init__.py": "from .cart import rate\n",
        "shop/tax.py": TAX,
        "shop/cart.py": (
            "def rate(region):\n    from .tax import rate\n    return rate(region)\n\n\n"
            "def bill():\n    return rate('eu')\n\n\ndef count(n):\n    return n and count(n - 1)\n"
        ),
        "app.py": "import shop\n\n\ndef run():\n    return shop.rate('eu')\n",
        "other.py": "def count(n):\n    return n\n",
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)
    pairs = call_pairs(graph)
    outer, inner = "shop/cart.py:rate:Function", "shop/tax.py:rate:Function"
    count = "shop/cart.py:count:Function"
    assert {target for caller, target in pairs if caller == outer} == {inner}
    assert {target for caller, target in pairs if caller == count} == {count}
    assert ("shop/cart.py:bill:Function", outer) in pairs and ("shop/cart.py:bill:Function", inner) not in pairs
    assert ("app.py:run:Function", outer) in pairs


def test_module_level_import_wins_over_a_function_local_one(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/tax.py": TAX,
            "shop/legacy_tax.py": TAX,
            "shop/checkout.py": (
                "from shop.tax import rate\n"
                "\n\n"
                "def old_total(order):\n"
                "    from shop.legacy_tax import rate\n"
                "    return rate('eu')\n"
                "\n\n"
                "def total(order):\n"
                "    return rate('eu')\n"
            ),
        },
        dead_code=False,
    )
    assert call_edge(graph, "shop/checkout.py:total:Function", "shop/tax.py:rate:Function") is not None
    assert call_edge(graph, "shop/checkout.py:total:Function", "shop/legacy_tax.py:rate:Function") is None


def test_a_function_local_alias_of_a_name_the_module_imports_binds_the_alias(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/tax.py": TAX,
            "shop/checkout.py": (
                "from shop.tax import rate\n\n\ndef total(order):\n    from shop.tax import rate as tax_rate\n    return tax_rate('eu')\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/checkout.py:total:Function", "shop/tax.py:rate:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"


def test_conditional_module_level_import_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/winconsole.py": "def console_size():\n    return (80, 24)\n",
            "shop/term.py": (
                "import sys\n"
                "\n"
                "if sys.platform == 'win32':\n"
                "    from shop.winconsole import console_size\n"
                "\n\n"
                "def width():\n"
                "    return console_size()[0]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/term.py:width:Function", "shop/winconsole.py:console_size:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"


def test_import_in_an_except_clause_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/slowjson.py": "def loads(text):\n    return text\n",
            "shop/codec.py": (
                "try:\n"
                "    from fastjsonlib import loads\n"
                "except ImportError:\n"
                "    from shop.slowjson import loads\n"
                "\n\n"
                "def decode(text):\n"
                "    return loads(text)\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/codec.py:decode:Function", "shop/slowjson.py:loads:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"
