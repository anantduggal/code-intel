"""What a one-shot review holds while the reader asks questions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review import checks, flows
from code_intel.review.checks import Index
from code_intel.review.snapshot import Snapshot, SnapshotBuilder


def test_refresh_records_end_with_the_last_seed(git_repo, tmp_path, monkeypatch):
    repo = git_repo("rates")
    repo.write("go.mod", "module rates\n\ngo 1.22\n")
    repo.write("rates.go", "package rates\nfunc Rate() int { return 1 }\n")
    base = repo.commit("first")
    repo.write("rates.go", "package rates\nfunc Rate() int { return 2 }\n")
    head = repo.commit("second")
    cache = tmp_path / "cache"
    release = Mock()
    monkeypatch.setattr(flows, "_release_pages", release)
    with flows.graphs(repo.path, base, head, cache) as (report, _):
        for ix in (report.context.bix, report.context.hix):
            assert not ix.snap.graph.kept
            assert ix._by_name is ix._by_qual is ix._other_out is None
            assert ix.by_name["Rate"]
        release.assert_called_once_with()
    logs = []
    with SnapshotBuilder(repo.path, cache_dir=cache, log=logs.append) as builder:
        for sha in (base, head):
            assert builder.at(sha).graph.kept
    assert sum("cache hit" in line for line in logs) == 2


@pytest.mark.parametrize("table", ["by_name", "by_qual", "other_out"])
def test_two_readers_build_one_complete_table(tmp_path, monkeypatch, table):
    graph = KnowledgeGraph()
    a, b = "a.py:run:Function", "b.py:run:Function"
    for key in (a, b):
        graph.add_node(Node(key, "run", NodeKind.FUNCTION, key.split(":")[0]))
    for line, target in enumerate((b, a, b), 1):
        graph.add_edge(Edge(a, target, EdgeType.REFERENCES, metadata={"call_line": line}))
    ix = Index.of(Snapshot("head", "head", tmp_path, graph), defer=True)
    assert getattr(ix, "_" + table) is None
    builds = Mock(wraps=checks.defaultdict)
    monkeypatch.setattr(checks, "defaultdict", builds)
    # Both readers must have seen the missing table before either enters the critical section.
    ready = Barrier(2, timeout=5)
    lock = ix._group_lock

    class Gate:
        def __enter__(self):
            ready.wait()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    monkeypatch.setattr(ix, "_group_lock", Gate())
    with ThreadPoolExecutor(2) as pool:
        left, right = [pool.submit(getattr, ix, table) for _ in range(2)]
        rows = left.result()
        assert rows is right.result()
    builds.assert_called_once_with(list)
    if table == "other_out":
        assert [edge.metadata["call_line"] for edge in rows[a]] == [1, 2, 3]
        assert not ix._pending
    else:
        key = "run" if table == "by_name" else ("run", str(NodeKind.FUNCTION))
        assert [node.id for node in rows[key]] == [a, b]


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_allocator_release(monkeypatch, platform):
    libc = Mock()
    load = Mock(return_value=libc)
    monkeypatch.setattr(flows.ctypes, "CDLL", load)
    monkeypatch.setattr(flows.sys, "platform", platform)
    flows._release_pages()
    if platform == "linux":
        libc.malloc_trim.assert_called_once_with(0)
    elif platform == "darwin":
        libc.malloc_zone_pressure_relief.assert_called_once_with(None, 0)
    else:
        load.assert_not_called()
    load.return_value = object()
    flows._release_pages()
