"""Hot reload: a running server follows CURRENT to each newly published graph revision."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.freshness.revisions import CURRENT_FILE, RevisionStore, resolve_graph
from code_intel.mcp.graph_state import FollowingFastMCP, GraphFollower, GraphState
from code_intel.tests.differential import INITIAL_FILES, Repo


def _follower(mcp: object) -> GraphFollower:
    """The follower behind a server built without a shared adapter (create_mcp_server's hot-reload path)."""
    assert isinstance(mcp, FollowingFastMCP)
    return mcp.graph_follower


def _current_rev(db: Path) -> str:
    cur = RevisionStore(db.parent).current()
    assert cur is not None
    return cur.rev


DISCOUNT = "def apply_discount(total):\n    return total\n"


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def _shop(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    return repo


def _build(repo: Repo, db: Path, *extra: str) -> None:
    from code_intel.cli import cli

    res = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *extra])
    assert res.exit_code == 0, res.output


def _text(out: object) -> str:
    blocks = out[0] if isinstance(out, tuple) else out
    return "".join(getattr(c, "text", "") for c in blocks)  # type: ignore[union-attr]


def _call(mcp, tool: str, args: dict) -> str:
    return _text(asyncio.run(mcp.call_tool(tool, args)))


def _names(mcp) -> str:
    return _call(mcp, "cypher", {"query": "MATCH (n:CodeNode) RETURN n.name"})


def test_server_picks_up_a_new_revision_without_restart(tmp_path: Path) -> None:
    from code_intel.explorer.app import create_mcp_server

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    mcp = create_mcp_server(db)
    first = _follower(mcp).get()
    assert "apply_discount" not in _names(mcp) and "Cart" in _names(mcp)

    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    _build(repo, db, "--incremental")  # succeeds although the server holds the old revision open

    assert "apply_discount" in _names(mcp)
    found = _call(mcp, "search", {"query": "apply_discount"})  # the 5-tool surface's search
    assert "apply_discount" in found and "shop/cart/discount.py" in found, found  # search indexes reloaded too
    state = _follower(mcp).get()
    assert state.rev == _current_rev(db) != first.rev
    assert state.db_path == resolve_graph(db) and _follower(mcp).reloads == 1
    # a request already holding the old state still reads its revision
    old = {row[0] for row in first.adapter.query("MATCH (n:CodeNode) RETURN n.name")}
    assert "apply_discount" not in old and "Cart" in old


def test_unchanged_current_does_not_reload(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    loads: list[str | None] = []

    def load(path: Path, rev: str | None) -> GraphState:
        loads.append(rev)
        return GraphState(db_path=path, rev=rev, adapter=None, mcp=None)  # type: ignore[arg-type]

    follower = GraphFollower(db, load)
    states = {id(follower.get()) for _ in range(50)}
    assert len(states) == 1 and loads == [_current_rev(db)]


def _wait_for(condition, seconds: float = 60.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _recording_follower(db: Path) -> tuple[GraphFollower, list[tuple[str | None, str]]]:
    loads: list[tuple[str | None, str]] = []  # (revision, thread that loaded it)

    def load(path: Path, rev: str | None) -> GraphState:
        loads.append((rev, threading.current_thread().name))
        return GraphState(db_path=path, rev=rev, adapter=None, mcp=None)  # type: ignore[arg-type]

    return GraphFollower(db, load), loads


def test_a_published_revision_is_loaded_before_any_request_asks_for_it(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    follower, loads = _recording_follower(db)
    follower.get()
    stop = follower.watch(interval=0.01)

    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    _build(repo, db, "--incremental")

    assert _wait_for(lambda: len(loads) == 2), loads  # nobody asked: the watcher loaded it
    new_rev, thread = loads[1]
    assert new_rev == _current_rev(db) and thread.startswith("graph-watch")
    assert follower.get().rev == new_rev and len(loads) == 2  # the first request finds it loaded
    stop.set()


def test_a_stopped_watcher_leaves_reloading_to_requests(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    follower, loads = _recording_follower(db)
    follower.get()
    follower.watch(interval=0.01).set()

    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    _build(repo, db, "--incremental")
    time.sleep(0.2)

    assert len(loads) == 1  # stopped: nothing loaded in the background
    assert follower.get().rev == _current_rev(db) and loads[1][1] == threading.current_thread().name


def test_a_revision_that_fails_to_load_keeps_the_old_one(tmp_path: Path) -> None:
    from code_intel.explorer.app import create_mcp_server

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    mcp = create_mcp_server(db)
    good = _follower(mcp).get().rev

    # Point CURRENT at a revision whose database is missing (a torn copy, a deleted dir).
    store = RevisionStore(db.parent)
    (store.graphs / "20990101T000000000000Z-broken").mkdir()
    record = {"rev": "20990101T000000000000Z-broken", "sha": "", "published_at": "2099-01-01T00:00:00+00:00"}
    (db.parent / CURRENT_FILE).write_text(json.dumps(record))

    assert "Cart" in _names(mcp)  # still serving the last good revision
    assert _follower(mcp).get().rev == good and _follower(mcp).reloads == 0

    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    shutil.rmtree(store.graphs / "20990101T000000000000Z-broken")
    (db.parent / CURRENT_FILE).write_text(json.dumps({**record, "rev": good}))
    _build(repo, db, "--incremental")
    assert "apply_discount" in _names(mcp)  # the next good revision is picked up


def test_server_on_a_legacy_layout_moves_to_the_first_revision(tmp_path: Path) -> None:
    from code_intel.explorer.app import create_mcp_server

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    rev = resolve_graph(db).parent
    for item in rev.iterdir():
        shutil.move(str(item), str(db.parent / item.name))
    shutil.rmtree(db.parent / "graphs")
    (db.parent / CURRENT_FILE).unlink()

    mcp = create_mcp_server(db)
    assert _follower(mcp).get().rev is None and "Cart" in _names(mcp)
    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    _build(repo, db, "--incremental")
    assert "apply_discount" in _names(mcp) and _follower(mcp).get().rev is not None


def test_http_server_health_and_bridge_follow_the_revision(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from code_intel.explorer.app import create_serve_app

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    count = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "cypher", "arguments": {"query": "MATCH (n:CodeNode) WHERE n.name = 'apply_discount' RETURN count(n) AS c"}},
    }
    search = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "query", "arguments": {"query": "apply_discount"}}}
    with TestClient(create_serve_app(db), base_url="http://localhost") as client:
        rev1 = client.get("/health").json()["revision"]
        assert rev1 == _current_rev(db)
        assert json.loads(client.post("/api/mcp", json=count).json()["result"]["content"][0]["text"]) == [{"c": 0}]

        repo.write("shop/cart/discount.py", DISCOUNT)
        repo.commit("add discount")
        _build(repo, db, "--incremental")

        rev2 = client.get("/health").json()["revision"]
        assert rev2 != rev1 and rev2 == _current_rev(db)
        assert json.loads(client.post("/api/mcp", json=count).json()["result"]["content"][0]["text"]) == [{"c": 1}]
        hits = json.loads(client.post("/api/mcp", json=search).json()["result"]["content"][0]["text"])
        assert any(h["node_id"].startswith("shop/cart/discount.py:apply_discount") for h in hits)
