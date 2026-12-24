"""A file that somebody has just written is the project's, before anybody adds it to git."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.freshness.revisions import graph_dir
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build, run_replay

CART = "def total():\n    return 1\n"
ORDER = "from shop.cart import total\n\n\ndef order():\n    return total()\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "repo")
    repo.write("shop/cart.py", CART)
    repo.commit("cart")
    return repo


def _files(db: Path) -> set[str]:
    return {node.file_path for node in load_graph(graph_dir(db)).iter_nodes() if node.kind == "File"}


@pytest.mark.parametrize("incremental", [False, True])
def test_a_new_file_and_its_calls_are_in_the_graph(repo: Repo, tmp_path: Path, incremental: bool) -> None:
    db = tmp_path / "out" / "graph.db"
    build(repo.path, db, incremental=False)
    repo.write("shop/order.py", ORDER)
    repo.write("web/page.ts", "export function page() {\n  return 1\n}\n")
    build(repo.path, db, incremental=incremental)
    graph = load_graph(graph_dir(db))
    assert _files(db) == {"shop/cart.py", "shop/order.py", "web/page.ts"}
    assert ("shop/order.py:order:Function", "shop/cart.py:total:Function") in {(e.source_id, e.target_id) for e in graph.iter_edges()}


def test_what_git_ignores_is_left_out(repo: Repo, tmp_path: Path) -> None:
    repo.write(".gitignore", "made/\n*.gen.py\n")
    repo.write("made/a.py", CART)
    repo.write("shop/b.gen.py", CART)
    build(repo.path, tmp_path / "out" / "graph.db", incremental=False)
    assert _files(tmp_path / "out" / "graph.db") == {"shop/cart.py"}


def test_another_repository_in_the_folder_is_left_out(repo: Repo, tmp_path: Path) -> None:
    other = Repo(repo.path / "other")
    other.write("a.py", CART)
    other.commit("its own")
    build(repo.path, tmp_path / "out" / "graph.db", incremental=False)
    assert _files(tmp_path / "out" / "graph.db") == {"shop/cart.py"}


@pytest.mark.parametrize("state", [".code-intel", "out/of/mine", "notes.code-intel"])
def test_the_graph_does_not_read_itself(repo: Repo, state: str) -> None:
    """Nobody has told git to ignore the folder."""
    db = repo.path / state / "graph.db"
    for incremental in (False, False, True):
        said = build(repo.path, db, incremental=incremental)
        assert _files(db) == {"shop/cart.py"}
    assert "Nothing changed since the last build" in said
    assert repo.git("status", "--porcelain", "--untracked-files=all", "--", ":!*CURRENT", ":!*build.lock", ":!*freshness.jsonl") == ""


@pytest.mark.parametrize("folder", ["notes", "notes.code-intel"])
def test_a_new_file_in_the_folder_that_the_user_named_for_the_graph_is_read(repo: Repo, folder: str) -> None:
    """Also where the folder's name ends like ours: what lies in it is the user's, but for ``graphs/``."""
    db = repo.path / folder / "graph.db"
    build(repo.path, db, incremental=False)
    repo.write(f"{folder}/late.py", ORDER)
    for incremental in (True, False):
        build(repo.path, db, incremental=incremental)
        assert _files(db) == {"shop/cart.py", f"{folder}/late.py"}


def test_an_update_gives_the_graph_of_a_full_build(tmp_path: Path) -> None:
    def write(path: str, text: str):
        return lambda repo: repo.write(path, text)

    steps = [
        ("dirty_new", write("shop/order.py", ORDER)),
        ("dirty_edited", write("shop/order.py", ORDER.replace("order()", "bill()"))),
        ("dirty_added", lambda repo: repo.git("add", "-A")),
        ("dirty_out", lambda repo: repo.git("rm", "-q", "--cached", "shop/order.py")),
        ("dirty_ignored", write(".gitignore", "order.py\n")),
        ("dirty_again", write(".gitignore", "")),
        ("dirty_gone", lambda repo: (repo.path / "shop/order.py").unlink()),
    ]
    for step in run_replay(tmp_path, steps, initial_files={"shop/cart.py": CART, "shop/__init__.py": ""}):
        assert step.diff.empty and step.db_diff == "" and step.strict == [], (step.name, step.diff.summary(), step.db_diff)
