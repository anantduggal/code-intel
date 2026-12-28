"""What the store gives back is what a build left, in every field, and an update writes the rows that differ and no others."""

from __future__ import annotations

import gc
import json
import random
from collections.abc import Iterator
from dataclasses import fields, replace
from pathlib import Path

import pytest

from code_intel import db
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load, stored_db_diff, stored_db_rows


def _graph(seed: int) -> KnowledgeGraph:
    """Symbols and links with every kind of value: missing, empty, false, zero, text that JSON has to escape."""
    draw = random.Random(seed)
    text = [None, "", "a", "é\n\t\"'\\\u2028", "[1, null]"]
    values: list[dict] = [{}, {"line": 3, "ok": False, "none": None}, {"é": ["x", 1.5, {"in": []}], "big": 1 << 70}]
    graph = KnowledgeGraph()
    for i in range(60):
        kind = draw.choice([NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.COMMUNITY])
        node = Node(
            f"f{draw.randrange(9)}.py:n{i}:{kind.value}",
            f"n{i}",
            kind,
            f"f{i % 9}.py",
            draw.choice([None, 0, i]),
            draw.choice([None, i + 2]),
        )
        node.docstring, node.parameters, node.source, node.qualified_name = (draw.choice(text) for _ in range(4))
        node.decorators, node.metadata = draw.choice([None, [], ["a", "b.c(1)"]]), draw.choice([None, *values])
        node.is_async, node.is_test, node.size_bytes = (
            draw.choice([None, True, False]),
            draw.choice([None, True, False]),
            draw.choice([None, 0, 7]),
        )
        graph.add_node(node)
    ids = sorted(graph.node_ids())
    for source, target, kind in {(draw.choice(ids), draw.choice(ids), draw.choice(list(EdgeType))) for _ in range(200)}:
        graph.add_edge(Edge(source, target, kind, draw.choice([1.0, 0.95, 0.5]), dict(draw.choice(values))))
    graph.set_import_sources("f1.py", ["f2.py", "f3.py"])
    graph.set_type_sources("f2.py", ["f1.py"])
    graph.set_import_digest("f1.py", {"x": "abc"})
    graph.canonicalize_order()
    return graph


def _same(a: KnowledgeGraph, b: KnowledgeGraph) -> None:
    """Every field, by what it prints: 1 is not True, a list is not a tuple, and the order counts."""
    for name in (field.name for field in fields(KnowledgeGraph)):
        one, two = getattr(a, name), getattr(b, name)
        if name in ("_import_sources", "_type_sources", "_import_digests"):
            assert one == two, name
        else:
            assert repr(one) == repr(two), name


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[GraphStore]:
    with GraphStore(tmp_path / "graph.db") as opened:
        opened.init_db()
        yield opened


@pytest.mark.parametrize("seed", range(5))
def test_the_graph_comes_back_in_every_field(store: GraphStore, seed: int) -> None:
    graph = _graph(seed)
    store.bulk_load(graph)
    _same(store.read(), graph)


