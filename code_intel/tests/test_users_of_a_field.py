"""``callers``, ``impact`` and ``context`` know a field: who sets it, to what, and who reads it."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import resolve_graph
from code_intel.mcp.resolve import resolve_symbol
from code_intel.mcp.serving import ServingGraph
from code_intel.skills.sites import find_sites
from code_intel.tests.differential import Repo, build

#: In Go a function has the name of a field. In both languages a type has the field of another one, and one field has no user.
FILES = {
    "shop.py": """\
class Cart:
    total: int = 5
    cost: int = 0

    def pay(self):
        self.total = 4
        if self.total > 3:
            self.total += 1
        return self.total


class Bill(Cart):
    nobody: int = 1

    def cost(self):
        return 1


class Late(Bill): ...


def check(cart: Cart, bill: Bill):
    return cart.total + bill.total


def guess(thing):
    return thing.total


def dear(cart: Cart):
    cart.cost += 1


def cheap(cart: Cart):
    return cart.cost
""",
    "desk.py": "class Cart:\n    cost: int = 0\n",
    "a.go": """\
package shop

var Limit = 3

type Cart struct {
	Total int
	Price int
}

type Bill struct {
	Cart
	Nobody int
}

func Total() int { return 1 }

func pay(c *Cart) int {
	c.Total = 4
	return c.Total + Limit
}

func owed(b Bill) int { return b.Total }

func fresh() Cart { return Cart{Total: Total(), Price: 2} }

func lend(c *Cart) *int { return &c.Total }
""",
    "rate.go": """\
package shop

var Rate = 1

func setRate() { Rate = 2 }

func raise() { Rate += 1 }

