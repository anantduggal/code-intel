"""SPEED #5: an incremental build with nothing to do returns at once and leaves the stored graph untouched."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import INITIAL_FILES, Repo

FAST = "Nothing changed since the last build"


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def _shop(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    return repo


def _build(repo: Repo, db: Path, *extra: str):
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *extra])
    assert res.exit_code == 0, res.output
    return res


def _digests(state: Path) -> dict[str, str]:
    return {str(p.relative_to(state)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(state.rglob("*")) if p.is_file()}


@pytest.fixture
def built(tmp_path: Path) -> tuple[Repo, Path]:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    return repo, db


def test_noop_returns_fast_and_leaves_the_graph_byte_identical(built, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db = built
    before = _digests(db.parent)

    def no_load(*args, **kwargs):
        raise AssertionError("the no-op path must not load the graph")

    monkeypatch.setattr("code_intel.cli.KnowledgeGraph.deserialize", no_load)
    t = time.process_time()  # what it works, not how long the machine lets it wait
    res = _build(repo, db, "--incremental")
    worked = time.process_time() - t
    assert FAST in res.output and "Incremental build complete" in res.output
    assert worked < 1.0, worked
    assert _digests(db.parent) == before
    assert "credential" not in res.output.lower()  # the gate's quiet no-op


def _assert_rebuilds(repo: Repo, db: Path, *extra: str) -> str:
    res = _build(repo, db, "--incremental", *extra)
    assert FAST not in res.output, res.output
    return res.output


def test_a_new_commit_rebuilds(built) -> None:
    repo, db = built
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    out = _assert_rebuilds(repo, db)
    assert "files changed" in out
    assert FAST in _build(repo, db, "--incremental").output  # and then it is a no-op again


def test_a_changed_config_file_rebuilds(built) -> None:
    repo, db = built
    (repo.path / ".code-intel.toml").write_text('[exclude]\npatterns = ["vendor/"]\n')
    _assert_rebuilds(repo, db)


def test_a_tool_version_bump_rebuilds(built, monkeypatch: pytest.MonkeyPatch) -> None:
    import code_intel

    repo, db = built
    monkeypatch.setattr(code_intel, "__version__", code_intel.__version__ + ".post1")
    _assert_rebuilds(repo, db)



def test_a_graph_format_bump_rebuilds_in_full(built, monkeypatch: pytest.MonkeyPatch) -> None:
    """A parser change at the same tool version (e.g. nested defs as nodes) must not no-op onto an old-shape graph,
    nor refresh it: an incremental build re-does only the changed files, and every other file would keep the old
    shape."""
    import pipeline

    repo, db = built
    monkeypatch.setattr(pipeline, "GRAPH_FORMAT", pipeline.GRAPH_FORMAT + 1)
    out = _assert_rebuilds(repo, db)
    assert "The stored graph uses a different format -- falling back to full build" in out
    assert FAST in _build(repo, db, "--incremental").output  # the full build recorded the new format


def test_a_small_update_indexes_only_what_it_changed(built, monkeypatch: pytest.MonkeyPatch) -> None:
    """The search indexes are updated in place, unlike the database: both get the ids that an update changed."""
    import search.build

    repo, db = built
    write, asked = search.build.write_segments, []

    def spy(path, documents, *, incremental, dirty, **more):
        asked.append((path.name, incremental, len(dirty or ()), len(documents)))
        return write(path, documents, incremental=incremental, dirty=dirty, **more)

    monkeypatch.setattr(search.build, "write_segments", spy)
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    assert "Storage delta:" in _assert_rebuilds(repo, db)
    assert [name for name, *_ in asked] == ["bm25_index.json", "bm25_body.json"]
    assert all(incremental and 0 < changed < total / 2 for _, incremental, changed, total in asked), asked


def test_a_graph_of_another_format_is_built_into_a_new_database_file(built, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not into a copy of the old file, where the old graph would stay."""
    import pipeline

    repo, db = built
    monkeypatch.setattr(pipeline, "GRAPH_FORMAT", pipeline.GRAPH_FORMAT + 1)
    _assert_rebuilds(repo, db)
    fresh = tmp_path / "empty" / "graph.db"
    _build(repo, fresh)
    assert (graph_dir(db) / "graph.db").stat().st_size == (graph_dir(fresh) / "graph.db").stat().st_size


