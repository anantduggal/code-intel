"""Imports nothing reads are dead code; re-exports and imports kept on purpose are not.

Each test pairs an import that must stay alive with one that is really unused, so a rule cannot pass by keeping
everything. The cross-module cases are what one file cannot see: ruff F401 and pyflakes report a re-export as unused.
"""

from __future__ import annotations

import time
from pathlib import Path

from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.dead_code import dead_code_data
from code_intel.tests.graph_fixture import build_python_graph


def _dead_imports(graph: KnowledgeGraph, file_path: str) -> dict[str, int]:
    """symbol -> line of each dead import in *file_path*."""
    node = graph.get_node(f"{file_path}:{file_path}:File") or next(
        n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == file_path
    )
    return {symbol: line for symbol, line, _bound, _why in (node.metadata or {}).get("dead_imports", [])}


def test_an_import_nothing_reads_is_dead_with_its_line_and_evidence(tmp_path: Path) -> None:
    cart = (
        "import json\n"
        "import os\n"
        "from decimal import Decimal, ROUND_HALF_UP\n\n\n"
        "def total(resp):\n"
        "    resp.json()\n"  # an attribute named json is not the json module
        "    return round(1, ROUND_HALF_UP) if os.sep else 0\n"
    )
    graph = build_python_graph(tmp_path, {"shop/cart.py": cart})
    assert _dead_imports(graph, "shop/cart.py") == {"json": 1, "Decimal": 3}
    node = next(n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == "shop/cart.py")
    assert "`json` is never read in this file, and no module imports it from here" in str((node.metadata or {})["dead_imports"])


def test_a_reexport_is_alive_and_its_unused_neighbour_is_not(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "",
        "shop/currency.py": "class Money:\n    pass\n\n\nclass Rate:\n    pass\n",
        "shop/money.py": "from shop.currency import Money, Rate\n",
        "shop/cart.py": "from shop.money import Money\n\n\ndef price():\n    return Money()\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _dead_imports(graph, "shop/money.py") == {"Rate": 1}


def test_a_relative_reexport_and_an_attribute_read_through_the_module_keep_imports_alive(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "",
        "shop/money.py": "from decimal import Decimal\nfrom fractions import Fraction\nfrom enum import Enum\n",
        "shop/cart.py": "from .money import Decimal\n\n\ndef price():\n    return Decimal(1)\n",
        "shop/report.py": "from shop import money\n\n\ndef ratio():\n    return money.Fraction(1, 2)\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _dead_imports(graph, "shop/money.py") == {"Enum": 3}


def test_imports_kept_on_purpose_are_not_dead(tmp_path: Path) -> None:
    source = (
        "import readline  # noqa: F401\n"
        "import shop_plugins as shop_plugins\n"
        "from typing import Any as Any\n"
        "import csv\n"
        "import sqlite3\n"
        "try:\n"
        "    import ujson\n"
        "    FAST = True\n"
        "except ImportError:\n"
        "    FAST = False\n"
        "__all__ = ['csv']\n"
    )
    graph = build_python_graph(tmp_path, {"shop/io.py": source})
    assert _dead_imports(graph, "shop/io.py") == {"sqlite3": 5}


def test_imports_used_only_as_types_are_alive(tmp_path: Path) -> None:
    source = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, TypeVar, cast\n"
        "if TYPE_CHECKING:\n"
        "    from shop.models import Order, Refund, Coupon, Basket\n\n"
        "T = TypeVar('T', bound='Basket')\n\n\n"
        "def apply(order: 'Order', item: Refund):\n"
        "    return cast('list[Coupon]', [order, item])\n"
    )
    graph = build_python_graph(tmp_path, {"shop/apply.py": source, "shop/models.py": "class Order:\n    pass\n"})
    assert _dead_imports(graph, "shop/apply.py") == {}
    graph = build_python_graph(tmp_path / "b", {"shop/apply.py": source.replace(", item: Refund", ", item")})
    assert _dead_imports(graph, "shop/apply.py") == {"Refund": 4}


def test_an_import_shadowed_by_a_local_import_of_the_same_name_is_not_reported(tmp_path: Path) -> None:
    # ruff reports the module-level Group (the read belongs to the function's own import), but a text search finds
    # the read, and labelers split on such duplicates: the evidence does not settle it, so it is not listed
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from shop.render import Group, Panel\n\n\n"
        "class Screen:\n"
        "    def __init__(self, items):\n"
        "        from shop.render import Group\n"
        "        self.group = Group(*items)\n"
    )
    graph = build_python_graph(tmp_path, {"shop/screen.py": source})
    assert _dead_imports(graph, "shop/screen.py") == {"Panel": 3}
    node = next(n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == "shop/screen.py")
    assert ["Group", 3, "Group", "tc,shadowed"] in (node.metadata or {})["unread_imports"]


