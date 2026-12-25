"""After an edit of a file in any language the graph is updated, and it is that of a fresh build: every node, link and search
row. A review of the edit makes the same graph of it, and neither reads the rest of the project again."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
from tree_sitter import Parser, Tree

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load_search, stored_db_diff
from pipeline import parse_cache
from pipeline.frameworks.context import FrameworkCtx
from search import text_repr

SHOP = {
    "go.mod": "module example.com/shop\n\ngo 1.21\n",
    "cart/cart.go": "package cart\n\ntype Priced interface{ Total() int }\n\ntype Cart struct{ n int }\n\nfunc (c *Cart) Total() int { return tax(c.n) }\n",
    "cart/tax.go": "package cart\n\nfunc tax(n int) int { return n }\n\nfunc rate() int { return 2 }\n",
    "order/order.go": 'package order\n\nimport (\n\t"os"\n\n\t"example.com/shop/cart"\n)\n\nfunc Pay(c *cart.Cart) int { os.Getpid(); return c.Total() }\n',
    "Cargo.toml": '[package]\nname = "till"\nversion = "0.1.0"\n\n[dependencies]\ntime = "0.3"\n',
    "src/lib.rs": "pub mod cart;\npub mod tax;\n\npub fn pay(c: &cart::Cart) -> u32 { c.total() }\n",
    "src/cart.rs": "use crate::tax::tax;\nuse time::Date;\n\npub struct Cart { pub n: u32, pub on: Date }\n\nimpl Cart { pub fn total(&self) -> u32 { tax(self.n) } }\n",
    "src/tax.rs": "pub fn tax(n: u32) -> u32 { n }\n\npub fn rate() -> u32 { 2 }\n",
    "java/shop/Cart.java": "package shop;\n\nimport json.Value;\n\npublic class Cart implements Priced {\n  Value held;\n  public int total() { return Tax.tax(1); }\n}\n",
    "java/shop/Priced.java": "package shop;\n\npublic interface Priced { int total(); }\n",
    "java/shop/Tax.java": "package shop;\n\npublic class Tax {\n  static int tax(int n) { return n; }\n  static int rate() { return 2; }\n}\n",
    "java/shop/Order.kt": "package shop\n\nfun pay(cart: Cart): Int = cart.total()\n",
    "c/cart.h": "int total(int n);\nint tax(int n);\nint rate(void);\n",
    "c/cart.c": '#include "cart.h"\n\nint total(int n) { return tax(n); }\n',
    "c/tax.c": '#include "cart.h"\n\nint tax(int n) { return n; }\n\nint rate(void) { return 2; }\n',
    "c/order.cpp": '#include <string>\n#include "cart.h"\n\nstruct Priced { virtual int pay() = 0; };\nstruct Order : Priced { std::string name; int pay() override { return total(1); } };\n',
    "web/cart.ts": "export class Cart { total() { return 1; } }\nexport function pay(cart: Cart) { return cart.total(); }\n",
    "web/health.ts": 'export function isUp() { return fetch("/health"); }\n',
    "py/fast.py": "import json, os, string, time\nfrom py import _speedups\n\n\ndef fast():\n    return _speedups.run(os, json, string, time)\n",
    "py/__init__.py": "",
    "py/jobs.py": 'from temporalio import activity\n\n\n@activity.defn(name="send")\ndef send():\n    return 1\n',
    "py/bill.py": (
        "from dataclasses import dataclass\n\n\n@dataclass\nclass Bill:\n    n: int\n\n    def __post_init__(self): ...\n\n\n"
        "class Key(str):\n    def __new__(cls, n): return str.__new__(cls, n)\n\n    def __init__(self, n): ...\n\n\n"
        "def make():\n    return Bill(1), Key('a')\n"
    ),
    "py/web.py": 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/health")\ndef health():\n    return True\n',
    "py/box.py": "LIMIT = 3\n\n\nclass Base:\n    size = 0\n\n\nclass Box(Base):\n    size = 1\n\n\ndef job():\n    global LIMIT\n    LIMIT = 4\n",
    "py/till.py": (
        "from py import box, web\n\nTABLE = [box.job]\n\n\nclass Till(box.Box):\n    size = 2\n\n\n"
        "def pay(b: box.Box):\n    box.LIMIT = 5\n    b.size = 3\n    box.job()\n    return b.size, map(box.job, [1]), web.app\n"
    ),
}
EDITS = {  # language -> edits one after another: (file, what goes, what comes), or (file, its whole text or None for no file)
    "go": [
        ("cart/tax.go", "return n }", "return n * rate() }"),
        ("cart/tax.go", "func rate()", "func Rate()"),
        ("cart/cart.go", "func (c *Cart) Total() int {", "func (c *Cart) Sum() int {"),
        ("cart/more.go", "package cart\n\nfunc rate() int { return 3 }\n\nfunc (c *Cart) Total() int { return rate() }\n"),
        ("cart/more.go", None),
        ("order/order.go", '\t"os"\n', ""),  # Python imports a package of this name, too
        ("go.mod", "example.com/shop", "example.com/store"),
    ],
    "rust": [
        ("src/tax.rs", "{ n }", "{ n * rate() }"),
        ("src/tax.rs", "pub fn rate", "pub fn quota"),
        ("src/cart.rs", "pub fn total", "pub fn sum"),
        ("src/more.rs", "pub fn rate() -> u32 { 3 }\n"),
        ("src/more.rs", None),
        ("src/cart.rs", "use time::Date;\n", ""),
        ("Cargo.toml", '[dependencies]\ntime = "0.3"\n', '[lib]\npath = "src/cart.rs"\n'),
    ],
    "java and kotlin": [
        ("java/shop/Tax.java", "return n;", "return n * rate();"),
        ("java/shop/Order.kt", "= cart.total()", "= cart.total() + Tax.tax(2)"),
        ("java/shop/Cart.java", "public int total()", "public int sum()"),
        ("java/shop/More.java", "package shop;\n\nclass More { int two() { return Tax.rate(); } }\n"),
        ("java/shop/More.java", None),
        ("java/shop/Cart.java", "import json.Value;\n", ""),
    ],
    "c and c++": [
        ("c/tax.c", "return n; }", "return n * rate(); }"),
        ("c/order.cpp", "return total(1);", "return total(1) + rate();"),
        ("c/cart.h", "int rate(void);\n", "int rate(void);\nint fee(void);\n"),
        ("c/more.c", '#include "cart.h"\n\nint fee(void) { return rate(); }\n'),
        ("c/more.c", None),
        ("c/order.cpp", "#include <string>\n", ""),
    ],
}


@pytest.fixture
def python_read(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The Python sources that were parsed, in every stage: also by the plug-ins for frameworks, which have a parser of their own."""
    read: list[bytes] = []
    parse: Callable[[Parser, bytes], Tree] = parse_cache._parse
    tree = FrameworkCtx.tree

    def noted_tree(self: FrameworkCtx, graph_path: str, language: str = "python") -> Tree | None:
        if language == "python":
            read.append(graph_path.encode())
        return tree(self, graph_path, language)

    def noted(parser: Parser, source: bytes) -> Tree:
        if parser.language == parse_cache._python():
            read.append(source)
        return parse(parser, source)

    monkeypatch.setattr(parse_cache, "_parse", noted)
    monkeypatch.setattr(FrameworkCtx, "tree", noted_tree)
    return read


