"""One question, "who uses this?", has one answer: every user with its line of code, and all that a text search for the name finds."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.commands import cli
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.mcp import room
from code_intel.mcp.code import Source
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools import callers, unexplained
from code_intel.skills import sites
from code_intel.skills.grammar import under_a_decorator
from code_intel.tests.differential import Repo, build
from pipeline.ts_parser import read_symbols

FILES = {
    "lib.py": "def price(x):\n    return x\n",
    "other.py": "def price(x, y):\n    return x + y\n\n\ndef sum_up():\n    return price(1, 2)\n",
    "both.py": "import lib\nimport other\n\n\ndef both():\n    return [lib.price(1), other.price(1, 2)]\n",
    "use.py": (
        "from lib import price\n\n\ndef table(items, box):\n    first = price(1)  # the price of one\n"
        "    rest = list(map(price, items))\n    return [first, rest, box.price(3)]\n"
    ),
    "mixed.py": "from other import price\n\n\ndef mixed(box):\n    return price(1, 2) + box.price(3)\n\n\ndef only_that():\n    return price(3, 4)\n",
    "conf.py": 'LABEL = "lib.price"\nRATE = 3\n\n\ndef rated():\n    return RATE\n',
    "README.md": "The price of a thing.\n",
    "pyproject.toml": '[project.scripts]\nshop = "lib:price"\n',
    "cart.ts": "export function useCart() {\n  return 1\n}\n",
    "cart.test.ts": (
        "import { useCart } from './cart'\n\ndescribe('cart', () => {\n  it('one', () => { useCart() })\n"
        "  it('two', () => { useCart(); useCart() })\n})\n"
    ),
    "box.ts": (
        "export class Box {\n  constructor(n: number) {}\n}\nclass Big extends Box {}\n\n"
        "export function fill() {\n  const small = new Box(1)\n  return [small, new Big(2)]\n}\n"
    ),
    "index.ts": "export { useCart as useBasket, useCart as default } from './cart'\n",
    "page.ts": "import { useBasket } from './index'\n\nexport function page() {\n  return useBasket()\n}\n",
    "till.ts": "import { useCart as u } from './cart'\n\nexport function till() {\n  return u()\n}\n",
    "sum.ts": (
        "export default function sum(u: number, useBasket: number) {\n  switch (u) {\n    case 1: return useBasket\n"
        "    default: return u\n  }\n}\n"
    ),
    "go.mod": "module shop\n\ngo 1.22\n",
    "stock.go": (
        "package shop\n\ntype Stock struct{}\n\nfunc (s Stock) load(n int) int { return n }\n\nfunc fill(s Stock) int {\n\tload := 1\n"
        "\treturn s.load(load)\n}\n\nconst help = `\nWhen you load it.\n`\n"
    ),
    "store.go": (
        "package shop\n\ntype Store interface{ Fetch(id int) int }\n\ntype Disk struct{}\n\nfunc (Disk) Fetch(id int) int { return id }\n\n"
        "var _ Store = Disk{}\n\nfunc open() Store { return Disk{} }\n\nfunc read(s Store) int { return s.Fetch(1) }\n\n"
        "func start() int { return read(open()) }\n\nfunc direct() int { return Disk{}.Fetch(2) }\n\nfunc top() int { return direct() + direct() }\n\n"
        "func pass() int { return read(Disk{}) }\n"
    ),
    "depot.ts": (
        "export interface Depot {\n  take(id: number): number\n}\n\nexport class Yard implements Depot {\n  take(id: number) { return id }\n}\n\n"
        "export function empty(depot: Depot) { return depot.take(1) }\n\nexport function visit() { return new Yard().take(2) }\n"
    ),
    "van.rs": (
        "struct Van;\n\nimpl Van {\n    fn haul(&self, n: i32) -> i32 { n }\n}\n\nfn go(van: &Van) -> i32 {\n    let haul = 1;\n"
        "    van.haul(haul)\n}\n"
    ),
    "shelf.ts": (
        "export class Shelf {\n  put(n: number) { return n }\n}\n\nexport function stack(shelf: Shelf) {\n  const put = 1\n"
        "  return shelf.put(put)\n}\n"
    ),
    "till.py": (
        "class Till:\n    def ring(self, n):\n        return n\n\n\ndef sell(till: Till):\n    ring = 1\n    return till.ring(ring)\n"
    ),
    "package.json": '{"name": "shop"}\n',
}
PRICE = "lib.py:price:Function"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("shop") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


@pytest.fixture
def shop(built: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(built, tmp_path / "repo"))


def _told(repo: Path, symbol: str, tool: str = "callers", **more: int) -> str:
    """The server's own reply, an asking back too."""
    asked = asyncio.run(create_mcp_server(repo / ".code-intel" / "graph.db", repo_path=repo).call_tool(tool, {"symbol": symbol, **more}))
    blocks = asked.content if isinstance(asked, CallToolResult) else asked[0] if isinstance(asked, tuple) else asked
    return "".join(getattr(block, "text", "") for block in blocks)


def _printed(repo: Path, *asked: str) -> str:
    """What the command prints."""
    given = [*asked, "--db", str(repo / ".code-intel" / "graph.db"), "--repo", str(repo)]
    done = CliRunner().invoke(cli, given, catch_exceptions=False, env={"COLUMNS": "300"})
    assert done.exit_code == 0, done.output
    return done.stdout


def _said(repo: Path, symbol: str = PRICE) -> str:
    """The answer from the graph as it is stored: nothing is built for the question."""
    db = repo / ".code-intel" / "graph.db"
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        return callers.format_callers(symbol, ServingGraph(store), "", Source({"": repo}, graph_dir(db)), store)


