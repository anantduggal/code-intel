"""An incremental build re-resolves a file whose imports were looked up in a changed package's re-exports.

``from stock import Cart`` resolves through ``stock/__init__.py``'s ``from stock.a import Cart`` to stock/a.py, and the
IMPORTS edge names a.py. When the package re-exports ``Cart`` from b.py instead, neither the edge-keyed cascade (no edge
points into the package) nor the name-keyed one (an import defines nothing) sees it. Each file therefore records the
``__init__.py`` files its imports were looked up in (its import sources), next to the files that typed its calls (its
type sources). An incremental build redoes a file when one of them changes, and re-traces a file whose calls were typed
through the imports it redoes. Each replay checks the incremental build against a full build of the same commit, on
every stored column.
"""

from __future__ import annotations

import json
import pickle
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.freshness.refresh import Fallback, refresh
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay
from pipeline import GRAPH_FORMAT
from pipeline.symbol_table import SymbolTable

CARTS = {
    "stock/a.py": "class Cart:\n    def total(self):\n        return 1\n",
    "stock/b.py": "class Cart:\n    def total(self):\n        return 2\n",
}
RE_EXPORT = "from stock.{module} import Cart\n"
USE = "from stock import Cart\n\n\ndef run(c: Cart):\n    return Cart().total() + c.total()\n"


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _replay(tmp_path: Path, base: dict[str, str], edit: dict[str, str]) -> list[StepResult]:
    """Add ``base`` to the fixture, then commit ``edit``; every step's incremental build equals the full one. (Adding
    ``base`` changes over 30% of the fixture's files, so that step may be a full build; the edit is incremental.)"""
    steps = run_replay(tmp_path, [("base", _writer({**CARTS, **base})), ("edit", _writer(edit))])
    assert steps[-1].incremental_path_taken
    for step in steps:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.strict == [], (step.name, [str(v) for v in step.strict])  # every stored column
        assert step.db_diff == "", (step.name, step.db_diff)  # and the database rows themselves
        for path in step.tracked:  # and what is recorded for the next build
            assert step.incremental.files_reading({path}) == step.full.files_reading({path}), (step.name, path)
    return steps


def _targets(graph: KnowledgeGraph, edge_type: EdgeType, source: str) -> set[str]:
    return {e.target_id for e in graph.iter_edges() if e.type == edge_type and e.source_id == source}


def test_an_import_follows_a_moved_re_export(tmp_path: Path) -> None:
    base = {"stock/__init__.py": RE_EXPORT.format(module="a"), "use.py": USE}
    first, last = _replay(tmp_path, base, {"stock/__init__.py": RE_EXPORT.format(module="b")})
    assert "stock/a.py:Cart:Class" in _targets(first.incremental, EdgeType.IMPORTS, "use.py:use.py:File")
    assert "stock/b.py:Cart:Class" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")
    assert "stock/b.py:Cart.total:Method" in _targets(last.incremental, EdgeType.CALLS, "use.py:run:Function")
    assert "use.py" in last.full.files_reading({"stock/__init__.py"})


def test_an_import_follows_a_re_export_moved_in_an_inner_package(tmp_path: Path) -> None:
    base = {
        "stock/__init__.py": "from stock.sub import Cart\n",
        "stock/sub/__init__.py": RE_EXPORT.format(module="a"),
        "use.py": USE,
    }
    _, last = _replay(tmp_path, base, {"stock/sub/__init__.py": RE_EXPORT.format(module="b")})
    assert "stock/b.py:Cart:Class" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")


def test_an_import_resolves_once_the_package_re_exports_it(tmp_path: Path) -> None:
    base = {"stock/__init__.py": "", "use.py": USE}  # the lookup misses, yet it read the package
    _, last = _replay(tmp_path, base, {"stock/__init__.py": RE_EXPORT.format(module="b")})
    assert "stock/b.py:Cart:Class" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")


def test_a_call_typed_through_an_import_of_a_moved_re_export(tmp_path: Path) -> None:
    base = {
        "stock/__init__.py": RE_EXPORT.format(module="a"),
        "stock/box.py": "from stock import Cart\n\n\nclass Box:\n    cart: Cart\n",
        "use.py": "from stock.box import Box\n\n\ndef run(b: Box):\n    return b.cart.total()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/__init__.py": RE_EXPORT.format(module="b")})
    assert _targets(last.incremental, EdgeType.CALLS, "use.py:run:Function") == {"stock/b.py:Cart.total:Method"}


def test_an_import_follows_a_plain_module_that_binds_the_name_elsewhere(tmp_path: Path) -> None:
    # not a package: ``from stock.api import Cart`` follows api.py's own import of Cart (its module binding)
    use = USE.replace("from stock import Cart", "from stock.api import Cart")
    base = {"stock/__init__.py": "", "stock/api.py": RE_EXPORT.format(module="a"), "use.py": use}
    _, last = _replay(tmp_path, base, {"stock/api.py": RE_EXPORT.format(module="b")})
    assert "stock/b.py:Cart:Class" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")
    assert "stock/b.py:Cart.total:Method" in _targets(last.incremental, EdgeType.CALLS, "use.py:run:Function")
    assert "use.py" in last.full.files_reading({"stock/api.py"})


