"""A graph knows how it was built, so that an update of it by somebody else gives the same graph."""

import json
from contextlib import AbstractContextManager
from dataclasses import asdict
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.options import BuildOptions
from code_intel.freshness.revisions import RevisionStore, graph_dir
from code_intel.graph_diff import load_graph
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
    graph = load_graph(graph_dir(db))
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


def _as_before_they_were_kept(graph: Path) -> None:
    (graph / "build_options.json").unlink()
    manifest = json.loads((graph / "manifest.json").read_text())
    del manifest["options"]
    (graph / "manifest.json").write_text(json.dumps(manifest))


def test_a_build_that_finds_its_work_done_says_its_options_once(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another build of the same code published while it waited for the lock, so it publishes a copy of that graph."""
    db = tmp_path / "state" / "graph.db"
    options = ("--exclude", "shop/order.py", "--incremental", "--wait")
    _build(repo, db, *options)
    really, others = RevisionStore.lock, []

    def lock(store: RevisionStore, wait: bool = False) -> AbstractContextManager[None]:
        if not others:
            others.append(db)
            others[0] = graph_dir(db)
            _build(repo, db, *options)
            others.append(graph_dir(db))
        return really(store, wait)

    monkeypatch.setattr(RevisionStore, "lock", lock)
    for n in range(2):
        repo.write("web/cart.ts", f"export function total() {{\n  return {n + 2}\n}}\n")
        others.clear()
        assert "Nothing changed since the last build" in _build(repo, db, *options)
        before, other = others
        assert len({before, other, graph_dir(db)}) == 3
        text = (graph_dir(db) / "manifest.json").read_text()
        assert [name for name, _ in json.loads(text, object_pairs_hook=lambda pairs: pairs)].count("options") == 1
        assert BuildOptions.of(graph_dir(db)).exclude == ("shop/order.py",)


@pytest.mark.parametrize("manifest", [None, "[]", "{"])
def test_options_beside_no_manifest(tmp_path: Path, manifest: str | None) -> None:
    """The other file has them then. Without a manifest the graph is not current, and the next build makes it anew."""
    if manifest is not None:
        (tmp_path / "manifest.json").write_text(manifest)
    BuildOptions(exclude=("vendor/",)).save(tmp_path, tmp_path)
    assert BuildOptions.said_of(tmp_path) == BuildOptions(exclude=("vendor/",))
    assert manifest is None or (tmp_path / "manifest.json").read_text() == manifest


def test_options_from_before_the_place_of_the_project_was_kept(tmp_path: Path) -> None:
    options = BuildOptions(exclude=("vendor/",), config="/settings.toml")
    (tmp_path / "build_options.json").write_text(json.dumps(asdict(options)))
    assert BuildOptions.said_of(tmp_path) == options


def test_a_graph_from_before_they_were_kept(repo: Repo, tmp_path: Path) -> None:
    db = tmp_path / "state" / "graph.db"
    _build(repo, db)
    assert BuildOptions.of(graph_dir(db)) == BuildOptions(repo=str(repo.path.resolve()))
    left_out = sorted(path for path in _files(db) if path.endswith(".py"))[0]
    _build(repo, db, "--exclude", left_out, "--no-language", "typescript")
    _as_before_they_were_kept(graph_dir(db))
    assert BuildOptions.of(graph_dir(db)) == BuildOptions(exclude=(left_out,), no_language=("typescript",), repo=str(repo.path.resolve()))


def test_patterns_of_the_configuration_are_not_taken_for_the_users(repo: Repo, tmp_path: Path) -> None:
    """A graph from before the options were kept: its manifest does not say who left the files out."""
    db = tmp_path / "state" / "graph.db"
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["shop/cart/"]\n')
    _build(repo, db)
    assert not any(path.startswith("shop/cart/") for path in _files(db))
    _as_before_they_were_kept(graph_dir(db))
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["nothing/"]\n')
    assert BuildOptions.of(graph_dir(db)).arguments() == []
