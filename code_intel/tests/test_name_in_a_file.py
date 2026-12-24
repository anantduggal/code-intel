"""``path:name`` is the definition of that name in that file, for the command as for the tools, in every language."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.tests.differential import Repo, build

FILES = {
    "tool/bus.py": "def utc():\n    return 1\n\n\nclass Cart:\n    def low(self):\n        return utc()\n\n\ndef only_here():\n    return 1\n",
    "other/bus.py": "def utc():\n    return 2\n",
    "web/a.ts": "export function utc() { return 1 }\nexport class Cart { low() { return utc() } }\n",
    "g/g.go": "package g\n\nfunc utc() int { return 1 }\n\ntype Cart struct{}\n\nfunc (c Cart) low() int { return utc() }\n",
    "go.mod": "module x\n\ngo 1.22\n",
    "src/lib.rs": "pub struct Cart;\nimpl Cart { pub fn low(&self) { utc() } }\npub fn utc() {}\n",
    "Cargo.toml": '[package]\nname = "r"\nversion = "0.1.0"\n',
}
ONE = {
    "tool/bus.py:utc": "tool/bus.py:utc:Function",
    "bus.py:Cart.low": "tool/bus.py:Cart.low:Method",
    "bus.py:low": "tool/bus.py:Cart.low:Method",
    "a.ts:utc": "web/a.ts:utc:Function",
    "a.ts:Cart.low": "web/a.ts:Cart.low:Method",
    "g.go:utc": "g/g.go:utc:Function",
    "g/g.go:Cart.low": "g/g.go:Cart.low:Method",
    "lib.rs:utc": "src/lib.rs:utc:Function",
    "lib.rs:Cart::low": "src/lib.rs:Cart.low:Method",
}


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("names") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


def _command(repo: Path, *args: str) -> str:
    return CliRunner().invoke(cli, [*args, "--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")]).output


@pytest.fixture(autouse=True)
def _every_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")


def _tool(repo: Path, tool: str, **asked: str) -> str:
    answer = asyncio.run(create_mcp_server(repo / ".code-intel" / "graph.db", repo_path=repo).call_tool(tool, asked))
    blocks = answer.content if isinstance(answer, CallToolResult) else answer[0] if isinstance(answer, tuple) else answer
    return "".join(getattr(block, "text", "") for block in blocks)


@pytest.mark.parametrize("name", ONE)
def test_the_name_in_the_file_is_found(built: Path, name: str) -> None:
    for command in ("callers", "impact"):
        assert json.loads(_command(built, command, name, "--json"))["symbol"]["id"] == ONE[name], command
    assert [row["id"] for row in json.loads(_command(built, "where", name, "--json"))["definitions"]] == [ONE[name]]
    path, qualified, _ = ONE[name].split(":")
    for tool in ("callers", "impact", "context"):
        told = _tool(built, tool, symbol=name)
        assert "No symbol" not in told and path in told and qualified.rpartition(".")[2] in told, tool


def test_two_files_that_fit_are_both_named(built: Path) -> None:
    both = ["other/bus.py:utc:Function", "tool/bus.py:utc:Function"]
    assert sorted(c["id"] for c in json.loads(_command(built, "callers", "bus.py:utc", "--json"))["candidates"]) == both
    assert _tool(built, "callers", symbol="bus.py:utc").count("## Callers of utc") == 2


def test_a_name_that_is_not_in_the_file_is_said_to_be_elsewhere(built: Path) -> None:
    """Also for ``trace``, which looks it up in its own way."""
    said = "`g.go` has no `only_here`. It is in `tool/bus.py:only_here:Function`"
    assert said in _command(built, "callers", "g.go:only_here") and said in _tool(built, "impact", symbol="g.go:only_here")
    traced = CliRunner().invoke(cli, ["trace", "g.go:only_here", "utc", "--db", str(built / ".code-intel" / "graph.db")])
    assert "tool/bus.py:only_here:Function" in traced.output
    assert "No symbol named `g.go:nowhere`" in _command(built, "callers", "g.go:nowhere")
    assert "No symbol named `g.go:nowhere`" in _tool(built, "callers", symbol="g.go:nowhere")


def test_what_has_a_colon_already_stays_what_it_is(built: Path) -> None:
    for asked, found in (("tool/bus.py:6", "tool/bus.py:Cart.low:Method"), ("Cart::low", "src/lib.rs:Cart.low:Method")):
        assert json.loads(_command(built, "callers", asked, "--json"))["symbol"]["id"] == found
