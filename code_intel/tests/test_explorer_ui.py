"""The 3D explorer: its built assets are committed and served at /explorer, `explore` serves them with the bridge,
and every query shape the frontend sends (code_intel/explorer/frontend/src/hooks/useGraphData.ts) runs through the
read-only /api/mcp cypher bridge."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_serve_app
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

LOCAL = "http://127.0.0.1:8000"
STATIC = Path(__file__).resolve().parents[1] / "explorer" / "static"

# Mirrors of the frontend's query building blocks (keep in step with useGraphData.ts).
STRUCTURAL = "['CALLS', 'IMPORTS', 'EXTENDS', 'IMPLEMENTS', 'USES_TYPE', 'RENDERS', 'USES_HOOK', 'ROUTES_TO', 'CALLS_ENDPOINT']"
MEMBER_OF = "[:CodeRelation {type: 'MEMBER_OF'}]"


def _lit(value: str) -> str:
    """Python twin of the frontend's cypherString(): a quote-safe literal the bridge's validator accepts."""
    return " + \"'\" + ".join("'" + part.replace("\\", "\\\\") + "'" for part in value.split("'"))


def _fn(path: str, name: str, **meta: object) -> Node:
    return Node(id=f"{path}:{name}:Function", name=name, kind=NodeKind.FUNCTION, file_path=path, start_line=1,
                end_line=5, metadata=dict(meta))


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    """Two communities (cart, orders) with calls inside and across, one dead function, one id with a quote."""
    g = KnowledgeGraph()
    cart = [_fn("shop/cart.py", n) for n in ("add_item", "remove_item", "cart_total", "apply_discount")]
    orders = [_fn("shop/orders.py", n) for n in ("place_order", "cancel_order", "order_total")]
    odd = _fn("shop/odd.py", "it's_odd", dead_status="dead", dead_reason="zero callers, no alive classification")
    for n in [*cart, *orders, odd]:
        g.add_node(n)
    for idx, (label, members) in enumerate([("shop/cart", cart), ("shop/orders", [*orders, odd])]):
        cid = f"community:{idx}:Community"
        g.add_node(Node(id=cid, name=label, kind=NodeKind.COMMUNITY, file_path="",
                        metadata={"top_symbols": [m.name for m in members[:2]], "directories": str(["shop"]),
                                  "member_count": len(members)}))
        for m in members:
            g.add_edge(Edge(source_id=m.id, target_id=cid, type=EdgeType.MEMBER_OF, confidence=1.0, metadata={}))
    calls = [(cart[0], cart[2]), (cart[1], cart[2]), (cart[3], cart[2]), (orders[0], cart[2]), (orders[0], orders[2]),
             (orders[1], orders[2]), (odd, orders[2])]
    for a, b in calls:
        g.add_edge(Edge(source_id=a.id, target_id=b.id, type=EdgeType.CALLS, confidence=0.9, metadata={}))
    path = tmp_path / "repo" / ".code-intel" / "graph.db"
    path.parent.mkdir(parents=True)
    writer = KuzuAdapter(path)
    writer.init_db()
    writer.bulk_load(g)
    writer._conn.close()
    writer._db.close()
    return path


def _rows(client: TestClient, query: str) -> list[dict]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "cypher", "arguments": {"query": query}}}
    out = client.post("/api/mcp", json=body).json()
    assert "error" not in out, out
    return json.loads(out["result"]["content"][0]["text"])


def test_built_explorer_is_committed_and_complete():
    index = STATIC / "index.html"
    assert index.exists(), "build it: cd code_intel/explorer/frontend && npm ci && npm run build"
    html = index.read_text()
    assets = re.findall(r'(?:src|href)="/explorer/(assets/[^"]+)"', html)
    assert any(a.endswith(".js") for a in assets) and any(a.endswith(".css") for a in assets)
    for a in assets:
        assert (STATIC / a).exists(), a


def test_serve_mounts_the_explorer(db):
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        page = client.get("/explorer/")
        assert page.status_code == 200 and '<div id="root">' in page.text
        asset = re.search(r'src="(/explorer/assets/[^"]+\.js)"', page.text).group(1)
        assert client.get(asset).status_code == 200


def test_explorer_queries_run_through_the_read_only_bridge(db):
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        # galaxy: communities with >= 3 members, then aggregated inter-community structural edges (paged by SKIP)
        comms = _rows(client, f"MATCH (m:CodeNode)-{MEMBER_OF}->(c:CodeNode) WITH c, count(m) AS members "
                              "WHERE members >= 3 RETURN c.id AS id, c.name AS name, c.metadata AS metadata, members "
                              "ORDER BY members DESC, id SKIP 0 LIMIT 1000")
        assert [(c["name"], c["members"]) for c in comms] == [("shop/cart", 4), ("shop/orders", 4)]
        links = _rows(client, f"MATCH (ca:CodeNode)<-{MEMBER_OF}-(a:CodeNode)-[r:CodeRelation]->(b:CodeNode)-{MEMBER_OF}->(cb:CodeNode) "
                              f"WHERE r.type IN {STRUCTURAL} AND ca.id <> cb.id "
                              "RETURN ca.id AS source, cb.id AS target, count(*) AS weight ORDER BY weight DESC, source, target SKIP 0 LIMIT 1000")
        assert links == [{"source": "community:1:Community", "target": "community:0:Community", "weight": 1}]

        # drill: members by structural degree, the total, and the edges touching a page
        cid = _lit("community:0:Community")
        members = _rows(client, f"MATCH (m:CodeNode)-{MEMBER_OF}->(c:CodeNode {{id: {cid}}}) "
                                f"OPTIONAL MATCH (m)-[r:CodeRelation]-(:CodeNode) WHERE r.type IN {STRUCTURAL} "
                                "WITH m, count(r) AS degree RETURN m.id AS id, m.name AS name, m.kind AS kind, "
                                "m.file_path AS file_path, m.start_line AS start_line, degree ORDER BY degree DESC, id SKIP 0 LIMIT 300")
        assert members[0]["name"] == "cart_total" and members[0]["degree"] == 4
        total = _rows(client, f"MATCH (m:CodeNode)-{MEMBER_OF}->(c:CodeNode {{id: {cid}}}) RETURN count(m) AS c")
        assert total == [{"c": 4}]
        ids = "[" + ", ".join(_lit(m["id"]) for m in members) + "]"
        out = _rows(client, f"MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE a.id IN {ids} AND r.type IN {STRUCTURAL} "
                            "RETURN a.id AS source, b.id AS target, r.type AS type, count(*) AS weight ORDER BY source, target, type SKIP 0 LIMIT 1000")
        assert len(out) == 3

        # detail panel: callers / callees and the node's own row, for an id holding a quote
        odd = _lit("shop/odd.py:it's_odd:Function")
        callees = _rows(client, f"MATCH (n:CodeNode {{id: {odd}}})-[r:CodeRelation]->(m:CodeNode) WHERE r.type <> 'MEMBER_OF' "
                                "RETURN r.type AS type, m.id AS id, m.name AS name, m.kind AS kind, m.file_path AS file_path ORDER BY type, name LIMIT 500")
        assert [c["name"] for c in callees] == ["order_total"]
        info = _rows(client, f"MATCH (n:CodeNode {{id: {odd}}}) OPTIONAL MATCH (n)-{MEMBER_OF}->(c:CodeNode) "
                             "RETURN n.id AS id, n.metadata AS metadata, c.id AS cid, c.name AS cname LIMIT 1")
        assert info[0]["cname"] == "shop/orders" and json.loads(info[0]["metadata"])["dead_status"] == "dead"

        # totals (the HUD's denominators)
        assert _rows(client, "MATCH ()-[r:CodeRelation]->() RETURN count(r) AS c") == [{"c": 15}]


def test_quote_safe_literals_pass_the_validator_and_round_trip(db):
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        for value in ["plain", "it's", "a\\b", "''", "tail'"]:
            assert _rows(client, f"RETURN {_lit(value)} AS s") == [{"s": value}]


def test_explore_serves_the_explorer_with_the_bridge(db, monkeypatch):
    from code_intel import cli
    from code_intel.explorer import command

    seen: dict = {}
    monkeypatch.setattr(command.uvicorn, "run", lambda app, host, port, log_level: seen.update(app=app, host=host, port=port))
    monkeypatch.setattr(command.webbrowser, "open", lambda url: seen.update(opened=url))
    assert cli.cli.commands["explore"] is command.explore  # registered from its own module
    result = CliRunner().invoke(cli.cli, ["explore", "--db", str(db), "--port", "8765", "--no-browser"])
    assert result.exit_code == 0, result.output
    assert seen["host"] == "127.0.0.1" and seen["port"] in range(8765, 8768)
    assert f"http://localhost:{seen['port']}/explorer/" in result.output
    assert "opened" not in seen
    routes = {getattr(r, "path", "") for r in seen["app"].routes}
    assert {"/api/mcp", "/explorer"} <= routes


def test_explore_opens_the_page_with_an_overlay(db, monkeypatch):
    """`explore --changes/--dead/--path` print (and open) the page's own overlay URL; the page reads it back
    (src/lib/hash.ts, whose test pins the same strings)."""
    from code_intel import cli
    from code_intel.explorer import command

    monkeypatch.setattr(command.uvicorn, "run", lambda app, host, port, log_level: None)
    base = ["explore", "--db", str(db), "--port", "8765", "--no-browser"]
    for args, fragment in [
        (["--changes", "origin/main...HEAD"], "#/?changes=origin/main...HEAD"),
        (["--changes"], "#/?changes="),
        (["--changes", "a&b=c+d #e"], "#/?changes=a%26b%3Dc%2Bd%20%23e"),
        (["--dead"], "#/?dead"),
        (["--path", "BaseCommand.main", "pkg/a.py:run:Function"], "#/?path=BaseCommand.main&to=pkg/a.py:run:Function"),
        ([], ""),
    ]:
        result = CliRunner().invoke(cli.cli, base + args)
        assert result.exit_code == 0, result.output
        assert re.search(rf"http://localhost:\d+/explorer/{re.escape(fragment)}\n", result.output), (args, result.output)

    two = CliRunner().invoke(cli.cli, [*base, "--dead", "--changes", "HEAD~1"])
    assert two.exit_code == 2 and "Pick one overlay" in two.output

    # --repo reaches the app, as with `serve`: the changes overlay diffs that repo.
    from code_intel.explorer import app as explorer_app

    made: dict = {}
    real = explorer_app.create_serve_app
    monkeypatch.setattr(explorer_app, "create_serve_app", lambda db_path, **kw: made.update(kw) or real(db_path, **kw))
    assert CliRunner().invoke(cli.cli, [*base, "--repo", str(db.parent.parent)]).exit_code == 0
    assert made == {"repo_path": str(db.parent.parent)}


def _tool(client: TestClient, name: str, arguments: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    return client.post("/api/mcp", json=body).json()


def test_search_box_queries(db):
    """The search box asks the bridge's `query` branch first; with no search index it falls back to a cypher name
    match, then resolves the hits with their community."""
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        no_index = _tool(client, "query", {"query": "cart", "top_k": 12})
        text = no_index["result"]["content"][0]["text"]
        with pytest.raises(json.JSONDecodeError):  # the frontend treats a non-JSON answer as "no engine"
            json.loads(text)
        hits = _rows(client, f"MATCH (n:CodeNode) WHERE lower(n.name) CONTAINS lower({_lit('Total')}) "
                             "RETURN n.id AS id ORDER BY size(n.name), id LIMIT 12")
        ids = [h["id"] for h in hits]
        assert ids == ["shop/cart.py:cart_total:Function", "shop/orders.py:order_total:Function"]
        resolved = _rows(client, f"MATCH (n:CodeNode) WHERE n.id IN [{', '.join(_lit(i) for i in ids)}] "
                                 f"OPTIONAL MATCH (n)-{MEMBER_OF}->(c:CodeNode) RETURN n.id AS id, n.name AS name, "
                                 "n.kind AS kind, n.file_path AS file_path, n.start_line AS start_line, c.id AS cid, c.name AS cname")
        assert {r["id"]: r["cname"] for r in resolved} == {ids[0]: "shop/cart", ids[1]: "shop/orders"}
        needle = _lit("it's")
        quoted = _rows(client, f"MATCH (n:CodeNode) WHERE lower(n.name) CONTAINS lower({needle}) RETURN n.id AS id LIMIT 12")
        assert quoted == [{"id": "shop/odd.py:it's_odd:Function"}]


def test_impact_branch_matches_the_impact_tool(db):
    """The overlay's blast radius is the `impact` tool's own BFS: same members, same tiers, ranked, capped."""
    from code_intel.mcp.tools.impact import _batch_bfs

    seed = "shop/cart.py:cart_total:Function"
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        out = _tool(client, "impact", {"symbol_id": seed, "max_depth": 3})
    payload = json.loads(out["result"]["content"][0]["text"])
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    tiers = _batch_bfs(adapter, seed, 3)
    assert payload["counts"] == {t: len(v) for t, v in tiers.items()}
    assert {s["id"] for s in payload["affected"]} == {s["id"] for v in tiers.values() for s in v}
    assert {s["name"] for s in payload["affected"]} == {"add_item", "remove_item", "apply_discount", "place_order"}
    assert all(s["depth"] == 1 and s["tier"] == "WILL BREAK" for s in payload["affected"])
    assert payload["total"] == 4 and payload["truncated"] is False and payload["callees"] == []
    order = [(-s["path_confidence"], s["depth"], s["id"]) for s in payload["affected"]]
    assert order == sorted(order)


# Mirror of useGraphData.ts DEAD_FILTER / IS_DEAD.
DEAD_FILTER = (
    "n.kind IN ['Function', 'Class', 'Method'] AND n.metadata CONTAINS '\"dead_reason\"' AND ("
    + " OR ".join(f"n.metadata CONTAINS '\"dead_status\": \"{s}\"'" for s in ("dead", "suspected", "deprecated"))
    + ")"
)
IS_DEAD = "n.metadata CONTAINS '\"dead_status\": \"dead\"'"


def test_dead_code_overlay_selects_what_the_dead_code_tool_reports(db):
    from code_intel.mcp.tools.dead_code import _query_dead_symbols

    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        counts = _rows(client, f"MATCH (n:CodeNode)-{MEMBER_OF}->(c:CodeNode) WHERE {DEAD_FILTER} "
                               f"RETURN c.id AS id, sum(CASE WHEN {IS_DEAD} THEN 1 ELSE 0 END) AS dead, count(n) AS flagged "
                               "ORDER BY flagged DESC, id SKIP 0 LIMIT 1000")
        members = _rows(client, f"MATCH (n:CodeNode)-{MEMBER_OF}->(c:CodeNode {{id: {_lit('community:1:Community')}}}) "
                                f"WHERE {DEAD_FILTER} RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, "
                                "n.start_line AS start_line, n.metadata AS metadata ORDER BY file_path, start_line LIMIT 1000")
    # Kuzu's sum() is an int128, which the bridge sends as a string; the frontend coerces it (num()).
    assert [{**c, "dead": int(c["dead"])} for c in counts] == [{"id": "community:1:Community", "dead": 1, "flagged": 1}]
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    tool = _query_dead_symbols(adapter, None)
    assert {m["id"] for m in members} == {t["id"] for t in tool} == {"shop/odd.py:it's_odd:Function"}
    assert json.loads(members[0]["metadata"])["dead_reason"] == tool[0]["dead_reason"]


def _git_repo_with_a_change(root: Path) -> dict[str, str]:
    """Commit the fixture's three files, then edit every function of shop/orders.py in the working tree (a neutral,
    isolated git)."""
    import os
    import subprocess

    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "shop",
           "GIT_AUTHOR_EMAIL": "shop@example.invalid", "GIT_COMMITTER_NAME": "shop",
           "GIT_COMMITTER_EMAIL": "shop@example.invalid"}
    orders = "".join(f"def {name}():\n    return 1\n\n\n" for name in ("place_order", "cancel_order", "order_total"))
    for rel in ("shop/cart.py", "shop/orders.py", "shop/odd.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(orders if rel == "shop/orders.py" else "# v1\n")
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "v1"]):
        subprocess.run(["git", *cmd], cwd=root, check=True, env=env)
    (root / "shop/orders.py").write_text(orders.replace("return 1", "return 2"))
    return env


def _payload(client: TestClient, name: str, arguments: dict) -> dict:
    out = _tool(client, name, arguments)
    assert "result" in out, out
    return json.loads(out["result"]["content"][0]["text"])


def test_changes_overlay_is_the_diff_impact_tools_answer(db, monkeypatch):
    from code_intel.explorer.changes import changes_payload
    from code_intel.mcp.tools.diff_impact import format_diff_impact

    root = db.parent.parent
    env = _git_repo_with_a_change(root)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", env["GIT_CONFIG_GLOBAL"])
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        payload = _payload(client, "changes", {"ref": "", "max_depth": 3})
        bad = _payload(client, "changes", {"ref": "--output=/tmp/x"})
    assert payload["status"] == "ok" and payload["files"] == ["shop/orders.py"]
    assert {c["name"] for c in payload["changed"]} == {"place_order", "cancel_order", "order_total"}
    # order_total's callers: the two other changed functions (drawn as changes) and it's_odd (a casualty).
    flagged = {a["name"]: a["changed"] for a in payload["affected"]}
    assert flagged == {"place_order": True, "cancel_order": True, "it's_odd": False}
    assert bad["status"] == "bad_ref"

    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    text = format_diff_impact(adapter, str(root), None, 3, "", include_hints=False)
    assert f"**{payload['total']} symbols affected**" in text
    for tier, n in payload["counts"].items():
        assert (f"{n} {tier}" in text) == (n > 0), (tier, n, text)
    assert changes_payload(adapter, str(root), None)["counts"] == payload["counts"]

    # A graph stored outside its repo diffs the repo it is served for, as the MCP tools do (resolve_repo_root).
    elsewhere = db.parent.parent.parent / "graphs"
    shutil.copytree(db.parent, elsewhere / ".code-intel")
    with TestClient(create_serve_app(elsewhere / ".code-intel" / db.name, repo_path=root), base_url=LOCAL) as client:
        moved = _payload(client, "changes", {"ref": "", "max_depth": 3})
    assert moved["files"] == ["shop/orders.py"] and moved["counts"] == payload["counts"]


def test_the_explorer_answers_its_own_urls(db):
    """No 404s of its own: /explorer redirects to the page, and the page names an icon (so no /favicon.ico request)."""
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        bare = client.get("/explorer", follow_redirects=False)
        page = client.get("/explorer/")
    assert bare.status_code == 307 and bare.headers["location"] == "/explorer/"
    assert page.status_code == 200 and 'rel="icon"' in page.text


def test_trace_branch_is_the_trace_tools_answer(db):
    """'Show path A→B' asks the bridge's `trace` branch, which returns the trace tool's own result as JSON."""
    from code_intel.advanced.trace import TRACE_EDGE_TYPES, trace

    src, dst = "shop/orders.py:place_order:Function", "shop/cart.py:cart_total:Function"
    with TestClient(create_serve_app(db), base_url=LOCAL) as client:
        got = _payload(client, "trace", {"source": src, "target": dst})
        back = _payload(client, "trace", {"source": dst, "target": src})
        wide = _payload(client, "trace", {"source": src, "target": dst, "all_edges": True})
        same = _payload(client, "trace", {"source": src, "target": src})
    assert [s["id"] for s in got["paths"][0]["steps"]] == [src, dst]
    assert got["paths"][0]["steps"][1]["via"] == "CALLS"

    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    want = trace(adapter, src, dst).as_dict()
    assert {k: v for k, v in got.items() if k != "elapsed_ms"} == {k: v for k, v in want.items() if k != "elapsed_ms"}
    # No path the other way: the answer says so and offers the reverse path, which the page draws instead.
    assert back["paths"] == [] and [s["id"] for s in back["reverse"]["steps"]] == [src, dst]
    # "Any edge" is the tool's own list of edge types, so the page keeps no copy of it.
    assert wide["edge_types"] == list(TRACE_EDGE_TYPES)
    # The tool's refusals come through as its message (the page shows it).
    assert same["error"] == "source and target are the same symbol" and same["paths"] == []
