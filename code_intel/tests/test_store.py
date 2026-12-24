"""The store holds what the graph holds, after a full write and after an update, whatever happens to its file."""

from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import threading
from collections import Counter
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import SYMBOL_COLUMNS, GraphStore, UnreadableDatabase, among, kept_edges
from code_intel.freshness.revisions import RevisionStore, resolve_graph
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.stdio_server import cli as stdio_server
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import write_repo

KINDS = [NodeKind.CLASS, NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.FILE]
TYPES = [EdgeType.CALLS, EdgeType.IMPORTS, EdgeType.DEFINES, EdgeType.EXTENDS]


def _graph(seed: int, nodes: int = 120) -> KnowledgeGraph:
    rnd = random.Random(seed)
    graph = KnowledgeGraph()
    for i in range(nodes):
        name = rnd.choice(["run", "__init__", "Élan", "it's", "a\nb"])
        kind = rnd.choice(KINDS)
        is_test, is_async = rnd.choice([True, False, None]), rnd.choice([True, False, None])
        metadata = rnd.choice([None, {"repo": "fe"}, {"dead_reason": "x", "n": i}])
        decorators = rnd.choice([None, [], ["cached"]])
        graph.add_node(
            Node(
                f"{i}", name, kind, f"{i % 9}.py", start_line=i, metadata=metadata, decorators=decorators,
                is_test=is_test, is_async=is_async,
            )
        )  # fmt: skip
    for _ in range(nodes * 4):
        ends = str(rnd.randrange(nodes)), str(rnd.randrange(nodes + 3))  # some links lead to a symbol that is not there
        graph.add_edge(Edge(*ends, rnd.choice(TYPES), confidence=rnd.choice([0.5, 0.8, 1.0]), metadata={"line": rnd.randrange(9)}))
    return graph


def _rows(store: GraphStore) -> tuple[Counter, Counter]:
    """Without the symbols' numbers: they are the store's own, and an update gives others than a full write."""
    return Counter(store.query(f"SELECT {SYMBOL_COLUMNS} FROM CodeNode")), Counter(store.query("SELECT * FROM CodeRelation"))


def _written(path: Path, graph: KnowledgeGraph) -> tuple[Counter, Counter]:
    with GraphStore(path) as store:
        store.init_db()
        store.bulk_load(graph)
        return _rows(store)


def _read(path: Path) -> tuple[Counter, Counter]:
    with GraphStore(path) as store:
        store.init_db(read_only=True)
        return _rows(store)


def test_it_holds_every_symbol_and_link(tmp_path: Path) -> None:
    graph = _graph(1)
    _written(tmp_path / "graph.db", graph)
    symbols, links = _read(tmp_path / "graph.db")
    assert {(r[0], r[1], r[2], r[3], r[4], r[10], r[12], r[13], r[16]) for r in symbols} == {
        (
            n.id, n.name, n.kind.value, n.file_path, n.start_line, json.dumps(n.decorators) if n.decorators is not None else None,
            n.is_async, n.is_test, json.dumps(n.metadata) if n.metadata is not None else None,
        )
        for n in graph.iter_nodes()
    }  # fmt: skip
    kept = kept_edges(graph.iter_edges(), graph.node_ids()).values()
    assert links == Counter((e.source_id, e.target_id, e.type.value, e.confidence, json.dumps(e.metadata)) for e in kept)
    assert {type(flag) for row in symbols for flag in (row[12], row[13])} == {bool, type(None)}


@pytest.mark.parametrize("seed", range(2))
def test_an_update_leaves_what_a_full_write_would(tmp_path: Path, seed: int) -> None:
    before, after = _graph(seed), _graph(seed)
    rnd = random.Random(seed)
    after.remove_nodes(set(rnd.sample(sorted(after.node_ids()), 15)))
    for node in rnd.sample(after.nodes(), 10):
        node.name, node.metadata = "renamed", {"changed": True}
    for edge in rnd.sample(list(after.iter_edges()), 20):
        edge.confidence, edge.metadata = 0.9, {"line": 99}
    after.add_node(Node("new", "new", NodeKind.FUNCTION, "new.py"))
    after.add_edge(Edge("new", "new", EdgeType.CALLS))
    with GraphStore(tmp_path / "patched.db") as store:
        store.init_db()
        store.bulk_load(before)
        store.read()
        store.update(after)
        assert _rows(store) == _written(tmp_path / "full.db", after)


