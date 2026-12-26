"""Python: what a function gives is followed however many functions stand in a row, each giving back what the next one gives.

Each is worked out inside the one that needs it, in a dozen frames of Python's stack or more, so a row of sixty could end the build."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.call_tracer import _ClassResolver

CART = "class Cart:\n    def total(self): ...\n\n\n"


def _functions(n: int, last: str = "Cart()") -> str:
    return CART + "".join(f"def f{i}(): return f{i + 1}()\n" for i in range(n)) + f"def f{n}(): return {last}\n"


def _mixed(n: int) -> str:
    """A function, a method, a property, a field, a def given back and an awaited one, in turns."""
    out = [CART]
    for i in range(0, n, 6):
        out.append(
            f"def f{i}(): return K{i}().go()\n\n\nclass K{i}:\n    def __init__(self): self.held = given{i}()()\n"
            f"    def go(self): return self.kept\n    @property\n    def kept(self): return self.held\n\n\n"
            f"def given{i}():\n    def inner(): return run{i}()\n    return inner\n\n\n"
            f"def run{i}(): return Task{i}().result()\n\n\nclass Task{i}:\n    def result(self): return f{i + 6}()\n\n\n"
        )
    return "".join(out) + f"def f{(n + 5) // 6 * 6}(): return Cart()\n"


ROWS = {
    "functions": (_functions, "f0().total()"),
    "a def given back": (
        lambda n: _functions(n, "inner").replace(
            f"def f{n}(): return inner", f"def f{n}():\n    def inner(): return Cart()\n    return inner"
        ),
        "f0()().total()",
    ),
    "methods": (
        lambda n: CART
        + "class K:\n"
        + "".join(f"    def f{i}(self): return self.f{i + 1}()\n" for i in range(n))
        + f"    def f{n}(self): return Cart()\n",
        "K().f0().total()",
    ),
    "fields": (
        lambda n: CART
        + "".join(f"class K{i}:\n    def __init__(self): self.next = K{i + 1}().next\n\n\n" for i in range(n))
        + f"class K{n}:\n    def __init__(self): self.next = Cart()\n",
        "K0().next.total()",
    ),
    "in turns": (_mixed, "f0().total()"),
    "a circle at the end": (lambda n: _functions(n, f"Cart() if f{n - 40}() else f{n - 5}()"), "f0().total()"),
}


def _calls(graph: KnowledgeGraph, user: str) -> set[tuple[str, float]]:
    return {
        (e.target_id.split(":")[1], round(e.confidence, 2))
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.split(":")[1] == user and e.target_id.split(":")[1] in ("Cart.total", "Bill.total")
    }


@pytest.mark.parametrize("n", [60, 200])
@pytest.mark.parametrize("row", ROWS)
def test_the_link_at_the_end_of_a_long_row_is_there(tmp_path, row, n):
    text, use = ROWS[row]
    graph = build_python_graph(tmp_path, {"row.py": f"{text(n)}\n\ndef user(): return {use}\n"})
    assert {name for name, _ in _calls(graph, "user")} == {"Cart.total"}


def test_the_length_costs_no_more_than_its_length(tmp_path, monkeypatch):
    begun: list[int] = []
    work_out = _ClassResolver._work_out
    monkeypatch.setattr(_ClassResolver, "_work_out", lambda self, *a: begun.append(1) or work_out(self, *a))
    counts = []
    for n in (500, 2000):
        begun.clear()
        graph = build_python_graph(tmp_path / str(n), {"row.py": f"{_functions(n)}\n\ndef user(): return f0().total()\n"})
        assert _calls(graph, "user") == {("Cart.total", 0.8)}
        counts.append(len(begun))
    assert counts[1] < 4.4 * counts[0], counts


@pytest.mark.parametrize(
    "last", ["Cart()", "Cart() if f60() else f95()", "f60() if f95() else (Cart() or f99())"], ids=["no circle", "a circle", "circles"]
)
def test_it_is_the_same_whoever_asks_first(tmp_path, last):
    row = _functions(100, last)
    users = {
        name: f"from row import f{at}\n\n\ndef {name}(): return f{at}().total()\n" for name, at in (("top", 0), ("middle", 50), ("end", 97))
    }
    told = []
    for turn in (("top", "middle", "end"), ("middle", "end", "top"), ("end", "top", "middle")):
        files = {"row.py": row, **{f"{place}.py": users[name] for place, name in zip("abc", turn, strict=True)}}
        graph = build_python_graph(tmp_path / "".join(turn), files)
        told.append({name: _calls(graph, name) for name in users})
    assert told[0] == told[1] == told[2] and all({name for name, _ in found} == {"Cart.total"} for found in told[0].values()), told


def test_an_update_in_the_middle_of_a_row_gives_the_links_a_full_build_does(tmp_path):
    def part(k: int, last: str) -> str:
        """Ten functions of the row in a file of their own."""
        return (f"from r{k + 1} import f{k * 10 + 10}\n\n\n" if k < 9 else "from shop import Cart\n\n\n") + "".join(
            f"def f{i}(): return {last if i == k * 10 + 9 else f'f{i + 1}()'}\n" for i in range(k * 10, k * 10 + 10)
        )

    files = {f"r{k}.py": part(k, f"f{k * 10 + 10}()" if k < 9 else "Cart()") for k in range(10)}
    files |= {
        "shop.py": f"{CART}class Bill:\n    def total(self): ...\n",
        "use.py": "from r0 import f0\n\n\ndef user(): return f0().total()\n",
    }
    files |= {f"beside/{i}.py": f"N = {i}\n" for i in range(12)}
    other = files["r5.py"].replace("from r6 import f60", "from shop import Bill").replace("return f60()", "return Bill()")
    edits = [("another at the end", lambda repo: repo.write("r5.py", other)), ("back", lambda repo: repo.write("r5.py", files["r5.py"]))]
    steps = run_replay(tmp_path, edits, initial_files=files)
    assert [(step.incremental_path_taken, step.db_diff, _calls(step.full, "user")) for step in steps] == [
        (True, "", {("Bill.total", 0.8)}),
        (True, "", {("Cart.total", 0.8)}),
    ]