def test_every_user_with_its_code_and_every_other_line_that_names_it(shop: Path) -> None:
    assert (
        _told(shop, PRICE)
        == """## Callers of price [lib.py:1]: 2

1. both [both.py:5] (Function)
   6 | return [lib.price(1), other.price(1, 2)]
2. table [use.py:4] (Function)
   5 | first = price(1)  # the price of one

3 refer to it in other ways: 1 imports it, 2 use it as a value
- table [use.py:4] (Function), uses it as a value
   6 | rest = list(map(price, items))
- use.py [use.py] (File), imports it
   1 | from lib import price
- conf.py [conf.py] (File), uses it as a value
   1 | LABEL = "lib.price" (uncertain)

2 more lines of code name `price`, and no link says what is meant there:
- mixed.py:5 in mixed | return price(1, 2) + box.price(3)
- use.py:7 in table | return [first, rest, box.price(3)]

Not it: 3 lines with another symbol of that name (price [other.py] 3); 1 other definition.

2 lines name it in a comment, in a longer string or in a file that is no code (settings, docs): README.md: 1; pyproject.toml: 2

Every line in the project's files that names `price`, as they are now, is above or counted here: a text search finds no more. \
A use under another name is not in the text."""
    )


def test_the_line_that_defines_it_is_no_open_question(shop: Path) -> None:
    said = _said(shop, "conf.py:RATE:Constant")
    assert "- rated [conf.py:5] (Function), uses it as a value\n   6 | return RATE\n" in said and "no link says" not in said


def test_a_file_that_uses_it_at_its_top_has_each_line(shop: Path) -> None:
    said = _said(shop, "cart.ts:useCart:Hook")
    assert "   4 | it('one', () => { useCart() })\n   5 | it('two', () => { useCart(); useCart() })\n" in said
    assert (
        "\n- cart.test.ts [cart.test.ts] (File), imports it\n   1 | import { useCart } from './cart'\n" in said
        and "no link says" not in said
    )


def test_another_name_counts_only_where_an_import_gives_it(shop: Path) -> None:
    said = _said(shop, "cart.ts:useCart:Hook")
    assert "till [till.ts:3] (Function)\n   4 | return u()\n" in said
    assert "page [page.ts:3] (Function)\n   4 | return useBasket()\n" in said
    assert "sum.ts" not in said and "names `useCart`, or in a file that imports it so `u` or `useBasket`, as they are now" in said


@pytest.mark.parametrize(
    ("method", "line"),
    [
        ("stock.go:Stock.load:Method", "9 | return s.load(load)"),
        ("van.rs:Van.haul:Method", "9 | van.haul(haul)"),
        ("shelf.ts:Shelf.put:Method", "7 | return shelf.put(put)"),
        ("till.py:Till.ring:Method", "8 | return till.ring(ring)"),
    ],
)
def test_a_bare_name_is_no_use_of_a_method(shop: Path, method: str, line: str) -> None:
    said = _said(shop, method)
    assert f"   {line}\n" in said and "no link says" not in said
    assert "1 line where the name stands alone, as no method is used." in said or "Not it: 1 local name." in said


