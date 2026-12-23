"""A file typed through another file's imports is traced again only when those imports now bind something else.

``import stock`` then ``stock.other()`` reads the package's imports. An edit of stock/a.py resolves the package's imports
again (one of them follows a.py's own import), and they bind what they bound: the file that reads the package has nothing
new to see. Django's ``django/db/models/__init__.py`` is such a package: an edit of ``query.py`` traced 219 more files
through it. Each replay checks the incremental build against a full build of the same commit, on every stored column.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType
from code_intel.freshness import refresh
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay
from pipeline.symbol_table import SymbolTable

A = "from stock.b import helper\n\n\nclass Cart:\n    def total(self):\n        return {total}\n"
BASE = {
    "stock/__init__.py": "from stock.a import helper\nfrom stock.c import other\n",
    "stock/a.py": A.format(total=1),
    "stock/b.py": "def helper():\n    return 1\n",
    "stock/c.py": "def other():\n    return 1\n\n\ndef helper():\n    return 2\n",
    "use.py": "import stock\n\n\ndef run():\n    return stock.other()\n\n\ndef help_():\n    return stock.helper()\n",
}


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The files each incremental build traces."""
    seen: list[set[str]] = []
    real = refresh.trace_calls

    def spy(
        graph: KnowledgeGraph, symbols: SymbolTable, root: Path, changed_files: Iterable[str] | None = None, **more: Any
    ) -> KnowledgeGraph:
        files = set(changed_files or ())
        seen.append(files)
        return real(graph, symbols, root, changed_files=files, **more)

    monkeypatch.setattr(refresh, "trace_calls", spy)
    return seen


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _replay(tmp_path: Path, base: dict[str, str], *edits: dict[str, str]) -> list[StepResult]:
    steps = run_replay(tmp_path, [("base", _writer(base)), *((f"edit {n}", _writer(e)) for n, e in enumerate(edits))])
    for step in steps:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.strict == [], (step.name, [str(v) for v in step.strict])
        assert step.db_diff == "", (step.name, step.db_diff)
        for path in step.tracked:
            assert step.incremental.files_reading({path}) == step.full.files_reading({path}), (step.name, path)
        assert step.incremental.import_digests(step.tracked) == step.full.import_digests(step.tracked), step.name
    assert all(step.incremental_path_taken for step in steps[1:])
    return steps


def _calls(graph: KnowledgeGraph, caller: str) -> set[str]:
    return {e.target_id for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.source_id == caller}


def test_readers_of_a_package_wait_for_its_imports_to_change(tmp_path: Path, traced: list[set[str]]) -> None:
    edits = [{"stock/a.py": A.format(total=2)}, {"stock/a.py": A.format(total=3) + "\n\ndef more():\n    return 1\n"}]
    _replay(tmp_path, BASE, *edits)
    assert len(traced) >= len(edits)
    for files in traced[-len(edits) :]:
        assert {"stock/a.py", "stock/__init__.py"} <= files
        assert "use.py" not in files