def _shop(folder: Path) -> Repo:
    """A project of Python, in which the other languages have a small part."""
    repo = Repo(folder)
    for path, text in SHOP.items():
        repo.write(path, text)
    for n in range(60):
        repo.write(f"py/m{n}.py", f"def f{n}():\n    return {n}\n")
    repo.commit("shop")
    return repo


def _edit(repo: Repo, path: str, *edit: str | None) -> None:
    file = repo.path / path
    if edit == (None,):
        file.unlink()
    elif len(edit) == 1:
        repo.write(path, str(edit[0]))
    else:
        old, new = map(str, edit)
        assert file.read_text().count(old) == 1
        repo.write(path, file.read_text().replace(old, new))
    repo.git("add", "-A")


@pytest.mark.parametrize("language", EDITS)
def test_an_edit_is_an_update_and_equals_a_fresh_build(tmp_path: Path, python_read: list[bytes], language: str) -> None:
    repo = _shop(tmp_path / "repo")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    assert python_read
    for turn, edit in enumerate(EDITS[language]):
        _edit(repo, *edit)
        python_read.clear()
        said = build(repo.path, updated, incremental=True)
        assert "Incremental build complete" in said, said
        assert not python_read
        _equals_a_fresh_build(repo, updated, tmp_path / f"fresh{turn}" / "graph.db")


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("cart/tax.go", "return 2", "return 3"),
        ("src/tax.rs", "{ 2 }", "{ 3 }"),
        ("java/shop/Tax.java", "return 2;", "return 3;"),
        ("c/tax.c", "return 2;", "return 3;"),
    ],
)
def test_the_search_index_reads_only_the_edited_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str
) -> None:
    repo = _shop(tmp_path / "repo")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    read: list[str] = []
    text_of = text_repr.read_source_text

    def noted(file: Path, *, errors: str = "strict") -> str:
        read.append(file.relative_to(repo.path).as_posix())
        return text_of(file, errors=errors)

    monkeypatch.setattr(text_repr, "read_source_text", noted)
    _edit(repo, path, old, new)
    assert "Incremental build complete" in build(repo.path, updated, incremental=True)
    assert read == [path]
    _equals_a_fresh_build(repo, updated, tmp_path / "fresh" / "graph.db")