@pytest.mark.parametrize("removed", [{"2048"}, {"1", "2048"}])
def test_an_update_deletes_the_symbol_that_left_and_no_other(tmp_path: Path, removed: set[str]) -> None:
    """With 2,049 symbols, where the store before this one (Kuzu, which read 2,048 rows at a time) deleted another one."""
    before, after = KnowledgeGraph(), KnowledgeGraph()
    for i in range(2049):
        for graph in (before, after):
            graph.add_node(Node(str(i), str(i), NodeKind.FUNCTION, "a.py", start_line=i))
    after.remove_nodes(removed)
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(before)
        store.read()
        store.update(after)
        left = {node_id for (node_id,) in store.query("SELECT id FROM CodeNode")}
    assert left == before.node_ids() - removed


def _served(path: Path) -> dict[str, tuple]:
    """What the server holds for each symbol: its row, and its links both ways."""
    with GraphStore(path) as store:
        store.init_db(read_only=True)
        graph = ServingGraph(store)
    held = {}
    for i, symbol in enumerate(graph.ids):
        ways = [Counter((graph.ids[j], graph.types[k], c) for j, k, c, _ in way.neighbors(i)) for way in (graph.outgoing, graph.incoming)]
        held[symbol] = (graph._row(i), *ways)
    return held


def test_the_server_starts_with_the_same_graph_after_an_update(tmp_path: Path) -> None:
    """When the symbols' numbers have holes."""
    before, after = _graph(8), _graph(8)
    after.remove_nodes({"3", "50"})
    with GraphStore(tmp_path / "patched.db") as store:
        store.init_db()
        store.bulk_load(before)
        store.read()
        store.update(after)
    _written(tmp_path / "full.db", after)
    held = _served(tmp_path / "patched.db")
    assert set(held) == after.node_ids()
    assert held == _served(tmp_path / "full.db")


def test_the_server_starts_with_an_empty_graph(tmp_path: Path) -> None:
    _written(tmp_path / "graph.db", KnowledgeGraph())
    assert _served(tmp_path / "graph.db") == {}


def test_an_update_that_fails_half_way_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before, after = _graph(2), _graph(2)
    after.add_node(Node("new", "new", NodeKind.FUNCTION, "new.py"))
    after.add_edge(Edge("new", "1", EdgeType.CALLS))
    after.remove_nodes({"5"})
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(before)
        held = _rows(store)
        store.read()
        with monkeypatch.context() as patched, pytest.raises(KeyError):
            patched.setattr("code_intel.db._link_rows", lambda edges, number: [number["no such symbol"] for _ in edges])
            store.update(after)
        assert _rows(store) == held


def test_one_question_takes_a_hundred_thousand_ids(tmp_path: Path) -> None:
    _written(tmp_path / "graph.db", _graph(3))
    ids = [f"no/such/file_{i}.py:thing:Function" for i in range(100_000)]
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db(read_only=True)
        found = store.query(f"SELECT id FROM CodeNode WHERE id {among('ids')}", {"ids": [*ids, "7", "8", "7"]})
    assert sorted(found) == [("7",), ("8",)]


def test_whoever_reads_while_updates_are_published_sees_one_whole_graph(tmp_path: Path) -> None:
    revisions, versions = RevisionStore(tmp_path), [_graph(seed, nodes=40 + seed) for seed in range(20)]
    whole = [_written(tmp_path / f"{i}.db", graph) for i, graph in enumerate(versions)]

    def publish(i: int) -> None:
        staging = revisions.stage()
        shutil.copyfile(tmp_path / f"{i}.db", staging / "graph.db")
        revisions.publish(staging)
        revisions.gc()

    publish(0)
    seen: list[list[int]] = [[], [], []]
    failed: list[Exception] = []
    done = threading.Event()

    def read(mine: list[int]) -> None:
        try:
            while not done.is_set():
                mine.append(whole.index(_read(tmp_path / "graph.db")))  # ValueError: a mixture of two graphs
        except Exception as error:  # noqa: BLE001 - a thread's error is shown by the test
            failed.append(error)

    readers = [threading.Thread(target=read, args=(mine,)) for mine in seen]
    for reader in readers:
        reader.start()
    try:
        for i in range(1, len(versions)):
            known = [len(mine) for mine in seen]
            publish(i)
            # Each of them reads again before the next one: the last three versions are kept, and none falls further behind.
            while not failed and any(len(mine) == before for mine, before in zip(seen, known, strict=True)):
                done.wait(0.001)
    finally:
        done.set()
        for reader in readers:
            reader.join()
    assert failed == []
    assert all(len(set(mine)) > 5 for mine in seen)  # they did read in between


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder that this user cannot write to")
def test_a_graph_in_a_folder_that_nobody_can_write_to_is_read(tmp_path: Path) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    held = _written(folder / "graph.db", _graph(4))
    (folder / "graph.db").chmod(0o444)
    folder.chmod(0o555)
    try:
        assert _read(folder / "graph.db") == held
        assert [p.name for p in folder.iterdir()] == ["graph.db"]
    finally:
        folder.chmod(0o755)