func rated() int { return Rate }
""",
    "go.mod": "module shop\n\ngo 1.21\n",
}
CART_PY = {
    ("Cart.pay", "WRITES", (6, 8), ("4", "+= 1")),
    ("Cart.pay", "READS", (7, 8, 9), ()),
    ("check", "READS", (23, 23), ()),
}  # ``cart.total + bill.total``
CART_GO = {
    ("pay", "WRITES", (18,), ("4",)),
    ("pay", "READS", (19,), ()),
    ("owed", "READS", (22,), ()),
    ("fresh", "WRITES", (24,), ("Total()",)),
    ("lend", "WRITES", (26,), ("&c.Total",)),
    ("lend", "READS", (26,), ()),
}


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("fields") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


def _command(repo: Path, *args: str) -> tuple[str, str]:
    asked = CliRunner().invoke(cli, [*args, "--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")])
    return asked.stdout, asked.stderr


def _users(repo: Path, name: str) -> set[tuple[str, str, tuple[int, ...], tuple[str, ...]]]:
    data = json.loads(_command(repo, "callers", name, "--json")[0])
    return {
        (row["id"].split(":")[1], row["via"], tuple(at[0] for at in row["called_at"]), tuple(value for _, value in row.get("values", ())))
        for row in data["callers"]
    }


def _tool(repo: Path, symbol: str, tool: str = "callers") -> str:
    asked = asyncio.run(create_mcp_server(repo / ".code-intel" / "graph.db", repo_path=repo).call_tool(tool, {"symbol": symbol}))
    blocks = asked.content if isinstance(asked, CallToolResult) else asked[0] if isinstance(asked, tuple) else asked
    return "".join(getattr(block, "text", "") for block in blocks)


@pytest.mark.parametrize(
    ("name", "users"),
    [
        ("Cart.total", CART_PY),
        ("shop.py:Cart.total", CART_PY),
        ("shop.Cart.total", CART_PY),
        ("Bill.total", CART_PY),  # inherited
        ("Cart.Total", CART_GO),
        ("a.go:Cart.Total", CART_GO),
        ("Bill.Total", CART_GO),  # of the struct that it embeds
        ("Price", {("fresh", "WRITES", (24,), ("2",))}),  # no other symbol has the name
        ("Bill.nobody", set()),
        ("Total", {("fresh", "CALLS", (24,), ())}),  # the function, as ever
    ],
)
def test_a_name_finds_the_field_and_its_users(built: Path, name: str, users: set[object]) -> None:
    assert _users(built, name) == users


@pytest.mark.parametrize("tool", ["callers", "impact", "context"])
def test_the_tools_name_who_sets_it_and_who_reads_it(built: Path, tool: str) -> None:
    told = _tool(built, "Cart.Total", tool)
    assert "No symbol" not in told
    assert all(user in told for user in ("pay", "owed", "fresh")), told
    beside = "`Total` is also a field: `Cart.Total` [a.go]."
    assert _tool(built, "Total", tool).startswith(beside)
    assert "`Bill.Total` is declared as `Cart.Total`" in _tool(built, "Bill.Total", tool)
    assert "also a field" not in _tool(built, "check", tool)


#: A field that has the name of its type. Only Go embeds, and there ``Item Item`` is a field like any other, too.
NAMED_AS_ITS_TYPE = {
    "one.py": "class Item:\n    id: int = 1\n\n\nclass Page:\n    Item: Item\n\n\ndef use(page: Page):\n    return page.Item.id\n",
    "two.ts": "export class Item { id = 1 }\nexport interface Page { Item: Item }\nexport const use = (page: Page) => page.Item.id\n",
    "three.go": "package shop\n\ntype Item struct{ id int }\ntype Page struct{ Item Item }\n\nfunc use(p Page) int { return p.Item.id }\n",
    "go.mod": "module shop\n\ngo 1.21\n",
}


@pytest.mark.parametrize("file", ["one.py", "two.ts", "three.go"])
def test_a_field_with_the_name_of_its_type_gives_none_of_its_own(tmp_path: Path, file: str) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in NAMED_AS_ITS_TYPE.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    assert "declared as" not in (told := _tool(repo.path, f"{file}:Page.id")) and "No symbol" in told
    assert {user for user, *_ in _users(repo.path, f"{file}:Item.id")} == {"use"}
    said = _command(repo.path, "callers", f"{file}:Page.id")
    assert "declared as" not in said[0] and "No symbol" in "".join(said)


def test_the_answer_has_the_lines_of_code_and_what_no_link_explains(built: Path) -> None:
    told = _tool(built, "shop.py:Cart.total")
    assert "## Field Cart.total [shop.py:2]: 1 sets it, 2 read it" in told
    assert "Cart.pay [shop.py:5] (Method), sets it; reads it\n   6 | self.total = 4\n   7 | if self.total > 3:\n" in told
    linked, _, beside = told.partition("no link says what is meant there")
    assert "guess" not in linked and "return thing.total" in beside
    assert "cart.total" not in beside
    assert "0 set it, 0 read it" in _tool(built, "Bill.nobody")
    linked, _, beside = _tool(built, "Total").partition("another symbol of that name")
    assert "c.Total" not in linked + beside and "no link says" not in linked and "Cart.Total [a.go] 4" in beside


def test_a_possible_write_is_told_as_one_beside_a_sure_read_on_its_line(built: Path) -> None:
    told = _tool(built, "Cart.Total")
    assert "## Field Cart.Total [a.go:6]: 2 set it (1 more may), 3 read it\n" in told
    assert "lend [a.go:26] (Function), may set it; reads it\n" in told


def test_the_terminal_says_what_it_is(built: Path) -> None:
    out, _ = _command(built, "callers", "Cart.Total")
    assert "Users of Field shop:Cart.Total" in out and "4 set or read it" in out and "sets it to" in out
    assert out.index("WRITES") < out.index("READS")
    out, beside = _command(built, "callers", "Total")
    assert "Callers of Function shop:Total" in out and beside.startswith("`Total` is also a field")
    assert "Nobody in the graph sets or reads it" in _command(built, "callers", "Bill.nobody")[0]


def test_who_sets_a_variable_uses_it_too(built: Path) -> None:
    refer = {
        (r["name"], r["via"], *(v for _, v in r.get("values", ())))
        for r in json.loads(_command(built, "callers", "Rate", "--json")[0])["references"]
    }
    assert refer == {("setRate", "WRITES", "2"), ("raise", "WRITES", "Rate += 1"), ("raise", "REFERENCES"), ("rated", "REFERENCES")}
    told = _tool(built, "Rate")
    assert "## Callers of Rate [rate.go:3]: 0\n" in told and "3 refer to it in other ways: 2 set it, 2 use it as a value\n" in told
    assert "- setRate [rate.go:5] (Function), sets it\n   5 | func setRate() { Rate = 2 }\n" in told
    assert all(user in _tool(built, "Rate", "impact") for user in ("setRate", "raise", "rated"))


def test_a_name_of_two_fields_names_both(built: Path) -> None:
    asked = json.loads(_command(built, "callers", "Cart.cost", "--json")[0])
    assert [(c["id"], c["callers"]) for c in asked["candidates"]] == [("shop.py:Cart.cost:Field", 2), ("desk.py:Cart.cost:Field", 0)]
    assert " users " in _command(built, "callers", "Cart.cost")[0]
    told = _tool(built, "Cart.cost")
    assert "names 2 symbols" in told and told.count("## Field Cart.cost") == 2


def test_an_update_answers_as_a_full_build(built: Path, tmp_path: Path) -> None:
    repo = Path(shutil.copytree(built, tmp_path / "repo"))
    (repo / "shop.py").write_text(FILES["shop.py"].replace("self.total = 4", "self.total = 7\n        self.total = 8"))
    (repo / "a.go").write_text(FILES["a.go"].replace("return b.Total }", "return b.Nobody }"))
    build(repo, repo / ".code-intel" / "graph.db", incremental=True)
    updated = [_users(repo, name) for name in ("Cart.total", "Cart.Total", "Nobody")]
    build(repo, repo / ".code-intel" / "graph.db", incremental=False)
    assert updated == [_users(repo, name) for name in ("Cart.total", "Cart.Total", "Nobody")]
    assert ("Cart.pay", "WRITES", (6, 7, 9), ("7", "8", "+= 1")) in updated[0]
    assert updated[2] == {("owed", "READS", (22,), ())}


def test_beside_a_function_of_the_name_a_variable_settles_only_its_own_words(tmp_path: Path) -> None:
    """``price = getattr(shop, "price")`` hands the function on, by its name. A read of the variable ``fee`` is no use of the function ``fee``."""
    repo = Repo(tmp_path / "repo")
    repo.write("shop.py", "def price(n):\n    return n\n\n\ndef fee(n):\n    return n\n")
    repo.write("till.py", 'import shop\n\nprice = getattr(shop, "price")\nfee = 3\n')
    repo.write("desk.py", "from till import fee\n\n\ndef use():\n    return fee\n")
    repo.write("late.py", "try:\n    from shop import *\nexcept ImportError:\n    fee = None\n\n\ndef late():\n    return fee\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    left = {
        name: _tool(repo.path, name).partition("no link says what is meant there")[2].partition("Not it")[0] for name in ("price", "fee")
    }
    assert 'till.py:3 | price = getattr(shop, "price")' in left["price"]
    assert "late.py:8 in late | return fee" in left["fee"]  # it may be the one or the other
    assert "desk.py" not in left["fee"]


@pytest.mark.parametrize("name", ["Bill.cost", "Late.cost"])
def test_a_method_of_the_type_hides_the_field_of_its_base(built: Path, name: str) -> None:
    """Also where the name finds no method: with no symbol index, or through a class below."""
    db = built / ".code-intel" / "graph.db"
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        for graph in (store, ServingGraph(store)):
            assert resolve_symbol(name, graph, None).node_id is None
            assert resolve_symbol("Late.total", graph, None).node_id == "shop.py:Cart.total:Field"


def test_where_a_field_begins_only_its_own_word_is_settled(tmp_path: Path) -> None:
    """The line can have the name once more, and hand on the function that is asked for: by its name in Python, as a value in Go."""
    files = {
        "till.py": (
            "import shop\n\n\nclass Till:\n    def __init__(self, fee):\n"
            '        self.price = getattr(shop, "price")\n        self.fee = fee\n        self.rate = 3\n'
        ),
        "shop.py": "def price(n):\n    return n\n\n\ndef fee(n):\n    return n\n\n\ndef rate(n):\n    return n\n",
        # A file that gives it another name is read twice.
        "desk.py": "from shop import fee as cost\n\n\nclass Desk:\n    def __init__(self, fee):\n        self.fee = fee\n        self.first = cost(1)\n",
        "go.mod": "module shop\n\ngo 1.22\n",
        "till.go": (
            "package shop\n\nfunc cost(n int) int { return n }\n\nfunc tax(n int) int { return n }\n\n"
            'type till struct { cost func(int) int }; var tills = byName("cost")\n\ntype bill struct {\n\ttax func(int) int\n}\n'
        ),
    }
    repo = Repo(tmp_path / "repo")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    asked = {name: _tool(repo.path, name) for name in ("price", "fee", "rate", "cost", "tax")}
    left = {name: said.partition("no link says what is meant there")[2].partition("Not it")[0] for name, said in asked.items()}
    assert 'till.py:6 in Till.__init__ | self.price = getattr(shop, "price")' in left["price"]
    assert "till.go:7" in left["cost"]
    assert (left["fee"], left["rate"], left["tax"]) == ("", "", "")  # `fee` on the right is the parameter


#: Of each line with a word ``a`` or ``Host``: whether that is the field of ``Row``. ``x`` is of another type.
BY_POSITION = {
    "lib.py": (
        "from dataclasses import dataclass\nfrom typing import NamedTuple\n\n\n@dataclass\nclass Row:\n    a: int = 0\n    b: int = 0\n\n\n"
        "class Pair(NamedTuple):\n    a: int\n"
    ),
    "app.py": """\
