"""What lies in .code-intel is data: a repository can bring that folder, and nothing in it runs or names what runs."""

from __future__ import annotations

import os
import pickle
import sqlite3
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.agent.grep_index import build_index, index_is_fresh
from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph, UnreadableGraph
from code_intel.tests.test_grep_hook import _hook
from pipeline.symbol_table import SymbolTable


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


class Runs:
    """In a stored file: the call of a function, here one that makes a folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def __reduce__(self) -> tuple[object, tuple[str]]:
        return os.mkdir, (str(self.folder),)


def test_the_graph_of_an_older_version_runs_nothing(tmp_path: Path) -> None:
    odd = KnowledgeGraph()
    odd.__dict__["_nodes"] = [1]
    for stored in ((KnowledgeGraph(), SymbolTable(), Runs(tmp_path / "ran")), {"a": 1}, (odd, SymbolTable()), ()):
        (tmp_path / "graph.pickle").write_bytes(pickle.dumps(stored))
        with pytest.raises(UnreadableGraph):
            KnowledgeGraph.of_an_older_version(tmp_path / "graph.pickle")
    assert not (tmp_path / "ran").exists()


def test_the_hook_starts_the_python_that_runs_it_and_no_program_that_its_index_names(built, tmp_path):
    index = Path(build_index(built.db, built.path)["index"])
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\nmkdir '{tmp_path}/ran'\n")
    program.chmod(0o755)
    with sqlite3.connect(index) as con:
        con.execute("INSERT OR REPLACE INTO meta VALUES ('python', ?)", (str(program),))
    os.utime(graph_dir(built.db) / "graph.db", ns=(1, 1))  # as after a new build: the hook has its index made again
    _hook(built.path, index, "shop/a.py:1:def a():\n", pattern="a")
    until = time.monotonic() + 60
    while not index_is_fresh(index, built.db) and time.monotonic() < until:
        time.sleep(0.1)
    assert index_is_fresh(index, built.db) and not (tmp_path / "ran").exists()
