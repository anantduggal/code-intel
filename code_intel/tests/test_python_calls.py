"""A bare Python call binds only to a Python definition. Call tracing's last resort matches a bare call ``f()`` to a
function or class named ``f`` anywhere in the repository. A full build traces Python with the repository's Go
already loaded but before its TypeScript; a refresh holds every language. So without the rule a full build bound
Python calls to Go functions, and a refresh also to TypeScript classes (dify: ``raise TimeoutError(...)`` to a
TypeScript ``class TimeoutError``), and the two builds disagreed."""

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, load, run_replay

PICK = {
    "shop/__init__.py": "",
    "shop/pick.py": ('def pick(code: str) -> str:\n    if not code:\n        raise TimeoutError("no such language")\n    return code\n'),
    "web/errors.ts": "export class TimeoutError {}\n",
}
COMMENT = {"shop/pick.py": PICK["shop/pick.py"] + "# codes are ISO 639-1\n"}
SETTINGS = {
    "shop/__init__.py": "",
    "shop/load.py": "def load():\n    return Default()\n",
    "svc/go.mod": "module svc\n\ngo 1.22\n",
    "svc/settings.go": "package svc\n\nfunc Default() int { return 1 }\n",
}


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _foreign_calls(graph: KnowledgeGraph, caller: str) -> set[str]:
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=caller)
    return {e.target_id for e in calls if not e.target_id.split(":", 1)[0].endswith((".py", ".pyi"))}


def test_a_refreshed_python_call_binds_no_typescript_class(tmp_path: Path) -> None:
    last = run_replay(tmp_path, [("pick", _writer(PICK)), ("comment", _writer(COMMENT))])[-1]
    assert last.incremental_path_taken
    assert not _foreign_calls(last.incremental, "shop/pick.py:pick:Function")
    assert not {k for k in last.diff.missing_edges | last.diff.stale_edges if k[2] == "CALLS"}


def test_a_python_call_binds_no_go_function(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "state" / "graph.db"
    _writer(SETTINGS)(repo)
    repo.commit("settings")
    build(repo.path, db, incremental=False)
    graph = load(db)
    assert graph.get_node("svc/settings.go:Default:Function")  # it is there to be taken for the Python name
    assert not _foreign_calls(graph, "shop/load.py:load:Function")
