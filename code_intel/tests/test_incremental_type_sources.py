"""An incremental build re-traces a file whose calls were typed with a declaration in a changed file.

A call's receiver type can come from a file the caller has no edge into: ``make().cart.total()`` reads ``cart: Cart``
in box.py, though the caller only imports ``make``. The edge-keyed cascade re-traces files with an edge into a
changed file, and the name-keyed one files that mention a definition added or removed, so neither sees box.py
retyping ``cart``. Each file therefore records its type sources (every file whose declarations its calls read), and
an incremental build re-traces it when one of them changes. Each replay below checks the incremental graph against a
full build of the same commit.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay

CARTS = {
    "stock/__init__.py": "",
    "stock/a.py": "class Cart:\n    def total(self):\n        return 1\n",
    "stock/b.py": "class Cart:\n    def total(self):\n        return 2\n",
}
BOX = "from stock.{module} import Cart\n\n\nclass Box:\n    cart: Cart\n"
MAKE = "from stock.box import Box\n\n\ndef make() -> Box:\n    return Box()\n"
CHAIN = "from stock.make import make\n\n\ndef run():\n    return make().cart.total()\n"


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _replay(tmp_path: Path, base: dict[str, str], edit: dict[str, str]) -> list[StepResult]:
    """Add ``base`` to the fixture, then commit ``edit``; every step's incremental graph equals the full one. (Adding
    ``base`` changes over 30% of the fixture's files, so that step may be a full build; the edit is incremental.)"""
    steps = run_replay(tmp_path, [("base", _writer({**CARTS, **base})), ("edit", _writer(edit))])
    assert steps[-1].incremental_path_taken
    for step in steps:
        calls = {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}
        assert not calls, (step.name, calls)
        for path in step.tracked:
            assert step.incremental.files_reading({path}) == step.full.files_reading({path}), (step.name, path)
    return steps


def _calls(graph: KnowledgeGraph, caller: str) -> set[str]:
    return {e.target_id for e in graph.iter_edges() if e.type == "CALLS" and e.source_id == caller}


def test_a_chain_typed_through_a_file_the_caller_does_not_import(tmp_path: Path) -> None:
    base = {"stock/box.py": BOX.format(module="a"), "stock/make.py": MAKE, "use.py": CHAIN}
    first, last = _replay(tmp_path, base, {"stock/box.py": BOX.format(module="b")})
    assert "stock/a.py:Cart.total:Method" in _calls(first.incremental, "use.py:run:Function")
    assert "stock/b.py:Cart.total:Method" in _calls(last.incremental, "use.py:run:Function")
    assert "use.py" in last.full.files_reading({"stock/box.py"})


def test_a_call_that_resolves_only_after_the_edit(tmp_path: Path) -> None:
    base = {"stock/box.py": "class Box:\n    cart = None\n", "stock/make.py": MAKE, "use.py": CHAIN}
    first, last = _replay(tmp_path, base, {"stock/box.py": BOX.format(module="a")})
    assert "stock/a.py:Cart.total:Method" not in _calls(first.incremental, "use.py:run:Function")
    assert "stock/a.py:Cart.total:Method" in _calls(last.incremental, "use.py:run:Function")


def test_a_module_value_typed_only_after_the_edit(tmp_path: Path) -> None:
    base = {
        "stock/box.py": "PLAIN = 0\n",
        "use.py": "from stock import box\n\n\ndef run():\n    return box.PLAIN.total()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/box.py": "from stock.a import Cart\n\nPLAIN = Cart()\n"})
    assert "stock/a.py:Cart.total:Method" in _calls(last.incremental, "use.py:run:Function")


def test_a_package_attribute_follows_a_moved_re_export(tmp_path: Path) -> None:
    base = {
        "stock/__init__.py": "from stock.a import Cart\n",
        "use.py": "import stock\n\n\ndef run(c: stock.Cart):\n    return c.total()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/__init__.py": "from stock.b import Cart\n"})
    assert "stock/b.py:Cart.total:Method" in _calls(last.incremental, "use.py:run:Function")


def test_a_module_call_follows_a_moved_re_export(tmp_path: Path) -> None:
    base = {
        "stock/make.py": "def make():\n    return 1\n",
        "stock/other.py": "def make():\n    return 2\n",
        "stock/__init__.py": "from stock.make import make\n",
        "use.py": "import stock\n\n\ndef run():\n    return stock.make()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/__init__.py": "from stock.other import make\n"})
    assert _calls(last.incremental, "use.py:run:Function") == {"stock/other.py:make:Function"}


