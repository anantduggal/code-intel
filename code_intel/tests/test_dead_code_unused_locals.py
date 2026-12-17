"""Nested functions and private module constants nothing reads are dead; the ones something reads are not.

The parser makes no graph node for either, so the call graph cannot judge them (pipeline/unused_locals.py). Each test
pairs a definition that must stay alive with one that is really unused, so a rule cannot pass by keeping everything.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.mcp.tools.dead_code import dead_code_data
from code_intel.tests.graph_fixture import build_python_graph


def _dead_locals(graph: KnowledgeGraph, file_path: str) -> dict[str, int]:
    """qualname -> line of each dead nested function or private constant in *file_path*."""
    node = next(n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == file_path)
    return {qualname: line for _kind, qualname, line, _end, _why in (node.metadata or {}).get("dead_locals", [])}


def test_a_nested_def_nothing_calls_is_dead_and_a_called_one_is_not(tmp_path: Path) -> None:
    src = (
        "def outer(items):\n"
        "    def unused(x):\n"
        "        return unused(x)\n"  # its own recursion is not a use
        "\n"
        "    def used(x):\n"
        "        return x\n"
        "\n"
        "    return [used(i) for i in items]\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_locals(graph, "app/core.py") == {"outer.<locals>.unused": 2}


def test_returned_passed_or_registered_nested_defs_are_alive(tmp_path: Path) -> None:
    src = (
        "import atexit\n\n\n"
        "def factory():\n"
        "    def made():\n"
        "        return 1\n"
        "    return made\n\n\n"
        "def callback(run):\n"
        "    def on_done():\n"
        "        pass\n"
        "    run(on_done)\n"
        "    def at_exit():\n"
        "        pass\n"
        "    atexit.register(at_exit)\n"
        "    def by_closure():\n"
        "        pass\n"
        "    return lambda: by_closure()\n\n\n"
        "class Shop:\n"
        "    def method(self):\n"
        "        def helper():\n"
        "            pass\n"
        "        def stale():\n"
        "            pass\n"
        "        return helper()\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_locals(graph, "app/core.py") == {"Shop.method.<locals>.stale": 26}


def test_decorated_dynamic_scope_and_rebound_nested_defs_are_alive(tmp_path: Path) -> None:
    src = (
        "import functools\n\n\n"
        "def wrap(fn):\n"
        "    @functools.wraps(fn)\n"
        "    def inner(*a):\n"
        "        return fn(*a)\n"
        "    def plain():\n"
        "        pass\n"
        "    return fn\n\n\n"
        "def by_name(name):\n"
        "    def handler():\n"
        "        pass\n"
        "    return locals()[name]\n\n\n"
        "def rebinds():\n"
        "    global hook\n"
        "    def hook():\n"
        "        pass\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_locals(graph, "app/core.py") == {"wrap.<locals>.plain": 8}


def test_a_private_constant_nothing_reads_is_dead_and_a_read_one_is_not(tmp_path: Path) -> None:
    src = (
        '_UNUSED = "x"\n'
        "_USED = 2\n"
        "_IN_FSTRING = 3\n"
        "_lower = 4\n"  # not a constant name: out of scope
        "_T = 5\n"  # one letter: the parser's pattern needs two
        "PUBLIC = 6\n"  # the graph has a node for it
        "\n\n"
        "def f():\n"
        '    return _USED, f"{_IN_FSTRING}"\n'
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_locals(graph, "app/core.py") == {"_UNUSED": 1}


def test_a_private_constant_another_module_imports_or_reads_is_alive(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/settings.py": "_IMPORTED = 1\n_READ_AS_ATTRIBUTE = 2\n_UNUSED = 3\n_GLOBAL = 4\n\n\ndef reset():\n    global _GLOBAL\n    _GLOBAL = 0\n",
        "app/a.py": "from app.settings import _IMPORTED\n\nprint(_IMPORTED)\n",
        "app/b.py": "from app import settings\n\nprint(settings._READ_AS_ATTRIBUTE)\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _dead_locals(graph, "app/settings.py") == {"_UNUSED": 3}


def test_dead_locals_are_listed_by_the_tool(tmp_path: Path) -> None:
    src = "_UNUSED = 1\n\n\ndef outer():\n    def stale():\n        pass\n    return 0\n"
    graph = build_python_graph(tmp_path / "repo", {"app/core.py": src, "app/__main__.py": "from app.core import outer\nouter()\n"})
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    data = dead_code_data(adapter)
    names = {(s["name"], s["kind"]) for s in data["confirmed"]}
    assert {("_UNUSED", "Constant"), ("outer.<locals>.stale", "Function")} <= names
    only_constants = {s["name"] for s in dead_code_data(adapter, kind="constant")["confirmed"]}
    assert "outer.<locals>.stale" not in only_constants and "_UNUSED" in only_constants


def _built(repo: Path, out: Path, *args: str) -> KnowledgeGraph:
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(out / "graph.db"), "--verbose", *args])
    assert result.exit_code == 0, result.output
    if "--incremental" in args:
        assert "Incremental build complete" in result.output and "falling back" not in result.output, result.output
    return load_graph(out)


def test_an_incremental_build_rejudges_unchanged_files_against_the_changed_ones(git_repo, tmp_path: Path) -> None:
    """Only b.py changes, yet a.py's private constant turns alive because b.py now imports it; a.py's unused nested
    function stays dead although a.py was not re-read."""
    repo = git_repo("shop")
    repo.write("a.py", "_LIMIT = 3\n\n\ndef run():\n    def helper():\n        return 1\n\n    return 2\n")
    repo.write("b.py", "def go():\n    return 1\n")
    for name in "cdef":  # a change to 1 file in 6 stays under the share that makes --incremental fall back to full
        repo.write(f"{name}.py", f"def {name}():\n    return 0\n")
    repo.commit("initial")
    assert _dead_locals(_built(repo.path, tmp_path / "inc"), "a.py") == {"_LIMIT": 1, "run.<locals>.helper": 5}
    repo.write("b.py", "from a import _LIMIT\n\n\ndef go():\n    return _LIMIT\n")
    repo.commit("b reads a's constant")
    changed = _built(repo.path, tmp_path / "inc", "--incremental")
    clean = _built(repo.path, tmp_path / "clean")
    assert _dead_locals(changed, "a.py") == _dead_locals(clean, "a.py") == {"run.<locals>.helper": 5}