def test_an_import_of_a_dropped_re_export_is_left_unbound(tmp_path: Path) -> None:
    # running ``from stock import Cart`` now raises ImportError: no edge may still name a.py's Cart
    base = {"stock/__init__.py": RE_EXPORT.format(module="a"), "use.py": USE}
    _, last = _replay(tmp_path, base, {"stock/__init__.py": "VERSION = 1\n"})
    assert "stock/a.py:Cart:Class" not in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")


def test_an_import_follows_a_moved_aliased_re_export(tmp_path: Path) -> None:
    use = USE.replace("Cart", "Basket")
    base = {"stock/__init__.py": "from stock.a import Cart as Basket\n", "use.py": use}
    _, last = _replay(tmp_path, base, {"stock/__init__.py": "from stock.b import Cart as Basket\n"})
    assert "stock/b.py:Cart:Class" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")


def test_an_import_gains_a_name_a_star_re_export_brings_in(tmp_path: Path) -> None:
    # the package re-exports whatever its core module binds (``from .core import *``), and core comes to import n.
    # An import changed, no definition did, and the importer's unbound import points at the unchanged package: only
    # the modules its lookup read reach it.
    impl = "def other():\n    return 0\n\n\ndef n():\n    return 1\n"
    use = "from stock import n\n\n\ndef run():\n    return n()\n"
    base = {
        "stock/__init__.py": "from .core import *\n",
        "stock/core.py": "from .impl import other\n",
        "stock/impl.py": impl,
        "use.py": use,
    }
    _, last = _replay(tmp_path, base, {"stock/core.py": "from .impl import other, n\n"})
    assert "stock/impl.py:n:Function" in _targets(last.incremental, EdgeType.IMPORTS, "use.py:use.py:File")
    assert "stock/impl.py:n:Function" in _targets(last.incremental, EdgeType.CALLS, "use.py:run:Function")
    assert "use.py" in last.full.files_reading({"stock/core.py"})


def test_sources_name_other_files_and_go_with_their_file() -> None:
    graph = KnowledgeGraph()
    graph.set_import_sources("box.py", ["box.py", "stock/__init__.py"])
    graph.set_type_sources("use.py", ["use.py", "box.py"])
    graph.set_type_sources("other.py", [])
    assert graph.files_reading({"box.py"}) == {"use.py"}
    assert graph.files_reading({"stock/__init__.py"}) == {"box.py", "use.py"}  # use.py read box.py's imports
    assert graph.files_reading({"use.py", "other.py"}) == set()
    graph.remove_nodes_for_files({"box.py"})
    assert graph.files_reading({"stock/__init__.py"}) == set()


@pytest.mark.parametrize("old", [{}, {"_type_sources": {}, "_type_sources_kept": True}], ids=["no sources", "type sources only"])
def test_a_graph_pickled_before_import_sources_were_kept_is_no_incremental_base(
    old: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = KnowledgeGraph()
    graph.__dict__ = {k: v for k, v in vars(graph).items() if "sources" not in k} | old  # as an older build pickled it
    manifest = {
        "be_commit_sha": "aaa111",
        "fe_commit_sha": "",
        "build_timestamp": "2026-01-01T00:00:00Z",
        "languages_off": [],
        "graph_format": GRAPH_FORMAT,  # current, so the missing sources are the only reason to rebuild
    }
    (tmp_path / "manifest.json").write_text(json.dumps({**manifest, "node_count": 0, "edge_count": 0, "symbol_names": []}))
    with (tmp_path / "graph.pickle").open("wb") as f:
        pickle.dump((graph, SymbolTable()), f, protocol=5)
    monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
    result = refresh(repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None)
    assert result == Fallback("The stored graph was built before its files' sources were kept")


@pytest.mark.parametrize("held", [False, True], ids=["a base class", "a class an attribute holds"])
@pytest.mark.parametrize(
    ("imports", "box"),
    [
        ("from shop.boxes import Box\nfrom shop.boxes import Box as Default", "Default"),
        ("from shop.boxes import Box as Default\nfrom shop.boxes import Box", "Box"),
        ("from shop import boxes\nimport shop.boxes as other", "other.Box"),
        ("import shop.boxes as other\nfrom shop import boxes", "boxes.Box"),
    ],
    ids=["alias second", "alias first", "module alias second", "module alias first"],
)
def test_a_thing_imported_under_two_names_keeps_both_after_an_update(tmp_path: Path, imports: str, box: str, held: bool) -> None:
    def base(repo: Repo) -> None:
        repo.write("shop/__init__.py", "")
        repo.write("shop/boxes.py", "class Box:\n    def __init__(self): pass\n")
        user = f"class Maker:\n    box = {box}\n    def make(self): self.box()\n" if held else f"class Crate({box}): pass\nCrate()\n"
        repo.write("maker.py", f"{imports}\n{user}")
        for n in range(6):
            repo.write(f"other{n}.py", "x = 1\n")

    step = run_replay(tmp_path, [("base", base), ("elsewhere", lambda repo: repo.write("other1.py", "x = 2\n"))])[1]
    assert step.incremental_path_taken
    linked = {(e.source_id, e.target_id.split(":")[1]) for e in step.full.get_edges(EdgeType.CALLS)}
    assert (("maker.py:Maker.make:Method", "Box") if held else ("maker.py:Crate:Class", "Box.__init__")) in linked
    assert step.diff.empty, step.diff.summary()
    assert step.strict == [], [str(v) for v in step.strict]
