"""An agent that asks the server who calls a class, a hook or a function hears of every use that the graph knows, as the command says it."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import TextContent

from code_intel.cli import cli
from code_intel.constants import ASIDE_EDGES
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import resolve_graph
from code_intel.mcp.tools.callers import _DOES
from code_intel.mcp.tools.impact import DEPENDENT_EDGE_WEIGHTS
from code_intel.tests.differential import Repo, build

FILES = {
    "lib.py": """class Mail:
    def send(self):
        return self.pack()

    def pack(self):
        return 1

    def copy(self):
        return Mail()


def price(x):
    return x
""",
    "use.py": """from lib import Mail, price


def ship(m: Mail):
    return m.send()


def make():
    return Mail()


def post():
    mail = Mail()
    return mail.send()


def table(items):
    return price(1), list(map(price, items))
""",
    "about.py": "from lib import Mail\n\n\ndef first(m):\n    return Mail.send(m)\n",
    "cart.ts": "export function useCart() {\n  return 1\n}\n",
    "row.tsx": "export function Row() {\n  return <b />\n}\n",
    "page.tsx": "import { useCart } from './cart'\nimport { Row } from './row'\n\nexport function Page() {\n  useCart()\n  return <Row />\n}\n",
    "cell.tsx": "export function Cell() {\n  return <b />\n}\n",
    "list.tsx": "import { Cell } from './cell'\n\nexport function List() {\n  const first = Cell()\n  return <Cell />\n}\n",
    "package.json": '{"name": "shop"}\n',
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("shop") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


def _tool(shop: Path, symbol: str) -> str:
    server = create_mcp_server(shop / ".code-intel" / "graph.db", repo_path=shop)
    asked = asyncio.run(server.call_tool("callers", {"symbol": symbol}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


def test_the_tool_recovers_locations_for_an_import_link_without_them(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("lib.py", "def price():\n    return 3\n")
    repo.write("use.py", "# prices\nfrom lib import price\n\nfrom lib import price as other\n")
    repo.commit("imports")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    with sqlite3.connect(resolve_graph(db)) as graph:
        changed = graph.execute(
            """UPDATE Link SET metadata = json_remove(metadata, '$.call_at', '$.places')
               WHERE type = 'IMPORTS' AND source = (SELECT num FROM CodeNode WHERE id = 'use.py:use.py:File')
               AND target = (SELECT num FROM CodeNode WHERE id = 'lib.py:price:Function')"""
        )
        assert changed.rowcount == 1

    said = _tool(repo.path, "price").splitlines()
    assert [line for line in said if "from lib import price" in line] == [
        "   2 | from lib import price",
        "   4 | from lib import price as other",
    ]


def test_the_tool_answers_for_a_file_loaded_by_path(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("loader.py", 'import runpy\n\ndef load():\n    return runpy.run_path("ledger.py")\n')
    repo.write("ledger.py", "def price():\n    return 3\n")
    repo.commit("load a file by its path")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)

    said = _tool(repo.path, "ledger.py:ledger.py:File")
    assert "loader.py" in said and "imports it" in said


def test_a_class_with_what_calls_its_methods_and_who_names_it(shop: Path) -> None:
    """Who makes one comes before who only calls a method, so that these never take its room."""
    assert (
        _tool(shop, "Mail")
        == """## Callers of Mail [lib.py:1], its methods included: 4

1. make [use.py:8] (Function)
   9 | return Mail()
2. post [use.py:12] (Function), calls `Mail`, `send`
   13 | mail = Mail()
   14 | return mail.send()
3. first [about.py:4] (Function), calls `send`
   5 | return Mail.send(m)
4. ship [use.py:4] (Function), calls `send`
   5 | return m.send()

3 refer to it in other ways: 2 import it, 1 uses it as a type
- about.py [about.py] (File), imports it
   1 | from lib import Mail
- use.py [use.py] (File), imports it
   1 | from lib import Mail, price
- ship [use.py:4] (Function), uses it as a type
   4 | def ship(m: Mail):

In the class itself: 1 line, 9
- Mail.copy [lib.py:8] (Method)
   9 | return Mail()

For the lines that name one of its methods ask with that method.

Every line in the project's files that names `Mail`, as they are now, is above or counted here: a text search finds no more. \
A use under another name is not in the text."""
    )


@pytest.mark.parametrize(
    ("symbol", "how", "line"), [("useCart", "uses the hook", "5 | useCart()"), ("Row", "renders it", "6 | return <Row />")]
)
def test_what_runs_a_hook_or_a_component_is_a_caller(shop: Path, symbol: str, how: str, line: str) -> None:
    said = _tool(shop, symbol)
    assert said.splitlines()[0].endswith(": 1") and f"\n1. Page [page.tsx:4] (Component), {how}\n   {line}\n" in said
    assert "\n1 refers to it in other ways: 1 imports it\n" in said


def test_who_uses_it_in_two_ways_is_one_caller_with_one_line(shop: Path) -> None:
    said = _tool(shop, "Cell").splitlines()
    assert said[0] == "## Callers of Cell [cell.tsx:1]: 1"
    assert [line for line in said if line[:1].isdigit()] == [
        "1. List [list.tsx:3] (Component), calls it; renders it",
        "1 refers to it in other ways: 1 imports it",
    ]


def test_each_kind_of_link_has_its_words() -> None:
    assert set(DEPENDENT_EDGE_WEIGHTS) | {"DEFINES"} | {"SHAPE"} | set(ASIDE_EDGES) == set(_DOES) | {"CALLS"}


@pytest.mark.parametrize("symbol", ["Mail", "Cell", "lib.py:Mail.send:Method"])
def test_the_tool_and_the_command_count_the_same(shop: Path, symbol: str) -> None:
    given = ["callers", symbol, "--json", "--db", str(shop / ".code-intel" / "graph.db"), "--repo", str(shop)]
    command = json.loads(CliRunner().invoke(cli, given, catch_exceptions=False).stdout)
    said = _tool(shop, symbol)
    others = len({row["id"] for row in command["references"]})
    assert said.splitlines()[0].endswith(f": {command['count']}")
    assert (f"\n{others} refer{'s' if others == 1 else ''} to it in other ways" in said) == bool(others)
