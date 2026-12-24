"""A graph knows how it was built, so that an update of it by somebody else gives the same graph."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.options import BuildOptions
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import INITIAL_FILES, Repo


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.write("web/cart.ts", "export function total() {\n  return 1\n}\n")
    repo.commit("initial shop")
    return repo


def _build(repo: Repo, db: Path, *extra: str) -> str:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *extra])
    assert done.exit_code == 0, done.output
    return done.output


def _files(db: Path) -> set[str]:
    graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
    return {node.file_path for node in graph.iter_nodes() if node.start_line}


def test_the_options_kept_build_the_same_graph(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain, db = tmp_path / "plain" / "graph.db", tmp_path / "state" / "graph.db"
    _build(repo, plain)
    left_out = sorted(path for path in _files(plain) if path.endswith(".py"))[:2]
    monkeypatch.chdir(tmp_path)
    Path("patterns.txt").write_text(left_out[1] + "\n")
    _build(repo, db, "--exclude", left_out[0], "--exclude-file", "patterns.txt", "--no-language", "typescript")
    first = _files(db)
    assert first < _files(plain) - set(left_out) and "web/cart.ts" not in first

    monkeypatch.chdir(repo.path)  # "patterns.txt" names nothing here
    kept = BuildOptions.of(graph_dir(db)).arguments()
    assert "Nothing changed since the last build" in _build(repo, db, "--incremental", *kept)
    repo.write("web/cart.ts", "export function total() {\n  return 2\n}\n")
    repo.write(left_out[0], "def new():\n    return 1\n")
    _build(repo, db, "--incremental", *kept)
    assert _files(db) == first
    assert BuildOptions.of(graph_dir(db)).arguments() == kept


def test_a_graph_from_before_they_were_kept(repo: Repo, tmp_path: Path) -> None:
    db = tmp_path / "state" / "graph.db"
    _build(repo, db)
    assert BuildOptions.of(graph_dir(db)) == BuildOptions(repo=str(repo.path.resolve()))
    left_out = sorted(path for path in _files(db) if path.endswith(".py"))[0]
    _build(repo, db, "--exclude", left_out, "--no-language", "typescript")
    (graph_dir(db) / "build_options.json").unlink()
    assert BuildOptions.of(graph_dir(db)) == BuildOptions(exclude=(left_out,), no_language=("typescript",), repo=str(repo.path.resolve()))


def test_patterns_of_the_configuration_are_not_taken_for_the_users(repo: Repo, tmp_path: Path) -> None:
    """A graph from before the options were kept: its manifest does not say who left the files out."""
    db = tmp_path / "state" / "graph.db"
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["shop/cart/"]\n')
    _build(repo, db)
    assert not any(path.startswith("shop/cart/") for path in _files(db))
    (graph_dir(db) / "build_options.json").unlink()
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["nothing/"]\n')
    assert BuildOptions.of(graph_dir(db)).arguments() == []
