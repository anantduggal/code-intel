"""An incremental Python edit must preserve other languages' symbols, files and liveness inputs."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, run_replay


def _build(repo: Path, out: Path, *args: str) -> tuple[KnowledgeGraph, str]:
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(out / "graph.db"), "--verbose", *args])
    assert result.exit_code == 0, result.output
    return load_graph(out), result.output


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
