"""Who asks for a symbol by its name reads the symbols of that name, not all that the graph has."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from code_intel.cli_graph.resolve import _own_names, find_by_name
from code_intel.constants import DEFINITION_KINDS
from code_intel.db import GraphStore, among
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.mcp.code import Source
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.tests.differential import Repo, build

FILES = {
    "shop/till.py": "class Till:\n    def pay(self):\n        return total()\n\n\ndef total():\n    return 1\n",
    "shop/late.py": "from shop.till import total\n\n\ndef late():\n    return total()\n\n\ndef Öffne():\n    return 1\n",
    "Cargo.toml": '[package]\nname = "store"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod desk;\n",
    "src/desk.rs": (
        "pub struct Desk;\n\nimpl Desk {\n    pub fn open(&self) {}\n}\n\n#[cfg(unix)]\npub fn close() {}\n\n#[cfg(windows)]\npub fn close() {}\n"
    ),
}
#: Every language that is installed, with the forms in which it writes a name that ends otherwise than the symbol's own.
LANGUAGES = {
    "a.py": "class A:\n    x: int = 1\n\n    def f(self):\n        def g():\n            return 1\n        return g\n\n\nB = 2\n",
    "b.ts": (
        "export class Box {\n  constructor() {}\n  get size() { return 1 }\n  *[Symbol.iterator]() { yield 1 }\n  'of-all'() { return 2 }\n}\n"
        "export namespace Deep { export function low() { return 1 } }\nexport const each = { one() { return 1 } }\n"
        "export function pick(a: string): string\nexport function pick(a: number): number\nexport function pick(a: any) { return a }\napp.get('/x', () => 1)\n"
    ),
    "c.tsx": "export function Page() { return <p>1</p> }\nexport const useOne = () => 1\n",
    "go.mod": "module shop\n\ngo 1.22\n",
    "d.go": "package shop\n\ntype Cart[T any] struct{ n int }\n\nfunc (c *Cart[T]) Pay() int { return c.n }\n\ntype Payer interface{ Pay() int }\n\nfunc init() {}\n",
    "Cargo.toml": '[package]\nname = "store"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": (
        "#[macro_export]\nmacro_rules! till { () => { 1 } }\npub trait Rated { fn rate(&self) -> i32; }\npub struct Bag<T>(T);\n"
        "impl<T> Bag<T> { pub fn open(&self) {} }\nimpl Rated for Bag<(u8, u8)> { fn rate(&self) -> i32 { 1 } }\nimpl Rated for Bag<u8> { fn rate(&self) -> i32 { 2 } }\n"
    ),
    "Till.java": (
        "package shop;\n\nimport java.util.List;\n\npublic class Till<T> {\n  Till() {}\n  Till(int n) {}\n  void pay() {}\n  void pay(int n) {}\n"
        "  void pay(java.util.Map<String, List<T>> all, int... more) {}\n  static class In { void deep(T[] one) {} }\n}\n"
    ),
    "Desk.kt": "package shop\n\nclass Desk(val n: Int) {\n  fun open(a: Int): Int = a\n  fun open(a: String): Int = 1\n  companion object { fun of() = Desk(1) }\n}\n\nfun Desk.close() = 1\n",
    "e.c": "static int add(int a) { return a; }\nint sum(int a) { return add(a); }\n",
    "f.cpp": (
        "namespace shop {\nclass Lamp {\n public:\n  Lamp();\n  ~Lamp();\n  int operator()(int a) { return a; }\n  bool operator==(const Lamp& b) const { return true; }\n"
        "  template <class T> T get(T a) { return a; }\n};\nint low(int a) { return a; }\nint low(double a) { return 1; }\n}\n"
    ),
}
TOTAL, PAY, OPEN = "shop/till.py:total:Function", "shop/till.py:Till.pay:Method", "src/desk.rs:Desk.open:Method"


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("names") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    return repo.path


@pytest.fixture
def asked(shop: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[GraphStore, list[tuple[str, str]]]:
    """The graph; and how SQLite goes about each question to it that has the name of a symbol as a condition."""
    plans, query = list[tuple[str, str]](), GraphStore.query

    def noted(self: GraphStore, sql: str, parameters: Any = None) -> list[tuple[Any, ...]]:
        if "name" in sql.partition(" WHERE ")[2]:
            plans.extend((sql, step) for *_, step in query(self, f"EXPLAIN QUERY PLAN {sql}", parameters))
        return query(self, sql, parameters)

    store = GraphStore(resolve_graph(shop / ".code-intel/graph.db"))
    store.init_db(read_only=True)
    monkeypatch.setattr(GraphStore, "query", noted)
    return store, plans


def _reads_all(plans: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(sql, step) for sql, step in plans if step.startswith("SCAN") and "json_each" not in step]


def test_the_own_name_of_every_symbol_stands_in_what_is_asked_for_its_qualified_name(tmp_path: Path) -> None:
    """The rule on which the index is asked. It turns red where a language comes with another form."""
    repo = Repo(tmp_path / "repo")
    for path, text in LANGUAGES.items():
        repo.write(path, text)
    repo.commit("each language")
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    with GraphStore(resolve_graph(repo.path / ".code-intel/graph.db")) as store:
        store.init_db(read_only=True)
        rows = store.query(
            f"SELECT name, qualified_name, file_path FROM CodeNode WHERE kind {among('kinds')} AND qualified_name IS NOT NULL",
            {"kinds": sorted(DEFINITION_KINDS)},
        )
        typed = (
            "Till.pay(int)",
            "shop.Till.pay(int)",
            "shop:Till.pay(int)",
            "Till.pay()",
            "Till.Till(int)",
            "Box.[Symbol.iterator]",
            "app.get#1",
        )
        found = {name: [m["qualified_name"] for m in find_by_name(store, name)[0]] for name in typed}
    numbered = [qualified for _, qualified, _ in rows if re.search(r"#\d+$", qualified)]
    assert [(name, qualified) for name, qualified, _ in rows if qualified not in numbered and name not in _own_names(qualified)] == []
    assert any(qualified.endswith("app.get#1") for qualified in numbered), numbered
    assert all(len(those) == 1 and those[0].endswith(name.rpartition(":")[2].removeprefix("shop.")) for name, those in found.items()), found
    assert {path for *_, path in rows} >= {path for path in LANGUAGES if path not in ("go.mod", "Cargo.toml", "Desk.kt")}
    assert any(qualified.endswith("!") for _, qualified, _ in rows) and any(qualified.endswith("(int)") for _, qualified, _ in rows)


def test_one_of_several_of_a_name_is_found_by_its_number(asked: tuple[GraphStore, list[tuple[str, str]]]) -> None:
    """Such a number can stand behind a function that has no name, so all are compared."""
    assert [m["id"] for m in find_by_name(asked[0], "desk.close#2")[0]] == ["src/desk.rs:close#2:Function"]


def test_a_name_with_other_letters_is_found_in_small_ones_too(asked: tuple[GraphStore, list[tuple[str, str]]]) -> None:
    assert [m["id"] for m in find_by_name(asked[0], "öffne")[0]] == ["shop/late.py:Öffne:Function"]


@pytest.mark.parametrize(
    ("name", "found", "how"),
    [
        ("total", [TOTAL], "name"),
        ("TOTAL", [TOTAL], "name-ci"),
        ("Till.pay", [PAY], "qualified"),
        ("shop.till.Till.pay", [PAY], "qualified"),
        ("shop.till:Till.pay", [PAY], "qualified"),
        ("till.total", [TOTAL], "qualified"),
        ("Desk::open", [OPEN], "qualified"),
        ("Desk.open", [OPEN], "qualified"),
        ("shop/till.py:total", [TOTAL], "in-file"),
        ("Till.nothing", [], "name-ci"),
        ("nothing", [], "name-ci"),
    ],
)
def test_a_symbol_is_found_by_its_name_in_the_index(
    asked: tuple[GraphStore, list[tuple[str, str]]], name: str, found: list[str], how: str
) -> None:
    store, plans = asked
    matches, said = find_by_name(store, name)
    assert (sorted(m["id"] for m in matches), said) == (found, how)
    assert plans and _reads_all(plans) == []


def test_no_question_for_the_places_of_a_name_reads_every_symbol(shop: Path, asked: tuple[GraphStore, list[tuple[str, str]]]) -> None:
    store, plans = asked
    graph, source = ServingGraph(store), Source({"": shop}, graph_dir(shop / ".code-intel/graph.db"))
    plans.clear()
    for said in (format_callers(TOTAL, graph, "", source, store), format_impact_answer(TOTAL, graph, None, source=source, store=store)):
        assert "late" in said
    assert plans and _reads_all(plans) == []
