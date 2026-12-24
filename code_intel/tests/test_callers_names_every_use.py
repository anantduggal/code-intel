"""An agent that asks the server who calls a class, a hook or a function hears of every use that the graph knows, as the command says it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import TextContent

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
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


def tax(x):
    return x


def total(x):
    return tax(x) + tax(1)


def register():
    def answer():
        return 1

    return 2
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
    many = "".join(f"def f{i:02}():\n    return busy()\n\n\n" for i in range(51))
    repo.write("many.py", f"def busy():\n    return 1\n\n\n{many}def kept():\n    return [busy]\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


def _tool(shop: Path, symbol: str) -> str:
    server = create_mcp_server(shop / ".code-intel" / "graph.db", repo_path=shop)
    asked = asyncio.run(server.call_tool("callers", {"symbol": symbol}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


def test_a_class_with_what_calls_its_methods_and_who_names_it(shop: Path) -> None:
    """Who makes one comes before who only calls a method, so that these never take its room."""
    assert (
        _tool(shop, "Mail")
        == """## Callers of Mail [lib.py:1], its methods included: 5

1. Mail.copy [lib.py:8] (Method) at 9
2. make [use.py:8] (Function) at 9
3. post [use.py:12] (Function), calls `Mail` at 13, `send` at 14
4. first [about.py:4] (Function) at 5, calls `send`
5. ship [use.py:4] (Function) at 5, calls `send`

3 refer to it in other ways: 2 import it, 1 uses it as a type
- about.py [about.py] (File) at 1, imports it
- use.py [use.py] (File) at 1, imports it
- ship [use.py:4] (Function) at 4, uses it as a type"""
    )


def test_a_function_that_is_called_and_handed_over(shop: Path) -> None:
    assert (
        _tool(shop, "price")
        == """## Callers of price [lib.py:12]: 1

1. table [use.py:17] (Function) at 18

2 refer to it in other ways: 1 imports it, 1 uses it as a value
- table [use.py:17] (Function) at 18, uses it as a value
- use.py [use.py] (File) at 1, imports it"""
    )


def test_a_function_that_is_only_called_keeps_its_reply(shop: Path) -> None:
    assert _tool(shop, "tax") == "## Callers of tax [lib.py:16]: 1\n\n1. total [lib.py:20] (Function) at 21 (2 times)"


def test_a_function_inside_another_one_names_the_one_that_defines_it(shop: Path) -> None:
    said = _tool(shop, "lib.py:register.answer:Function")
    assert said.endswith("\n1 refers to it in other ways: 1 defines it\n- register [lib.py:24] (Function), defines it")


@pytest.mark.parametrize(("symbol", "how", "line"), [("useCart", "uses the hook", 5), ("Row", "renders it", 6)])
def test_what_runs_a_hook_or_a_component_is_a_caller(shop: Path, symbol: str, how: str, line: int) -> None:
    said = _tool(shop, symbol)
    assert said.startswith("## Callers of ") and ": 1\n" in said.splitlines()[0] + "\n"
    assert f"1. Page [page.tsx:4] (Component) at {line}, {how}" in said
    assert "1 refers to it in other ways: 1 imports it" in said


def test_who_uses_it_in_two_ways_is_one_caller_with_one_line(shop: Path) -> None:
    said = _tool(shop, "Cell").splitlines()
    assert said[0] == "## Callers of Cell [cell.tsx:1]: 1"
    assert [line for line in said if line[:1].isdigit()] == [
        "1. List [list.tsx:3] (Component) at 4, calls it; at 5, renders it",
        "1 refers to it in other ways: 1 imports it",
    ]


def test_each_kind_of_link_has_its_words() -> None:
    assert set(DEPENDENT_EDGE_WEIGHTS) | {"DEFINES"} == set(_DOES) | {"CALLS"}


def test_the_other_uses_are_counted_also_where_the_calls_fill_the_room(shop: Path) -> None:
    said = _tool(shop, "busy")
    assert said.splitlines()[0] == "## Callers of busy [many.py:1]: 51"
    assert "\n50. " in said and "\n51. " not in said
    assert "1 more not shown. For all of them use sql, or impact for transitive callers." in said
    assert said.endswith("\n1 refers to it in other ways: 1 uses it as a value (not shown)")


@pytest.mark.parametrize("symbol", ["Mail", "price", "tax", "useCart", "Row", "busy", "lib.py:Mail.send:Method"])
def test_the_tool_and_the_command_count_the_same(shop: Path, symbol: str) -> None:
    given = ["callers", symbol, "--json", "--db", str(shop / ".code-intel" / "graph.db"), "--repo", str(shop)]
    command = json.loads(CliRunner().invoke(cli, given, catch_exceptions=False).stdout)
    said = _tool(shop, symbol)
    others = len({row["id"] for row in command["references"]})
    assert said.splitlines()[0].endswith(f": {command['count']}")
    assert (f"\n{others} refer{'s' if others == 1 else ''} to it in other ways" in said) == bool(others)
