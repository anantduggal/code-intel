"""A function that calls another one several times is one caller with several places, and whoever asks is told all of them."""

from __future__ import annotations

import asyncio
import json
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.agent.grep_hook import Index, hit_lines, ident_lines
from code_intel.agent.grep_index import build_index
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore
from code_intel.explorer.app import create_mcp_server, impact_payload, trace_payload
from code_intel.explorer.changes import changes_payload
from code_intel.explorer.drawing import draw
from code_intel.explorer.project import Project
from code_intel.graph import KnowledgeGraph, Place, each_call, one_for_each_pair, places_of
from code_intel.mcp.formatting import format_places
from code_intel.models import Edge, Node
from code_intel.pr.markdown import render_markdown
from code_intel.tests.differential import Repo, build
from code_intel.tests.test_java_plugin import needs_grammar

SHOP = """from lib import price


def order(items):
    first = price(items[0])
    rest = 0
    for item in items[1:]:
        rest += price(item)
    return first + price(rest, 2)


def quote(item):
    return price(item) + price(item, 3)


def once(item):
    return price(item)
"""
MANY = "from lib import price\n\n\ndef many(x):\n" + "    price(x)\n" * 40


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "repo")
    made.write("lib.py", "def price(x, rate=1):\n    return x * rate\n")
    made.write("shop.py", SHOP)
    made.commit("shop")
    return made


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel" / "graph.db"


def _drawn(store: GraphStore, repo: Repo, node_id: str) -> dict[str, tuple[str, str]]:
    """Who stands above it on its page of the explorer: where, and what it is said to do."""
    rows = draw(Project(store, repo.path, _db(repo).parent), {"at": node_id}, {})["rows"]
    return {row["label"]: (row["sub"], row["names"][0]["why"]) for row in rows if row["names"]}


def _asked(repo: Repo, *args: str) -> str:
    given = [*args, "--db", str(_db(repo)), "--repo", str(repo.path)]
    return CliRunner().invoke(cli, given, catch_exceptions=False, env={"COLUMNS": "200"}).stdout


def _told(repo: Repo, tool: str, **given: object) -> str:
    out = asyncio.run(create_mcp_server(_db(repo), repo_path=repo.path).call_tool(tool, given))
    content = out.content if isinstance(out, CallToolResult) else out[0] if isinstance(out, tuple) else out
    return "".join(getattr(part, "text", "") for part in content)


def _links(db: Path) -> list[list[Any]]:
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        return [
            list(row)
            for row in store.query(f"SELECT a.id, b.id, r.type, r.confidence, r.metadata FROM {LINKS} ORDER BY a.id, b.id, r.type")
        ]


