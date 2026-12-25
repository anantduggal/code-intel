"""``from ._impl import _load as load`` in a package: whoever imports ``load`` from there calls ``_load``."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

IMPL = "class _Cart:\n    def total(self): ...\n\n\ndef _load(): ...\n\n\ndef _other(): ...\n"
GIVES = "from ._impl import _Cart as Cart\nfrom ._impl import _load as load\n"
FILES = {
    "pkg/_impl.py": IMPL,
    "pkg/__init__.py": GIVES,
    "pkg/api.py": GIVES,
    "pkg/further.py": "from .api import Cart, load\n",
    "pkg/again.py": "from .api import Cart as Basket\nfrom .api import load as run\n",
}
LOAD, CART, TOTAL = "pkg/_impl.py:_load:Function", "pkg/_impl.py:_Cart:Class", "pkg/_impl.py:_Cart.total:Method"
#: How a file imports the two, and what it calls them.
IMPORTS = {
    "from a package": ("from pkg import Cart, load", "Cart", "load"),
    "from a module": ("from pkg.api import Cart, load", "Cart", "load"),
    "handed on": ("from pkg.further import Cart, load", "Cart", "load"),
    "renamed twice": ("from pkg.again import Basket, run", "Basket", "run"),
    "renamed here, too": ("from pkg import Cart as Mine\nfrom pkg import load as mine", "Mine", "mine"),
}


def _links(graph: KnowledgeGraph, kind: EdgeType, source: str) -> set[str]:
    return {e.target_id for e in graph.get_edges(edge_type=kind) if e.source_id.startswith(f"app.py:{source}:")}


@pytest.mark.parametrize(("imports", "cart", "load"), IMPORTS.values(), ids=IMPORTS)
def test_who_imports_the_new_name_uses_what_has_the_old_one(tmp_path, imports, cart, load):
    app = f"{imports}\n\n\ndef use(): {load}()\n\n\ndef pay(cart: {cart}): cart.total()\n\n\nclass Late({cart}): ...\n\n\nuse()\npay(Late())\n"
    graph = build_graph(tmp_path, {**FILES, "app.py": app})
    assert _links(graph, EdgeType.CALLS, "use") == {LOAD}
    assert _links(graph, EdgeType.CALLS, "pay") == {TOTAL}
    assert _links(graph, EdgeType.USES_TYPE, "pay") == {CART}
    assert _links(graph, EdgeType.EXTENDS, "Late") == {CART}
    status = {n.id: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes()}
    assert (status[LOAD], status[CART], status[TOTAL], status["pkg/_impl.py:_other:Function"]) == ("alive", "alive", "alive", "dead")


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that calls the name."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    steps = [
        ("the package gives another one", _write("pkg/__init__.py", GIVES.replace("_load as", "_other as"))),
        ("under its own name", _write("pkg/__init__.py", "from ._impl import _load\n\n\ndef load(): ...\n")),
        ("and back", _write("pkg/__init__.py", GIVES)),
    ]
    files = {**FILES, "app.py": "from pkg import load\n\n\ndef use(): load()\n", **beside}
    done = run_replay(tmp_path, steps, initial_files=files)
    assert [_links(step.full, EdgeType.CALLS, "use") for step in done] == [
        {"pkg/_impl.py:_other:Function"},
        {"pkg/__init__.py:load:Function"},
        {LOAD},
    ]
    assert [(step.name, step.db_diff[:300]) for step in done if step.db_diff] == []
