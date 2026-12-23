"""The default CLI scope and the review of the same tracked tree must agree."""

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph_diff import load_graph
from code_intel.review import snapshot


def _files(graph):
    return {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}


@pytest.mark.parametrize("python_only", [True, False])
def test_same_tree_same_files_in_cli_and_review(git_repo, tmp_path, python_only):
    repo = git_repo()
    repo.write("src/main.py", "def keep(): return 7\n")
    repo.write("src/client.ts", "export function send() { return 1; }\n")
    repo.write("src/vendor/drop.py", "def drop(): return 1\n")
    repo.write("src/tracked.py", "def tracked(): return 2\n")
    repo.write("src/generated_pb2.py", "def generated(): pass\n")
    repo.write("outside/skip.py", "def skip(): pass\n")
    repo.commit("track before ignoring")
    repo.write(".gitignore", "src/tracked.py\n")
    config = '[include]\npatterns = ["src/**"]\n[exclude]\npatterns = ["vendor/"]\n'
    if python_only:
        config += '[languages]\nenabled = ["python"]\n'
    repo.write(".code-intel.toml", config)
    sha = repo.commit("set scope")
    output = tmp_path / "cli"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(output / "graph.db")])
    assert result.exit_code == 0, result.output
    with snapshot.SnapshotBuilder(repo.path) as builder:
        side = builder.at(sha)
        assert _files(side.graph) == _files(load_graph(output))
        assert {"src/main.py", "src/generated_pb2.py", "src/tracked.py"} <= _files(side.graph)
        assert not {"src/vendor/drop.py", "outside/skip.py"} & _files(side.graph)
        assert ("typescript" in snapshot.parsed_languages(side)) == (not python_only)
