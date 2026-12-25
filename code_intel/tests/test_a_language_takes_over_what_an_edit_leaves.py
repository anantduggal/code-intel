"""In an update a language can put in again what the stored graph has of the files that an edit left alone."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import ClassVar

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline import languages, repo_files
from pipeline.languages import BaseLanguagePlugin, RepoCtx
from pipeline.symbol_table import SymbolTable


class CartLang(BaseLanguagePlugin):
    """Each word in ``pay.cart`` is a call of the function that another file is; ``cart.mod`` says how all files are read."""

    id = "cartlang"
    display_name = "Cart"
    extensions = frozenset({".cart"})
    maturity = "L3"
    read: ClassVar[list[str]] = []

    def parse(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        repo_files.look_for("cart.mod")
        self.files = [n for n in graph.nodes() if n.kind == NodeKind.FILE and self.owns(n.file_path)]
        for file in self.files:
            name = Path(file.file_path).stem
            node = Node(
                f"{file.file_path}:{name}:Function", name, NodeKind.FUNCTION, file.file_path, qualified_name=f"{file.file_path}:{name}"
            )
            graph.add_node(node)
            graph.add_edge(Edge(file.id, node.id, EdgeType.DEFINES))
            symtab.add(node)
        return graph

    def trace_calls(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        kept = ctx.before.kept.get(self.id) if ctx.before is not None else None
        words: dict[str, list[str]] = dict(kept) if isinstance(kept, dict) else {}
        changed = {*ctx.changed.added, *ctx.changed.modified, *ctx.changed.removed} if ctx.changed is not None else None
        for file in self.files:
            if changed is None or file.file_path in changed:
                self.read.append(file.file_path)
                words[file.file_path] = (ctx.root / file.file_path).read_text().split()
        here = {Path(file.file_path).stem: file.file_path for file in self.files}
        graph.kept[self.id] = {path: words[path] for path in sorted(here.values())}
        for name, path in here.items():
            for word in words[path]:
                if word in here:
                    graph.add_edge(Edge(f"{path}:{name}:Function", f"{here[word]}:{word}:Function", EdgeType.CALLS))
        return graph


class BoxLang(CartLang):
    """The same for ``.box`` files, but that its phases ask ``box.mod`` again in each update."""

    id = "boxlang"
    extensions = frozenset({".box"})
    asks_settings_again = True
    read: ClassVar[list[str]] = []

    def parse(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        repo_files.look_for("box.mod")
        return super().parse(graph, symtab, ctx)


class _Installed:
    dist = None

    def __init__(self, language: type[CartLang]) -> None:
        self.name, self._language = language.id, language

    def load(self) -> type[CartLang]:
        return self._language


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    installed = [_Installed(CartLang), _Installed(BoxLang)]
    monkeypatch.setattr(languages, "declared", lambda group: installed if group == languages.ENTRY_POINT_GROUP else [])
    CartLang.read.clear()
    repo = Repo(tmp_path / "repo")
    for path, text in {
        "cart.mod": "1\n",
        "pay.cart": "tax rate\n",
        "tax.cart": "rate\n",
        "rate.cart": "\n",
        "web/a.ts": "export const a = 1;\n",
    }.items():
        repo.write(path, text)
    for n in range(20):
        repo.write(f"py/m{n}.py", f"def f{n}():\n    return {n}\n")
    repo.commit("shop")
    return repo


EDITS = [  # (file, its text or None for no file), and which files are read then
    (("tax.cart", "rate pay\n"), ["tax.cart"]),
    (("fee.cart", "tax\n"), ["fee.cart"]),
    (("rate.cart", None), []),
    (("py/m1.py", "def f1():\n    return 2\n"), []),
    (("fee.cart", "pay\n"), ["fee.cart"]),  # what was kept is there after an update that did not touch the language
    (("cart.mod", "2\n"), ["fee.cart", "pay.cart", "tax.cart"]),
]


def _edit(repo: Repo, path: str, text: str | None) -> str:
    if text is None:
        (repo.path / path).unlink()
    else:
        repo.write(path, text)
    repo.git("add", "-A")
    return repo.commit("edit")


def test_an_update_reads_only_what_changed_and_equals_a_fresh_build(repo: Repo, tmp_path: Path) -> None:
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    for turn, (edit, read) in enumerate(EDITS):
        _edit(repo, *edit)
        CartLang.read.clear()
        assert "Incremental build complete" in build(repo.path, updated, incremental=True)
        assert sorted(CartLang.read) == read, edit
        fresh = tmp_path / f"fresh{turn}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(updated, fresh)
        assert load(updated).kept == load(fresh).kept


@pytest.mark.parametrize(
    ("settings", "carts", "boxes"),
    [
        ({"box.mod"}, [], []),
        ({"cart.mod"}, ["pay.cart", "rate.cart", "tax.cart"], []),
        ({"box.mod", "cart.mod"}, ["pay.cart", "rate.cart", "tax.cart"], []),
    ],
)
def test_a_language_that_asks_its_settings_again_starts_from_the_last_build(
    repo: Repo, tmp_path: Path, settings: set[str], carts: list[str], boxes: list[str]
) -> None:
    """Whatever the other languages of the same update get."""
    for path, text in {"box.mod": "1\n", "one.box": "two\n", "two.box": "\n"}.items():
        repo.write(path, text)
    repo.commit("boxes")
    updated, fresh = tmp_path / "updated" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, updated, incremental=False)
    for path in settings:
        repo.write(path, "2\n")
    repo.commit("settings")
    CartLang.read.clear()
    BoxLang.read.clear()
    assert "Incremental build complete" in build(repo.path, updated, incremental=True)
    assert (sorted(CartLang.read), sorted(BoxLang.read)) == (carts, boxes)
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)
    assert load(updated).kept == load(fresh).kept


def test_a_review_reads_only_what_changed(repo: Repo) -> None:
    with SnapshotBuilder(repo.path) as builder:
        before = builder.at("HEAD")
        for edit, read in EDITS:
            sha, kept = _edit(repo, *edit), dict(before.graph.kept)
            CartLang.read.clear()
            after = builder.at(sha, seed=before)
            assert sorted(CartLang.read) == read, edit
            assert before.graph.kept == kept
            fresh = builder.at(sha).graph
            assert after.graph.kept == fresh.kept
            assert [(e.source_id, e.target_id) for e in after.graph.get_edges(EdgeType.CALLS)] == [
                (e.source_id, e.target_id) for e in fresh.get_edges(EdgeType.CALLS)
            ]
            before = after


def test_a_stored_graph_of_the_version_before_can_be_read(repo: Repo, tmp_path: Path) -> None:
    """No update goes on from one, as its format is another; but `code-intel diff` and a report read what they are given."""
    db = tmp_path / "g" / "graph.db"
    build(repo.path, db, incremental=False)
    now = load(db)
    with sqlite3.connect(GraphStore(db).path) as conn:
        assert conn.execute("DELETE FROM Kept WHERE name = 'kept'").rowcount == 1
    before = load(db)
    assert before.kept == {}
    assert [vars(e) for e in before.iter_edges()] == [vars(e) for e in now.iter_edges()]