def _equals_a_fresh_build(repo: Repo, updated: Path, fresh: Path) -> None:
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)
    assert not any(load_search(updated).diff(load_search(fresh)).values())


def _whole(graph: KnowledgeGraph) -> tuple[dict[str, str], list[str]]:
    """Every node with all it holds, and every link in its order: a review shows the first callers of many."""
    return {n.id: json.dumps(vars(n), sort_keys=True) for n in graph.iter_nodes()}, [
        json.dumps(vars(e), sort_keys=True) for e in graph.iter_edges()
    ]


def _in_order(links: list[str]) -> list[str]:
    """All but those from a folder to what it holds, of which nobody asks for the first ones."""
    return [link for link in links if json.loads(link)["type"] != EdgeType.CONTAINS]


@pytest.mark.parametrize("language", EDITS)
def test_a_review_of_an_edit_reads_only_that_language_again(tmp_path: Path, python_read: list[bytes], language: str) -> None:
    repo = _shop(tmp_path / "repo")
    said: list[str] = []
    with SnapshotBuilder(repo.path, log=said.append) as builder:
        before = builder.at("HEAD")
        for edit in EDITS[language]:
            _edit(repo, *edit)
            sha, as_it_was = repo.commit("edit"), _whole(before.graph)
            said.clear()
            python_read.clear()
            after = builder.at(sha, seed=before)
            assert f"Review graph refreshed from {before.sha[:12]} to {sha[:12]}" in said, said
            assert not python_read
            assert _whole(before.graph) == as_it_was
            (nodes, links), (fresh_nodes, fresh_links) = _whole(after.graph), _whole(builder.at(sha).graph)
            assert nodes == fresh_nodes
            assert Counter(links) == Counter(fresh_links)
            assert _in_order(links) == _in_order(fresh_links)
            before = after


def test_a_review_has_the_routes_in_the_order_of_a_build(tmp_path: Path) -> None:
    """A build finds the routes of all frameworks, then what runs in the background. A route can be declared in two files."""
    repo = _shop(tmp_path / "repo")
    for name, path in (("alive", "/health"), ("bills", "/bills"), ("zone", "/health")):
        repo.write(
            f"py/{name}.py", f'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("{path}")\ndef {name}():\n    return True\n'
        )
    repo.commit("routes")
    with SnapshotBuilder(repo.path) as builder:
        before = builder.at("HEAD")
        for path, text in (
            ("py/m1.py", "def f1():\n    return 2\n"),
            ("cart/tax.go", SHOP["cart/tax.go"].replace("2", "3")),
            ("py/alive.py", "x = 1\n"),
            ("py/jobs.py", SHOP["py/jobs.py"].replace("return 1", "return 2")),
        ):
            repo.write(path, text)
            sha = repo.commit("edit")
            before, fresh = builder.at(sha, seed=before), builder.at(sha)
            assert _in_order(_whole(before.graph)[1]) == _in_order(_whole(fresh.graph)[1]), path


def test_a_route_that_the_settings_name_comes_with_an_edit_of_them(tmp_path: Path) -> None:
    repo = _shop(tmp_path / "repo")
    repo.write("py/own.py", '@route("/own")\ndef own():\n    return 1\n')
    repo.commit("own")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    settings = '[[entry_points.decorators]]\ndecorator = "route"\npath_arg = 0\n'
    with SnapshotBuilder(repo.path) as builder:
        before = builder.at("HEAD")
        for turn, (path, text) in enumerate(((".code-intel.toml", settings), ("cart/tax.go", SHOP["cart/tax.go"].replace("2", "3")))):
            repo.write(path, text)
            sha = repo.commit("edit")
            build(repo.path, updated, incremental=True)
            _equals_a_fresh_build(repo, updated, tmp_path / f"fresh{turn}" / "graph.db")
            before = builder.at(sha, seed=before)
            assert _whole(before.graph)[0] == _whole(builder.at(sha).graph)[0]


