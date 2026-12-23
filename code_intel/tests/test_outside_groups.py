"""The explorer's first view shows all of a graph: what is in no star is drawn itself (code_intel/explorer/outside_groups.py)."""

from __future__ import annotations

import json
import random
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_serve_app
from code_intel.explorer.outside_groups import REST, folders_that_fit, outside_groups
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node


def _graph(
    files: dict[str, list[str]], calls: Sequence[tuple[str, str]] = (), groups: Sequence[list[str]] = (), kind: NodeKind = NodeKind.FUNCTION
) -> KnowledgeGraph:
    """Files with what they define, calls and communities by name; whoever is in no named community is one alone, as in a build."""
    g = KnowledgeGraph()
    ids = {name: f"{path}:{name}:{kind}" for path, names in files.items() for name in names}

    def link(source: str, target: str, type_: EdgeType) -> None:
        g.add_edge(Edge(source_id=source, target_id=target, type=type_, confidence=1.0, metadata={}))

    for path, names in files.items():
        file = Node(id=f"{path}:{Path(path).name}:File", name=Path(path).name, kind=NodeKind.FILE, file_path=path)
        g.add_node(file)
        for line, name in enumerate(names, 1):
            g.add_node(Node(id=ids[name], name=name, kind=kind, file_path=path, start_line=line, end_line=line))
            link(file.id, ids[name], EdgeType.DEFINES)
    for a, b in calls:
        link(ids[a], ids[b], EdgeType.CALLS)
    alone = [[name] for name in ids if not any(name in group for group in groups)] if kind != NodeKind.CONSTANT else []
    for number, members in enumerate([*groups, *alone]):
        community = Node(id=f"community:{number}:Community", name=f"group {number}", kind=NodeKind.COMMUNITY, file_path="")
        g.add_node(community)
        for name in members:
            link(ids[name], community.id, EdgeType.MEMBER_OF)
    return g