def test_a_functions_own_unread_import_is_dead_even_when_the_name_is_read_elsewhere(tmp_path: Path) -> None:
    # main's `import json` binds a local nothing in main reads; the reads in dump belong to the module's import
    source = "import json\n\n\ndef dump(order):\n    return json.dumps(order)\n\n\ndef main(order):\n    import json\n    return order\n"
    graph = build_python_graph(tmp_path, {"shop/cli.py": source})
    assert _dead_imports(graph, "shop/cli.py") == {"json": 9}


def test_each_dotted_import_needs_its_own_attribute_path(tmp_path: Path) -> None:
    source = "import urllib.parse\nimport urllib.request\n\n\ndef fetch(url):\n    return urllib.request.urlopen(url)\n"
    graph = build_python_graph(tmp_path, {"shop/fetch.py": source})
    assert _dead_imports(graph, "shop/fetch.py") == {"urllib.parse": 1}


def test_a_plain_import_that_a_submodule_import_beside_it_binds_is_redundant(tmp_path: Path) -> None:
    # `import torch.nn` binds `torch` too, so deleting `import torch` changes nothing; the evidence names the import
    # that binds it. Each other case keeps the plain import: a read before the submodule import, a submodule import
    # in another block (it may not run), one bound under an alias, and one that is unread itself
    train = "import torch\nimport torch.nn\n\n\ndef build():\n    return torch.load('m'), torch.nn.Linear(1, 1)\n"
    early = "import torch\nDEVICE = torch.device('cpu')\nimport torch.nn\n\nLAYER = torch.nn.Linear\n"
    probe = (
        "import torch\n"
        "try:\n"
        "    import torch.nn\n"
        "except ImportError:\n"
        "    pass\n"
        "\n"
        "\n"
        "def build():\n"
        "    return torch.load('m'), torch.nn.Linear\n"
    )
    alias = "import torch\nimport torch.nn as nn\n\n\ndef build():\n    return torch.load('m'), nn.Linear\n"
    unread = "import torch\nimport torch.nn\n\n\ndef build():\n    return torch.load('m')\n"
    files = {"m/train.py": train, "m/early.py": early, "m/probe.py": probe, "m/alias.py": alias, "m/unread.py": unread}
    graph = build_python_graph(tmp_path, files)
    assert _dead_imports(graph, "m/train.py") == {"torch": 1}
    node = next(n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == "m/train.py")
    assert "`import torch.nn` binds `torch` too" in str((node.metadata or {})["dead_imports"])
    assert _dead_imports(graph, "m/early.py") == {}
    assert _dead_imports(graph, "m/probe.py") == {}
    assert _dead_imports(graph, "m/alias.py") == {}
    assert _dead_imports(graph, "m/unread.py") == {"torch.nn": 2}  # the submodule goes, the plain import stays


def test_dotted_imports_stay_when_their_root_module_is_read_itself(tmp_path: Path) -> None:
    # logging.getLogger() needs `logging` bound: deleting both submodule imports would unbind it (ruff agrees)
    source = (
        "import logging.handlers\n"
        "import logging.config\n"
        "import urllib.parse\n"
        "import urllib.request\n"
        "log = logging.getLogger()\n"
        "page = urllib.request.urlopen\n"
    )
    graph = build_python_graph(tmp_path, {"shop/log.py": source})
    assert _dead_imports(graph, "shop/log.py") == {"urllib.parse": 3}


def test_an_import_under_a_global_declaration_binds_the_module_name(tmp_path: Path) -> None:
    source = (
        "np = None\n\n\ndef setup():\n    global np\n    import numpy as np\n    import json\n\n\ndef use():\n    return np.array([1])\n"
    )
    graph = build_python_graph(tmp_path, {"shop/num.py": source})
    assert _dead_imports(graph, "shop/num.py") == {"json": 7}


def test_an_import_as_a_name_that_python_asks_a_module_for_is_no_unused_import(tmp_path: Path) -> None:
    lazy = (
        "from shop.tools import find as __getattr__, spare, other as __getattribute__\n"
        "if True:\n    from shop.tools import names as __dir__\n\n\n"
        "def load():\n    from shop.tools import inner as __getattr__\n"
    )
    tools = "".join(f"def {name}(*_):\n    return []\n\n\n" for name in ("find", "spare", "other", "names", "inner"))
    graph = build_python_graph(
        tmp_path, {"main.py": "import shop.lazy\nprint(shop.lazy.CART)\n", "shop/lazy.py": lazy, "shop/tools.py": tools}
    )
    assert _dead_imports(graph, "shop/lazy.py") == {"spare": 1, "other": 1, "inner": 7}
    find = next(node for node in graph.iter_nodes() if node.id == "shop/tools.py:find:Function")
    assert (find.metadata or {})["dead_status"] == "alive"