def test_readers_of_a_package_follow_an_import_that_moved(tmp_path: Path, traced: list[set[str]]) -> None:
    moved = {"stock/a.py": A.format(total=1).replace("stock.b", "stock.c")}
    first, last = _replay(tmp_path, BASE, moved)
    assert _calls(first.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function"}
    assert _calls(last.incremental, "use.py:help_:Function") == {"stock/c.py:helper:Function"}
    assert "use.py" in traced[-1]


def test_readers_of_a_package_follow_a_name_that_gets_another_choice(tmp_path: Path, traced: list[set[str]]) -> None:
    """The imports resolve to what they did. What else the name may be stands beside them (decision 0149)."""
    either = "try:\n    from stock.c import helper\nexcept ImportError:\n    from stock.b import helper\n"
    first, last = _replay(tmp_path, BASE, {"stock/a.py": A.format(total=1).replace("from stock.b import helper\n", either)})
    assert _calls(first.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function"}
    assert _calls(last.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function", "stock/c.py:helper:Function"}
    assert "use.py" in traced[-1]


def test_readers_follow_an_import_that_binds_only_after_the_edit(tmp_path: Path) -> None:
    base = {
        "stock/__init__.py": "",
        "stock/a.py": "LIMIT = 1\n",
        "stock/box.py": "from stock.a import Cart\n\n\nclass Box:\n    cart: Cart\n",
        "use.py": "from stock.box import Box\n\n\ndef run(b: Box):\n    return b.cart.total()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/a.py": "LIMIT = 1\n\n\nclass Cart:\n    def total(self):\n        return 1\n"})
    assert _calls(last.incremental, "use.py:run:Function") == {"stock/a.py:Cart.total:Method"}


def test_imports_without_a_kept_digest_count_as_moved(tmp_path: Path, traced: list[set[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph stored before digests were kept: every reader of a redone file's imports is traced, as it used to be."""
    monkeypatch.setattr(KnowledgeGraph, "import_digests", lambda _self, files: dict.fromkeys(files))
    run_replay(tmp_path, [("base", _writer(BASE)), ("edit", _writer({"stock/a.py": A.format(total=2)}))])
    assert "use.py" in traced[-1]


def test_two_names_from_one_module_are_told_apart(tmp_path: Path, traced: list[set[str]]) -> None:
    """Storage keeps one edge per (file, target), so the stored edges of ``from stock.a import LOW, HIGH`` are fewer than
    the resolved ones. That is no move."""
    base = {**BASE, "stock/__init__.py": BASE["stock/__init__.py"] + "from stock.a import LOW, HIGH\n"}
    base["stock/a.py"] += "\nif True:\n    LOW = 1\n    HIGH = 2\n"
    _replay(tmp_path, base, {"stock/a.py": base["stock/a.py"].replace("return 1", "return 2")})
    assert "stock/__init__.py" in traced[-1]
    assert "use.py" not in traced[-1]


@pytest.mark.parametrize("names", ["*", "Cart"])
def test_an_import_through_a_package_follows_a_module_that_is_new(tmp_path: Path, names: str) -> None:
    """stock/__init__.py takes Cart from stock.box, which only now becomes a package. Neither the new file nor use.py names
    the other: what leads from one to the other is what stock/__init__.py imports."""
    base = {
        "stock/__init__.py": f"from .box import {names}\n",
        "stock/box/core.py": "class Cart:\n    def total(self):\n        return 1\n",
        "use.py": "from stock import Cart\n\n\ndef run():\n    return Cart().total()\n",
        "again.py": "from use import Cart\n\n\ndef more():\n    return Cart().total()\n",
    }
    steps = _replay(tmp_path, base, {"stock/box/__init__.py": "from .core import Cart\n"})
    total = "stock/box/core.py:Cart.total:Method"
    assert [total in _calls(steps[-1].incremental, caller) for caller in ("use.py:run:Function", "again.py:more:Function")] == [True, True]


#: a file with an import of two choices and a call on ``self`` that nothing answers: each is an entry stored with the file
DECODER = """from errors import Broken

try:
    import fast as codec
except ImportError:
    import slow as codec


class Decoder:
    def decode(self, data):
        return self.unpack(data)
"""


@pytest.mark.parametrize(
    "errors",
    ["class Broken(Exception):\n    code = 2\n", "from slow import Broken\n", "Other = 1\n"],
    ids=["its imports bind what they bound", "an import now leads elsewhere", "an import binds nothing"],
)
def test_what_is_stored_with_a_file_keeps_its_order(tmp_path: Path, errors: str) -> None:
    base = {
        "errors.py": "class Broken(Exception):\n    code = 1\n",
        "fast.py": "def go():\n    return 1\n",
        "slow.py": "class Broken(Exception):\n    pass\n\n\ndef go():\n    return 2\n",
        "decoder.py": DECODER,
    }
    _replay(tmp_path, base, {"errors.py": errors}, {"errors.py": base["errors.py"]})