def test_callers_names_every_place(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    places = {row["name"]: row["called_at"] for row in json.loads(_asked(repo, "callers", "price", "--json"))["callers"]}
    assert places == {"order": [[5, 12], [8, 16], [9, 19]], "quote": [[13, 11], [13, 25]], "once": [[17, 11]]}
    listed = {line.split()[0]: line for line in _asked(repo, "callers", "price").splitlines() if "shop.py" in line}
    assert "5, 8, 9" in listed["order"] and "13 (2 times)" in listed["quote"] and "17" in listed["once"].split("shop.py:16")[1]


@pytest.mark.parametrize(("tool", "given"), [("context", {"include": ["all"]}), ("impact", {}), ("impact", {"include": ["all"]})])
def test_each_tool_names_every_place(repo: Repo, tool: str, given: dict[str, object]) -> None:
    build(repo.path, _db(repo), incremental=False)
    said = _told(repo, tool, symbol="price", **given)
    by_name = {
        name: next(line for line in said.splitlines() if name in line and "price" not in line) for name in ("order", "quote", "once")
    }
    assert "at 5, 8, 9" in by_name["order"] and "at 13 (2 times)" in by_name["quote"] and "at 17" in by_name["once"]


def test_callers_shows_each_of_many_places(repo: Repo) -> None:
    repo.write("many.py", MANY)
    repo.commit("many")
    build(repo.path, _db(repo), incremental=False)
    assert "".join(f"   {line} | price(x)\n" for line in range(5, 45)) in _told(repo, "callers", symbol="price")
    row = next(r for r in json.loads(_asked(repo, "callers", "price", "--json"))["callers"] if r["name"] == "many")
    assert [line for line, _ in row["called_at"]] == list(range(5, 45))


def test_a_file_that_calls_outside_any_function_has_every_line(repo: Repo) -> None:
    repo.write("prices.py", "from lib import price\n\nLOW = price(1)\nHIGH = price(2)\n\nprint(LOW, HIGH)\nBOTH = price(3) + price(4)\n")
    repo.commit("prices")
    build(repo.path, _db(repo), incremental=False)
    row = next(r for r in json.loads(_asked(repo, "callers", "price", "--json"))["callers"] if r["file_path"] == "prices.py")
    assert (row["kind"], row["called_at"]) == ("File", [[3, 6], [4, 7], [7, 7], [7, 18]])
    for said in (_asked(repo, "callers", "price"), _told(repo, "impact", symbol="price")):
        assert any("prices.py" in line and "3, 4, 7 (2 times)" in line for line in said.splitlines()), said
    lines = "   3 | LOW = price(1)\n   4 | HIGH = price(2)\n   7 | BOTH = price(3) + price(4)\n"
    assert f". prices.py [prices.py] (File)\n{lines}" in _told(repo, "callers", symbol="price")


STORES = """package shop

type Store interface{ Load(id int) int }

type Reader interface{ Load(id int) int }

type Disk struct{}

func (Disk) Load(id int) int { return id }

type Tape struct{}

func (Tape) Load(id int) int { return -id }

func Twice(s Store) int {
	first := s.Load(1)
	return first + s.Load(2)
}

func Each(s Store, r Reader, d Disk) int {
	a := s.Load(1)
	b := r.Load(2)
	return a + b + d.Load(3)
}
"""


def test_a_line_that_only_possibly_reads_a_field_says_so_in_every_answer(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Line 3 surely reads the amount of a Price, line 4 that of a Price or of a Cost: one link, and each line is as sure as it is."""
    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,diff_impact")
    till = "export interface Price { amount: number }\nexport interface Cost { amount: string }\n"
    repo.write("till.ts", till)
    use = """import type { Cost, Price } from "./till"
export function use(price: Price, either: Price | Cost) {
  const sure = price.amount
  return [sure, either.amount]
}
"""
    repo.write("use.ts", use)
    repo.commit("till")
    build(repo.path, _db(repo), incremental=False)
    field, lines = "till.ts:Price.amount:Field", "3, 4 (uncertain)"
    for command in ("callers", "impact"):
        assert lines in _asked(repo, command, field), command
    assert "3 | const sure = price.amount\n   4 | return [sure, either.amount] (uncertain)\n" in _told(repo, "callers", symbol=field)
    assert f"at {lines}" in _told(repo, "impact", symbol=field)
    repo.write("till.ts", till.replace("amount: number", "amount: bigint"))
    build(repo.path, _db(repo), incremental=True)
    for said in (_asked(repo, "diff-impact", "HEAD"), _told(repo, "diff_impact", ref="HEAD")):
        assert "use.ts:3, use.ts:4 (possible)" in " ".join(said.split()), said


def test_a_call_through_an_interface_has_every_line_and_is_only_possible(repo: Repo) -> None:
    repo.write("go.mod", "module shop\n\ngo 1.22\n")
    repo.write("stores.go", STORES)
    repo.commit("stores")
    build(repo.path, _db(repo), incremental=False)
    disk = "stores.go:Disk.Load:Method"
    called = {
        r["name"]: [(line, *more[1:]) for line, *more in r["called_at"]]
        for r in json.loads(_asked(repo, "callers", disk, "--json"))["callers"]
    }
    assert called == {"Twice": [(16, 0.6), (17, 0.6)], "Each": [(21, 0.6), (22, 0.6), (23,)]}
    table = [line for line in _asked(repo, "callers", disk).splitlines() if "stores.go:" in line]
    assert any("Twice" in line and "16 (uncertain), 17 (uncertain)" in line and "through Store.Load" in line for line in table), table
    assert any("Each" in line and "21 (uncertain), 22 (uncertain), 23 " in line for line in table), table
    said = _told(repo, "context", symbol=disk, include=["all"])
    assert "at 16, 17 (possible, through Store.Load)" in next(line for line in said.splitlines() if "Twice [" in line), said
    assert "at 21 (uncertain), 22 (uncertain), 23" in next(line for line in said.splitlines() if "Each [" in line), said
    said = _told(repo, "callers", symbol=disk)
    assert "Twice [stores.go:15] (Function) (possible, through Store.Load)\n   16 | first := s.Load(1) (uncertain)\n" in said
    assert "\n   22 | b := r.Load(2) (uncertain)\n   23 | return a + b + d.Load(3)\n" in said
    said = _told(repo, "impact", symbol=disk)
    assert "direct caller at 16 (uncertain), 17 (uncertain), through Store.Load" in next(
        line for line in said.splitlines() if "`Twice`" in line
    ), said
    callees = _told(repo, "context", symbol="stores.go:Each:Function", include=["all"]).partition("## Callees")[2]
    assert "at 21 (uncertain), 22 (uncertain), 23" in next(line for line in callees.splitlines() if "Disk.Load [" in line), callees
    assert "at 21, 22 (possible, through " in next(line for line in callees.splitlines() if "Tape.Load [" in line), callees
    way = CliRunner().invoke(cli, ["trace", "Twice", "Tape.Load", "--db", str(_db(repo))], catch_exceptions=False).output
    assert "called at stores.go:16 (uncertain), 17 (uncertain) as Store.Load, may run this one" in way, way


def test_an_update_leaves_the_places_that_a_fresh_build_finds(repo: Repo, tmp_path: Path) -> None:
    kept = tmp_path / "kept" / "graph.db"  # outside, or the other build would read its files
    repo.write(
        "base.py",
        "class A:\n    def run(self):\n        A().step()\n        self.step()\n        return self.step()\n\n    def step(self):\n        return 1\n",
    )
    repo.write("sub.py", "from base import A\n\n\nclass B(A):\n    def step(self):\n        return 2\n")
    repo.commit("classes")
    build(repo.path, kept, incremental=False)
    override = next(json.loads(row[4]) for row in _links(kept) if row[:3] == ["base.py:A.run:Method", "sub.py:B.step:Method", "CALLS"])
    assert override["places"] == [[4, 13], [5, 20]]  # ``A()`` is no B
    for name, text in {
        "shop.py": SHOP.replace("    rest = 0\n", "").replace("price(rest, 2)", "rest"),  # places move and go, in the caller
        "lib.py": "# moved\n\ndef price(x, rate=1):\n    return x * rate\n",  # the callers' file is not read again
        "sub.py": "from base import A\n\n\nclass C(A):\n    def step(self):\n        return 3\n",  # what an override's callers may run
    }.items():
        repo.write(name, text)
        repo.commit(name)
        build(repo.path, kept, incremental=True)
        build(repo.path, tmp_path / name / "graph.db", incremental=False)
        assert _links(kept) == _links(tmp_path / name / "graph.db"), name


def test_the_grep_hook_knows_every_place(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    build_index(_db(repo), repo.path, index := repo.path / ".code-intel" / "grep_hook.sqlite")
    found = "\n".join(f"shop.py:{n}:{line}" for n, line in enumerate(SHOP.splitlines(), 1) if "price(" in line)
    said, _ = hit_lines(Index(str(index), str(repo.path)), found, str(repo.path))
    assert [line.split(":")[0].strip() for line in said if "-> calls price" in line] == ["5", "8", "9", "13", "17"]


@pytest.mark.parametrize(
    ("files", "target", "lines"),
    [
        (
            {"go.mod": "module shop\n\ngo 1.22\n", "a.go": "package shop\n\nfunc price(x int) int { return x }\n\nfunc order(x int) int {\n\ta := price(x)\n\tb := price(a)\n\treturn b + price(b)\n}\n"},
            "a.go:price:Function",
            [6, 7, 8],
        ),
        (
            {"Cargo.toml": "[package]\nname = \"shop\"\nversion = \"0.1.0\"\n", "src/lib.rs": "fn price(x: i32) -> i32 { x }\n\npub fn order(x: i32) -> i32 {\n    let a = price(x);\n    let b = price(a);\n    b + price(b)\n}\n"},
            "src/lib.rs:price:Function",
            [4, 5, 6],
        ),
        (
            {"shop.c": "static int price(int x) { return x; }\n\nint order(int x) {\n    int a = price(x);\n    int b = price(a);\n    return b + price(b);\n}\n"},
            "shop.c:price:Function",
            [4, 5, 6],
        ),
        (
            {"src/Shop.java": "class Shop {\n    int price(int x) { return x; }\n\n    int order(int x) {\n        int a = price(x);\n        int b = price(a);\n        return b + price(b);\n    }\n}\n"},
            "src/Shop.java:Shop.price:Method",
            [5, 6, 7],
        ),
        (
            {"lib.ts": "export function price(x: number): number { return x }\n", "shop.ts": "import { price } from './lib'\n\nexport function order(x: number): number {\n  const a = price(x)\n  const b = price(a)\n  return b + price(b)\n}\n"},
            "lib.ts:price:Function",
            [4, 5, 6],
        ),
    ],
    ids=["Go", "Rust", "C", "Java", "TypeScript"],
)  # fmt: skip
def test_other_languages_name_every_line(tmp_path: Path, files: dict[str, str], target: str, lines: list[int]) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in files.items():
        repo.write(name, text)
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    (row,) = json.loads(_asked(repo, "callers", target, "--json"))["callers"]
    assert (row["name"], [line for line, *_ in row["called_at"]]) == ("order", lines)


JAVA = """class Shop {
    static int tax(int n) { return n; }
    static int tax(long n) { return 0; }

    void run(java.util.List<Integer> all, Shop shop) {
        shop.tax(1); /* é */ shop.tax(2);
        shop.tax(3L);
        all.forEach(Shop::tax);
    }

    void each(java.util.List<Integer> all, Shop shop) {
        new java.util.ArrayList<Integer>(); new Shop.Till<Integer>(1);
        shop.one(1);
        all.forEach(Shop::one);
    }

    static int one(int n) { return n; }

    static class Till<T> {
        Till(int n) { }
    }
}
"""


@needs_grammar
def test_java_stores_line_and_column_of_each_call_and_each_reference(tmp_path: Path) -> None:
    """A reference through the class is surer than a call on a variable: whichever link stays, it has the places of both."""
    repo = Repo(tmp_path / "repo")
    repo.write("Shop.java", JAVA)
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    lines = JAVA.splitlines()
    found = {}
    for source, target, kind, _, metadata in _links(_db(repo)):
        if kind == "CALLS":
            called = target.split(":")[1].rsplit(".", 1)[1]
            places = places_of(json.loads(metadata))
            found[source.split(":")[1].split("(")[0], called] = [(at[0], lines[at[0] - 1][at[1] :][:4]) for at in places]
    assert found == {
        ("Shop.run", "tax(int)"): [(6, "tax("), (6, "tax(")],
        ("Shop.run", "tax(long)"): [(7, "tax(")],
        ("Shop.each", "Till"): [(12, "Till")],
        ("Shop.each", "one"): [(13, "one("), (14, "one)")],
    }


def test_trace_sites_the_pack_and_the_plan_name_every_place(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    of_path = CliRunner().invoke(cli, ["trace", "order", "price", "--db", str(_db(repo))], catch_exceptions=False).stdout
    assert "called at shop.py:5, 8, 9" in of_path
    assert "calls #0 at 5, 8, 9 conf=" in _asked(repo, "pack", "price")
    assert "Check order in shop.py (call 5, 8, 9, confidence" in _asked(repo, "plan", "price is wrong in lib.py")
    sites = [line for line in _asked(repo, "sites", "price").splitlines() if "shop.py" in line]
    assert len(sites) >= 4


def test_the_link_that_stays_is_the_surest_and_has_the_places_of_all() -> None:
    graph = KnowledgeGraph()
    for name in "ab":
        graph.add_node(Node(name, name, NodeKind.FUNCTION, "a.py"))
    for confidence, more in ((0.8, {"call_at": [9, 4]}), (1.0, {"call_line": 7}), (0.8, {"call_at": [2, 0]}), (0.8, {"call_at": [9, 4]})):
        graph.add_edge(Edge("a", "b", EdgeType.CALLS, confidence, more))
    graph.normalize_for_storage()
    graph.normalize_for_storage()
    (link,) = graph.iter_edges()
    said = {key: value for key, value in link.metadata.items() if key != "calls"}
    assert (link.confidence, said) == (1.0, {"call_line": 7, "places": [[2, 0, 0.8], [7], [9, 4, 0.8]]})
    assert [(call.confidence, places_of(call.metadata)) for call in each_call(link)] == [
        (0.8, [[2, 0]]),
        (1.0, [[7]]),
        *[(0.8, [[9, 4]])] * 2,
    ]


def test_the_places_are_written_in_the_order_of_the_text() -> None:
    examples: list[tuple[list[Place], str]] = [
        ([], ""),
        ([[5, 12]], "5"),
        ([[5, 12], [8], [9, 19]], "5, 8, 9"),
        ([[13, 11], [13, 25]], "13 (2 times)"),
        ([[5, 4, 0.6], [6, 4], [7, 11]], "5 (uncertain), 6, 7"),
        ([[5, 4], [8, 4, 0.5], [9, None, 0.5], [9, None, 0.5], [11, 0, 0.8]], "5, 8 (uncertain), 9 (2 times) (uncertain), 11"),
        ([[5, 4], [5, 20, 0.6]], "5, 5 (uncertain)"),
        ([*([line] for line in range(1, 12)), [11, 30]], "1, 2, 3, 4, 5, 6, 7, 8, 9, 10, ... (12 places)"),
    ]
    assert [format_places(places) for places, _ in examples] == [said for _, said in examples]


def test_a_change_names_every_place_that_calls_what_it_touches(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,diff_impact")
    repo.write("lib.py", "def price(x, rate=2):\n    return x * rate\n")
    repo.commit("another rate")
    build(repo.path, _db(repo), incremental=False)
    report = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))
    assert {row["name"]: [line for line, _ in row["called_at"]] for row in report["outside_callers"]} == {
        "order": [5, 8, 9], "quote": [13, 13], "once": [17],
    }  # fmt: skip
    for said in (
        _asked(repo, "diff-impact", "HEAD~1..HEAD"),
        _told(repo, "diff_impact", ref="HEAD~1..HEAD", include=["all"]),
        render_markdown(report),
    ):
        line = {name: next(row for row in said.splitlines() if name in row and "shop.py" in row) for name in ("order", "quote")}
        assert "5, 8, 9" in line["order"] and "13 (2 times)" in line["quote"], said


def test_a_caller_that_hands_the_function_on_too_is_named_there(repo: Repo) -> None:
    repo.write("desk.py", "from lib import price\n\n\ndef bill(show):\n    show(price)\n    return price(1)\n")
    repo.commit("desk")
    build(repo.path, _db(repo), incremental=False)
    found = json.loads(_asked(repo, "callers", "price", "--json"))
    at = {kind: {r["name"]: [line for line, *_ in r["called_at"]] for r in found[kind]} for kind in ("callers", "references")}
    assert at["callers"]["bill"] == [6] and at["references"]["bill"] == [5]
    said = _asked(repo, "callers", "price")
    assert "refer to it in other ways" in said


def test_the_page_is_given_every_place(repo: Repo) -> None:
    repo.write("lib.py", "def price(x, rate=2):\n    return x * rate\n")
    repo.commit("another rate")
    build(repo.path, _db(repo), incremental=False)
    with GraphStore(_db(repo)) as store:
        store.init_db(read_only=True)
        for given in (impact_payload(store, "lib.py:price:Function"), changes_payload(store, str(repo.path), "HEAD~1..HEAD")):
            (order,) = (row for row in given["affected"] if row["name"] == "order")
            assert [line for line, _ in order["called_at"]] == [5, 8, 9]
            assert "uses" not in order  # what the places were found with
        callers = _drawn(store, repo, "lib.py:price:Function")
        assert callers["order"] == ("shop.py, line 5", "calls it in lines 5, 8, 9") and callers["once"] == ("shop.py, line 17", "calls it")
        (path,) = trace_payload(store, {"source": "order", "target": "price"})["paths"]
        assert [line for line, _ in path["steps"][1]["called_at"]] == [5, 8, 9]


def test_a_caller_of_two_changed_functions_has_the_places_of_both(repo: Repo) -> None:
    repo.write("lib.py", "def price(x, rate=1):\n    return x * rate\n\n\ndef tax(x):\n    return x\n")
    repo.write("desk.py", "from lib import price, tax\n\n\ndef bill(x):\n    a = tax(x)\n    b = price(a)\n    return tax(b)\n")
    repo.commit("desk")
    repo.write("lib.py", "def price(x, rate=2):\n    return x * rate\n\n\ndef tax(x):\n    return x + 1\n")
    repo.commit("both")
    build(repo.path, _db(repo), incremental=False)
    report = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))
    (row,) = (row for row in report["outside_callers"] if row["name"] == "bill")
    assert row["called_at"] == [[5, 8], [6, 8], [7, 11]]


def test_a_removed_name_is_shown_with_every_line_that_uses_it(repo: Repo) -> None:
    repo.write("lib.py", "RATE = 1\n")
    repo.commit("no price")
    build(repo.path, _db(repo), incremental=False)
    report = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))
    (gone,) = report["removed"]
    assert [ref["lines"] for ref in gone["referenced_by"]] == [[1, 5, 8, 9, 13, 17]]
    places = {row["name"]: [line for line, *_ in row["called_at"]] for row in report["outside_callers"]}
    assert places == {"order": [5, 8, 9], "quote": [13], "once": [17]}
    cli = _asked(repo, "diff-impact", "HEAD~1..HEAD")
    row = next(line for line in cli.splitlines() if "price" in line and "lib.py:1" in line)
    assert "5, 8, 9, 13, 17" in row

    removed, heading, callers = render_markdown(report).partition("#### Callers outside the diff")
    assert heading
    row = next(line for line in removed.splitlines() if "price" in line and "lib.py:1" in line)
    assert row.split("|")[-2].strip() == "`shop.py:1`"
    table = callers.partition("\n#### ")[0]
    for name, lines in {"order": "5, 8, 9", "quote": "13", "once": "17"}.items():
        shown = [line.split("|")[3].strip() for line in table.splitlines() if line.startswith(f"| `{name}` |")]
        assert shown == [lines]


def test_a_removed_name_is_shown_in_every_file_that_uses_it(repo: Repo) -> None:
    desks = [f"desk{n}.py" for n in range(5)]
    for desk in desks:
        repo.write(desk, "from lib import price\n\nBILL = price(1)\n")
    repo.commit("desks")
    repo.write("lib.py", "RATE = 1\n")
    repo.commit("no price")
    build(repo.path, _db(repo), incremental=False)
    said = _asked(repo, "diff-impact", "HEAD~1..HEAD")
    row = next(line for line in said.splitlines() if "price" in line and "lib.py:1" in line)
    assert [desk for desk in desks if f"{desk}:1, 3" not in row] == []


def test_a_call_that_may_reach_a_changed_override_has_its_places(repo: Repo) -> None:
    text = "class A:\n    def step(self):\n        return 1\n\n\nclass B(A):\n    def step(self):\n        return 2\n\n\ndef run(a: A):\n    a.step()\n    return a.step()\n"
    repo.write("steps.py", text)
    repo.commit("steps")
    repo.write("steps.py", text.replace("return 2", "return 3"))
    repo.commit("another step")
    build(repo.path, _db(repo), incremental=False)
    (row,) = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))["outside_callers"]
    assert (row["name"], [line for line, *_ in row["called_at"]]) == ("run", [12, 13])


JOBS = """class Job:
    def run(self):
        return 0


class Mail(Job):
    def run(self):
        return 1

    def stop(self):
        return 2


def use(job: Job, mail: Mail):
    job.run()
    mail.stop()
    return mail.stop()


def each(jobs: list[Job], mail: Mail):
    for job in jobs:
        job.run()
    return mail.stop()
"""
BOTH = """

def both(job: Job, mail: Mail):
    job.run()
    return mail.run()
"""


def _places_of(rows: list[dict[str, Any]], name: str) -> list[tuple[int, float | None]]:
    (row,) = (row for row in rows if row["name"] == name)
    return [(at[0], at[2] if len(at) > 2 else None) for at in row["called_at"]]


def test_a_question_about_a_class_says_which_places_are_only_possible(repo: Repo) -> None:
    """``job.run()`` may run ``Mail.run``; ``mail.stop()`` runs ``Mail.stop``. The row of ``use`` shows its surest link."""
    repo.write("jobs.py", JOBS)
    repo.commit("jobs")
    build(repo.path, _db(repo), incremental=False)
    assert _places_of(json.loads(_asked(repo, "callers", "Mail", "--json"))["callers"], "use") == [(15, 0.6), (16, None), (17, None)]
    assert _places_of(json.loads(_asked(repo, "callers", "Mail", "--json"))["references"], "use") == [(14, None)]  # its type
    assert _places_of(json.loads(_asked(repo, "callers", "Mail.run", "--json"))["callers"], "use") == [(15, 0.6)]
    impact = json.loads(_asked(repo, "impact", "Mail", "--json"))["tiers"]
    assert _places_of([row for rows in impact.values() for row in rows], "use") == [(14, None), (15, 0.6), (16, None), (17, None)]
    for said in (_asked(repo, "callers", "Mail"), _asked(repo, "impact", "Mail"), _told(repo, "impact", symbol="Mail")):
        assert "15 (uncertain), 16, 17" in next(line for line in said.splitlines() if "use" in line and ":14" in line)


def test_the_page_is_told_which_places_are_only_possible(repo: Repo) -> None:
    repo.write("jobs.py", JOBS + BOTH)
    repo.commit("jobs")
    build(repo.path, _db(repo), incremental=False)
    repo.write("jobs.py", (JOBS + BOTH).replace("return 1\n", "return 5\n"))
    repo.commit("another mail")
    build(repo.path, _db(repo), incremental=False)
    with GraphStore(_db(repo)) as store:
        store.init_db(read_only=True)
        changed = changes_payload(store, str(repo.path), "HEAD~1..HEAD")["affected"]
        callers = _drawn(store, repo, "jobs.py:Mail.run:Method")
    assert _places_of(changed, "use") == [(15, 0.6)] and _places_of(changed, "both") == [(27, 0.6), (28, None)]
    assert callers == {
        "use": ("jobs.py, line 15", "may call it"),
        "each": ("jobs.py, line 22", "may call it"),
        "both": ("jobs.py, line 27", "calls it in lines 27 (uncertain), 28"),
    }


def test_a_call_is_no_surer_for_what_else_its_row_stands_for(repo: Repo) -> None:
    """``typed`` surely names the type ``Mail``, and the module surely imports it: neither says that ``job.run()`` runs ``Mail.run``."""
    repo.write("jobs.py", JOBS)
    repo.write(
        "main.py",
        "from jobs import Job, Mail, load\n\nbase: Job = load()\nbase.run()\n\n\ndef typed(job: Job, mail: Mail):\n    job.run()\n    return mail\n",
    )
    repo.commit("jobs")
    repo.write("jobs.py", JOBS.replace("class Mail(Job):", "class Mail(Job, object):"))
    repo.commit("another mail")
    build(repo.path, _db(repo), incremental=False)
    impact = json.loads(_asked(repo, "impact", "Mail", "--json"))["tiers"]
    outside = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))["outside_callers"]
    rows = [row for found in impact.values() for row in found]
    assert _places_of(rows, "typed") == _places_of(outside, "typed") == [(7, None), (8, 0.6)]
    assert _places_of(rows, "main.py") == [(1, None), (4, 0.6)]
    for said in (_asked(repo, "impact", "Mail"), _told(repo, "impact", symbol="Mail"), _asked(repo, "diff-impact", "HEAD~1..HEAD")):
        assert "8 (uncertain)" in next(line for line in said.splitlines() if "typed" in line), said


@pytest.mark.parametrize("lines", [[9], [7, 9]])
def test_a_stored_place_says_how_sure_it_is_beside_a_surer_link_without_one(lines: list[int]) -> None:
    edges = [Edge("a", "b", EdgeType.CALLS, 1.0, {}), *(Edge("a", "b", EdgeType.CALLS, 0.6, {"call_at": [line, 4]}) for line in lines)]
    for order in permutations(edges):
        (link,) = one_for_each_pair(order, {"a", "b"})[0].values()
        assert (link.confidence, places_of(link.metadata)) == (1.0, [[line, 4, 0.6] for line in lines])


def test_a_place_that_the_surest_link_has_is_stored_once() -> None:
    edges = [Edge("a", "b", EdgeType.CALLS, 1.0, {"call_at": [9, 4]}), Edge("a", "b", EdgeType.CALLS, 0.6, {"call_at": [9, 4]})]
    for order in permutations(edges):
        (link,) = one_for_each_pair(order, {"a", "b"})[0].values()
        assert "places" not in link.metadata and places_of(link.metadata) == [[9, 4]]


def test_the_lines_of_sites_and_of_the_grep_hook_say_which_calls_are_only_possible(repo: Repo) -> None:
    repo.write("jobs.py", JOBS + BOTH)
    repo.commit("jobs")
    build(repo.path, _db(repo), incremental=False)
    said = _asked(repo, "sites", "Mail.run").splitlines()
    assert [line.split()[:2] for line in said if "in use " in line or "in both " in line] == [
        ["jobs.py:15", "(uncertain)"], ["jobs.py:27", "(uncertain)"], ["jobs.py:28", "in"]
    ]  # fmt: skip
    assert next(line for line in said if line.startswith("Direct callers")).endswith(
        "(3): jobs.py:use (uncertain), jobs.py:each (uncertain), jobs.py:both"
    )
    found = json.loads(_asked(repo, "sites", "Mail.run", "--json"))
    assert [(hit["line"], hit["uncertain"]) for hit in found["hits"] if hit["cls"] == "calls-target"] == [
        (15, True),
        (22, True),
        (27, True),
        (28, False),
    ]
    assert found["callers"] == ["jobs.py:use", "jobs.py:each", "jobs.py:both"]

    build_index(_db(repo), repo.path, index := repo.path / ".code-intel" / "grep_hook.sqlite")
    hook = Index(str(index), str(repo.path))
    lines, _ = hit_lines(hook, "jobs.py:15:    job.run()\njobs.py:27:    job.run()\njobs.py:28:    return mail.run()", str(repo.path))
    assert lines[1:] == [
        "  15: in use -> calls Job.run, Mail.run (uncertain)",
        "  27: in both -> calls Job.run, Mail.run (uncertain)",
        "  28: in both -> calls Mail.run",
    ]
    (mail,) = (line for line in ident_lines(hook, "run") if "Mail.run" in line)
    assert mail.endswith("3 resolved caller(s): use (jobs.py:15, uncertain); each (jobs.py:22, uncertain); both (jobs.py:28)")


def test_a_change_says_which_places_are_only_possible(repo: Repo) -> None:
    """A call to the method that a changed one overrides may run it."""
    repo.write("jobs.py", JOBS)
    repo.commit("jobs")
    repo.write("jobs.py", JOBS.replace("return 1", "return 3").replace("return 2", "return 4"))
    repo.commit("both methods")
    build(repo.path, _db(repo), incremental=False)
    outside = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))["outside_callers"]
    assert _places_of(outside, "each") == [(22, 0.6), (23, None)]
    assert _places_of(outside, "use") == [(15, 0.6), (16, None), (17, None)]


def test_a_removed_method_that_a_base_class_answers_now_is_only_possible(repo: Repo) -> None:
    jobs = JOBS.replace("job: Job,", "job: Mail,")
    repo.write("jobs.py", jobs)
    repo.commit("jobs")
    gone = jobs.replace("    def run(self):\n        return 1\n\n    def stop(self):\n        return 2\n", "    pass\n")
    repo.write("jobs.py", gone)
    repo.commit("no methods")
    build(repo.path, _db(repo), incremental=False)
    outside = json.loads(_asked(repo, "diff-impact", "HEAD~1..HEAD", "--json"))["outside_callers"]
    lines = [n for n, line in enumerate(gone.splitlines(), 1) if "job.run()" in line or "mail.stop()" in line][:3]
    assert _places_of(outside, "use") == list(zip(lines, [0.5, None, None], strict=True))
