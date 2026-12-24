"""Security batch S1: each test replays a reproduced exploit against the tool that takes a query, the HTTP bridge or `serve`."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp.types import CallToolResult

from code_intel.constants import NodeKind
from code_intel.db import BadQuestion, GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node

LOCAL = "http://127.0.0.1:8000"


def _content(out):
    """Content blocks of a call_tool reply: a CallToolResult (errors), or (content, structured) / content."""
    if isinstance(out, CallToolResult):
        return out.content
    return out[0] if isinstance(out, tuple) else out


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    """A small graph in <tmp>/repo/.code-intel/graph.db, closed after writing (servers open it read-only)."""
    graph = KnowledgeGraph()
    graph.add_node(Node(id="shop/cart.py:shop/cart.py:File", name="cart.py", kind=NodeKind.FILE, file_path="shop/cart.py"))
    graph.add_node(Node(id="shop/cart.py:checkout:Function", name="checkout", kind=NodeKind.FUNCTION,
                        file_path="shop/cart.py", start_line=3, end_line=9, docstring="original docstring"))
    path = tmp_path / "repo" / ".code-intel" / "graph.db"
    path.parent.mkdir(parents=True)
    writer = GraphStore(path)
    writer.init_db()
    writer.bulk_load(graph)
    writer.close()
    return path


@pytest.fixture()
def canary(tmp_path: Path) -> Path:
    path = tmp_path / "canary.csv"
    path.write_text("CANARY_SECRET_LINE\n")
    return path


def _docstring(db: Path) -> str:
    reader = GraphStore(db)
    reader.init_db(read_only=True)
    try:
        return reader.query("SELECT docstring FROM CodeNode WHERE id = 'shop/cart.py:checkout:Function'")[0][0]
    finally:
        reader.close()


# -- exploit 1: the tool that takes a query read and wrote arbitrary files -----------------------------------------

@pytest.mark.parametrize(
    "query",
    [
        "SELECT id FROM CodeNode",
        "with one as (select 1 as x) select x from one",
        "SELECT id FROM CodeNode WHERE starts_with(name, 'create') AND instr(docstring, 'ATTACH; DROP') ORDER BY id LIMIT 5 OFFSET 1;",
        "SELECT name FROM CodeNode /* DELETE FROM CodeNode */ -- PRAGMA",
        "SELECT a.name FROM CodeRelation JOIN CodeNode a ON a.id = source_id WHERE type = 'CALLS' UNION ALL SELECT name FROM CodeNode",
        "VALUES (1), (2)",
        "SELECT value FROM json_each('[1, 2]')",
    ],
)
def test_a_question_that_reads_is_allowed(db, query):
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        store.ask(query, 5)


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize(
    "query",
    [
        "ATTACH '{file}' AS other",
        "aTtAcH DATABASE '{file}' AS other",
        "VACUUM INTO '{file}'",
        "CREATE TABLE more (x)",
        "CREATE TEMP TABLE more AS SELECT * FROM CodeNode",
        "CREATE TEMP VIEW CodeNode AS SELECT 1",
        "CREATE VIRTUAL TABLE temp.more USING fts5(x)",
        "INSERT INTO CodeNode (id) VALUES ('x')",
        "WITH one AS (SELECT 1) INSERT INTO CodeNode (id) SELECT 'x' FROM one",
        "UPDATE CodeNode SET docstring = 'x'",
        "DELETE FROM CodeNode",
        "DROP TABLE CodeNode",
        "ALTER TABLE CodeNode ADD COLUMN x",
        "PRAGMA writable_schema = 1",
        "PRAGMA journal_mode = DELETE",
        "SELECT * FROM pragma_database_list",
        "BEGIN IMMEDIATE",
        "SAVEPOINT s",
        "ANALYZE",
        "REINDEX",
    ],
)
def test_everything_but_reading_the_graph_is_refused(db, tmp_path, query, read_only):
    """Also in a store that is open for writing: the connection for such a question has no right to."""
    before = sorted(tmp_path.rglob("*"))
    with GraphStore(db) as store:
        store.init_db(read_only=read_only)
        with pytest.raises(BadQuestion) as caught:
            store.ask(query.format(file=tmp_path / "written.db"), 5)
        assert caught.value.refused, caught.value
    assert sorted(tmp_path.rglob("*")) == before
    assert _docstring(db) == "original docstring"


def test_no_function_reaches_a_file(db, canary, tmp_path):
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        for query in (f"SELECT load_extension('{canary}')", f"SELECT readfile('{canary}')", f"SELECT writefile('{tmp_path / 'written'}', 'x')",
                      f"SELECT * FROM csv('{canary}')", f"SELECT * FROM fsdir('{tmp_path}')"):
            with pytest.raises(BadQuestion) as caught:
                store.ask(query, 5)
            assert "CANARY_SECRET_LINE" not in str(caught.value)
    assert not (tmp_path / "written").exists()


def test_a_second_statement_never_runs(db):
    with GraphStore(db) as store:
        store.init_db()
        with pytest.raises(BadQuestion):
            store.ask("SELECT 1; UPDATE CodeNode SET docstring = 'x'", 5)
    assert _docstring(db) == "original docstring"


def test_servers_open_the_database_read_only(db):
    from code_intel.explorer.app import create_mcp_server

    mcp = create_mcp_server(db)
    out = asyncio.run(mcp.call_tool("sql", {"query": "UPDATE CodeNode SET docstring = 'pwned'"}))
    text = "".join(getattr(c, "text", "") for c in _content(out))
    assert "Query rejected: only a SELECT may run here." in text
    adapter = GraphStore(db)
    adapter.init_db(read_only=True)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        adapter.query("UPDATE CodeNode SET docstring = 'pwned'")  # even past the first guard


# -- exploit 2: the HTTP server --------------------------------------------------------------------------------

def _bridge(client: TestClient, tool: str, **arguments: object) -> str:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return client.post("/api/mcp", json=body).json()["result"]["content"][0]["text"]


def test_the_pages_server_runs_no_query_from_outside(db):
    from code_intel.explorer.app import create_serve_app

    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        for tool in ("cypher", "sql"):
            assert _bridge(client, tool, query="MATCH (n:CodeNode) RETURN n.name") == f"Unknown tool: {tool}"
        assert "checkout" in _bridge(client, "find", text="checkout")
        for text in ("' OR 1 = 1 --", "'; UPDATE CodeNode SET docstring = 'pwned'; --"):
            assert _bridge(client, "find", text=text) == "[]"
            said = json.loads(_bridge(client, "drawing", scope={"at": text}, question={"break": text}))
            assert said.pop("gone") == text  # what was asked for and is not there is named, once
            assert "pwned" not in json.dumps(said)
    assert _docstring(db) == "original docstring"


def test_foreign_host_headers_are_refused(db):
    from code_intel.explorer.app import create_serve_app

    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health", headers={"host": "localhost:8000"}).status_code == 200
        for path in ("/health", "/api/mcp", "/mcp"):
            assert client.get(path, headers={"host": "attacker.example"}).status_code == 400


def test_cors_is_off_unless_asked_for(db):
    from code_intel.explorer.app import create_serve_app

    preflight = {"origin": "http://evil.example", "access-control-request-method": "POST"}
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        r = client.options("/api/mcp", headers=preflight)
        assert "access-control-allow-origin" not in r.headers
    app = create_serve_app(db, cors_origins=("http://localhost:3000",))
    with TestClient(app, base_url=LOCAL) as client:
        r = client.options("/api/mcp", headers={**preflight, "origin": "http://localhost:3000"})
        assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"
        r = client.options("/api/mcp", headers=preflight)
        assert r.headers.get("access-control-allow-origin") != "http://evil.example"


def test_token_is_required_when_set(db):
    from code_intel.explorer.app import create_serve_app

    with TestClient(create_serve_app(db, token="s3cret"), base_url=LOCAL) as client:
        assert client.get("/health").status_code == 401
        assert client.get("/health", headers={"authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/health", headers={"authorization": "Bearer s3cret"}).status_code == 200


def test_serve_binds_localhost_by_default_and_warns_when_widened(db, monkeypatch):
    import code_intel.explorer.command as command
    from code_intel.commands import cli

    calls: list[dict] = []
    monkeypatch.setattr(command.uvicorn, "run", lambda app, **kw: calls.append(kw))
    res = CliRunner().invoke(cli, ["serve", "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert calls[-1]["host"] == "127.0.0.1"
    assert "WARNING" not in res.output
    res = CliRunner().invoke(cli, ["serve", "--db", str(db), "--host", "0.0.0.0"])
    assert res.exit_code == 0, res.output
    assert calls[-1]["host"] == "0.0.0.0"
    assert "WARNING" in res.output and "--token" in res.output


# -- 3: the tool that takes a query reached clients with an empty description -----------------------------------------------

def test_sql_tool_has_a_description_with_the_schema(db):
    """The S1 bug was an empty description. The description now carries the tables and the common edge types;
    the full schema (every kind and edge type) comes back with a failed query (test_tool_surface)."""
    from code_intel.explorer.app import create_mcp_server

    tools = {t.name: t for t in asyncio.run(create_mcp_server(db).list_tools())}
    desc = tools["sql"].description or ""
    assert "one SELECT" in desc and "CodeNode(id, name, file_path" in desc and "CodeRelation(source_id, target_id" in desc
    assert "CALLS" in desc
