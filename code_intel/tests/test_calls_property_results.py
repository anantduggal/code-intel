"""What a property without a written type gives."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph

CART = (
    "from functools import cached_property\n\n\nclass Cart:\n    def total(self): ...\n\n\nclass Big(Cart):\n    def total(self): ...\n\n\n"
)
USE = "\n\ndef use(s: Shop):\n    s.cart.total()\n"
SHOP = "class Shop:\n    @property\n    def cart(self):\n        return {}\n"
ONE = {"Cart.total": 0.8}
FORMS = {
    "a written type: a subclass can be there, too": (
        SHOP.replace("(self)", "(self) -> Cart").format("make()") + USE,
        {**ONE, "Big.total": 0.6},
    ),
    "made in it": (SHOP.format("Cart()") + USE, ONE),
    "a field": (SHOP.format("self._cart") + "\n    def __init__(self):\n        self._cart = Cart()\n" + USE, ONE),
    "kept": (SHOP.replace("@property", "@cached_property").format("Cart()") + USE, ONE),
    "of a class above": (SHOP.replace("Shop", "Base").format("Cart()") + "\n\nclass Shop(Base): ...\n" + USE, ONE),
    "or none": (SHOP.format("Cart() if self.open else None") + USE, ONE),
    "the object itself": (SHOP.format("self") + "\n    def total(self): ...\n" + USE, {"Shop.total": 0.8}),
    "what another property gives": (
        SHOP.replace("Shop", "Held").format("Cart()") + "\n\n" + SHOP.format("Held().cart") + USE,
        ONE,
    ),
    "asked on the object itself": (SHOP.format("Cart()") + "\n    def use(self):\n        self.cart.total()\n", ONE),
    "by way of a variable": (SHOP.format("Cart()") + "\n\ndef use(s: Shop):\n    c = s.cart\n    c.total()\n", ONE),
    "one of two": (SHOP.format("Cart() if self.open else Big()") + USE, {**ONE, "Big.total": 0.6}),
    "a method, which nobody calls": (SHOP.replace("    @property\n", "").format("Cart()") + USE, {}),
    "itself again": (SHOP.format("self.cart") + USE, {}),
}


def _totals(graph) -> dict[str, float]:
    edges = graph.get_edges(edge_type=EdgeType.CALLS)
    return {
        e.target_id.split(":")[1]: e.confidence
        for e in edges
        if e.source_id.split(":")[1].endswith("use") and e.target_id.endswith("total:Method")
    }


@pytest.mark.parametrize(("code", "links"), FORMS.values(), ids=FORMS)
def test_a_call_on_what_a_property_gives(tmp_path, code, links):
    assert _totals(build_python_graph(tmp_path, {"app.py": CART + code}, dead_code=False)) == links


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that calls."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    files = {"shop.py": CART + SHOP.format("Cart()"), "app.py": "from shop import Shop\n" + USE, **beside}
    steps = [
        ("the property gives another", lambda repo: repo.write("shop.py", CART + SHOP.format("Big()"))),
        ("nobody knows what", lambda repo: repo.write("shop.py", CART + SHOP.format("make()"))),
        ("the first again", lambda repo: repo.write("shop.py", files["shop.py"])),
    ]
    done = run_replay(tmp_path, steps, initial_files=files)
    assert [_totals(step.full) for step in done] == [{"Big.total": 0.8}, {}, ONE]
    assert [step.name for step in done if step.db_diff or not step.incremental_path_taken] == []
