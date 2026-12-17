"""Calling a value declared ``Callable[..., R]`` gives an ``R``, so a method call on the result resolves.

``make: Callable[[int], Price]`` as a parameter, or a local ``pricer: Optional[Callable[..., "Price"]] = ...`` (rich's
``Measurement.get`` holds ``__rich_measure__`` this way): ``make(1).total()`` reaches ``Price.total``. Only the declared
return type counts; a ``Callable`` returning something else, or a value that is not declared ``Callable``, gives
nothing.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

PRICING = """from typing import Callable, Optional


class Price:
    def rounded(self) -> "Price":
        return self

    def total(self):
        return 1

"""
TOTAL = "shop/pricing.py:Price.total:Method"
ROUNDED = "shop/pricing.py:Price.rounded:Method"


def _callees(tmp_path: Path, function: str) -> set[str]:
    files = {"shop/__init__.py": "", "shop/pricing.py": PRICING + function}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    caller = "shop/pricing.py:checkout:Function"
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == caller}


def test_a_callable_parameter_returns_its_declared_type(tmp_path: Path) -> None:
    function = "def checkout(make: Callable[[int], Price]):\n    return make(1).total()\n"
    assert TOTAL in _callees(tmp_path, function)


def test_an_optional_callable_local_returns_its_declared_type(tmp_path: Path) -> None:
    function = (
        "def checkout(source):\n"
        '    pricer: Optional[\n        Callable[..., "Price"]\n    ] = getattr(source, "price", None)\n'
        "    if pricer is not None:\n"
        "        return pricer().rounded().total()\n"
    )
    assert {ROUNDED, TOTAL} <= _callees(tmp_path, function)


def test_a_callable_returning_another_type_gives_nothing(tmp_path: Path) -> None:
    function = "def checkout(make: Callable[[int], int]):\n    return make(1).total()\n"
    assert TOTAL not in _callees(tmp_path, function)


def test_a_value_not_declared_callable_gives_nothing(tmp_path: Path) -> None:
    # calling a Price instance is ``Price.__call__``, whose return type is not declared here
    function = "def checkout(make: Price):\n    return make(1).total()\n"
    assert TOTAL not in _callees(tmp_path, function)