def test_a_review_sees_that_a_module_of_go_was_downloaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Go's part of the graph stays as it is after an edit in Python, but types of other modules are read outside of the project."""
    downloads = tmp_path / "downloads"
    monkeypatch.setenv("GOMODCACHE", str(downloads))
    repo = _shop(tmp_path / "repo")
    repo.write("go.mod", SHOP["go.mod"] + "\nrequire example.com/table v1.2.0\n")
    repo.write(
        "cart/row.go", 'package cart\n\nimport "example.com/table"\n\nfunc row(t *table.Table[*Cart]) int { return t.Last.Total() }\n'
    )
    repo.commit("table")
    with SnapshotBuilder(repo.path) as builder:
        before = builder.at("HEAD")
        module = downloads / "example.com" / "table@v1.2.0"
        module.mkdir(parents=True)
        (module / "table.go").write_text("package table\n\ntype Table[V any] struct { Last V }\n")
        repo.write("py/m1.py", "def f1():\n    return 2\n")
        sha = repo.commit("edit")
        after, fresh = builder.at(sha, seed=before), builder.at(sha)
        assert "cart/row.go:row:Function" in {e.source_id for e in fresh.graph.get_edges(EdgeType.CALLS)}
        assert Counter(_whole(after.graph)[1]) == Counter(_whole(fresh.graph)[1])


def test_a_module_in_c_that_python_imports_is_seen_to_come_and_to_go(tmp_path: Path) -> None:
    repo = _shop(tmp_path / "repo")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    for turn, text in enumerate(("int run(void) { return 1; }\n", None)):
        _edit(repo, "py/_speedups.c", text)
        build(repo.path, updated, incremental=True)
        _equals_a_fresh_build(repo, updated, tmp_path / f"fresh{turn}" / "graph.db")


def test_an_edit_in_several_languages_at_once(tmp_path: Path) -> None:
    repo = _shop(tmp_path / "repo")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    for turn in range(3):
        for edits in EDITS.values():
            _edit(repo, *edits[turn])
        _edit(repo, "py/m1.py", f"import os\n\n\ndef f1():\n    return {turn}\n")
        _edit(repo, "web/cart.ts", SHOP["web/cart.ts"] + f"export const n = {turn};\n")
        assert "Incremental build complete" in build(repo.path, updated, incremental=True)
        _equals_a_fresh_build(repo, updated, tmp_path / f"fresh{turn}" / "graph.db")


def test_a_small_part_in_python_is_not_read_again_either(tmp_path: Path, python_read: list[bytes]) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in SHOP.items():
        if path.startswith(("go.mod", "cart/", "order/", "py/")):
            repo.write(path, text)
    for n in range(12):
        repo.write(f"cart/item{n}.go", f"package cart\n\nfunc item{n}() int {{ return tax({n}) }}\n")
    repo.commit("shop")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    python_read.clear()
    _edit(repo, *EDITS["go"][0])
    assert "Incremental build complete" in build(repo.path, updated, incremental=True)
    assert not python_read
    _equals_a_fresh_build(repo, updated, tmp_path / "fresh" / "graph.db")


def test_the_first_and_the_last_file_of_a_language(tmp_path: Path, python_read: list[bytes]) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in SHOP.items():
        if path.startswith("py/"):
            repo.write(path, text)
    repo.commit("shop")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    with SnapshotBuilder(repo.path) as builder:
        before = builder.at("HEAD")
        for turn, path in enumerate(("cart/tax.go", "src/tax.rs", "java/shop/Tax.java", "java/shop/Order.kt", "c/tax.c", "c/order.cpp")):
            for text in (SHOP[path], None):
                _edit(repo, path, text)
                sha = repo.commit("edit")
                python_read.clear()
                assert "Incremental build complete" in build(repo.path, updated, incremental=True)
                before = builder.at(sha, seed=before)
                assert not python_read
                _equals_a_fresh_build(repo, updated, tmp_path / f"fresh{turn}{text is None}" / "graph.db")
                assert _whole(before.graph)[0] == _whole(builder.at(sha).graph)[0]


def test_a_language_that_is_off_stays_off_after_an_edit(tmp_path: Path) -> None:
    repo = _shop(tmp_path / "repo")
    repo.write(".code-intel.toml", '[languages]\ndisabled = ["go"]\n')
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    _edit(repo, *EDITS["go"][0])
    assert "Incremental build complete" in build(repo.path, updated, incremental=True)
    _equals_a_fresh_build(repo, updated, tmp_path / "fresh" / "graph.db")