def test_a_base_class_swapped_in_a_file_the_caller_does_not_import(tmp_path: Path) -> None:
    base = {
        "stock/mid.py": "from stock.a import Cart\n\n\nclass Mid(Cart):\n    pass\n",
        "stock/top.py": "from stock.mid import Mid\n\n\nclass Top(Mid):\n    pass\n",
        "use.py": "from stock.top import Top\n\n\ndef run(t: Top):\n    return t.total()\n",
    }
    edit = {"stock/mid.py": "from stock.b import Cart\n\n\nclass Mid(Cart):\n    pass\n"}
    _, last = _replay(tmp_path, base, edit)
    assert "stock/b.py:Cart.total:Method" in _calls(last.incremental, "use.py:run:Function")


def _links_to(graph: KnowledgeGraph, target: str) -> set[str]:
    return {e.source_id.partition(":")[0] for e in graph.iter_edges() if e.target_id == target and e.source_id.startswith("use_")}


def test_each_user_of_a_class_sees_what_a_class_above_it_keeps(tmp_path: Path) -> None:
    """The constructor is looked up once for all files that make an object. The second edit is in a file that all of them read since the first."""
    users = {
        f"use_{name}_{n}.py": f"from stock.{module} import Row\n\n\ndef run():\n    return Row({given})\n"
        for name, module, given in (("place", "row", "4"), ("name", "row", "size=4"), ("data", "data", "4"))
        for n in "ab"
    }
    base = {
        "stock/low.py": "class Low:\n    pass\n",
        "stock/base.py": "class Base:\n    pass\n",
        "stock/row.py": "from stock.base import Base\n\n\nclass Row(Base):\n    pass\n",
        "stock/kinds.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Kind:\n    pass\n",
        "stock/data.py": "from dataclasses import dataclass\n\nfrom stock.kinds import Kind\n\n\n@dataclass\nclass Row(Kind):\n    pass\n",
        **users,
    }
    keeps = {
        "stock/base.py": "from stock.low import Low\n\n\nclass Base(Low):\n    pass\n",
        "stock/kinds.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Kind:\n    size: int\n",
    }
    below = {"stock/low.py": "class Low:\n    def __init__(self, size):\n        self.size = size\n"}
    steps = run_replay(tmp_path, [("base", _writer({**CARTS, **base})), ("keeps", _writer(keeps)), ("below", _writer(below))])
    assert all(step.incremental_path_taken for step in steps[1:])
    data, rest = ({path for path in users if ("data" in path) is is_data} for is_data in (True, False))
    assert _links_to(steps[1].incremental, "stock/kinds.py:Kind.size:Field") == data
    assert _links_to(steps[2].incremental, "stock/low.py:Low.size:Field") == rest


def test_each_user_of_a_function_sees_what_a_shared_type_variable_becomes(tmp_path: Path) -> None:
    order = "class Order:\n    def run(self):\n        return 1\n\n\n"
    find = "from stock.kinds import T\n\n\ndef find(kind: T) -> T:\n    return kind\n\n\ndef each(kind: T) -> list[T]:\n    return [kind]\n"
    box = "from typing import Generic\n\nfrom stock.kinds import T\n\n\nclass Box(Generic[T]):\n    item: T\n"
    base = {
        "stock/kinds.py": f'from typing import TypeVar\n\n\n{order}T = TypeVar("T")\n',
        "stock/find.py": find,
        **{f"stock/box_{n}.py": box for n in "ab"},
        **{f"use_call_{n}.py": "from stock.find import find\n\n\ndef run(x):\n    return find(x).run()\n" for n in "ab"},
        **{f"use_loop_{n}.py": "from stock.find import each\n\n\ndef run(x):\n    for one in each(x):\n        one.run()\n" for n in "ab"},
        **{f"use_box_{n}.py": f"from stock.box_{n} import Box\n\n\ndef run(box: Box):\n    return box.item.run()\n" for n in "ab"},
    }
    first, last = _replay(tmp_path, base, {"stock/kinds.py": f"{order}T = Order\n"})
    assert _links_to(first.incremental, "stock/kinds.py:Order.run:Method") == set()
    assert _links_to(last.incremental, "stock/kinds.py:Order.run:Method") == {path for path in base if path.startswith("use_")}