def _of_an_older_version(path: Path) -> None:
    path.write_bytes(b"KUZU" + bytes(5000))


def _cut_short(path: Path) -> None:
    _written(path, _graph(1))
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])


def _noise(path: Path) -> None:
    path.write_bytes(random.Random(1).randbytes(9000))


def _with_a_view_for_a_table(path: Path) -> None:
    _written(path, _graph(1))
    with sqlite3.connect(path) as conn:
        conn.executescript("ALTER TABLE Link RENAME TO Hidden; CREATE VIEW Link AS SELECT * FROM Hidden WHERE type <> 'CALLS'")


@pytest.mark.parametrize("make", [_of_an_older_version, _cut_short, _noise, _with_a_view_for_a_table, Path.touch])
def test_a_file_that_is_no_graph_of_ours_is_named_and_never_read(tmp_path: Path, make) -> None:
    path = tmp_path / "graph.db"
    make(path)
    with GraphStore(path) as store, pytest.raises(UnreadableDatabase, match="Run `code-intel build`"):
        store.init_db(read_only=True)


@pytest.mark.parametrize("command", [["impact", "f"], ["serve", "--port", "0"], None], ids=str)
def test_a_command_on_a_graph_of_an_earlier_version_says_what_to_do(tmp_path: Path, command: list[str] | None) -> None:
    """Everybody meets this once: after the upgrade, before the first build. ``None`` is the server that an editor starts."""
    path = tmp_path / "graph.db"
    _of_an_older_version(path)
    result = CliRunner().invoke(cli if command else stdio_server, [*(command or []), "--db", str(path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), repr(result.exception)
    assert f"Error: {path} holds no graph that this version of code-intel can read. Run `code-intel build`" in result.output


@pytest.mark.parametrize("what", ["a folder", "a file that this user may not read"])
def test_a_command_on_something_that_cannot_be_opened_says_so(tmp_path: Path, what: str) -> None:
    path = tmp_path / "graph.db"
    if what == "a folder":
        path.mkdir()
    else:
        _written(path, _graph(1))
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this user may read everything")
    result = CliRunner().invoke(cli, ["where", "f", "--db", str(path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), repr(result.exception)
    said = (
        f"{path} is a folder. --db names the file of a graph, such as {path / 'graph.db'}."
        if what == "a folder"
        else f"This user may not read {path}."
    )
    assert f"Error: {said}" in result.output


def test_damage_behind_the_first_page_shows_at_the_question_that_reads_it(tmp_path: Path) -> None:
    path, graph = tmp_path / "graph.db", _graph(1)
    _written(path, graph)
    _damaged_behind_its_first_page(path)
    with GraphStore(path) as store:
        store.init_db(read_only=True)
        for question in (
            store.symbol_table,
            store.link_table,
            lambda: store.find_node("a"),
            lambda: store.ask("SELECT * FROM CodeNode", 9),
            lambda: store.facts([b"a"]),
            store.read,
        ):
            with pytest.raises(UnreadableDatabase, match="Run `code-intel build`"):
                question()
    with GraphStore(path) as store:
        store.init_db()
        with pytest.raises(UnreadableDatabase), store._transaction(check_links=False) as conn:
            conn.execute("DELETE FROM CodeNode")


def _damaged_behind_its_first_page(path: Path) -> None:
    whole = path.read_bytes()
    size = int.from_bytes(whole[16:18], "big")
    path.write_bytes(whole[:size] + bytes(len(whole) - size))


def _of_another_program(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE notes (text); INSERT INTO notes VALUES ('mine')")


@pytest.mark.parametrize("make", [_of_an_older_version, _of_another_program])
def test_the_store_never_writes_into_a_file_that_is_not_its_own(tmp_path: Path, make) -> None:
    path = tmp_path / "graph.db"
    make(path)
    before = path.read_bytes()
    with GraphStore(path) as store:
        with pytest.raises(UnreadableDatabase):
            store.init_db()
    assert path.read_bytes() == before


@pytest.mark.parametrize("make", [_of_an_older_version, _cut_short, _damaged_behind_its_first_page])
def test_an_update_builds_the_database_anew_when_the_one_before_is_not_readable(tmp_path: Path, make) -> None:
    repo = write_repo(tmp_path / "repo", {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n\n\ndef g():\n    return f()\n"})
    db = repo / ".code-intel" / "graph.db"

    def build(*how: str) -> None:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), *how], catch_exceptions=False)
        assert result.exit_code == 0, result.output

    build()
    make(resolve_graph(db))
    (repo / "b.py").write_text("from a import f\n\n\ndef h():\n    return f()\n")
    build("--incremental")
    updated = _read(db)
    build()
    assert updated == _read(db)
    assert "b.py:h:Function" in {row[0] for row in updated[0]}