def test_noqa_on_the_first_line_of_a_parenthesised_import_keeps_every_name(tmp_path: Path) -> None:
    source = "from json import (  # noqa: F401\n    dumps,\n    loads,\n)\nfrom os import (\n    sep,\n)\n"
    graph = build_python_graph(tmp_path, {"shop/compat.py": source})
    assert _dead_imports(graph, "shop/compat.py") == {"sep": 6}


def test_a_class_body_import_is_a_class_attribute_and_is_not_reported(tmp_path: Path) -> None:
    source = "import os\n\n\nclass Codec:\n    import json\n\n    def dump(self):\n        return self.json.dumps({})\n"
    graph = build_python_graph(tmp_path, {"shop/codec.py": source})
    assert _dead_imports(graph, "shop/codec.py") == {"os": 1}


def test_a_name_read_through_a_package_attribute_chain_keeps_the_submodules_import(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "from . import money\n",
        "app/money.py": "from decimal import Decimal\nfrom fractions import Fraction\n",
        "app/cart.py": "import app\n\n\ndef total():\n    return app.money.Decimal(1)\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _dead_imports(graph, "app/money.py") == {"Fraction": 2}


def test_a_string_argument_of_a_generic_type_is_a_forward_reference_and_a_dict_key_is_not(tmp_path: Path) -> None:
    source = (
        "from typing import TYPE_CHECKING, Optional, TypeAlias\n"
        "if TYPE_CHECKING:\n"
        "    from shop.models import Order, Refund, Invoice\n"
        "MaybeOrder = Optional['Order']\n"
        "RefundRef: TypeAlias = 'Refund'\n"
        "HANDLERS = {}\n"
        "pick = HANDLERS['Invoice']\n"
    )
    graph = build_python_graph(tmp_path, {"shop/types.py": source, "shop/models.py": "class Order: ...\n"})
    assert _dead_imports(graph, "shop/types.py") == {"Invoice": 3}


def test_strings_in_lookups_literals_and_annotated_metadata_name_no_type(tmp_path: Path) -> None:
    source = (
        "import json\n"
        "import csv\n"
        "from typing import Annotated, Literal\n"
        "from colors import RED\n"
        "Settings = {}\n"
        "Color = {}\n"
        "x = Settings['json']\n"
        "Format = Literal['csv']\n"
        "Raw = Annotated[str, 'json']\n"
        "c = Color['RED']\n"
    )
    graph = build_python_graph(tmp_path, {"shop/config.py": source})
    assert _dead_imports(graph, "shop/config.py") == {"json": 1, "csv": 2, "RED": 4}


def test_every_way_of_building_dunder_all_exports_its_names(tmp_path: Path) -> None:
    source = (
        "from json import dumps\n"
        "from os import sep\n"
        "from re import sub\n"
        "from io import StringIO\n"
        "__all__ = ['dumps'] + ['sep']\n"
        "__all__.append('sub')\n"
    )
    graph = build_python_graph(tmp_path, {"shop/api.py": source})
    assert _dead_imports(graph, "shop/api.py") == {"StringIO": 4}


def test_imports_in_a_package_init_are_not_reported(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "from shop.cart import Cart\nimport json\n",
        "shop/cart.py": "import json\n\n\nclass Cart:\n    pass\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _dead_imports(graph, "shop/__init__.py") == {}
    assert _dead_imports(graph, "shop/cart.py") == {"json": 1}


def test_dead_code_data_lists_dead_imports_with_the_symbols(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path / "repo", {"shop/cart.py": "import json\n\n\ndef _unused():\n    return 1\n"})
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    data = dead_code_data(db)
    names = {(s["kind"], s["name"], s["start_line"]) for s in data["confirmed"]}
    assert ("Import", "json", 1) in names and ("Function", "_unused", 4) in names
    only = dead_code_data(db, kind="import")
    assert [(s["name"], s["dead_evidence"]) for s in only["confirmed"]] == [
        ("json", "`json` is never read in this file, and no module imports it from here")
    ]


def test_the_time_grows_with_the_file(tmp_path: Path) -> None:
    """Each function imports the name itself: 1,500 of them took 45 s."""
    text = "".join(f"def f{n}():\n    from shop import price\n    return price()\n\n\n" for n in range(1500))
    started = time.process_time()
    graph = build_python_graph(tmp_path, {"shop.py": "def price(): ...\n", "app.py": text})
    assert time.process_time() - started < 15
    assert _dead_imports(graph, "app.py") == {}
