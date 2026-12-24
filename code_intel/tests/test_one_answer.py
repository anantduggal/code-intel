"""One question, "who uses this?", has one answer: every user with its line of code, and all that a text search for the name finds."""

from __future__ import annotations

import asyncio
import re
import shutil
import sqlite3
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.mcp import room
from code_intel.mcp.code import Source
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools import callers
from code_intel.tests.differential import Repo, build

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
    assert "\n1 more line of code names `RATE`, and no link says what is meant there:\n- conf.py:6 in rated | return RATE\n\nEvery" in said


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
    assert "\n\n## Changing `price` [other.py:1] affects " in said and "- `sum_up`:5 -- will break (direct caller at 6)" in said


def test_who_runs_a_method_and_who_needs_its_shape_are_told_apart(shop: Path) -> None:
    """Of three steps the answer names whom each one uses on the way, and that it is whole: an agent asked once more for each row."""
    said = _told(shop, "store.go:Disk.Fetch:Method", "impact", max_depth=3)
    assert (
        said
        == """## Changing `Disk.Fetch` [store.go:7] affects 5 symbols in 1 file, 3 of them only possible, and no tests

All that the graph has up to 3 steps, tests among it. Each row beyond the first step names whom it uses on the way (via).

store.go
- `direct`:17 -- will break (direct caller at 17)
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
    assert "- `empty`:9 -- will break" in typescript and typescript.endswith(":\ndepot.ts\n- `Yard.take`:6") and "visit" not in typescript
    assert "- open [store.go:11] (Function), needs its shape alone, a value is taken as an interface there\n   11 | " in _said(
        shop, "store.go:Disk.Fetch:Method"
    )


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
