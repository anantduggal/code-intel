"""Callees by depth: impact(direction="callees") walks what a symbol calls, and what those call, up to 3 calls down,
each callee once at its nearest depth, with file:line and the first lines of its code; the in-memory graph and the
database give the same answer."""

from __future__ import annotations

import asyncio

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_mcp_server
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import callees_by_depth
from code_intel.mcp.tools.impact_answer import format_callees
from code_intel.models import Edge, Node
from code_intel.tests.mcp_fixture import build_mcp_db

SOURCE = {
    "app/flow.py": "def run(order):\n    check(order)\n    return save(order)\n\n\ndef check(order):\n    return validate(order)\n",
    "app/store.py": "def save(order):\n    return write(order)\n\n\ndef validate(order):\n    return write(order)\n\n\ndef write(order):\n    return order\n",
}


def _id(path: str, name: str) -> str:
    return f"{path}:{name}:{NodeKind.FUNCTION.value}"


@pytest.fixture
def chain(tmp_path):
    """run -> check -> validate -> write, and run -> save -> write (write: depth 2 by save, 3 by validate)."""
    for rel, text in SOURCE.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    graph = KnowledgeGraph()
    lines = {"run": 1, "check": 6, "save": 1, "validate": 5, "write": 9}
    files = {"run": "app/flow.py", "check": "app/flow.py", "save": "app/store.py", "validate": "app/store.py", "write": "app/store.py"}
    for name, path in files.items():
        graph.add_node(Node(_id(path, name), name, NodeKind.FUNCTION, path, start_line=lines[name]))
    for caller, callee in [("run", "check"), ("run", "save"), ("check", "validate"), ("save", "write"), ("validate", "write")]:
        graph.add_edge(Edge(_id(files[caller], caller), _id(files[callee], callee), EdgeType.CALLS, 0.9))
    with KuzuAdapter(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        yield db, ServingGraph(db), tmp_path


def test_each_callee_is_listed_once_at_its_nearest_depth(chain):
    db, snap, _root = chain
    run = _id("app/flow.py", "run")
    found = [(c["name"], c["depth"]) for c in callees_by_depth(snap, run, 3)]
    assert found == [("check", 1), ("save", 1), ("validate", 2), ("write", 2)]  # write: by save at 2, not 3
    assert [(c["name"], c["depth"]) for c in callees_by_depth(snap, run, 1)] == [("check", 1), ("save", 1)]
    assert callees_by_depth(snap, _id("app/store.py", "write"), 3) == []


def test_the_answer_lists_depths_file_lines_and_the_first_lines_of_code(chain):
    _db, snap, root = chain
    text = format_callees(_id("app/flow.py", "run"), snap, 3, roots={"": root})
    assert text.startswith("## `run` [app/flow.py:1] calls 4 symbols within 3 calls (2 at depth 1, 2 at depth 2, 0 at")
    assert "- depth 2: `write` app/store.py:9\n    | def write(order):\n    |     return order" in text
    assert "    | def check(order):" in text
    assert "within 3 calls" in format_callees(_id("app/flow.py", "run"), snap, 9)  # never deeper than 3
    assert "calls nothing in this index" in format_callees(_id("app/store.py", "write"), snap, 2)
    assert "    |" not in format_callees(_id("app/flow.py", "run"), snap, 2)  # no source roots: no code, no error


def test_the_in_memory_graph_and_the_database_give_the_same_answer(chain):
    db, snap, root = chain
    for sid in (_id("app/flow.py", "run"), _id("app/flow.py", "check"), _id("app/store.py", "write"), "missing"):
        for depth in (1, 2, 3):
            assert format_callees(sid, snap, depth, roots={"": root}) == format_callees(sid, db, depth, roots={"": root})


def test_the_impact_tool_answers_callees_callers_or_both(tmp_path):
    path = build_mcp_db(tmp_path)
    with KuzuAdapter(path) as db:
        db.init_db(read_only=True)
        server = create_mcp_server(path, adapter=db)

        def ask(**args):
            return str(asyncio.run(server.call_tool("impact", {"symbol": "quick_checkout", **args})))

        callers, callees, both = ask(), ask(direction="callees", max_depth=2), ask(direction="both", max_depth=2)
        assert "calls 2 symbols within 2 calls (1 at depth 1, 1 at depth 2)" in callees
        assert "depth 1: `checkout`" in callees and "depth 2: `apply_discount`" in callees
        assert "within 2 calls" not in callers  # the default answer is unchanged: callers only
        assert "Changing `quick_checkout`" in both and "within 2 calls" in both
        assert "direction is callers, callees or both" in ask(direction="down")
