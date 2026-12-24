"""The work for a chain grows with its steps and with the values of the names in it, not with all combinations of them."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph, called_by
from pipeline.call_tracer import _ClassResolver

SHOP = "class Cart:\n    def total(self): ...\n\n\nclass Shop:\n    carts: dict[str, list[Cart]]\n    def next(self) -> 'Shop': ...\n\n\n"


def _rebound(times: int) -> str:
    return (
        "def use(x):\n" + "".join(f"    if x: x = x.a{n}()\n    else: x = x.b{n}()\n" for n in range(times)) + "    x.run()\n    x['a']()\n"
    )


CODE = {
    "a chain of forty steps": "def use(x): x" + "[0].get(1)" * 20 + ".run()\n",
    "a name set anew in one branch or the other, eight times": _rebound(8),
    "a chain through a class": "def use(s: Shop):\n    s" + ".next()" * 30 + ".run()\n    s.carts['a'][0].total()\n",
}


@pytest.mark.parametrize("name", CODE)
def test_each_step_is_worked_out_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    asked = 0
    for work in ("_chain_class", "_chain_declared_text"):
        inner = getattr(_ClassResolver, work)

        def counted(self, *args, _inner=inner, _name=work):
            nonlocal asked
            asked += 1
            assert asked < 3_000, "the steps multiply"
            return _inner(self, *args)

        counted.__name__ = work
        monkeypatch.setattr(_ClassResolver, work, counted)
    graph = build_python_graph(tmp_path, {"app.py": SHOP + CODE[name]}, dead_code=False)
    assert ("app.py:Cart.total:Method" in called_by(graph, "app.py:use:Function")) is (name == "a chain through a class")
