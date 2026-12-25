"""Go and C in one project: what `C.name` and the comment above `import "C"` lead to, and what C calls in Go (pipeline/languages/cgo.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, stored_db_diff
from pipeline.languages import cgo

pytest.importorskip("tree_sitter_go")
pytest.importorskip("tree_sitter_c")

MOD = {"go.mod": "module example.com/shop\n\ngo 1.24\n"}
BLOCK = 'package shop\n\n/*\n#include "x.h"\n\nstatic int twice(int n) { return price(n) * 2; }\n*/\nimport "C"\n\n'
LINES = 'package shop\n\n// #cgo CFLAGS: -I${SRCDIR}/deep\n// #include "x.h"\n// static int twice(int n) { return price(n) * 2; }\nimport "C"\n\n'
USES = "func Price(n int) int { return int(C.price(C.int(n))) }\n\nfunc Twice(n int) int { return int(C.twice(C.int(n))) }\n"
HEADER = "#ifndef X_H\n#define X_H\nint price(int n);\nint unused(int n);\n#endif\n"
SOURCE = (
    '#include "x.h"\n\nstatic int base(void) { return 1; }\n\nint price(int n) { return n + base(); }\n\nint unused(int n) { return n; }\n'
)
SHOP = {**MOD, "x.go": BLOCK + USES, "x.h": HEADER, "x.c": SOURCE}


def _built(tmp_path: Path, files: dict[str, str]) -> tuple[Repo, Path, KnowledgeGraph]:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "db" / "graph.db"
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("before")
    build(repo.path, db, incremental=False)
    return repo, db, _graph(db)


def _graph(db: Path) -> KnowledgeGraph:
    store = GraphStore(db)
    store.init_db(read_only=True)
    try:
        return store.read()
    finally:
        store.close()


def _links(graph: KnowledgeGraph, kind: EdgeType = EdgeType.CALLS) -> set[tuple[str, str]]:
    """User and target without the kinds of the symbols."""
    return {(e.source_id.rpartition(":")[0], e.target_id.rpartition(":")[0]) for e in graph.get_edges(kind)}


def _dead(graph: KnowledgeGraph) -> set[str]:
    return {n.name for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION and (n.metadata or {}).get("dead_status") == "dead"}


@pytest.mark.parametrize("comment", [BLOCK, LINES], ids=["/* */", "//"])
def test_a_call_of_c_leads_to_the_function(tmp_path: Path, comment: str) -> None:
    _repo, _db, graph = _built(tmp_path, SHOP | {"x.go": comment + USES})
    assert {
        ("x.go:Price", "x.c:price"),
        ("x.go:Twice", "x.go:C.twice"),
        ("x.go:C.twice", "x.c:price"),
        ("x.c:price", "x.c:base"),
    } <= _links(graph)
    assert ("x.go:x.go", "x.h:x.h") in _links(graph, EdgeType.IMPORTS)
    assert _dead(graph) & {"price", "twice", "base", "unused"} == {"unused"}


def test_where_the_name_stands(tmp_path: Path) -> None:
    _repo, _db, graph = _built(tmp_path, SHOP)
    [link] = [e for e in graph.get_edges(EdgeType.CALLS) if e.source_id == "x.go:Price:Function"]
    line = (BLOCK + USES).split("\n").index("func Price(n int) int { return int(C.price(C.int(n))) }")
    assert (link.metadata or {})["call_at"] == [line + 1, "func Price(n int) int { return int(C.price".rindex("price")]


def test_a_header_in_another_folder_of_the_project(tmp_path: Path) -> None:
    files = {"lib/include/x.h": HEADER, "lib/src/x.c": SOURCE.replace('"x.h"', '"../include/x.h"')}
    files |= {"bind/x.go": BLOCK.replace('"x.h"', '"../lib/include/x.h"') + USES, "other/x.c": "static int price(int n) { return n; }\n"}
    _repo, _db, graph = _built(tmp_path, MOD | files)
    assert ("bind/x.go:Price", "lib/src/x.c:price") in _links(graph)
    assert ("bind/x.go:bind/x.go".replace("bind/x.go:bind/", "bind/x.go:"), "lib/include/x.h:x.h") in _links(graph, EdgeType.IMPORTS)


def test_a_function_of_c_as_a_value(tmp_path: Path) -> None:
    use = "func Hand() uintptr { return keep(C.price) }\n\nfunc keep(f any) uintptr { return 0 }\n\nvar held = C.unused\n"
    _repo, _db, graph = _built(tmp_path, SHOP | {"x.go": BLOCK + use})
    assert {("x.go:Hand", "x.c:price"), ("x.go:x.go", "x.c:unused")} <= _links(graph, EdgeType.REFERENCES)
    assert "unused" not in _dead(graph)


def test_c_calls_an_exported_go_function(tmp_path: Path) -> None:
    go = 'package shop\n\n// #include "x.h"\nimport "C"\n\n//export goTotal\nfunc goTotal(n C.int) C.int { return n }\n\nfunc Run() { C.run() }\n'
    files = {"x.go": go, "x.h": "void run(void);\n", "x.c": '#include "x.h"\n#include "_cgo_export.h"\n\nvoid run(void) { goTotal(1); }\n'}
    _repo, _db, graph = _built(tmp_path, MOD | files)
    assert {("x.go:Run", "x.c:run"), ("x.c:run", "x.go:goTotal")} <= _links(graph)


def test_two_go_files_with_a_static_function_of_one_name(tmp_path: Path) -> None:
    file = 'package shop\n\n// static int size(void) {{ return {n}; }}\nimport "C"\n\nfunc {name}() int {{ return int(C.size()) }}\n'
    _repo, _db, graph = _built(tmp_path, MOD | {"a.go": file.format(n=1, name="A"), "b.go": file.format(n=2, name="B")})
    assert _links(graph) == {("a.go:A", "a.go:C.size"), ("b.go:B", "b.go:C.size")}


def test_a_go_function_and_one_of_c_with_one_name_in_one_file(tmp_path: Path) -> None:
    go = 'package shop\n\n// static int size(void) { return 1; }\nimport "C"\n\nfunc size() int { return int(C.size()) }\n\nfunc Use() int { return size() }\n'
    _repo, _db, graph = _built(tmp_path, MOD | {"a.go": go})
    assert _links(graph) == {("a.go:size", "a.go:C.size"), ("a.go:Use", "a.go:size")}


def test_a_function_that_c_plus_plus_gives_to_c(tmp_path: Path) -> None:
    files = {"x.go": 'package shop\n\n// #include "x.h"\nimport "C"\n\nfunc Run() { C.start() }\n'}
    files |= {"x.h": '#ifdef __cplusplus\nextern "C" {\n#endif\nvoid start(void);\n#ifdef __cplusplus\n}\n#endif\n'}
    files |= {"x.cpp": '#include "x.h"\n\nnamespace other { void start() {} }\n\nextern "C" void start(void) { other::start(); }\n'}
    _repo, _db, graph = _built(tmp_path, MOD | files)
    assert ("x.go:Run", "x.cpp:start") in _links(graph)


def test_a_name_that_only_looks_like_it(tmp_path: Path) -> None:
    go = (
        'package shop\n\n// #include "x.h"\nimport "C"\n\ntype bag struct{ price func() int }\n\nfunc Use(C bag) int { return C.price() }\n'
    )
    _repo, _db, graph = _built(tmp_path, SHOP | {"x.go": go})
    assert ("x.go:Use", "x.c:price") not in _links(graph)


EDITS = {
    "the Go code": {"x.go": BLOCK + USES + "\nfunc More() int { return int(C.unused(1)) }\n"},
    "the comment": {"x.go": BLOCK.replace("price(n) * 2", "unused(n) * 2") + USES},
    "a Go file beside it": {"y.go": "package shop\n\nfunc Other() int { return Price(1) }\n"},
    "the C file": {"x.c": SOURCE.replace("int price(int n) { return n + base(); }\n\n", "")},
    "the header": {
        "x.h": HEADER.replace("int price(int n);", "#define price(n) unused(n)"),
        "x.c": '#include "x.h"\n\nint unused(int n) { return n; }\n',
    },
    "C is no longer imported": {"x.go": "package shop\n\nfunc Price(n int) int { return n }\n"},
}


@pytest.mark.parametrize("edit", EDITS)
def test_an_update_gives_what_a_build_gives(tmp_path: Path, edit: str) -> None:
    repo, db, before = _built(tmp_path, SHOP)
    for path, text in EDITS[edit].items():
        repo.write(path, text)
    repo.commit("after")
    out = build(repo.path, db, incremental=True)
    assert "Incremental build complete" in out
    build(repo.path, tmp_path / "fresh" / "graph.db", incremental=False)
    assert stored_db_diff(db, tmp_path / "fresh" / "graph.db") == ""
    assert _links(_graph(db)) != _links(before)


BOTH_WAYS = {  # C calls Go, Go hands a function of C on, and a macro of the comment is used
    "x.go": BLOCK.replace("static int", "#define TAX 7\nstatic int")
    + USES
    + "\n//export Back\nfunc Back(n C.int) C.int { return n + C.TAX }\n\nfunc Hand() any { return C.unused }\n",
    "x.c": SOURCE + "\nint Back(int n);\n\nint round_trip(int n) { return Back(n); }\n",
    "y.go": "package shop\n\nfunc Other() int { return Price(1) }\n",
}


def test_an_edit_of_other_go_code_leaves_c_as_it_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = []
    real = cgo.read
    monkeypatch.setattr(cgo, "read", lambda source: read.append(source) or real(source))
    repo, db, before = _built(tmp_path, SHOP | BOTH_WAYS)
    assert {("x.c:round_trip", "x.go:Back"), ("x.go:Price", "x.c:price")} <= _links(before)
    read.clear()
    repo.write("y.go", "package shop\n\nfunc Other() int { return Price(1) + Twice(2) }\n")
    repo.commit("after")
    out = build(repo.path, db, incremental=True)
    assert "files of go again" in out and read == []
    build(repo.path, tmp_path / "fresh" / "graph.db", incremental=False)
    assert stored_db_diff(db, tmp_path / "fresh" / "graph.db") == ""


VENDORED = {
    "go.mod": "module example.com/shop\n\ngo 1.24\n\nrequire example.net/far v1.0.0\n",
    "shop.go": "package shop\n\nfunc Price(n int) int { return n }\n",
    **{f"vendor/example.net/far/{path}": text for path, text in SHOP.items() if path != "go.mod"},
}
MODULES = "# example.net/far v1.0.0\n## explicit\nexample.net/far\n"


def test_c_of_another_module_that_go_keeps_beside_the_project(tmp_path: Path) -> None:
    """It is no more code of the project than the Go files beside it, whose calls nobody follows. A folder of that name without Go's list can
    be the project's own."""
    repo, db, graph = _built(tmp_path, VENDORED)
    assert {"price", "unused"} <= {n.name for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION}
    repo.write("vendor/modules.txt", MODULES)
    repo.commit("after")
    build(repo.path, db, incremental=True)
    assert {n.name for n in _graph(db).iter_nodes() if n.kind == NodeKind.FUNCTION} == {"Price"}
    build(repo.path, tmp_path / "fresh" / "graph.db", incremental=False)
    assert stored_db_diff(db, tmp_path / "fresh" / "graph.db") == ""


def test_the_first_import_of_c_in_an_update(tmp_path: Path) -> None:
    repo, db, before = _built(tmp_path, SHOP | {"x.go": "package shop\n\nfunc Price(n int) int { return n }\n"})
    assert "price" in _dead(before)
    repo.write("x.go", SHOP["x.go"])
    repo.commit("after")
    build(repo.path, db, incremental=True)
    build(repo.path, tmp_path / "fresh" / "graph.db", incremental=False)
    assert stored_db_diff(db, tmp_path / "fresh" / "graph.db") == ""
    assert ("x.go:Price", "x.c:price") in _links(_graph(db))


def test_a_project_without_import_c_pays_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No file is read for it, and an edit in one language leaves the other as it is."""

    def never(*_args: object) -> cgo.GoSide:
        raise AssertionError("a file was read as one that imports C")

    monkeypatch.setattr(cgo, "read", never)
    repo, db, _graph_before = _built(tmp_path, SHOP | {"x.go": "package shop\n\nfunc Price(n int) int { return n }\n"})
    repo.write("x.go", "package shop\n\nfunc Price(n int) int { return n + 1 }\n")
    repo.commit("after")
    assert "files of go again" in build(repo.path, db, incremental=True)