def test_a_name_of_several_symbols_has_all_of_them_in_one_answer(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    said = _told(shop, "price")
    assert said.startswith("`price` names 2 symbols, each under a heading of its own.\n")
    assert "\n## Callers of price [lib.py:1]: 2\n" in said and "\n## Callers of price [other.py:1]: 4\n" in said
    assert "with another symbol of that name" not in said and said.count("as they are now, is above or counted here") == 1
    assert _told(shop, "other.py:price") == _told(shop, "other.py:price:Function") != said
    monkeypatch.setattr(room, "ROOM", 400)  # more than one answer holds: a list to choose from, and no other line of the text
    assert _told(shop, "price").endswith("\n\n- `other.py:price:Function`: 4 callers\n- `lib.py:price:Function`: 2 callers")


def test_impact_of_a_name_of_several_symbols_is_of_all_of_them(shop: Path) -> None:
    said = _told(shop, "price", "impact")
    assert said.startswith("`price` names 2 symbols, each under a heading of its own.\n\n## Changing `price` [lib.py:1] affects ")
    assert "\n\n## Changing `price` [other.py:1] affects " in said and "- `sum_up`:5 -- calls it directly at 6" in said


def test_impact_of_more_symbols_than_have_room_searches_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Such an answer is the list of them. The lines that no link explains were looked for one symbol after the other, and thrown away."""
    repo = Repo(tmp_path / "repo")
    for name in ("Cart", "Row"):
        text = f"class {name}:\n    def price(self):\n        return 1\n\n\ndef of_{name.lower()}(one: {name}):\n    return one.price()\n"
        repo.write(f"{name.lower()}.py", text)
    repo.write("later.py", "def show(thing):\n    return getattr(thing, 'price')()\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    searched, search = list[str](), unexplained.open_lines

    def counted(ids: list[str], *more: Any) -> callers.Open:
        searched.append(ids[0])
        return search(ids, *more)

    monkeypatch.setattr(unexplained, "open_lines", counted)
    each = _told(repo.path, "price", "impact")
    assert each.startswith("`price` names 2 symbols, each under a heading") and each.count("- `price`: later.py: 2") == 2
    assert sorted(searched) == ["cart.py:Cart.price:Method", "row.py:Row.price:Method"]
    for has_room in (300, len(each) - 150):  # for neither of them, and for both without these lines
        searched.clear()
        monkeypatch.setattr(room, "ROOM", has_room)
        said = _told(repo.path, "price", "impact")
        assert "Call again with one of these ids" in said and "later.py" not in said
        assert (len(searched) == 0) == (has_room == 300)


def test_who_runs_a_method_and_who_needs_its_shape_are_told_apart(shop: Path) -> None:
    """Of three steps the answer names whom each one uses on the way, and that it is whole: an agent asked once more for each row."""
    said = _told(shop, "store.go:Disk.Fetch:Method", "impact", max_depth=3)
    assert (
        said
        == """## Changing `Disk.Fetch` [store.go:7] affects 5 symbols in 1 file, 3 of them only possible, and no tests

Whole up to 3 steps, tests among it, 3 of them only possible: no other line of code, settings or scripts names one of these, but for imports in these files. Each row beyond the first step names whom it uses on the way (via).

store.go
- `direct`:17 -- calls it directly at 17
- `top`:19 -- likely affected (2 hops via `direct` [store.go:17] at 19 (2 times))
- `read`:13 -- likely affected (direct caller at 13 (uncertain), through Store.Fetch, possible)
- `start`:15 -- likely affected (2 hops via `read` [store.go:13] at 15, possible)
- `pass`:21 -- likely affected (2 hops via `read` [store.go:13] at 21, possible)

3 places only need its shape and run nothing: a value is taken as an interface there, or a type implements one. A changed signature breaks it:
store.go
- `store.go` at 9
- `open`:11 at 11
- `pass`:21 at 21"""
    )
    typescript = _told(shop, "depot.ts:Depot.take:Method", "impact")  # who calls the class that implements it does not run the interface
    assert (
        "- `empty`:9 -- calls it directly" in typescript
        and typescript.endswith(":\ndepot.ts\n- `Yard.take`:6")
        and "visit" not in typescript
    )
    assert "- open [store.go:11] (Function), needs its shape alone, a value is taken as an interface there\n   11 | " in _said(
        shop, "store.go:Disk.Fetch:Method"
    )


#: By language: a class with a caller, a line that may use it, which nobody can say, and the same line where it is known.
MAY_USE = {
    "Python": (
        {"cart.py": "class Cart:\n    def price(self):\n        return 1\n\n\ndef total(cart: Cart):\n    return cart.price()\n"},
        ("later.py", "def show(thing):\n    return getattr(thing, 'price')()\n"),
        "from cart import Cart\n\n\ndef show(thing: Cart):\n    return thing.price()\n",
        ("cart.py:Cart.price:Method", "`price`: later.py: 2"),
    ),
    "TypeScript": (
        {"cart.ts": "export class Cart {\n  price() { return 1 }\n}\nexport function total(cart: Cart) { return cart.price() }\n"},
        ("later.ts", "export function show(thing: any) {\n  return thing.price()\n}\n"),
        "import { Cart } from './cart'\nexport function show(thing: Cart) {\n  return thing.price()\n}\n",
        ("cart.ts:Cart.price:Method", "`price`: later.ts: 2"),
    ),
    "Go": (
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "cart.go": "package shop\n\ntype Cart struct{}\n\nfunc (Cart) Price() int { return 1 }\n\nfunc total(c Cart) int { return c.Price() }\n",
        },
        ("later.go", 'package shop\n\nimport "reflect"\n\nfunc show(v any) { reflect.ValueOf(v).MethodByName("Price").Call(nil) }\n'),
        "package shop\n\nfunc show(c Cart) int { return c.Price() }\n",
        ("cart.go:Cart.Price:Method", "`Price`: later.go: 5"),
    ),
}


@pytest.mark.parametrize(("files", "later", "known", "asked"), MAY_USE.values(), ids=MAY_USE)
def test_impact_is_whole_only_where_every_line_of_code_is_explained(
    tmp_path: Path, files: dict[str, str], later: tuple[str, str], known: str, asked: tuple[str, str]
) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in [*files.items(), later]:
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    open_line = f"1 line of code names one of these, and no link says what is meant there:\n- {asked[1]}"
    said, printed = _told(repo.path, asked[0], "impact"), _printed(repo.path, "impact", asked[0])
    assert open_line in said and open_line in printed
    assert "Whole" not in said + printed and "All that the graph has to the end" in said
    name, path, line = re.findall(r"[\w.]+", asked[1])
    data = json.loads(_printed(repo.path, "impact", asked[0], "--json"))
    assert (data["lines_without_a_link"], data["not_looked_at"], data["whole"]) == ({name: [[path, int(line)]]}, [], False)
    assert [
        (at["file_path"], at["line"]) for at in json.loads(_printed(repo.path, "callers", asked[0], "--json"))["lines_without_a_link"]
    ] == [(path, int(line))]
    in_callers = f"1 more line of code names `{name}`, and no link says what is meant there:\n- {path}:{line} in show | "
    assert in_callers in _told(repo.path, asked[0]) and in_callers in _printed(repo.path, "callers", asked[0])
    repo.write(later[0], known)
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    said, printed = _told(repo.path, asked[0], "impact"), _printed(repo.path, "impact", asked[0])
    whole = "no other line of code, settings or scripts names one of these, but for imports in these files."
    assert f"Whole to the end, tests among it: {whole}" in said and f"Whole: {whole}" in printed and "no link says" not in said + printed
    assert json.loads(_printed(repo.path, "impact", asked[0], "--json"))["whole"]


def test_a_file_outside_the_graph_that_names_it_and_cannot_use_it_is_the_reason_why_the_answer_is_not_whole(tmp_path: Path) -> None:
    """It said neither that nobody is missing nor what to read, and the agent began to search."""
    repo = Repo(tmp_path / "repo")
    repo.write("cart.py", "def price():\n    return 1\n\n\ndef total():\n    return price()\n")
    repo.write("made/night.py", "")
    repo.commit("shop")
    made = CliRunner().invoke(
        cli, ["build", "--repo", str(repo.path), "--db", str(repo.path / ".code-intel" / "graph.db"), "--exclude", "made/"]
    )
    assert made.exit_code == 0, made.output
    why = "1 file outside the graph with one of these names, but in no line that can use it: `made/night.py`."
    for text in ("# runs price once a night\ndef night():\n    return 0\n", "import shop.price\n"):  # a comment, and a module of that name
        repo.write("made/night.py", text)
        said, printed = _told(repo.path, "cart.py:price:Function", "impact"), _printed(repo.path, "impact", "cart.py:price:Function")
        assert why in said and why in printed and "Whole" not in said + printed
        said = _told(repo.path, "cart.py:total:Function", "impact")  # nobody calls it, and nothing names it
        assert "No line of code, settings or scripts in the project names it, but for imports." in said and "grep" not in said
    repo.write("made/night.py", "# total\nfrom cart import price\n\n\ndef night():\n    return price()\n")
    said = _told(repo.path, "cart.py:total:Function", "impact")
    assert why in said and "no callers found" in said and "grep" not in said
    said = _told(repo.path, "cart.py:price:Function", "impact")  # a file that is to be read for one name is not told for another
    assert "`price`: made/night.py: 2, 6" in said and "outside the graph" not in said


def test_a_route_and_an_event_are_named_as_they_are_written(tmp_path: Path) -> None:
    """Their functions have no name, and their ids only a turn, ``app.get#1``."""
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop", "dependencies": {"express": "4"}}\n')
    repo.write("store.ts", "export function load(id: string) {\n  return id\n}\nexport function close() {\n  return 1\n}\n")
    repo.write(
        "routes.ts",
        "import { close, load } from './store'\n\nexport function routes(app: any) {\n  app.get('/orders/:id', (req: any) => load(req.id))\n"
        "  app.on('end', () => close())\n  app.route('/box').get(() => load('5'))\n}\n"
        "\ndeclare const app: any\napp.put('/parcels', (req: any) => load(req.id))\n",
    )
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    routes = ("app.get('/orders/:id')", "app.route('/box').get()")
    for tool in ("callers", "impact"):
        for said in (_told(repo.path, "load", tool), _printed(repo.path, tool, "load")):
            assert all(name in said for name in routes) and "#1" not in said
        assert "app.on('end')" in _told(repo.path, "close", tool)
    assert "## app.put('/parcels')" in _printed(repo.path, "explain", "parcels")  # the others stand in ``routes`` and are shown with it
    for name in routes:  # taken as a question, too
        assert "`routes`:3" in _told(repo.path, name, "impact") and "routes.ts:3" in _printed(repo.path, "impact", name)
    for name in ("close", "load"):  # who asks for the route or the event can be anywhere, and nobody is missing of the others
        for said in (_told(repo.path, name, "impact"), _printed(repo.path, "impact", name)):
            assert "Whole" in said and ", but for who asks for a route or an event by its text: no other line" in said


def test_who_only_may_use_it_is_in_a_whole_answer_and_counted(tmp_path: Path) -> None:
    """Nobody can say what ``thing`` is, and the only class with a price is this one: it is in the list, so nobody is missing."""
    repo = Repo(tmp_path / "repo")
    repo.write("cart.py", "class Cart:\n    def price(self):\n        return 1\n\n\ndef total(cart: Cart):\n    return cart.price()\n")
    repo.write("later.py", "def show(thing):\n    return thing.price()\n\n\ndef page(thing):\n    return show(thing)\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    said, printed = _told(repo.path, "cart.py:Cart.price:Method", "impact"), _printed(repo.path, "impact", "cart.py:Cart.price:Method")
    assert "Whole to the end, tests among it, 2 of them only possible: " in said and "\nWhole, 2 of them only possible: " in printed
    assert "- `show`:1 -- " in said and "possible" in said.partition("- `show`:1 -- ")[2].partition("\n")[0]


def test_what_nobody_uses_by_the_graph_may_be_used_all_the_same(tmp_path: Path) -> None:
    """There such a line counts most: all that the answer said was to look for it with another program."""
    repo = Repo(tmp_path / "repo")
    repo.write("cart.py", "class Cart:\n    def price(self):\n        return 1\n\n    def spare(self):\n        return 2\n")
    repo.write("later.py", "def show(thing):\n    return getattr(thing, 'price')()\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    open_line = "1 line of code names one of these, and no link says what is meant there:\n- `price`: later.py: 2"
    said = _told(repo.path, "cart.py:Cart.price:Method", "impact")
    assert "no callers found" in said and open_line in said and "grep" not in said
    assert open_line in _printed(repo.path, "impact", "cart.py:Cart.price:Method")
    said = _told(repo.path, "cart.py:Cart.spare:Method", "impact")
    assert "No line of code, settings or scripts in the project names it, but for imports." in said and "grep" not in said


def test_impact_names_what_it_did_not_look_at_and_is_not_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What was asked for comes first."""
    repo = Repo(tmp_path / "repo")
    repo.write("lib.py", "def price():\n    return 1\n\n\ndef total():\n    return price()\n")
    repo.write("use.py", "from lib import total\n\n\ndef pay():\n    return total()\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    assert "Whole to the end" in _told(repo.path, "price", "impact")
    monkeypatch.setattr(unexplained, "_MOST_SYMBOLS", 1)
    said = _told(repo.path, "price", "impact")
    assert "\nNot looked at for lines without a link: `total`, `pay`. `callers` has them for each." in said and "Whole" not in said
    monkeypatch.setattr(unexplained, "_ROOM_OF_NAMES", 9)
    assert "without a link: `total` and 1 more (`code-intel impact --json` has them all). `callers` has" in _told(
        repo.path, "price", "impact"
    )


def test_a_name_that_stands_in_very_many_files_is_looked_at_in_each(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With 200 files for all names of an answer, one in five of a Go project and two in five of a Python project left names out. A file where a
    link stands at each place of the name, to this symbol or to another one, is not opened."""
    repo, opened, view_of = Repo(tmp_path / "repo"), list[str](), sites.view_of
    repo.write("lib.py", "def price():\n    return 1\n")
    repo.write("other.py", "def price():\n    return 2\n")
    for n in range(210):
        repo.write(
            f"of_other/use_{n}.py",
            "import other\n\n\ndef pay():\n    return other.price()\n" if n % 2 else "from other import price\n\nprice()\n",
        )
    repo.write("z/last.py", "def show(box):\n    return box.price\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    monkeypatch.setattr(sites, "view_of", lambda root, path, starts: opened.append(path) or view_of(root, path, starts))
    said = _told(repo.path, "lib.py:price:Function", "impact")
    assert "names one of these, and no link says what is meant there:\n- `price`: z/last.py: 2" in said and "Not looked at" not in said
    assert "z/last.py" in opened and not [path for path in opened if path.startswith("of_other/")]


def test_the_lines_that_no_answer_can_hold_are_counted_and_their_files_are_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With that many open lines an answer is not whole, whatever the others say: a common name took two seconds of parsing for a number."""
    repo, opened, view_of = Repo(tmp_path / "repo"), list[str](), sites.view_of
    repo.write("lib.py", "def price():\n    return 1\n")
    for n in range(40):
        repo.write(f"open/use_{n:02}.py", "def show(box):\n" + "    box.price\n" * 10)
    repo.write("z.yml", "hook: lib:price\n")
    repo.write("zz/made.py", "# the price of it\n")
    repo.commit("shop")
    db = str(repo.path / ".code-intel" / "graph.db")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", db, "--exclude", "zz/"]).exit_code == 0
    monkeypatch.setattr(sites, "view_of", lambda root, path, starts: opened.append(path) or view_of(root, path, starts))
    said = _told(repo.path, "price", "impact")
    assert (
        "zz/made.py" in opened and "in no line that can use it: `zz/made.py`" in said
    )  # the graph does not have it, so no link says anything
    assert "160 lines of code name one of these, and no link says what is meant there:\n- `price`: open/use_00.py: 2, 3, 4, " in said
    assert (
        "`code-intel sites price --json` has them all); and 240 lines in 24 further files with the name, which that command judges, too"
        in said
    )
    assert len([path for path in opened if path.startswith("open/")]) == 16 and "Whole" not in said and "- `price`: z.yml: 1" in said
    hits = json.loads(_printed(repo.path, "sites", "price", "--json"))["hits"]
    assert len({(hit["path"], hit["line"]) for hit in hits if hit["path"].startswith("open/")}) == 400


def test_the_command_for_the_lines_without_room_is_of_one_symbol_and_takes_no_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Typed as it stands, for a name of two symbols it was refused; and a long command took the lines of the next name out of the answer."""
    repo = Repo(tmp_path / "repo")
    repo.write("the shop/lib.py", "def price():\n    return 1\n\n\ndef total():\n    return price()\n\n\ndef pay():\n    return total()\n")
    repo.write("other.py", "def price():\n    return 2\n")
    for n in range(40):
        repo.write(f"open/use_{n:02}.py", "def show(box):\n" + "    box.price, box.total\n" * 10)
    repo.write("z.py", "def show(box):\n    return box.pay\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    one = "the shop/lib.py:price:Function"
    lines = _told(repo.path, one, "impact").split("no link says what is meant there:\n")[1].splitlines()
    assert lines[0].startswith("- `price`: open/use_00.py: 2, 3, ") and lines[1].startswith("- `total`: open/use_00.py: 2, 3, ")
    assert lines[2] == "- `pay`: z.py: 2"
    commands = [re.findall(r"`code-intel (.*?)`", line) for line in lines[:2]]
    assert commands == [[f"sites '{one}' --json"], ["sites total --json"]]
    for (command,) in commands:
        hits = json.loads(_printed(repo.path, *shlex.split(command)))["hits"]
        assert len({(hit["path"], hit["line"]) for hit in hits if hit["path"].startswith("open/")}) == 400

    further = "; and 241 lines in 25 further files with the name, which that command judges, too"  # the other definition, too
    assert lines[0].endswith(further) and lines[1].endswith(further.replace("241", "240").replace("25", "24"))
    of_price = len(lines[0].removesuffix(further).replace(f"'{one}'", "price"))
    monkeypatch.setattr(unexplained, "_ROOM_OPEN", of_price + 1)  # as if the name were short and all files read: the next one has its lines
    assert "\n- `total`: open/use_00.py: 2, 3, " in _told(repo.path, one, "impact")
    monkeypatch.setattr(unexplained, "_ROOM_OPEN", of_price)
    said = _told(repo.path, one, "impact")
    assert "\n321 lines of code name one of these" in said
    assert "\n- and 161 lines for 2 more names, and 240 in further files, `callers` has them: `total`, `pay`" in said


def test_the_lines_of_one_file_without_room_are_of_one_file(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("lib.py", "def price():\n    return 1\n")
    repo.write("use.py", "def show(box):\n" + "    box.price\n" * 120)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    assert "- `price`: 120 more lines in 1 file (`code-intel sites price --json` has them all)" in _told(repo.path, "price", "impact")


def test_the_names_whose_lines_have_no_room_are_told(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody can ask `callers` for a name that the answer only counts."""
    repo = Repo(tmp_path / "repo")
    repo.write("lib.py", "def price():\n    return 1\n\n\ndef total():\n    return price()\n\n\ndef pay():\n    return total()\n")
    repo.write(
        "later.py", "import lib\n\n\ndef show(name):\n    getattr(lib, 'price')()\n    getattr(lib, 'total')()\n    getattr(lib, 'pay')()\n"
    )
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    monkeypatch.setattr(unexplained, "_ROOM_OPEN", 1)
    assert "- `price`: later.py: 5\n- and 2 lines for 2 more names, `callers` has them: `total`, `pay`" in _told(
        repo.path, "price", "impact"
    )


def test_impact_names_what_it_did_not_look_at_though_another_has_the_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("lib.py", "def price():\n    return 1\n")
    repo.write("use.py", "import lib\n\n\ndef price():\n    return lib.price()\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    asked = "lib.py:price:Function"
    assert "Whole to the end" in _told(repo.path, asked, "impact")
    monkeypatch.setattr(unexplained, "_MOST_SYMBOLS", 1)
    said = _told(repo.path, asked, "impact")
    assert "\nNot looked at for lines without a link: `price`." in said and "Whole" not in said


#: Users that no call in the code leads to, or that stand in no code at all, beside `spare`, of which only its docs speak.
HOLES = {
    "lib.py": """from typing import Protocol


class Cart:
    def __init__(self, n):
        self.n = n


def makes():
    return Cart(3)


def makes_user():
    return makes()


def tax(n):
    return n * 2


def duty():
    return tax(4)


def table(n):
    return n


TABLE = {"a": table}


def table_user(k):
    return TABLE[k](1)


def spare():
    return 1  # as spare as it gets


if __name__ == "__main__":
    spare()


class Costs(Protocol):
    def cost(self): ...


class Apple:
    def cost(self):
        return 1


class Stone:
    def weight(self):
        return 2


def far_right():
    return 3


def renamed():
    return 4


def ask(thing: Costs):
    return thing.cost()
""",
    "kept.py": """from lib import far_right, renamed as other

KEPT = {}


def register(work):
    KEPT[work.__name__] = work
    return work


@register
def nightly():
    return 1


LONG = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "far": far_right}
OTHER = {"cheap": other}


def run(name):
    return KEPT[name]() + LONG["far"]() + OTHER["cheap"]()


class Shelf:
    def copy(self):
        return Shelf()
""",
    "hooks.toml": '[hooks]\non_pay = "lib:duty"\n',
    "run.sh": 'python -c "import lib; print(lib.tax(3))"\n',
    "README.md": "`spare` gives one.\n",
    "shop.ts": """export class Box {
  $price(n: number) { return n }
  price(n: number) { return n }
}
export function sure(b: Box) { return b.$price(1) }
export function open(box: any) { return box.$price(2) }
interface Fetches { fetch(): number }
class Disk { fetch() { return 1 } }
class Tape { fetch() { return 2 } rewind() {} }
export function read(from: Fetches) { return from.fetch() }
export function wind(tape: Tape) { return tape.fetch() }
function keep(target: any, name?: any): any { return target }
@keep
export class Kept {
  @keep
  jump() { return 3 }
}
export class Pair {
  twin() { return new Pair() }
}
@keep({
  path: 'routed',
})
// what comes first
export class Routed {}
""",
    "pages.tsx": """export function Home() { return <p>home</p> }
export function Aside() { return <p>aside</p> }
export function Shown() { return <main><Aside /></main> }
export function useCart() { return 1 }
export function useAny(hook: any) { return hook() }
const PAGES = [{ page: Home }]
export function App() { const Page = PAGES[0].page; useAny(useCart); return <Page /> }
""",
    "text.py": """import subprocess
import sys


def paid(n):
    return n


def taxed(n):
    return n


def named(n):
    "Never call text.named(1) twice."
    return n


def start():
    subprocess.run([sys.executable, "-c", "import text; text.paid(4)"])
    print("named in a sentence, not in code")
    return eval("taxed(3)")
""",
    "go.mod": "module shop\n\ngo 1.22\n",
    "shop.go": """package shop

import "example.com/outside"

type Lone struct{}

func (Lone) Weight() int { return 1 }

type Bag struct{ Weight int }

func Both(v any, b Bag) int { return outside.Made(v).Weight() + b.Weight }

type Duo struct{}

func (Duo) Copy() Duo {
	return Duo{}
}
""",
}


@pytest.fixture(scope="module")
def holes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("holes") / "repo")
    for path, text in HOLES.items():
        repo.write(path, text)
    repo.commit("holes")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


_Lines = dict[str, list[list[str | int]]]  # by name, each with its file


def test_who_makes_one_is_a_step_from_its_constructor_and_who_calls_that_two(holes: Path) -> None:
    """The class runs its constructor, but nobody asks for that step: with two steps the answer had one, and called itself whole."""
    asked = "lib.py:Cart.__init__:Method"
    data = json.loads(_printed(holes, "impact", asked, "--depth", "2", "--json"))
    steps = {row["name"]: (row["depth"], row["possible"]) for rows in data["tiers"].values() for row in rows}
    assert steps == {"Cart": (1, False), "makes": (1, False), "makes_user": (2, False)} and data["whole"]
    assert "- `makes_user`:13 -- likely affected (2 hops via `makes` [lib.py:9] at 14)" in _told(holes, asked, "impact", max_depth=2)
    [one] = [
        row for row in json.loads(_printed(holes, "impact", asked, "--depth", "1", "--json"))["tiers"]["uses_it"] if row["name"] == "makes"
    ]
    assert one["depth"] == 1


@pytest.mark.parametrize(
    ("asked", "code", "beside", "handed_on"),
    [
        ("lib.py:tax:Function", {}, {"duty": [["hooks.toml", 2]], "tax": [["run.sh", 1]]}, {}),
        ("lib.py:duty:Function", {}, {"duty": [["hooks.toml", 2]]}, {}),
        ("lib.py:table:Function", {}, {}, {"table": [["lib.py", 29]]}),
        ("shop.ts:Box.$price:Method", {"$price": [["shop.ts", 6]]}, {}, {}),
        ("shop.ts:Box.price:Method", {}, {}, {}),
        ("lib.py:spare:Function", {}, {}, {}),
        ("lib.py:Apple.cost:Method", {"cost": [["lib.py", 67]]}, {}, {}),
        ("shop.ts:Disk.fetch:Method", {"fetch": [["shop.ts", 10]]}, {}, {}),
        ("shop.ts:Tape.fetch:Method", {"fetch": [["shop.ts", 10]]}, {}, {}),
        ("shop.go:Lone.Weight:Method", {"Weight": [["shop.go", 11]]}, {}, {}),
        # ``run`` calls what stands in the table, so it is among the users, and another line has its name: ``subprocess.run``
        ("lib.py:far_right:Function", {"run": [["text.py", 19]]}, {}, {"far_right": [["kept.py", 16]]}),
        ("lib.py:renamed:Function", {"run": [["text.py", 19]]}, {}, {"renamed": [["kept.py", 17]]}),
        ("kept.py:nightly:Function", {}, {}, {"nightly": [["kept.py", 11]]}),
        ("shop.ts:Kept.jump:Method", {}, {}, {"jump": [["shop.ts", 15]]}),
        ("shop.ts:Routed:Class", {}, {}, {"Routed": [["shop.ts", 21]]}),
        ("pages.tsx:Home:Component", {}, {}, {"Home": [["pages.tsx", 6]]}),
        ("pages.tsx:Aside:Component", {}, {}, {}),
        ("pages.tsx:useCart:Hook", {}, {}, {"useCart": [["pages.tsx", 7]]}),
        ("text.py:paid:Function", {"paid": [["text.py", 19]]}, {}, {}),
        ("text.py:taxed:Function", {"taxed": [["text.py", 21]]}, {}, {}),
        ("text.py:named:Function", {}, {}, {}),
    ],
    ids=[
        "a script",
        "settings",
        "a table",
        "a dollar",
        "not the one with a dollar",
        "docs alone",
        "a protocol",
        "an interface that it fits, and no class that it does not",
        "an interface beside its own caller",
        "two of the name on one line",
        "a table, far to the right",
        "a table, under another name",
        "a decorator",
        "a decorator in TypeScript",
        "one over several lines",
        "a component in a table",
        "one that is only shown",
        "a hook that is handed on",
        "code for another Python",
        "code for eval",
        "a docstring and a sentence",
    ],
)
def test_impact_names_each_line_that_may_use_it_and_is_whole_without_any(
    holes: Path, asked: str, code: _Lines, beside: _Lines, handed_on: _Lines
) -> None:
    data = json.loads(_printed(holes, "impact", asked, "--json"))
    assert (data["lines_without_a_link"], data["lines_beside_the_code"], data["handed_on"]) == (code, beside, handed_on)
    assert data["whole"] == (not code and not beside and not handed_on)
    said, printed = _told(holes, asked, "impact"), _printed(holes, "impact", asked)
    for name, places in [*code.items(), *beside.items(), *handed_on.items()]:
        line = f"\n- `{name}`: {places[0][0]}: {places[0][1]}\n"
        assert line in f"{said}\n" and line in printed
    if beside:
        n = "1 line" if len(beside) == 1 else f"{len(beside)} lines"
        head = f"\n{n} in settings, scripts or pages name{'s' if len(beside) == 1 else ''} one of these, and only reading tells whether"
        assert head in said and head in printed


#: A class under a decorator that keeps what it gets, in each form that TypeScript has for it.
DECORATED = {
    "one": "@keep\nclass {name} {{}}\n",
    "one on its line": "@keep class {name} {{}}\n",
    "two": "@seal\n@keep\nclass {name} {{}}\n",
    "two on one line": "@seal @keep\nclass {name} {{}}\n",
    "one over lines": "@keepAs({{\n  name: 'x',\n}})\nclass {name} {{}}\n",
    "with a comment": "@keep\n// what it is\nclass {name} {{}}\n",
    "with a class above it": "@keep\nclass {name} extends Base {{}}\n",
    "abstract": "@keep\nabstract class {name} {{}}\n",
    "exported": "@keep\nexport class {name} {{}}\n",
    "exported, two": "@seal\n@keep\nexport class {name} {{}}\n",
    "exported over lines": "@keepAs({{\n  name: 'x',\n}})\nexport class {name} {{}}\n",
    "exported, abstract": "@keep\nexport abstract class {name} {{}}\n",
    "exported before it": "export @keep class {name} {{}}\n",
    "the default": "@keep\nexport default class {name} {{}}\n",
    "its export on a line of its own": "@keep\nexport\nclass {name} {{}}\n",
}


@pytest.fixture(scope="module")
def decorated(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("decorated") / "repo")
    keep = "const kept: unknown[] = [];\nexport function keep(of: unknown) {\n  kept.push(of);\n}\n"
    keep += "export function keepAs(how: object) {\n  return keep;\n}\nexport function seal(of: unknown) {}\nexport class Base {}\n"
    repo.write("keep.ts", keep + "export function price(n: number) {\n  return n;\n}\n")
    for n in range(8):
        repo.write(f"till{n}.ts", f"import {{ keep, price }} from './keep';\n\n@keep\nexport class Till{n} {{\n  cost = price({n});\n}}\n")
    for n, form in enumerate(DECORATED.values()):
        text = "import { Base, keep, keepAs, seal } from './keep';\n\n" + form.format(name=f"Row{n}")
        repo.write(f"row{n}.ts", f"{text}\nclass Plain{n} {{}}\n")
    repo.commit("one")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


@pytest.mark.parametrize("form", DECORATED)
def test_a_class_that_a_decorator_gets_is_not_whole_exported_or_not(decorated: Path, form: str) -> None:
    n = [*DECORATED].index(form)
    lines = (decorated / f"row{n}.ts").read_text().splitlines()
    data = json.loads(_printed(decorated, "impact", f"row{n}.ts:Row{n}:Class", "--json"))
    handed_to = {line for _, line in data["handed_on"].get(f"Row{n}", [])}
    assert not data["whole"] and handed_to
    assert handed_to == {at for at, text in enumerate(lines, 1) if re.search(r"@\w+", text)}
    assert json.loads(_printed(decorated, "impact", f"row{n}.ts:Plain{n}:Class", "--json"))["whole"]


def test_what_decorators_get_is_told_in_one_order_in_every_process(decorated: Path) -> None:
    """Python orders a set of texts anew in each process, by a seed that is fixed when it starts."""
    asked = ["impact", "keep.ts:price:Function", "--db", str(decorated / ".code-intel" / "graph.db"), "--repo", str(decorated)]
    one, other = (
        subprocess.run(
            [sys.executable, "-P", "-m", "code_intel.cli", *asked],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    )
    assert re.findall(r"^- `(Till\d)`: till\d\.ts: 3$", one, re.M) == [f"Till{n}" for n in range(8)]
    assert one == other


def test_what_a_decorator_gets_begins_where_the_graph_has_it() -> None:
    source = b"""@keep
class A {
  @keep
  run = () => 1
  @keep // why
  go() {}
  @seal
  @keep
  async two() {}
  @keep
  private five = function () {}
}
@keep
export class B { @keep x() {} }
function f() {
  @keep
  class In {}
  return In
}
"""
    graph = {(node.name, node.start_line) for node in read_symbols("a.ts", source)[1]}
    found = [(name, line) for name, line, _, _ in under_a_decorator(source, ".ts")]
    assert {name for name, _ in found} == {"A", "run", "go", "two", "five", "B", "x", "In"} and set(found) <= graph


@pytest.mark.parametrize(
    ("asked", "lines"),
    [
        ("kept.py:Shelf:Class", [["kept.py", 26]]),
        ("shop.ts:Pair:Class", [["shop.ts", 19]]),
        ("shop.go:Duo:Class", [["shop.go", 15], ["shop.go", 16]]),
    ],
    ids=["Python", "TypeScript", "Go"],
)
def test_where_it_uses_itself_is_told(holes: Path, asked: str, lines: list[list[str | int]]) -> None:
    """Such a line breaks with it, and its link leads from the symbol to itself: it was neither among the users nor among the open lines."""
    data = json.loads(_printed(holes, "impact", asked, "--json"))
    assert (data["inside_itself"], data["lines_without_a_link"], data["whole"]) == (lines, {}, True)
    told = f"\nInside itself: {lines[0][0]}: {', '.join(str(line) for _, line in lines)}"
    assert told in _told(holes, asked, "impact") and told in _printed(holes, "impact", asked)


def test_who_uses_a_constructor_is_who_makes_one(shop: Path) -> None:
    said = _said(shop, "box.ts:Box.constructor:Method")
    assert (
        "\n1. fill [box.ts:6] (Function), calls `Big`, `Box`\n   7 | const small = new Box(1)\n   8 | return [small, new Big(2)]\n" in said
    )
    assert (
        said.startswith("## Callers of Box.constructor [box.ts:2]: 1\n")
        and "\nWho makes one names the class: for every line that does, ask with `Box`.\n" in said
    )


def test_a_use_that_the_graph_lost_stands_in_the_answer(shop: Path) -> None:
    """The graph cannot say what it lacks. The text can, so "every line" is said of the text."""
    with sqlite3.connect(resolve_graph(shop / ".code-intel" / "graph.db")) as graph:
        ends = "source = (SELECT num FROM CodeNode WHERE name = 'table') AND target = (SELECT num FROM CodeNode WHERE id = ?)"
        assert graph.execute(f"DELETE FROM Link WHERE {ends}", (PRICE,)).rowcount == 2
    said = _said(shop)
    assert said.startswith("## Callers of price [lib.py:1]: 1\n")
    assert "- use.py:5 in table | first = price(1)  # the price of one\n- use.py:6 in table | rest = list(map(price, items))\n" in said


def test_a_line_that_moved_since_the_build_is_no_user(shop: Path) -> None:
    """A project whose update takes long is answered from the last build, beside files that are newer."""
    (shop / "use.py").write_text(FILES["use.py"].replace("def table", "TAX = 2\n\n\ndef table"))
    said = _said(shop)
    assert (
        "\n2 uses of the last build at a line that does not name it now, in a file edited since (moved, gone, or under another name): use.py: 5, 6\n"
        in said
    )
    assert "- use.py:8 in table | first = price(1)" in said and "- use.py:9 in table | rest = list(map(price, items))" in said


def test_what_has_no_room_is_named_by_file_and_line(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 150
    (shop / "many.py").write_text(
        "from lib import price\n\n\n" + "".join(f"def f{i}():\n    return price({i})\n\n\n" for i in range(calls))
    )
    build(shop, shop / ".code-intel" / "graph.db", incremental=True)
    whole = _said(shop)
    assert len(re.findall(r"^   \d+ \| return price\(", whole, re.M)) == calls and "more, by file and line" not in whole
    monkeypatch.setattr(room, "ROOM", 2_000)
    said = _said(shop)
    [rest] = re.findall(r"^(\d+) more, by file and line: many\.py: ([\d, ]+)", said, re.M)[:1]
    shown = [int(line) for line in re.findall(r"^   (\d+) \| return price\(", said, re.M)]
    assert int(rest[0]) > 100 and len(said) < 5_000
    assert sorted([*shown, *map(int, rest[1].split(", "))]) == [5 + 4 * i for i in range(calls)]
