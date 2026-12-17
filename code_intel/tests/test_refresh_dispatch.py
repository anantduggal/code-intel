"""Override dispatch survives a refresh. A call on a receiver of a declared type (``self._remote: Catalog``) also
reaches every override of the method below that type; the call's edge carries the mark (``dispatch_from``) the
dispatch edges are derived from. Storage keeps one CALLS edge per caller and callee, and a refresh derives dispatch
again from what was stored, so when two call sites in one method reach the same method, the stored edge must carry
the mark of either: else every refresh drops those dispatch edges, even for an edit in an unrelated file."""

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay

CATALOG = {
    "shop/source/__init__.py": "",
    "shop/source/catalog.py": (
        "class Catalog:\n"
        "    def items(self) -> list[str]:\n"
        "        return []\n\n\n"
        "class Remote(Catalog):\n"
        "    def items(self) -> list[str]:\n"
        '        return ["remote"]\n\n\n'
        "class Router(Catalog):\n"
        "    def __init__(self, remote: Catalog) -> None:\n"
        "        self._remote = remote\n\n"
        "    def _source(self) -> Catalog:\n"
        "        return self._remote\n\n"
        "    def items(self) -> list[str]:\n"
        "        source = self._source()\n"
        "        if source is not self._remote:\n"
        "            return source.items()\n"
        "        return self._remote.items()\n"
    ),
    "shop/source/note.py": "def note() -> str:\n    return 'catalog'\n",
}
UNRELATED = {"shop/source/note.py": CATALOG["shop/source/note.py"] + "# nothing calls this\n"}
ITEMS = "shop/source/catalog.py:Router.items:Method"


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _dispatched(graph: KnowledgeGraph) -> set[str]:
    edges = graph.get_edges(edge_type=EdgeType.CALLS, source_id=ITEMS)
    return {e.target_id for e in edges if (e.metadata or {}).get("resolution_tier") == "override_dispatch"}


def test_dispatch_from_a_method_calling_its_base_twice_survives_a_refresh(tmp_path: Path) -> None:
    steps = run_replay(tmp_path, [("catalog", _writer(CATALOG)), ("unrelated", _writer(UNRELATED))])
    first, last = steps
    assert "shop/source/catalog.py:Remote.items:Method" in _dispatched(first.full)
    assert last.incremental_path_taken
    assert _dispatched(last.incremental) == _dispatched(last.full)
    for step in steps:
        calls = {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}
        assert not calls, (step.name, calls)
