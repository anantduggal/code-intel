"""``from m import n`` binds what m binds as n, never a definition of that name elsewhere.

When n has no node in m, m's own source says what n is: m's import of it (followed to the definition), something m
assigns (the edge stays on m's file), or nothing at all, which raises ImportError when the import runs: the importing
file records it as an unbound import. Before, a name lookup across the repository bound the import, and every call
through it, to whatever else was named n (astropy: ``from .core import any``, core.py no longer binding ``any``,
went to a vendored configobj's ``any``)."""

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay

VENDOR = {
    "shop/vendor/__init__.py": "",
    "shop/vendor/configobj.py": "def any(seq):\n    return bool(seq)\n\n\ndef helpers():\n    return []\n",
}
ASCII = {
    **VENDOR,
    "shop/ascii/__init__.py": "",
    "shop/ascii/core.py": "import io\n\n\ndef read(text):\n    return io.StringIO(text)\n",
    "shop/ascii/rpc.py": "def connect():\n    return None\n",
    "shop/ascii/rpc.pyi": "class Stub: ...\n\ndef connect() -> Stub: ...\n",  # generated: Stub only in the stub
    "shop/ascii/basic.py": (
        "from .core import io, any, read\nfrom .rpc import Stub\n\n\ndef has_rows(text):\n    return any(read(text).readlines())\n"
    ),
}
REEXPORT = {
    **VENDOR,
    "shop/tools/__init__.py": "",
    "shop/tools/_impl.py": "def helpers():\n    return ['trim']\n",
    "shop/tools/_cache.py": "def helpers():\n    return []\n",  # nearer by name order than _impl.py
    "shop/tools/api.py": "from ._impl import helpers\n",
    "shop/tools/use.py": "from shop.tools.api import helpers\n\n\ndef names():\n    return helpers()\n",
}
ASSIGNED = {
    **VENDOR,
    "shop/conf/__init__.py": "class Config:\n    pass\n\n\nhelpers = Config()\n",
    "shop/conf/use.py": "from shop.conf import helpers\n\n\ndef read():\n    return helpers\n",
}
# Before the change core.py still has its ``any`` shim; the change removes it.
WITH_SHIM = {**ASCII, "shop/ascii/core.py": ASCII["shop/ascii/core.py"] + "\n\ndef any(seq):\n    return bool(seq)\n"}
SHIM_REMOVED = {"shop/ascii/core.py": ASCII["shop/ascii/core.py"]}


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _full(tmp_path: Path, files: dict[str, str]) -> KnowledgeGraph:
    return run_replay(tmp_path, [("tree", _writer(files))])[-1].full


def _targets(graph: KnowledgeGraph, source_id: str, edge_type: EdgeType) -> set[str]:
    return {e.target_id for e in graph.get_edges(edge_type=edge_type, source_id=source_id)}


def _unbound(graph: KnowledgeGraph, file_id: str) -> list[dict]:
    node = graph.get_node(file_id)
    assert node is not None
    return (node.metadata or {}).get("unbound_imports", [])


def test_an_import_of_a_name_its_module_does_not_bind_is_unbound_not_bound_elsewhere(tmp_path: Path) -> None:
    graph = _full(tmp_path, ASCII)
    basic = "shop/ascii/basic.py:basic.py:File"
    assert "shop/vendor/configobj.py:any:Function" not in _targets(graph, basic, EdgeType.IMPORTS)
    assert "shop/vendor/configobj.py:any:Function" not in _targets(graph, "shop/ascii/basic.py:has_rows:Function", EdgeType.CALLS)
    assert _unbound(graph, basic) == [{"line": 1, "module": ".core", "name": "any"}]  # io is core's ``import io``


def test_an_import_follows_its_modules_own_import_to_the_definition(tmp_path: Path) -> None:
    graph = _full(tmp_path, REEXPORT)
    assert _targets(graph, "shop/tools/use.py:use.py:File", EdgeType.IMPORTS) == {"shop/tools/_impl.py:helpers:Function"}
    assert _targets(graph, "shop/tools/use.py:names:Function", EdgeType.CALLS) == {"shop/tools/_impl.py:helpers:Function"}


def test_an_import_of_a_name_its_module_assigns_stays_on_that_module(tmp_path: Path) -> None:
    graph = _full(tmp_path, ASSIGNED)
    use = "shop/conf/use.py:use.py:File"
    assert _targets(graph, use, EdgeType.IMPORTS) == {"shop/conf/__init__.py:__init__.py:File"}
    assert _unbound(graph, use) == []


def test_a_refresh_that_removes_the_name_records_the_import_as_a_full_build_does(tmp_path: Path) -> None:
    steps = run_replay(tmp_path, [("shim", _writer(WITH_SHIM)), ("shim removed", _writer(SHIM_REMOVED))])
    first, last = steps
    basic = "shop/ascii/basic.py:basic.py:File"
    assert "shop/ascii/core.py:any:Function" in _targets(first.full, basic, EdgeType.IMPORTS)
    assert last.incremental_path_taken
    assert _unbound(last.incremental, basic) == _unbound(last.full, basic) == [{"line": 1, "module": ".core", "name": "any"}]
    assert not {k for k in last.diff.missing_edges | last.diff.stale_edges if k[2] in ("IMPORTS", "CALLS")}