from lib import Pair, Row


def given(x): return Row(x.a)
def beside(x): return Row(b=x.a)
def by_name(x): return Row(a=x.a)  # the first word
def reads(row: Row): return row.a  # it
def both(row: Row): return Row(row.a)  # it
def called(x): return Row(x.a())
def later(x):
    row = Row(x.a())
    return row, x.a()
def alone(x):
    return Row(
        x.a,
    )
def pair(x): return Pair(x.a)
def number(): return Row(1)
def by_an_alias(row: Row):
    take = row.a  # it
    return take(1)
""",
    "go.mod": "module shop\n\ngo 1.21\n",
    "row.go": """\
package shop

import "net/url"

type Row struct{ Host, Port string }

func given(x url.URL) Row { return Row{x.Host, "2"} }

func reads(row Row) string { return row.Host } // it

func both(row Row) Row { return Row{row.Host, "2"} } // it
""",
    "row.ts": """\
export class Row { constructor(public a: number) {} }
interface Other { a: number }
export function given(x: Other) { return new Row(x.a) }
export function reads(row: Row) { return row.a } // it
export function both(row: Row) { return new Row(row.a) } // it
""",
}


@pytest.mark.parametrize("checker", ["0", "1"], ids=["own rules", "a type checker"])
def test_a_value_that_gets_into_a_field_by_its_position_is_no_use_of_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checker: str
) -> None:
    """Who renames the field by the list would edit another object's."""
    monkeypatch.setenv("CODE_INTEL_CHECKER", checker)
    repo = Repo(tmp_path / "repo")
    for path, text in BY_POSITION.items():
        repo.write(path, text)
    repo.commit("rows")
    db = repo.path / ".code-intel" / "graph.db"
    for incremental in (False, True):
        build(repo.path, db, incremental=incremental)
        with GraphStore(resolve_graph(db)) as store:
            store.init_db(read_only=True)
            found = {
                name: find_sites(store, f"{name}:Field", repo.path)
                for name in ("lib.py:Row.a", "lib.py:Pair.a", "row.go:Row.Host", "row.ts:Row.a")
            }
        sure = {name: [hit.code.split("(")[0] for hit in sites.hits if hit.cls == "calls-target"] for name, sites in found.items()}
        assert sure == {
            "lib.py:Row.a": ["def by_name", "def reads", "def both", "take = row.a  # it"],
            "lib.py:Pair.a": [],
            "row.go:Row.Host": ["func reads", "func both"],
            "row.ts:Row.a": ["export function reads", "export function both"],
        }
        # who sets it so is told once all the same: by a line to decide, or where that has no such word, by the link alone
        lines = {
            name: {hit.line for hit in sites.hits if hit.path == name.partition(":")[0].replace("lib", "app")}
            for name, sites in found.items()
        }
        only = {name: [(link.caller.split(":")[1], link.line) for link in sites.graph_only] for name, sites in found.items()}
        assert lines["lib.py:Row.a"] >= {4, 9, 11, 15} and 17 in lines["lib.py:Pair.a"] and 7 in lines["row.go:Row.Host"]
        by_the_link = {
            "lib.py:Row.a": [("number", 18)],
            "lib.py:Pair.a": [],
            "row.go:Row.Host": [("given", 7)],
            "row.ts:Row.a": [("given", 3)],
        }
        assert only == by_the_link  # of `x.Host` in Go it is known that it is the one of `url.URL`
        repo.write("app.py", BY_POSITION["app.py"] + "\n\nLATER = 1\n")
        repo.write("row.go", BY_POSITION["row.go"] + "\nvar later = 1\n")
        repo.write("row.ts", BY_POSITION["row.ts"] + "export const later = 1\n")