def test_a_graph_whose_manifest_has_no_format_rebuilds_in_full(built) -> None:
    """A graph built before the format was recorded may be of any older shape."""
    repo, db = built
    manifest = graph_dir(db) / "manifest.json"
    data = json.loads(manifest.read_text())
    del data["graph_format"]
    manifest.write_text(json.dumps(data))
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    assert "The stored graph has no recorded format -- falling back to full build" in _assert_rebuilds(repo, db)

def test_an_uncommitted_edit_is_built_once(built) -> None:
    repo, db = built
    path = repo.path / "shop" / "cart" / "cart.py"
    path.write_text(path.read_text() + "\n# edited, not committed\n")
    _assert_rebuilds(repo, db)
    before = _digests(db.parent)
    assert FAST in _build(repo, db, "--incremental").output
    assert _digests(db.parent) == before
    path.write_text(path.read_text() + "\n# and once more\n")
    _assert_rebuilds(repo, db)


def test_an_edit_undone_finds_the_graph_from_before_it(built) -> None:
    """Also when another edit, which that graph holds, is still not committed."""
    repo, db = built
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    path = repo.path / "shop" / "cart" / "cart.py"
    text = path.read_text() + "\n\ndef kept_helper():\n    return 1\n"
    path.write_text(text)
    _assert_rebuilds(repo, db)
    first = graph_dir(db)
    path.write_text(text + "\n\ndef undone_helper():\n    return 1\n")
    _assert_rebuilds(repo, db)
    assert graph_dir(db) != first
    path.write_text(text)
    assert "nothing to build" in _build(repo, db, "--incremental").output
    assert graph_dir(db) == first


def test_a_file_staged_or_taken_out_of_git_is_seen(built) -> None:
    """At the same commit, with every file on disk as it was."""
    repo, db = built
    (repo.path / "shop" / "new.py").write_text("def new():\n    return 1\n")
    assert FAST in _build(repo, db, "--incremental").output  # git does not hold it
    for *command, there in (("add", "shop/new.py", True), ("rm", "-q", "--cached", "shop/new.py", False)):
        subprocess.run(["git", *command], cwd=repo.path, check=True)
        _build(repo, db, "--incremental")
        graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
        assert (graph.get_node("shop/new.py:new:Function") is not None) == there


@pytest.mark.parametrize("name", ["web/package-lock.json", ".github/workflows/ci.yml", "Makefile", "vendor/x/x.go"])
def test_an_uncommitted_edit_of_a_file_that_only_has_its_lines_counted(tmp_path: Path, name: str) -> None:
    repo = _shop(tmp_path)
    repo.write(name, "one\n")
    repo.commit("a file no language reads")
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    assert FAST in _build(repo, db, "--incremental").output
    repo.write(name, "one\ntwo\n")
    out = _assert_rebuilds(repo, db)
    assert "falling back to full build" not in out
    graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
    node = graph.get_node(f"{name}:{Path(name).name}:File")
    assert node is not None and node.line_count == 2
    (repo.path / name).unlink()
    _assert_rebuilds(repo, db)
    graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
    assert graph.get_node(f"{name}:{Path(name).name}:File") is None


def test_a_graph_built_from_a_dirty_tree_is_never_a_noop_base(built) -> None:
    """Build on uncommitted edits, revert them: the graph holds the edits, so the next build must not skip."""
    repo, db = built
    path = repo.path / "shop" / "cart" / "cart.py"
    clean = path.read_text()
    path.write_text(clean + "\n\ndef uncommitted_helper():\n    return 1\n")
    _build(repo, db)  # a full build reads the working tree
    path.write_text(clean)  # clean again, same HEAD
    _assert_rebuilds(repo, db)


def test_other_options_and_old_manifests_rebuild(built) -> None:
    repo, db = built
    _assert_rebuilds(repo, db, "--exclude", "shop/products/")
    _build(repo, db)  # back to the original inputs
    assert FAST in _build(repo, db, "--incremental").output
    manifest = graph_dir(db) / "manifest.json"  # the published revision's
    data = json.loads(manifest.read_text())
    data.pop("inputs_digest")  # a manifest written before this change
    manifest.write_text(json.dumps(data))
    _assert_rebuilds(repo, db)
