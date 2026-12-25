"""Hot reload: a running server follows CURRENT to each newly published graph revision."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.freshness.revisions import CURRENT_FILE, RevisionStore, resolve_graph
from code_intel.mcp.graph_state import FollowingFastMCP, GraphFollower, GraphState
from code_intel.tests.conftest import watchers_end
from code_intel.tests.differential import INITIAL_FILES, Repo
from code_intel.tests.mcp_fixture import build_mcp_db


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
    return _call(mcp, "sql", {"query": "SELECT name FROM CodeNode"})


def test_a_question_moves_a_running_server_to_a_new_revision(tmp_path: Path) -> None:
    from code_intel.explorer.app import create_mcp_server

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    mcp = create_mcp_server(db)
    first = _follower(mcp).get()
    assert "apply_discount" not in _names(mcp) and "Cart" in _names(mcp)

    torn = _publish(db)  # its database is missing: a torn copy, a deleted folder
    assert _follower(mcp).get().rev == first.rev and _follower(mcp).reloads == 0  # what is no question has the last good one

    repo.write("shop/cart/discount.py", DISCOUNT)
    repo.commit("add discount")
    assert "apply_discount" in _names(mcp)
    found = _call(mcp, "search", {"query": "apply_discount"})  # the 5-tool surface's search
    assert "apply_discount" in found and "shop/cart/discount.py" in found, found  # search indexes reloaded too
    state = _follower(mcp).get()
    assert state.rev == _current_rev(db) not in (first.rev, torn) and state.db_path == resolve_graph(db)
    # a request already holding the old state still reads its revision
    old = {row[0] for row in first.adapter.query("SELECT name FROM CodeNode")}
    assert "apply_discount" not in old and "Cart" in old


def _publish(db: Path) -> str:
    """Publish an empty revision: the follower's rules need no graph, only a CURRENT that moves."""
    store = RevisionStore(db.parent)
    return store.publish(store.stage()).rev


class _Loads:
    """A follower's loader that notes (revision, database, thread) and says when something was loaded."""

    def __init__(self) -> None:
        self.seen: list[tuple[str | None, Path, str]] = []
        self.happened = threading.Event()

    def __call__(self, path: Path, rev: str | None) -> GraphState:
        self.seen.append((rev, path, threading.current_thread().name))
        self.happened.set()
        return GraphState(db_path=path, rev=rev, adapter=None, mcp=None)  # type: ignore[arg-type]


def test_requests_load_a_revision_once_and_a_legacy_graph_until_the_first(tmp_path: Path) -> None:
    db = tmp_path / ".code-intel" / "graph.db"
    follower = GraphFollower(db, loads := _Loads())
    assert follower.get().rev is None  # no CURRENT: the graph lies in the state folder itself
    rev = _publish(db)
    assert {follower.get().rev for _ in range(50)} == {rev}
    assert [(r, path) for r, path, _ in loads.seen] == [(None, db), (rev, resolve_graph(db))]
    assert follower.reloads == 1


def test_a_published_revision_is_loaded_before_any_request_asks_for_it(tmp_path: Path) -> None:
    db = tmp_path / ".code-intel" / "graph.db"
    _publish(db)
    follower = GraphFollower(db, loads := _Loads())
    follower.get()
    loads.happened.clear()
    stop = follower.watch(interval=0.001)
    rev = _publish(db)

    assert loads.happened.wait(30)  # nobody asked: the watcher loaded it
    stop.set()
    assert follower.get().rev == rev and len(loads.seen) == 2  # the first request finds it loaded
    assert loads.seen[1][0] == rev and loads.seen[1][2].startswith("graph-watch")


def test_a_revision_is_loaded_once_however_often_its_name_is_written(tmp_path: Path) -> None:
    db = tmp_path / ".code-intel" / "graph.db"
    _publish(db)
    follower = GraphFollower(db, loads := _Loads())
    state, current = follower.get(), db.parent / CURRENT_FILE
    second = current.with_name("second")
    second.hardlink_to(current)  # as for a moment while a file is replaced: the same content, another stamp
    second.unlink()

    assert follower.get() is state and len(loads.seen) == 1
    rev = _publish(db)
    assert follower.get().rev == rev and len(loads.seen) == 2


def test_no_watcher_outlives_the_test_that_made_its_server(tmp_path: Path) -> None:
    from code_intel.explorer.app import create_mcp_server

    before = set(threading.enumerate())
    with watchers_end():  # as around each test and each module
        server = create_mcp_server(build_mcp_db(tmp_path))
        (watcher,) = set(threading.enumerate()) - before
        assert watcher.name.startswith("graph-watch")
    assert not watcher.is_alive() and _follower(server).reloads == 0  # the server is still held, so nothing else ended it


def test_a_stopped_watcher_leaves_reloading_to_requests(tmp_path: Path) -> None:
    db = tmp_path / ".code-intel" / "graph.db"
    _publish(db)
    follower = GraphFollower(db, loads := _Loads())
    follower.get()
    before = set(threading.enumerate())
    stop = follower.watch(interval=30)
    (watcher,) = set(threading.enumerate()) - before
    stop.set()
    watcher.join(10)
    assert not watcher.is_alive()  # stopped at once, not at its next look

    rev = _publish(db)
    assert follower.get().rev == rev and loads.seen[1][2] == threading.current_thread().name


def test_http_server_health_and_bridge_follow_the_revision(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from code_intel.explorer.app import create_serve_app

    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    _build(repo, db)
    named = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "find", "arguments": {"text": "apply_discount"}},
    }
    search = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "query", "arguments": {"query": "apply_discount"}}}
    with TestClient(create_serve_app(db), base_url="http://localhost") as client:
        rev1 = client.get("/health").json()["revision"]
        assert rev1 == _current_rev(db)
        assert json.loads(client.post("/api/mcp", json=named).json()["result"]["content"][0]["text"]) == []

        repo.write("shop/cart/discount.py", DISCOUNT)
        repo.commit("add discount")
        _build(repo, db, "--incremental")  # succeeds although the server holds the old revision open

        rev2 = client.get("/health").json()["revision"]
        assert rev2 != rev1 and rev2 == _current_rev(db)
        found = json.loads(client.post("/api/mcp", json=named).json()["result"]["content"][0]["text"])
        assert [found[0]["at"], len(found)] == ["shop/cart/discount.py:apply_discount:Function", 1]
        hits = json.loads(client.post("/api/mcp", json=search).json()["result"]["content"][0]["text"])
        assert any(h["node_id"].startswith("shop/cart/discount.py:apply_discount") for h in hits)
