"""A small repository with a graph of it, for tests that ask about both."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

from code_intel.cli import cli
from code_intel.tests.test_skills_sites_languages import committed_repo

FILES = {
    "shop/__init__.py": "",
    "shop/price.py": "def total(n):\n    return n\n",
    "shop/cart.py": "from shop.price import total\n\n\ndef checkout():\n    return total(1)\n",
    "shop/other.py": "def apart():\n    return 0\n",
    "README.md": "shop\n",
}
WEB = {
    "src/price.ts": "export function total(n: number) {\n  return n;\n}\n",
    "src/cart.ts": 'import { total } from "./price";\n\nexport function checkout() {\n  return total(1);\n}\n',
    "src/other.ts": "export function apart() {\n  return 0;\n}\n",
}


def _git(folder: Path, *args: str) -> None:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, *args], cwd=folder, check=True, capture_output=True)


class Shop:
    def __init__(self, base: Path, files: dict[str, str]) -> None:
        self.repo, self.db = base / "shop", base / "graph" / "graph.db"
        committed_repo(self.repo, files)

    def build(self, *more: str) -> None:
        run = CliRunner().invoke(cli, ["build", "--repo", str(self.repo), "--db", str(self.db), *more])
        assert run.exit_code == 0, run.output

    def append(self, path: str, text: str = "\n\n") -> None:
        with (self.repo / path).open("a") as f:
            f.write(text)

    def commit(self) -> None:
        _git(self.repo, "commit", "-q", "-a", "-m", "more")


def tool_text(server: FastMCP, name: str, arguments: dict[str, str]) -> str:
    """The text a tool answers with, and the line about an old graph after it. An answer without a text fails, so none
    reads as an empty one."""
    result = asyncio.run(server.call_tool(name, arguments))
    blocks = list(result.content if isinstance(result, CallToolResult) else result[0] if isinstance(result, tuple) else result)
    texts = [block.text for block in blocks if isinstance(block, TextContent)]
    assert texts and len(texts) == len(blocks) and all(texts)
    return "\n".join(texts)
