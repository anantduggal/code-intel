"""The same graph gives the same replies, in whatever order its rows were written: an update writes new symbols after all others."""

from __future__ import annotations

import asyncio
import random
import re
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

FILES = ("web/a.ts", "web/b.ts", "api/a.py", "tests/test_a.py")
ENDS = {  # the links that a stage makes between two kinds only
    EdgeType.CALLS_ENDPOINT: (NodeKind.API_CALL, NodeKind.ENDPOINT),
    EdgeType.COUPLED_WITH: (NodeKind.FILE, NodeKind.FILE),
}


def _graph() -> tuple[list[Node], list[Edge]]:
    """Every kind of symbol and of link, and many ties: few names, few lines, links as sure as others."""
    lot = random.Random(1)
    nodes = [Node(f"{f}:{f}:File", f.rsplit("/", 1)[-1], NodeKind.FILE, f, start_line=1, end_line=90) for f in FILES]
    for kind in sorted(set(NodeKind) - {NodeKind.FILE}):
        for i in range(8):
            path, name, line = lot.choice(FILES), lot.choice(["run", "get"]), lot.choice([None, 3, 3, 9])
            name = f"GET /v1/{name}" if kind in (NodeKind.ENDPOINT, NodeKind.API_CALL) else name
            nodes.append(Node(f"{path}:{name}{i}:{kind.value}", name, kind, path, start_line=line, end_line=line and line + 5))
    of_kind = {kind: [n.id for n in nodes if n.kind is kind] for kind in NodeKind}
    links = {}
    for kind in sorted(EdgeType):
        sources, targets = (of_kind[k] for k in ENDS[kind]) if kind in ENDS else ([n.id for n in nodes],) * 2
        for _ in range(6 if kind in ENDS else 90):
            source, target = lot.choice(sources), lot.choice(targets)
            links[source, target, kind] = Edge(source, target, kind, lot.choice([1.0, 0.9]), {"line": 3})
    return nodes, list(links.values())


def _replies(folder: Path, nodes: list[Node], links: list[Edge], repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    graph = KnowledgeGraph()
    for node in nodes:
        graph.add_node(node)
    for link in links:
        graph.add_edge(link)
    folder.mkdir()
    db = folder / "graph.db"
    with GraphStore(db) as store:
        store.init_db()
        store.bulk_load(graph)
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    server, replies = create_mcp_server(db, repo_path=repo), {}

    async def ask() -> None:
        values: dict[str, Any] = {"symbol": symbols, "target": symbols, "name": symbols, "file_path": FILES, "path": ["/v1"]}
        values |= {"query": ["run"], "issue": ["get runs twice"]}
        more = {"include": ["all"], "source": symbols[0]}
        for tool in await server.list_tools():
            takes = tool.inputSchema["properties"]
            asked = [{key: value} for key in sorted(values.keys() & takes.keys()) for value in values[key]]
            if not tool.inputSchema.get("required"):
                asked.append({})
            for question in asked:
                said = question | {key: value for key, value in more.items() if key in takes}
                replies[f"{tool.name} {said}"] = str(await server.call_tool(tool.name, said)).replace(str(folder), "")
        for resource in await server.list_resources():
            replies[str(resource.uri)] = str(await server.read_resource(resource.uri)).replace(str(folder), "")
        replies["module"] = str(await server.call_tool("api_surface", {"module": "web/a.ts"}))

    symbols = sorted(n.id for n in nodes)[::9]
    asyncio.run(ask())
    for command in ("impact", "callers", "sites", "where"):
        for symbol in symbols[::3]:
            said = CliRunner().invoke(cli, [command, symbol, "--db", str(db), "--repo", str(repo)])
            replies[f"{command} {symbol}"] = said.output
    return {question: re.sub(r"\b\d+ ms\b", "", reply) for question, reply in replies.items()}  # `span` says how long it searched


def test_the_order_of_the_rows_reaches_no_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nodes, links = _graph()
    for path in FILES:
        (tmp_path / "repo" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / path).write_text("run(get)\n" * 90)
    first = _replies(tmp_path / "first", nodes, links, tmp_path / "repo", monkeypatch)
    random.Random(2).shuffle(nodes)
    random.Random(2).shuffle(links)
    second = _replies(tmp_path / "second", nodes, links, tmp_path / "repo", monkeypatch)
    assert first.keys() == second.keys() and len(first) > 100
    assert [question for question in first if first[question] != second[question]] == []
