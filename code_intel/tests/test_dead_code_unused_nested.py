"""A nested def its owner never reads is dead; one the owner calls, returns, passes or registers is not. The dead tool
lists every dead symbol once, private constants included.

A nested def is its own Function node, kept alive by its owner (pipeline/dead_code.py ``_nested_uses``) only when
the owner reads its name (pipeline/unused_nested.py). Each test pairs a def that must stay alive with one that is
really unused, so a rule cannot pass by keeping everything.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.mcp.tools.dead_code import dead_code_data
from code_intel.tests.graph_fixture import build_python_graph


def _dead_nested(graph: KnowledgeGraph, file_path: str) -> set[str]:
    """Qualified names (``outer.inner``) of the dead nested defs in *file_path*."""
    return {
        n.id.rsplit(":", 2)[1]
        for n in graph.iter_nodes()
        if n.file_path == file_path and (n.metadata or {}).get("nested_in") and (n.metadata or {}).get("dead_status") == "dead"
    }


def test_a_nested_def_its_owner_never_reads_is_dead_and_a_called_one_is_not(tmp_path: Path) -> None:
    src = (
        "def outer(items):\n"
        "    def unused(x):\n"
        "        return unused(x)\n"  # its own recursion is not a use
        "\n"
        "    def used(x):\n"
        "        return x\n"
        "\n"
        "    return [used(i) for i in items]\n"
        "\n\n"
        "outer([])\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_nested(graph, "app/core.py") == {"outer.unused"}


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
        "        return helper()\n\n\n"
        "factory()\ncallback(print)\nShop().method()\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_nested(graph, "app/core.py") == {"Shop.method.stale"}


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
        "        pass\n\n\n"
        "wrap(print)\nby_name('handler')\nrebinds()\n"
    )
    graph = build_python_graph(tmp_path, {"app/core.py": src})
    assert _dead_nested(graph, "app/core.py") == {"wrap.plain"}


def test_the_dead_tool_lists_each_dead_symbol_once(tmp_path: Path) -> None:
    """The shapes of the real private constants found dead on rich and code-intel: a column-index table read in part
    (code_intel/mcp/tools/context.py ``_COL_*``), an unused module-level prompt string (``_REFINE_PROMPT``) and two
    adjacent unused SVG constants (rich/_export_format.py ``_SVG_*``)."""
    core = (
        "_COL_ID = 0\n_COL_NAME = 1\n_COL_END_LINE = 2\n\n"
        '_REFINE_PROMPT = """\\\nRefine it.\n"""\n\n'
        '_SVG_FONT_FAMILY = "Fira Code"\n_SVG_CLASSES_PREFIX = "rich-svg"\n\n\n'
        "def name_of(row):\n"
        "    def stale():\n"
        "        pass\n"
        "    return row[_COL_NAME]\n"
    )
    graph = build_python_graph(tmp_path / "repo", {"app/core.py": core, "app/__main__.py": "from app.core import name_of\nname_of([])\n"})
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    rows = [r for r in dead_code_data(adapter)["confirmed"] if r["file_path"] == "app/core.py"]
    listed = Counter((r["name"], r["kind"]) for r in rows)
    assert listed == {
        ("_COL_ID", "Constant"): 1,
        ("_COL_END_LINE", "Constant"): 1,
        ("_REFINE_PROMPT", "Constant"): 1,
        ("_SVG_FONT_FAMILY", "Constant"): 1,
        ("_SVG_CLASSES_PREFIX", "Constant"): 1,
        ("stale", "Function"): 1,
    }
    assert len({r["id"] for r in rows}) == len(rows)
    only_functions = {r["name"] for r in dead_code_data(adapter, kind="function")["confirmed"]}
    assert "stale" in only_functions and "_COL_ID" not in only_functions


def _built(repo: Path, out: Path, *args: str) -> KnowledgeGraph:
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(out / "graph.db"), "--verbose", *args])
    assert result.exit_code == 0, result.output
    if "--incremental" in args:
        assert "Incremental build complete" in result.output and "falling back" not in result.output, result.output
    return load_graph(out)


def test_an_incremental_build_keeps_an_unchanged_files_nested_verdicts(git_repo, tmp_path: Path) -> None:
    """Only b.py changes; a.py is not re-read, yet its unused nested def stays dead and its used one alive."""
    repo = git_repo("shop")
    repo.write(
        "a.py", "def run():\n    def helper():\n        return 1\n\n    def used():\n        return 2\n\n    return used()\n\n\nrun()\n"
    )
    repo.write("b.py", "def go():\n    return 1\n")
    for name in "cdef":  # a change to 1 file in 6 stays under the share that makes --incremental fall back to full
        repo.write(f"{name}.py", f"def {name}():\n    return 0\n")
    repo.commit("initial")
    assert _dead_nested(_built(repo.path, tmp_path / "inc"), "a.py") == {"run.helper"}
    repo.write("b.py", "def go():\n    return 2\n")
    repo.commit("b changes")
    changed = _built(repo.path, tmp_path / "inc", "--incremental")
    clean = _built(repo.path, tmp_path / "clean")
    assert _dead_nested(changed, "a.py") == _dead_nested(clean, "a.py") == {"run.helper"}