def test_the_graph_of_a_real_build_comes_back_in_every_field(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in INITIAL_FILES.items():
        repo.write(path, text)
    repo.commit("start")
    build(repo.path, tmp_path / "state" / "graph.db", incremental=False)
    saved = load(tmp_path / "state" / "graph.db")
    saved.canonicalize_order()
    assert saved._type_sources, "the build kept nothing for updates, so this proves nothing"
    with GraphStore(tmp_path / "state" / "graph.db") as store:
        store.init_db(read_only=True)
        _same(store.read(), saved)


@pytest.mark.parametrize("seed", range(20))
def test_an_update_leaves_what_a_full_write_would(tmp_path: Path, seed: int) -> None:
    """Of a graph with other values, symbols and links gone and new, and links given again as an analysis does it."""
    draw = random.Random(seed)
    with GraphStore(tmp_path / "updated.db") as store:
        store.init_db()
        store.bulk_load(_graph(seed))
        for _ in range(3):
            graph = store.read()
            for node in draw.sample(list(graph.iter_nodes()), 6):
                node.name, node.metadata, node.is_test = "other", draw.choice([None, {}, {"new": 1}]), draw.choice([None, True, False])
            graph.remove_nodes({node.id for node in draw.sample(list(graph.iter_nodes()), 4)})
            for i in range(3):
                graph.add_node(Node(f"new{draw.random()}.py:x{i}:Function", "x", NodeKind.FUNCTION, "new.py"))
            ids = sorted(graph.node_ids())
            edges = list(graph.iter_edges())
            for edge in draw.sample(edges, 9):
                edge.metadata["touched"] = draw.random()
            other = draw.choice([node for node in graph.iter_nodes() if node.kind is NodeKind.FUNCTION])
            other.kind = NodeKind.CLASS  # its id says otherwise, and stays
            again = draw.choice(ids)  # goes and comes back under its id, with none of its links
            graph.remove_nodes({again})
            graph.add_node(Node(again, "again", NodeKind.FUNCTION, "again.py"))
            for edge in draw.sample(edges, 9):
                edge.confidence = 0.25
            graph.remove_edges_of_type(draw.choice(list(EdgeType)))
            for edge in edges[:5]:
                graph.add_edge(replace(edge))  # the same once more: stored once
            graph.add_edge(Edge(ids[0], "nobody", EdgeType.CALLS))  # leads nowhere: not stored
            graph.add_edge(Edge(ids[1], ids[2], EdgeType.CALLS, 0.75, {"line": 1}))
            graph.set_import_digest("f1.py", {"x": str(draw.random())})
            store.update(graph)
            with GraphStore(tmp_path / f"full{seed}.db") as full:
                full.init_db()
                full.bulk_load(graph)
            assert stored_db_diff(tmp_path / "updated.db", tmp_path / f"full{seed}.db") == ""
            assert store.query("SELECT * FROM Kept ORDER BY name") == _kept(tmp_path / f"full{seed}.db")


def _kept(path: Path) -> list[tuple[str, str]]:
    with GraphStore(path) as store:
        store.init_db(read_only=True)
        return store.query("SELECT * FROM Kept ORDER BY name")


def test_an_update_writes_the_rows_that_differ_and_no_others(store: GraphStore) -> None:
    store.bulk_load(_graph(1))
    graph = store.read()
    one = next(iter(graph.iter_nodes()))
    one.docstring = "another one"
    link = next(graph.iter_edges())
    link.metadata["line"] = 99
    assert store._conn is not None
    before, ran = store._conn.total_changes, []
    store._conn.set_trace_callback(ran.append)
    store.update(graph)
    assert store._conn.total_changes - before == 3, ran  # a symbol, and a link that goes and comes


def _with_rust_files() -> KnowledgeGraph:
    graph = _graph(1)
    graph.kept = {
        "go": {"unchanged": ["keep"]},
        "rust": {
            "version": 4,
            "records": {path: ["place", "record", []] for path in ("a.rs", "b.rs", "old.rs")},
            "reads": {"a.rs": [0], "b.rs": [0]},
            "uses": {"b.rs": []},
            "unplaced": {"old.rs": [["method"]]},
            "entries": [["scope", "name"]],
        },
    }
    return graph


def test_rust_kept_files_migrate_and_only_changed_rows_are_written(store: GraphStore) -> None:
    graph = _with_rust_files()
    store.bulk_load(graph)
    assert store._conn is not None
    store._conn.execute("DELETE FROM Kept WHERE name LIKE 'rust:file:%' OR name = 'rust:0'")
    store._conn.execute("UPDATE Kept SET value = ? WHERE name = 'kept'", (json.dumps(graph.kept),))
    assert store.read().kept == graph.kept  # the legacy row contains everything
    store.update(store.read())
    assert store.read().kept == graph.kept

    loaded = store.read()
    rust = loaded.kept["rust"]
    rust["records"]["a.rs"][1] = "changed record"
    rust["records"]["new.rs"] = rust["records"].pop("old.rs")
    rust["unplaced"].pop("old.rs")
    rust["entries"].insert(0, ["scope", "earlier"])
    rust["reads"] = {"a.rs": [0, 1], "b.rs": [1]}
    untouched = store.query("SELECT value FROM Kept WHERE name = 'rust:file:b.rs'")
    before = store._conn.total_changes
    store.update(loaded)
    assert store._conn.total_changes - before == 4  # the header, the edited file, the new file and the removed file
    assert store.query("SELECT value FROM Kept WHERE name = 'rust:file:b.rs'") == untouched
    assert store.query("SELECT name FROM Kept WHERE name LIKE 'rust:file:%' ORDER BY name") == [
        ("rust:file:a.rs",),
        ("rust:file:b.rs",),
        ("rust:file:new.rs",),
    ]
    assert store.read().kept == loaded.kept


@pytest.mark.parametrize("write", ["bulk_load", "update"])
def test_rust_kept_files_roll_back_if_writing_stops_partway(store: GraphStore, monkeypatch: pytest.MonkeyPatch, write: str) -> None:
    graph = _with_rust_files()
    store.bulk_load(graph)
    original_rows = store.query("SELECT * FROM Kept ORDER BY name")
    changed = store.read()
    changed.kept["rust"]["records"]["a.rs"][1] = "would be changed"
    changed.kept["rust"]["records"].pop("b.rs")
    original = db._kept

    def interrupted(at: KnowledgeGraph) -> Iterator[tuple[str, str | bytes]]:
        for name, value in original(at):
            yield name, value
            if name == "rust:file:a.rs":
                raise RuntimeError("interrupted after writing a file")

    monkeypatch.setattr(db, "_kept", interrupted)
    with pytest.raises(RuntimeError, match="interrupted after writing a file"):
        getattr(store, write)(changed)
    assert store.query("SELECT * FROM Kept ORDER BY name") == original_rows
    assert store.read().kept == graph.kept


def test_a_malformed_kept_header_is_an_unreadable_graph(store: GraphStore) -> None:
    store.bulk_load(_with_rust_files())
    assert store._conn is not None
    store._conn.execute("UPDATE Kept SET value = 'null' WHERE name = 'kept'")
    with pytest.raises(UnreadableDatabase):
        store.read()


@pytest.mark.parametrize("seed", range(3))
def test_an_unchanged_graph_writes_nothing(store: GraphStore, seed: int) -> None:
    store.bulk_load(_graph(seed))
    graph = store.read()
    assert store._conn is not None
    before = store._conn.total_changes
    store.update(graph)
    assert store._conn.total_changes == before


@pytest.mark.parametrize("at", [0, 255, 256, 511, 512, 599])
def test_one_value_among_many_is_found(store: GraphStore, at: int) -> None:
    """The values are compared in blocks: the first and the last of a block, and of the last one."""
    graph = KnowledgeGraph()
    for i in range(600):
        graph.add_node(Node(f"a.py:n{i:03}:Function", "n", NodeKind.FUNCTION, "a.py", decorators=["a, b"], metadata={"i": i, "ok": 1}))
    ids = sorted(graph.node_ids())
    for i in range(600):
        graph.add_edge(Edge(ids[i], ids[0], EdgeType.CALLS, 0.5, {"line": i, "ok": 1}))
    store.bulk_load(graph)
    graph = store.read()
    nodes, edges = list(graph.iter_nodes()), list(graph.iter_edges())
    nodes[at].metadata = {"i": at, "ok": True}  # equal to 1 for Python, another value in JSON
    nodes[599 - at].decorators = ["a", "b"]  # joined by a comma it looks like the one before
    edges[at].metadata["ok"] = True
    store.update(graph)
    assert store.query("SELECT id FROM CodeNode WHERE json_type(metadata, '$.ok') = 'true'") == [(ids[at],)]
    assert store.query("SELECT id FROM CodeNode WHERE json_array_length(decorators) = 2") == [(ids[599 - at],)]
    assert store.query("SELECT source_id FROM CodeRelation WHERE json_type(metadata, '$.ok') = 'true'") == [(ids[at],)]


def test_nothing_is_updated_that_was_not_read(store: GraphStore) -> None:
    graph = _graph(3)
    store.bulk_load(graph)
    with pytest.raises(RuntimeError, match="read"):
        store.update(graph)
    store.update(store.read())
    with pytest.raises(RuntimeError, match="read"):
        store.update(graph)  # the rows of that reading are used up


@pytest.mark.parametrize("on", [True, False])
def test_the_collector_is_left_as_it_was(store: GraphStore, on: bool) -> None:
    was = gc.isenabled()
    try:
        (gc.enable if on else gc.disable)()
        store.bulk_load(_graph(4))
        store.update(store.read())
        assert gc.isenabled() is on
    finally:
        (gc.enable if was else gc.disable)()


def test_every_field_of_a_link_or_symbol_has_its_column(store: GraphStore) -> None:
    """A new field must be stored, or an update would lose it."""
    columns = {row[1] for row in store.query("PRAGMA table_info(CodeNode)")}
    assert {field.name for field in fields(Node)} <= columns
    assert {field.name for field in fields(Edge)} == {"source_id", "target_id", "type", "confidence", "metadata"}
    beside = {field.name for field in fields(KnowledgeGraph)} - {"_nodes", "_edges"}
    assert set(KnowledgeGraph().kept_for_updates()) == beside
    assert stored_db_rows(store.path)[0].total() == 0
