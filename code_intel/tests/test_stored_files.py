"""What lies in .code-intel is data: a repository can bring that folder, and nothing in it runs or names what runs."""

from __future__ import annotations

import enum
import hashlib
import json
import os
import pickle
import sqlite3
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.agent.grep_index import build_index, index_is_fresh
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph, UnreadableGraph
from code_intel.models import Edge, Node
from code_intel.tests.test_grep_hook import _hook
from pipeline.symbol_table import SymbolTable


class Runs:
    """In a stored file: the call of a function, here one that makes a folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def __reduce__(self) -> tuple[object, tuple[str]]:
        return os.mkdir, (str(self.folder),)


@pytest.fixture
def built(git_repo):
    """A repository with a stored graph, and a change since."""
    repo = git_repo("shop")
    repo.write(".gitignore", ".code-intel/\n")
    for name in ("a", "b", "c", "d", "e"):
        repo.write(f"shop/{name}.py", f"def {name}():\n    return 1\n")
    repo.commit("start")
    repo.db = repo.path / ".code-intel/graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(repo.db)]).exit_code == 0
    repo.write("shop/a.py", "def a():\n    return 2\n")
    return repo


def bring(repo, data: bytes) -> None:
    """Put *data* in the place of the stored graph, as whoever writes the whole folder can."""
    folder = graph_dir(repo.db)
    (folder / "graph.pickle").write_bytes(data)
    manifest = json.loads((folder / "manifest.json").read_text())
    (folder / "manifest.json").write_text(json.dumps(manifest | {"pickle_checksum": hashlib.sha256(data).hexdigest()}))


def test_a_stored_graph_that_calls_a_function_is_refused_and_built_new(built, tmp_path):
    bring(built, pickle.dumps((KnowledgeGraph(), SymbolTable(), Runs(tmp_path / "ran"))))
    res = CliRunner().invoke(cli, ["build", "--repo", str(built.path), "--db", str(built.db), "--incremental"])
    assert res.exit_code == 0 and not (tmp_path / "ran").exists()
    assert "which is no part of a graph), falling back to full build" in res.output
    KnowledgeGraph.deserialize(graph_dir(built.db) / "graph.pickle")  # its own again


@pytest.mark.parametrize("held", ["a function", "another thing", "a graph with something else for its nodes", "nothing"])
def test_a_command_that_reads_it_says_so_in_one_line(built, tmp_path, held):
    odd = KnowledgeGraph()
    odd.__dict__["_nodes"] = [1]
    stored = {
        "a function": Runs(tmp_path / "ran"),
        "another thing": {"a": 1},
        "a graph with something else for its nodes": (odd, SymbolTable()),
    }
    bring(built, pickle.dumps(stored[held]) if held in stored else b"")
    built.write("shop/a.py", "def a():\n    return 1\n")  # as it was built: a question has nothing to update
    check = ["check", "--db", str(built.db)]
    docs = ["docs", "--repo", str(built.path), "--db", str(built.db), "--out", str(tmp_path / "docs")]
    for command in (check, docs):
        res = CliRunner().invoke(cli, command)
        assert isinstance(res.exception, SystemExit) and res.exit_code and "cannot be read" in res.output, res.output
    assert not (tmp_path / "ran").exists()


CLASSES = (KnowledgeGraph, SymbolTable, Node, Edge, NodeKind, EdgeType)


@pytest.mark.parametrize("what", [*CLASSES, NodeKind.FILE, EdgeType.CALLS], ids=lambda what: str(getattr(what, "__name__", what)))
@pytest.mark.parametrize("how", ["attributes", "slots"])
def test_a_refused_file_leaves_our_own_classes_and_kinds_as_they_were(tmp_path, what, how):
    """A pickle may give a state to a class, or to an enum's value, which is there once in the process."""
    cls = what if isinstance(what, type) else type(what)
    state: object = {"left": "behind", "__name__": "Other", "__doc__": "Other"}
    parts = [b"\x80\x02c", f"{cls.__module__}\n{cls.__name__}\n".encode()]
    parts += [] if what is cls else [pickle.dumps((what.value,), protocol=2)[2:-1], b"R"]
    file = tmp_path / "graph.pickle"
    file.write_bytes(b"".join([*parts, pickle.dumps(state if how == "attributes" else (None, state), protocol=2)[2:-1], b"b."]))
    before = dict(vars(what)), cls.__name__
    with pytest.raises(UnreadableGraph):
        KnowledgeGraph.deserialize(file)
    assert (dict(vars(what)), cls.__name__) == before


def test_a_graph_comes_back_as_it_was_stored_however_python_stores_an_enum(monkeypatch, tmp_path):
    """Python 3.11 had stored a call of getattr at first."""
    monkeypatch.setattr(enum.Enum, "__reduce_ex__", lambda self, _protocol: (getattr, (type(self), self.name)))
    graph, symbols = KnowledgeGraph(), SymbolTable()
    node = Node("a.py:f:Function", "f", NodeKind.FUNCTION, "a.py", qualified_name="a.py:f", metadata={"seen": {1, 2}, "in": ("x", None)})
    graph.add_node(node)
    graph.add_edge(Edge("a.py", node.id, EdgeType.DEFINES, metadata={"of": frozenset({"y"})}))
    symbols.add(node)
    file = tmp_path / "graph.pickle"
    file.write_bytes(pickle.dumps((graph, symbols), protocol=5))
    read, names = KnowledgeGraph.deserialize(file)
    assert read == graph and names.get("a.py:f") == node and read._nodes[node.id].kind is NodeKind.FUNCTION


def test_the_hook_starts_the_python_that_runs_it_and_no_program_that_its_index_names(built, tmp_path):
    index = Path(build_index(built.db, built.path)["index"])
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\nmkdir '{tmp_path}/ran'\n")
    program.chmod(0o755)
    with sqlite3.connect(index) as con:
        con.execute("INSERT OR REPLACE INTO meta VALUES ('python', ?)", (str(program),))
    os.utime(graph_dir(built.db) / "graph.pickle", ns=(1, 1))  # as after a new build: the hook has its index made again
    _hook(built.path, index, "shop/a.py:1:def a():\n", pattern="a")
    until = time.monotonic() + 60
    while not index_is_fresh(index, built.db) and time.monotonic() < until:
        time.sleep(0.1)
    assert index_is_fresh(index, built.db) and not (tmp_path / "ran").exists()
