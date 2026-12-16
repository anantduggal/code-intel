"""Security batch S1: each test replays a reproduced exploit against the cypher tool, the HTTP bridge or `serve`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from mcp.types import CallToolResult

from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.mcp.tools.cypher import format_cypher, validate_read_query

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
    writer = KuzuAdapter(path)
    writer.init_db()
    writer.bulk_load(graph)
    writer._conn.close()
    writer._db.close()
    return path


@pytest.fixture()
def canary(tmp_path: Path) -> Path:
    path = tmp_path / "canary.csv"
    path.write_text("CANARY_SECRET_LINE\n")
    return path


def _docstring(db: Path) -> str:
    reader = KuzuAdapter(db)
    reader.init_db(read_only=True)
    try:
        return reader.query("MATCH (n:CodeNode) WHERE n.id = 'shop/cart.py:checkout:Function' RETURN n.docstring")[0][0]
    finally:
        reader._conn.close()
        reader._db.close()


# -- the validator ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n:CodeNode) RETURN n.id",
        "OPTIONAL MATCH (n:CodeNode) RETURN count(n)",
        "WITH 1 AS x RETURN x",
        "UNWIND [1, 2] AS x RETURN x",
        "MATCH (n:CodeNode) WHERE n.name STARTS WITH 'create' AND n.docstring CONTAINS 'load from; set' RETURN n.id ORDER BY n.id SKIP 1 LIMIT 5;",
        "MATCH (n:CodeNode) RETURN n.set, n.from /* LOAD */",
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' RETURN a.name UNION ALL MATCH (c:CodeNode) RETURN c.name",
    ],
)
def test_read_queries_are_allowed(query):
    assert validate_read_query(query) is None


@pytest.mark.parametrize(
    "query",
    [
        "LOAD FROM '/etc/hosts' RETURN *",
        "lOaD FrOm '/etc/hosts' RETURN *",
        "MATCH (n:CodeNode) WITH n LIMIT 1 LOAD FROM '/etc/hosts' RETURN *",
        "COPY (RETURN 1) TO '/tmp/x.csv'",
        "MATCH (n:CodeNode) RETURN n.id // note\nCOPY (RETURN 1) TO '/tmp/x.csv'",
        "CALL show_tables() RETURN *",
        "MATCH (n:CodeNode) CALL show_tables() RETURN *",
        "ATTACH '/tmp/other.db' AS o (dbtype kuzu)",
        "INSTALL httpfs",
        "LOAD EXTENSION httpfs",
        "EXPORT DATABASE '/tmp/dump'",
        "IMPORT DATABASE '/tmp/dump'",
        "CREATE (n:CodeNode {id: 'x'})",
        "MERGE (n:CodeNode {id: 'x'})",
        "MATCH (n:CodeNode) SET n.docstring = 'x'",
        "MATCH (n:CodeNode) DETACH DELETE n",
        "MATCH (n:CodeNode) REMOVE n.docstring",
        "DROP TABLE CodeNode",
        "ALTER TABLE CodeNode ADD x STRING",
        "RETURN 1; COPY (RETURN 1) TO '/tmp/x.csv'",
        "RETURN 'a\\' LOAD FROM x",
        "RETURN 'unterminated",
        "EXPLAIN MATCH (n) RETURN n",
        "BEGIN TRANSACTION",
    ],
)
def test_everything_but_reading_clauses_is_rejected(query):
    assert validate_read_query(query) is not None


# -- exploit 1: the cypher tool read and wrote arbitrary files ---------------------------------------------------

def test_cypher_tool_cannot_read_files(db, canary):
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    out = format_cypher(adapter, f"LOAD FROM '{canary}' RETURN *", "")
    assert "CANARY_SECRET_LINE" not in out
    assert "Query rejected" in out


def test_cypher_tool_cannot_write_files(db, tmp_path):
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    target = tmp_path / "written.csv"
    for q in (f"COPY (RETURN 1) TO '{target}'", f"MATCH (n:CodeNode) WITH n LIMIT 1 COPY (RETURN 1) TO '{target}'"):
        assert "Query rejected" in format_cypher(adapter, q, "")
    assert not target.exists()


def test_servers_open_the_database_read_only(db):
    from code_intel.explorer.app import create_mcp_server

    mcp = create_mcp_server(db)
    out = asyncio.run(mcp.call_tool("cypher", {"query": "MATCH (n:CodeNode) SET n.docstring = 'pwned' RETURN n.id"}))
    text = "".join(getattr(c, "text", "") for c in _content(out))
    assert "Query rejected" in text
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    with pytest.raises(RuntimeError, match="read-only"):
        adapter.query("MATCH (n:CodeNode) SET n.docstring = 'pwned'")  # even past the validator


# -- exploit 2: the HTTP server --------------------------------------------------------------------------------

def _bridge(client: TestClient, query: str) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "cypher", "arguments": {"query": query}}}
    return client.post("/api/mcp", json=body).json()


def test_bridge_rejects_file_access_and_writes(db, canary, tmp_path):
    from code_intel.explorer.app import create_serve_app

    target = tmp_path / "bridge.csv"
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        assert "CANARY_SECRET_LINE" not in json.dumps(_bridge(client, f"LOAD FROM '{canary}' RETURN *"))
        assert "error" in _bridge(client, f"COPY (RETURN 1) TO '{target}'")
        assert "error" in _bridge(client, "MATCH (n:CodeNode) SET n.docstring = 'pwned' RETURN n.id")
        ok = _bridge(client, "MATCH (n:CodeNode) RETURN n.name ORDER BY n.name")
        assert "checkout" in ok["result"]["content"][0]["text"]
    assert not target.exists()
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
    import code_intel.cli as cli_mod

    calls: list[dict] = []
    monkeypatch.setattr(cli_mod.uvicorn, "run", lambda app, **kw: calls.append(kw))
    res = CliRunner().invoke(cli_mod.cli, ["serve", "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert calls[-1]["host"] == "127.0.0.1"
    assert "WARNING" not in res.output
    res = CliRunner().invoke(cli_mod.cli, ["serve", "--db", str(db), "--host", "0.0.0.0"])
    assert res.exit_code == 0, res.output
    assert calls[-1]["host"] == "0.0.0.0"
    assert "WARNING" in res.output and "--token" in res.output


# -- 3: the cypher tool reached clients with an empty description -----------------------------------------------

def test_cypher_tool_has_a_description_with_the_schema(db):
    """The S1 bug was an empty description. The description now carries the tables and the common edge types;
    the full schema (every kind and edge type) comes back with a failed query (test_tool_surface)."""
    from code_intel.explorer.app import create_mcp_server

    tools = {t.name: t for t in asyncio.run(create_mcp_server(db).list_tools())}
    desc = tools["cypher"].description or ""
    assert "read-only" in desc and "CodeNode(id, name, kind, file_path" in desc and "CodeRelation(type" in desc
    assert "CALLS" in desc
