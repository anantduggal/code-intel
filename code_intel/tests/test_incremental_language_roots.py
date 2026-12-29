"""An incremental Python edit must preserve other languages' symbols, files and liveness inputs."""

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.commands import open_graph
from code_intel.cli_graph.queries import callers_data
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, run_replay, stored_db_diff
from pipeline import ts_file_walker


def _build(repo: Path, out: Path, *args: str) -> tuple[KnowledgeGraph, str]:
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(out / "graph.db"), "--verbose", *args])
    assert result.exit_code == 0, result.output
    return load_graph(out), result.output


@pytest.mark.parametrize("layout", ["sibling", "inside", "own", "Python only"])
def test_a_real_frontend_folder_survives_an_update(tmp_path: Path, layout: str) -> None:
    repo = Repo(tmp_path / "repo")
    web = Repo(tmp_path / "web") if layout == "sibling" else repo
    prefix = "" if web is not repo else "frontend/"
    side = ["--frontend", str(web.path / prefix)] if layout in ("sibling", "inside") else []
    server = "frontend/src/server.py"
    callers = {f"{server}:encode:Function": "items"}
    source = "import json\n\n\ndef encode():\n    return json.dumps(1)\n\n\ndef items():\n    return encode()\n"
    repo.write(server, source)
    for n in range(12):
        repo.write(f"pad{n}.py", f"x = {n}\n")
    if web is not repo:  # Same graph paths, different files. Only the repository supplies Python and only web supplies TS.
        web.write("src/server.py", "def wrong(): pass\n")
        repo.write("frontend/src/price.ts", "export function wrong() {}\n")
    if layout != "Python only":
        callers["frontend/src/price.ts:bill:Function"] = "pay"
        web.write(prefix + "src/price.ts", "export function bill() { return 1 }\n")
        web.write(prefix + "src/pay.ts", 'import { bill } from "./price"\nexport function pay() { return bill() }\n')
    repo.commit("base")
    if web is not repo:
        web.commit("base")
    kept = tmp_path / "kept"
    _build(repo.path, kept, *side)

    def check(step: str, *changed_ts: str) -> None:
        repo.git("add", "-A")
        if web is not repo:
            web.git("add", "-A")
        with patch.object(ts_file_walker, "count_lines", wraps=ts_file_walker.count_lines) as count:
            graph, output = _build(repo.path, kept, "--incremental", *side)
        assert "Incremental build complete" in output and "falling back" not in output, output
        assert [call.args[0] for call in count.call_args_list] == [web.path / prefix / path for path in changed_ts]
        fresh = tmp_path / step
        _build(repo.path, fresh, *side)
        updated, clean = kept / "graph.db", fresh / "graph.db"
        assert stored_db_diff(updated, clean) == ""
        encode = graph.get_node(f"{server}:encode:Function")
        assert encode is not None and (encode.metadata or {}).get("dead_status") == "dead"
        with open_graph(str(updated)) as a, open_graph(str(clean)) as b:
            for symbol, caller in callers.items():
                answer = callers_data(a, symbol)
                assert answer == callers_data(b, symbol)
                assert [row["name"] for row in answer["callers"]] == [caller]

    if web is not repo:
        web.write("src/price.ts", "export function bill() { return 42 }\n")
        check("client", "src/price.ts")
    repo.write(server, source.replace("dumps(1)", "dumps(42)"))
    check("edit")
    repo.write("frontend/new/extra.py", "def extra(): pass\n")
    if layout != "Python only":
        web.write(prefix + "new/extra.ts", "export function extraTS() {}\n")
        check("add", "new/extra.ts")
    else:
        check("add")
    (repo.path / "frontend/new/extra.py").unlink()
    if layout != "Python only":
        (web.path / prefix / "new/extra.ts").unlink()
    check("remove")


def _facts(graph: KnowledgeGraph) -> dict:
    return {
        node.id: {key: value for key, value in (node.metadata or {}).items() if key.startswith(("alive_", "dead_"))}
        for node in graph.iter_nodes()
        if node.file_path.endswith((".rs", ".java"))
    }


@pytest.mark.parametrize("disabled", [(), ("--no-language", "java")])
def test_python_edit_keeps_only_the_enabled_languages_files_and_roots(git_repo, tmp_path: Path, disabled: tuple[str, ...]) -> None:
    pytest.importorskip("tree_sitter_java")
    pytest.importorskip("tree_sitter_rust")
    repo = git_repo("shop")
    repo.write("pricing.py", "def tax():\n    return 1\n")
    repo.write("totals.py", "def total():\n    return 2\n")
    repo.write("src/Store.java", "class Store { private void update() {} }")
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("src/main.rs", "fn main() { register(checkout); }\nfn register(_: fn()) {}\nfn checkout() {}\nfn spare() {}\n")
    repo.commit("initial")
    _build(repo.path, tmp_path / "inc", *disabled)
    repo.write("pricing.py", "def tax():\n    return 3\n")
    repo.commit("change only Python")
    changed, output = _build(repo.path, tmp_path / "inc", "--incremental", *disabled)
    assert "Incremental build complete" in output and "falling back" not in output, output
    clean, _ = _build(repo.path, tmp_path / "clean", *disabled)
    expected = _facts(clean)
    assert "src/main.rs:main.rs:File" in expected
    assert expected["src/main.rs:checkout:Function"]["dead_status"] == "alive"
    assert ("src/Store.java:Store.java:File" in expected) == (not disabled)
    assert _facts(changed) == expected


def test_a_c_file_leaves_the_nodes_of_other_languages_as_they_were(tmp_path: Path) -> None:
    """The C step wrote an empty metadata dict on every node that had none; an update of a Python file wrote none."""

    pytest.importorskip("tree_sitter_c")

    def files(repo: Repo) -> None:
        repo.write("native.c", "int twice(int x) { return 2 * x; }\n")
        repo.write("a.py", "import json\n\n\ndef dump():\n    return json.dumps(1)\n")
        for name in "bcd":
            repo.write(f"{name}.py", "x = 1\n")

    def edit(repo: Repo) -> None:
        repo.write("a.py", "import json\n\n\ndef dump():\n    return json.dumps(2)\n")

    _, after = run_replay(tmp_path, [("files", files), ("edit", edit)])
    assert after.incremental_path_taken
    assert after.strict == [], [str(v) for v in after.strict]


@pytest.mark.parametrize(
    "python",
    ["import os\n\n\ndef where():\n    return os.getcwd()\n", "def where():\n    return 1\n"],
    ids=["still imports it", "no longer imports it"],
)
def test_a_module_two_languages_import_stays_as_a_full_build_stores_it(tmp_path: Path, python: str) -> None:
    pytest.importorskip("tree_sitter_go")

    def files(repo: Repo) -> None:
        repo.write("go.mod", "module example.com/x\n\ngo 1.22\n")
        repo.write("main.go", 'package main\n\nimport "os"\n\nfunc main() { os.Exit(0) }\n')
        repo.write("a.py", "import os\n\n\ndef where():\n    return os.name\n")
        for name in "bcd":
            repo.write(f"{name}.py", "x = 1\n")

    _, after = run_replay(tmp_path, [("files", files), ("edit", lambda repo: repo.write("a.py", python))])
    assert after.incremental_path_taken
    assert after.strict == [], [str(v) for v in after.strict]
