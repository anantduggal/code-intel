"""A def with no return annotation returns the class every one of its ``return`` statements gives, read in its scope.

``bar = _create_progress(); bar.update(3)`` in click's tests: ``_create_progress`` returns ``progress``, bound to
``click.progressbar(...)``, which is annotated. Its callers' calls on the result went unresolved, while a type
checker infers the return and reports them. A return is typed as the tracer types an assigned value (a name's hint in
the def's scope, ``T(...)``, ``a.f(...)``, ``self``); ``return`` and ``return None`` are left out as ``x = None`` is,
returns of several classes give each as a possible one, and a generator gives none.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, called_by

STOCK = {
    "stock/__init__.py": "",
    "stock/cart.py": "class Cart:\n    def total(self):\n        return 1\n\n    def add(self, sku):\n        return self\n",
    "stock/box.py": "class Box:\n    def total(self):\n        return 2\n",
}
CART_TOTAL = "stock/cart.py:Cart.total:Method"


def _callees(tmp_path: Path, make: str, use: str) -> set[str]:
    files = {**STOCK, "stock/make.py": make, "use.py": use}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "use.py:run:Function"}


USE = "from stock.make import make\n\n\ndef run():\n    cart = make()\n    return cart.total()\n"


def test_a_returned_name_has_the_type_its_assignment_gives(tmp_path: Path) -> None:
    make = "from stock.cart import Cart\n\n\ndef make():\n    cart = Cart()\n    cart.add('a')\n    return cart\n"
    assert CART_TOTAL in _callees(tmp_path, make, USE)


def test_a_returned_call_is_typed_like_an_assigned_one(tmp_path: Path) -> None:
    make = "from stock.cart import Cart\n\n\ndef make():\n    return Cart()\n"
    chained = "from stock.make import make\n\n\ndef run():\n    return make().total()\n"
    assert CART_TOTAL in _callees(tmp_path, make, chained)


def test_a_method_returning_self_returns_the_class_it_is_called_on(tmp_path: Path) -> None:
    use = "from stock.cart import Cart\n\n\ndef run():\n    return Cart().add('a').total()\n"
    assert CART_TOTAL in _callees(tmp_path, "", use)


def test_a_return_of_none_leaves_the_type(tmp_path: Path) -> None:
    make = "from stock.cart import Cart\n\n\ndef make(flag):\n    if flag:\n        return None\n    return Cart()\n"
    assert CART_TOTAL in _callees(tmp_path, make, USE)


def test_returns_of_two_classes_may_give_either(tmp_path: Path) -> None:
    make = (
        "from stock.box import Box\nfrom stock.cart import Cart\n\n\n"
        "def make(flag):\n    if flag:\n        return Box()\n    return Cart()\n"
    )
    graph = build_python_graph(tmp_path, {**STOCK, "stock/make.py": make, "use.py": USE}, dead_code=False)
    called = called_by(graph, "use.py:run:Function")
    assert called.pop("stock/make.py:make:Function")
    assert called == {CART_TOTAL: [MAY_RUN], "stock/box.py:Box.total:Method": [MAY_RUN]}


def test_a_generator_returns_no_value_to_type(tmp_path: Path) -> None:
    make = "from stock.cart import Cart\n\n\ndef make():\n    yield Cart()\n    return Cart()\n"
    assert _callees(tmp_path, make, USE) == {"stock/make.py:make:Function"}


def test_defs_returning_each_other_give_no_type(tmp_path: Path) -> None:
    make = "def make():\n    return other()\n\n\ndef other():\n    return make()\n"
    assert _callees(tmp_path, make, USE) == {"stock/make.py:make:Function"}


def test_a_def_inside_a_def_reads_the_names_around_it(tmp_path: Path) -> None:
    """``Made`` is Box in the def around it, and Cart in the module."""
    make = (
        "from stock.box import Box\nfrom stock.cart import Cart as Made\n\n\n"
        "def make():\n    Made = Box\n\n    class Local:\n        def get(self):\n            return Made()\n\n"
        "    return Local().get().total()\n"
    )
    graph = build_python_graph(tmp_path, {**STOCK, "stock/make.py": make}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "stock/make.py:make:Function"}
    assert {"stock/make.py:make.Local.get:Method", "stock/box.py:Box.total:Method"} <= calls
    assert CART_TOTAL not in calls


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _calls(graph: KnowledgeGraph) -> set[str]:
    return {e.target_id for e in graph.iter_edges() if e.type == "CALLS" and e.source_id == "use.py:run:Function"}


def test_an_incremental_build_follows_a_change_of_what_a_def_returns(tmp_path: Path) -> None:
    before = "from stock.cart import Cart\n\n\ndef make():\n    return Cart()\n"
    after = "from stock.box import Box\n\n\ndef make():\n    return Box()\n"
    steps = run_replay(
        tmp_path,
        [("base", _writer({**STOCK, "stock/make.py": before, "use.py": USE})), ("edit", _writer({"stock/make.py": after}))],
    )
    assert steps[-1].incremental_path_taken
    for step in steps:
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name
    assert CART_TOTAL in _calls(steps[0].incremental)
    assert "stock/box.py:Box.total:Method" in _calls(steps[-1].incremental)