@contextmanager
def _stored(tmp_path: Path, graph: KnowledgeGraph) -> Iterator[KuzuAdapter]:
    (tmp_path / ".code-intel").mkdir()
    adapter = KuzuAdapter(tmp_path / ".code-intel" / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    try:
        yield adapter
    finally:
        adapter.close()


def _ask(tmp_path: Path, graph: KnowledgeGraph, room: int = 80, min_members: int = 3) -> dict:
    with _stored(tmp_path, graph) as adapter:
        return outside_groups(adapter, tmp_path, tmp_path / ".code-intel", min_members, room)


def _links(view: dict) -> set[tuple[str, str, str]]:
    return {(e["source"].split(":")[1], e["target"].split(":")[1], e["type"]) for e in view["edges"]}


def test_a_project_without_a_star_is_drawn_by_name(tmp_path: Path) -> None:
    view = _ask(tmp_path, _graph({"shop.py": ["price", "total"]}, [("total", "price")], [["price", "total"]]))
    assert [(n["name"], n["kind"]) for n in view["nodes"]] == [("shop.py", "File"), ("price", "Function"), ("total", "Function")]
    assert _links(view) == {("total", "price", "CALLS"), ("shop.py", "price", "DEFINES"), ("shop.py", "total", "DEFINES")}
    assert view["looked_at"] is None


def test_a_function_in_no_group_at_all_is_drawn(tmp_path: Path) -> None:
    """An update writes the changed functions first and their communities later."""
    graph = _graph({"cart.py": ["price", "total", "receipt"], "new.py": []}, [], [["price", "total", "receipt"]])
    graph.add_node(Node(id="new.py:fresh:Function", name="fresh", kind=NodeKind.FUNCTION, file_path="new.py", start_line=1, end_line=1))
    assert [n["name"] for n in _ask(tmp_path, graph)["nodes"]] == ["new.py", "fresh"]


def test_the_imports_of_a_file_that_is_drawn_are_drawn(tmp_path: Path) -> None:
    graph = _graph({"a.py": ["one"], "b.py": ["two"]})
    graph.add_edge(Edge(source_id="a.py:a.py:File", target_id="b.py:b.py:File", type=EdgeType.IMPORTS, confidence=1.0, metadata={}))
    assert ("a.py", "b.py", "IMPORTS") in _links(_ask(tmp_path, graph))


def test_what_stands_beside_a_star_is_drawn_and_its_calls_lead_to_the_star(tmp_path: Path) -> None:
    loose = [f"helper_{i}" for i in range(40)]
    view = _ask(
        tmp_path,
        _graph(
            {"cart.py": ["price", "total", "receipt"], "util.py": loose},
            [("total", "price"), ("helper_7", "price")],
            [["price", "total", "receipt"]],
        ),
    )
    assert [n["name"] for n in view["nodes"]] == ["util.py", *loose]  # the star's members are in the star
    assert view["count"] == 40
    assert ("helper_7", "0", "CALLS") in _links(view)  # community:0
    assert not any("price" in link for link in _links(view))


@pytest.mark.parametrize(
    ("room", "kinds", "names"),
    [
        (9, {"File", "Function"}, {"a.py", "b.py", "c.py", "one", "two", "three", "four", "five", "six"}),
        (8, {"File"}, {"a.py", "b.py", "c.py"}),
        (3, {"File"}, {"a.py", "b.py", "c.py"}),
        (2, {"File", "Folder"}, {"pkg", "c.py"}),
    ],
)
def test_what_does_not_fit_is_drawn_as_its_file_or_folder(tmp_path: Path, room: int, kinds: set[str], names: set[str]) -> None:
    files = {"pkg/a.py": ["one", "two", "three"], "pkg/b.py": ["four", "five"], "c.py": ["six"]}
    view = _ask(tmp_path, _graph(files, [("one", "six"), ("two", "six")]), room)
    assert len(view["nodes"]) <= room
    assert {n["kind"] for n in view["nodes"]} == kinds
    assert {n["name"] for n in view["nodes"]} == names
    by_name = [n for n in view["nodes"] if n["kind"] == "Function"]
    assert sum(n["count"] for n in by_name or view["nodes"]) == view["count"] == 6  # each definition once, whatever stands for it
    if room == 3:
        assert [(e["type"], e["weight"]) for e in view["edges"]] == [("CALLS", 2)]


def test_the_parts_hold_every_file_once_and_fit() -> None:
    rng = random.Random(7)
    for _ in range(200):
        files = {
            "/".join(rng.choice("abcd") for _ in range(rng.randint(0, 4))) + f"/f{i}.py": rng.randint(1, 9)
            for i in range(rng.randint(1, 60))
        }
        files = {path.lstrip("/"): n for path, n in files.items()}
        room = rng.randint(2, 40)
        parts = folders_that_fit(files, room)
        assert min(2, len(files)) <= len(parts) <= room
        assert sorted(path for paths in parts.values() for path in paths) == sorted(files)
        assert all(part == REST or path == part or path.startswith(f"{part}/") for part, paths in parts.items() for path in paths)


def test_every_part_opens_to_the_names(tmp_path: Path) -> None:
    """Whoever opens part after part comes to each definition by name, however many files lie side by side."""
    files = {f"{'deep/down/' if i % 3 else ''}m{i}.py": [f"f{i}", f"g{i}"] for i in range(60)}

    def names(inside: list[str]) -> list[str]:
        nodes = outside_groups(adapter, tmp_path, tmp_path / ".code-intel", 3, 7, inside)["nodes"]
        here = [node["name"] for node in nodes if node["kind"] == NodeKind.FUNCTION]
        assert here or 1 < len(nodes) <= 7
        return here or [name for node in nodes for name in names(node["files"] or [node["file_path"]])]

    with _stored(tmp_path, _graph(files)) as adapter:
        assert sorted(names([])) == sorted(name for defined in files.values() for name in defined)


def test_a_graph_without_a_definition_says_what_the_build_looked_at(tmp_path: Path) -> None:
    for path in ("README.md", "notes/todo.txt", "LICENSE", "app.py", "out/built.py", "state/graph"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text("x = 1\n")
    (tmp_path / ".git" / "info").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("out/\napp.py\nstate/\n.code-intel/\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "README.md", "notes", "LICENSE"], check=True)
    at = _ask(tmp_path, KnowledgeGraph())["looked_at"]  # a build makes no node for a file of text
    assert (at["files"], at["read"], at["skipped"], at["constants"]) == (3, 0, 0, 0)
    assert sorted(at["endings"]) == [(".md", 1), (".txt", 1), ("LICENSE", 1)]
    assert at["ignored"] == ["app.py", "out/", "state/"]  # and not the graph itself
    assert "Python" in at["languages"]


def test_the_page_gets_it_through_the_bridge(tmp_path: Path) -> None:
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(_graph({"hello.py": ["hello"]}))
    adapter.close()
    with TestClient(create_serve_app(tmp_path / "graph.db"), base_url="http://127.0.0.1:8000") as client:
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "outside_groups", "arguments": {"min_members": 3, "room": 80}},
        }
        answer = client.post("/api/mcp", json=call).json()
    view = json.loads(answer["result"]["content"][0]["text"])
    assert [n["name"] for n in view["nodes"]] == ["hello.py", "hello"]
