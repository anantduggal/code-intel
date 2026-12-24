"""A module-level value used from another module keeps the type its own module gives it.

``DOUBLE: Box = Box()`` or ``console = Console()`` at module level types the name in its module; a module that
imports it (``from shop.box import DOUBLE``, a package re-export, or ``box.DOUBLE``) calls methods on that type. A
local or parameter of the same name hides the import.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import USED_ON_VALUE
from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

BOX = "class Box:\n    def get_row(self):\n        return 1\n\n\nDOUBLE: Box = Box()\nplain = Box()\n"
GET_ROW = "shop/box.py:Box.get_row:Method"


def _callees(tmp_path: Path, files: dict[str, str], caller: str) -> set[str]:
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/box.py": BOX, **files}, dead_code=False)
    return {t for s, t in call_pairs(graph) if s == caller}


def test_an_imported_annotated_constant_types_its_receiver(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/box.py": BOX,
            "shop/use.py": "from shop.box import DOUBLE\n\n\ndef draw():\n    return DOUBLE.get_row()\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/use.py:draw:Function", GET_ROW)
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "receiver_method"


def test_an_imported_constructed_value_types_its_receiver(tmp_path: Path) -> None:
    files = {"shop/use.py": "from shop.box import plain\n\n\ndef draw():\n    return plain.get_row()\n"}
    assert GET_ROW in _callees(tmp_path, files, "shop/use.py:draw:Function")


def test_a_value_re_exported_by_a_package_keeps_its_type(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "from shop.box import DOUBLE\n",
        "shop/use.py": "from shop import DOUBLE\n\n\ndef draw():\n    return DOUBLE.get_row()\n",
    }
    assert GET_ROW in _callees(tmp_path, files, "shop/use.py:draw:Function")


def test_a_value_reached_through_its_module_keeps_its_type(tmp_path: Path) -> None:
    files = {"shop/use.py": "from shop import box\n\n\ndef draw():\n    return box.DOUBLE.get_row()\n"}
    assert GET_ROW in _callees(tmp_path, files, "shop/use.py:draw:Function")


def test_a_parameter_named_like_an_import_hides_it(tmp_path: Path) -> None:
    files = {"shop/use.py": "from shop.box import DOUBLE\n\n\ndef draw(DOUBLE):\n    return DOUBLE.get_row()\n"}
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/box.py": BOX, **files}, dead_code=False)
    edge = call_edge(graph, "shop/use.py:draw:Function", GET_ROW)
    assert edge is not None and edge.metadata["resolution_tier"] == USED_ON_VALUE  # it may be anything with ``get_row``


def test_an_incremental_build_follows_a_value_whose_class_moves_to_another_file(tmp_path: Path) -> None:
    """``plain = A()`` becomes ``plain = B()``: the module that calls ``plain.get_row()`` is unchanged, and so are the
    files of both classes, yet its edge moves from A's method to B's, as in a full build."""
    from code_intel.tests.differential import run_replay

    def base(repo) -> None:
        repo.write("shop/__init__.py", "")
        repo.write("shop/a.py", "class A:\n    def get_row(self):\n        return 1\n")
        repo.write("shop/b.py", "class B:\n    def get_row(self):\n        return 2\n")
        repo.write("shop/box.py", "from shop.a import A\n\nplain = A()\n")
        repo.write("shop/use.py", "from shop.box import plain\n\n\ndef draw():\n    return plain.get_row()\n")

    def retype(repo) -> None:
        repo.write("shop/box.py", "from shop.b import B\n\nplain = B()\n")

    for step in run_replay(tmp_path, [("base", base), ("retype", retype)]):
        calls = {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}
        assert not calls, step.name
    pairs = {(e.source_id, e.target_id) for e in step.incremental.iter_edges() if e.type == "CALLS"}
    assert ("shop/use.py:draw:Function", "shop/b.py:B.get_row:Method") in pairs
