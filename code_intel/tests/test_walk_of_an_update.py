"""An update opens no file only to count its lines, unless the file changed; and it searches the disk for no guide."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.freshness.revisions import graph_dir
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build
from pipeline import file_walker, scan

FILES = {
    "shop/cart.py": "def total():\n    return 1\n",
    "shop/order.py": "from shop.cart import total\n\n\ndef order():\n    return total()\n",
    "web/page.ts": "export function page() {\n  return 1\n}\n",
    ".github/workflows/ci.yml": "on: push\n",
    "data/one.json": "{}\n",
    "shop/AGENTS.md": "# Shop\n\nWhat we sell.\n",
}


@pytest.fixture
def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repo, Path]:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    return repo, db


def _lines(db: Path) -> dict[str, tuple[int | None, int | None]]:
    return {node.file_path: (node.size_bytes, node.line_count) for node in load_graph(graph_dir(db)).iter_nodes() if node.kind == "File"}


@pytest.mark.parametrize("path", ["shop/cart.py", "data/one.json", ".github/workflows/ci.yml"])
def test_only_what_changed_is_counted(built: tuple[Repo, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    repo, db = built
    counted: list[str] = []
    count = file_walker.count_lines

    def note(file: Path) -> int:
        counted.append(file.relative_to(repo.path).as_posix())
        return count(file)

    monkeypatch.setattr(file_walker, "count_lines", note)
    repo.write(path, FILES[path] + "\n")
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    assert counted == [path]
    build(repo.path, tmp_path / "fresh" / "graph.db", incremental=False)
    assert _lines(db) == _lines(tmp_path / "fresh" / "graph.db")


def test_the_guides_come_from_the_list_of_files(built: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    def search(*_args: object) -> Callable[..., None]:
        raise AssertionError("the disk was searched")

    repo, db = built
    monkeypatch.setattr(scan.os, "walk", search)
    repo.write("shop/cart.py", FILES["shop/cart.py"].replace("1", "2"))
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
