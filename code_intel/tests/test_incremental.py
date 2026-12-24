"""Tests for incremental pipeline building blocks (Phase 46).

Covers graph mutation methods, symbol table cleanup, git commit count helper,
and scoped resolver file filtering.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import GRAPH_FORMAT
from pipeline.fingerprint import ChangedFileSet
from pipeline.symbol_table import SymbolTable


@pytest.fixture(autouse=True)
def _no_files_to_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """These refreshes run in a folder without git; each test says what changed by replacing ``changed_sources``."""
    monkeypatch.setattr("code_intel.freshness.refresh.source_states", lambda *args: {})
    monkeypatch.setattr("code_intel.freshness.refresh.listed", lambda *args: "")


def _get(graph: KnowledgeGraph, node_id: str) -> Node:
    """``graph.get_node`` for a node the test knows exists."""
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_node(
    node_id: str,
    name: str = "test",
    kind: NodeKind = NodeKind.FUNCTION,
    file_path: str = "test.py",
    qualified_name: str | None = None,
    **kwargs,
) -> Node:
    """Factory for test nodes with sensible defaults."""
    return Node(id=node_id, name=name, kind=kind, file_path=file_path, qualified_name=qualified_name, **kwargs)


def _make_edge(
    source_id: str,
    target_id: str,
    edge_type: EdgeType = EdgeType.CALLS,
    confidence: float = 1.0,
) -> Edge:
    """Factory for test edges."""
    return Edge(source_id=source_id, target_id=target_id, type=edge_type, confidence=confidence)


# ---------------------------------------------------------------------------
# TestGraphMutation
# ---------------------------------------------------------------------------


class TestGraphMutation:
    """Test KnowledgeGraph.remove_nodes_for_files, remove_edges_for_sources, remove_edges_for_targets."""

    @pytest.fixture()
    def graph(self) -> KnowledgeGraph:
        """Build a graph with 3 File nodes (a.py, b.py, c.py) each with 1 Function child.

        Plus edges: a_func->b_func (CALLS), b_func->c_func (CALLS), a->b (IMPORTS).
        """
        g = KnowledgeGraph()
        # File nodes
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("b.py:b.py:File", name="b.py", kind=NodeKind.FILE, file_path="b.py"))
        g.add_node(_make_node("c.py:c.py:File", name="c.py", kind=NodeKind.FILE, file_path="c.py"))
        # Function nodes
        g.add_node(_make_node("a.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="a.py"))
        g.add_node(_make_node("b.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="b.py"))
        g.add_node(_make_node("c.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="c.py"))
        # Edges
        g.add_edge(_make_edge("a.py:func:Function", "b.py:func:Function", EdgeType.CALLS))
        g.add_edge(_make_edge("b.py:func:Function", "c.py:func:Function", EdgeType.CALLS))
        g.add_edge(_make_edge("a.py:a.py:File", "b.py:b.py:File", EdgeType.IMPORTS))
        return g

    def test_remove_nodes_for_files_returns_removed_ids(self, graph: KnowledgeGraph) -> None:
        """remove_nodes_for_files({'a.py'}) returns IDs of a.py File and Function nodes."""
        removed = graph.remove_nodes_for_files({"a.py"})
        assert set(removed) == {"a.py:a.py:File", "a.py:func:Function"}

    def test_remove_nodes_for_files_leaves_others(self, graph: KnowledgeGraph) -> None:
        """After removing a.py nodes, b.py and c.py nodes still present."""
        graph.remove_nodes_for_files({"a.py"})
        assert graph.node_count == 4  # 2 per remaining file
        assert graph.get_node("b.py:b.py:File") is not None
        assert graph.get_node("c.py:c.py:File") is not None

    def test_remove_nodes_for_files_empty_set(self, graph: KnowledgeGraph) -> None:
        """remove_nodes_for_files(set()) returns empty list, graph unchanged."""
        removed = graph.remove_nodes_for_files(set())
        assert removed == []
        assert graph.node_count == 6

    def test_remove_edges_for_sources(self, graph: KnowledgeGraph) -> None:
        """remove_edges_for_sources({'a.py:func:Function'}) removes edges where source is a_func."""
        count = graph.remove_edges_for_sources({"a.py:func:Function"})
        assert count == 1  # a_func->b_func removed
        # Remaining edges: b_func->c_func, a_file->b_file
        assert graph.edge_count == 2

    def test_remove_edges_for_targets(self, graph: KnowledgeGraph) -> None:
        """remove_edges_for_targets({'b.py:func:Function'}) removes edges where target is b_func."""
        count = graph.remove_edges_for_targets({"b.py:func:Function"})
        assert count == 1  # a_func->b_func removed
        # Remaining edges: b_func->c_func, a_file->b_file
        assert graph.edge_count == 2


# ---------------------------------------------------------------------------
# TestSymbolTableRemove
# ---------------------------------------------------------------------------


class TestSymbolTableRemove:
    """Test SymbolTable.remove_for_files."""

    def test_remove_for_files_removes_matching(self) -> None:
        """Add 3 symbols from 2 files, remove_for_files({'file1.py'}) removes file1 symbols."""
        st = SymbolTable()
        st.add(_make_node("n1", name="foo", file_path="file1.py", qualified_name="file1:foo"))
        st.add(_make_node("n2", name="bar", file_path="file1.py", qualified_name="file1:bar"))
        st.add(_make_node("n3", name="baz", file_path="file2.py", qualified_name="file2:baz"))

        st.remove_for_files({"file1.py"})

        assert st.get("file1:foo") is None
        assert st.get("file1:bar") is None
        assert st.get("file2:baz") is not None

    def test_remove_for_files_returns_count(self) -> None:
        """Returns number of symbols removed."""
        st = SymbolTable()
        st.add(_make_node("n1", name="foo", file_path="file1.py", qualified_name="file1:foo"))
        st.add(_make_node("n2", name="bar", file_path="file1.py", qualified_name="file1:bar"))
        st.add(_make_node("n3", name="baz", file_path="file2.py", qualified_name="file2:baz"))

        count = st.remove_for_files({"file1.py"})
        assert count == 2

    def test_remove_for_files_no_match(self) -> None:
        """remove_for_files({'nonexistent.py'}) returns 0, length unchanged."""
        st = SymbolTable()
        st.add(_make_node("n1", name="foo", file_path="file1.py", qualified_name="file1:foo"))

        count = st.remove_for_files({"nonexistent.py"})
        assert count == 0
        assert len(st) == 1


# ---------------------------------------------------------------------------
# TestGitCommitCount
# ---------------------------------------------------------------------------


class TestGitCommitCount:
    """Test _git_commit_count_between helper."""

    def test_returns_count_on_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Mock subprocess.run to return '42\\n', assert returns 42."""
        from unittest.mock import MagicMock

        mock_result = MagicMock()
        mock_result.stdout = "42\n"
        monkeypatch.setattr(
            "pipeline.fingerprint.subprocess.run",
            lambda *args, **kwargs: mock_result,
        )

        from pipeline.fingerprint import _git_commit_count_between

        result = _git_commit_count_between(Path("/tmp/repo"), "abc123", "def456")
        assert result == 42

    def test_returns_999_on_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Mock subprocess.run to raise CalledProcessError, assert returns 999."""
        def _raise(*args, **kwargs):
            raise subprocess.CalledProcessError(1, "git")

        monkeypatch.setattr("pipeline.fingerprint.subprocess.run", _raise)

        from pipeline.fingerprint import _git_commit_count_between

        result = _git_commit_count_between(Path("/tmp/repo"), "abc123", "def456")
        assert result == 999


# ---------------------------------------------------------------------------
# TestScopedResolvers
# ---------------------------------------------------------------------------


class TestScopedResolvers:
    """Test changed_files parameter on resolve_imports, trace_calls, resolve_ts_imports."""

    @pytest.fixture()
    def _resolver_graph(self, tmp_path: Path) -> tuple[KnowledgeGraph, SymbolTable, Path]:
        """Build a graph with 2 .py File nodes and import metadata for testing resolve_imports."""
        g = KnowledgeGraph()
        repo = tmp_path / "repo"
        repo.mkdir()

        # Create two Python files with import metadata
        for name in ("a.py", "b.py"):
            fpath = repo / name
            fpath.write_text(f"# {name}\nimport os\n")
            file_id = f"{name}:{name}:File"
            g.add_node(_make_node(
                file_id,
                name=name,
                kind=NodeKind.FILE,
                file_path=name,
                metadata={"py_imports": [{"module_path": "os", "names": [], "style": "import"}]},
            ))

        st = SymbolTable()
        return g, st, repo

    def test_resolve_imports_with_changed_files_skips_unchanged(self, _resolver_graph: tuple) -> None:
        """Only a.py processed when changed_files={'a.py'}, b.py skipped."""
        from pipeline.import_resolver import resolve_imports

        graph, st, repo = _resolver_graph
        resolve_imports(graph, st, repo, changed_files={"a.py"})

        # b.py should have no edges (skipped), a.py may have edges
        b_edges = [e for e in graph.iter_edges() if "b.py" in e.source_id]
        assert len(b_edges) == 0

    def test_resolve_imports_none_changed_files_processes_all(self, _resolver_graph: tuple) -> None:
        """changed_files=None processes all files (backward compat)."""
        from pipeline.import_resolver import resolve_imports

        graph, st, repo = _resolver_graph
        resolve_imports(graph, st, repo, changed_files=None)

        # Both a.py and b.py should be processed -- both import os (external)
        a_edges = [e for e in graph.iter_edges() if "a.py" in e.source_id]
        b_edges = [e for e in graph.iter_edges() if "b.py" in e.source_id]
        assert len(a_edges) > 0
        assert len(b_edges) > 0

    def test_trace_calls_with_changed_files_skips_unchanged(self, tmp_path: Path) -> None:
        """Only a.py calls traced when changed_files={'a.py'}."""
        from pipeline.call_tracer import trace_calls

        g = KnowledgeGraph()
        repo = tmp_path / "repo"
        repo.mkdir()

        # Create two Python files with function calls
        (repo / "a.py").write_text("def foo():\n    bar()\n\ndef bar():\n    pass\n")
        (repo / "b.py").write_text("def baz():\n    qux()\n\ndef qux():\n    pass\n")

        # Add File nodes
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("b.py:b.py:File", name="b.py", kind=NodeKind.FILE, file_path="b.py"))

        # Add Function nodes
        g.add_node(_make_node("a.py:foo:Function", name="foo", kind=NodeKind.FUNCTION, file_path="a.py"))
        g.add_node(_make_node("a.py:bar:Function", name="bar", kind=NodeKind.FUNCTION, file_path="a.py"))
        g.add_node(_make_node("b.py:baz:Function", name="baz", kind=NodeKind.FUNCTION, file_path="b.py"))
        g.add_node(_make_node("b.py:qux:Function", name="qux", kind=NodeKind.FUNCTION, file_path="b.py"))

        st = SymbolTable()
        trace_calls(g, st, repo, changed_files={"a.py"})

        # Only a.py calls should be traced
        call_edges = [e for e in g.iter_edges() if e.type == EdgeType.CALLS]
        for edge in call_edges:
            assert "a.py" in edge.source_id, f"Unexpected edge from b.py: {edge.source_id}"

    def test_resolve_ts_imports_with_empty_changed_files(self, tmp_path: Path) -> None:
        """changed_files=set() produces 0 new edges (all files skipped)."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        g = KnowledgeGraph()
        g.add_node(_make_node(
            "frontend/packages/app/src/foo.tsx:foo.tsx:File",
            name="foo.tsx",
            kind=NodeKind.FILE,
            file_path="frontend/packages/app/src/foo.tsx",
            metadata={"imports": [{"source": "./bar", "specifiers": []}]},
        ))

        frontend = tmp_path / "frontend"
        frontend.mkdir()
        (frontend / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n")

        st = SymbolTable()
        initial_edges = g.edge_count
        resolve_ts_imports(g, st, frontend, changed_files=set())

        assert g.edge_count == initial_edges  # No new edges


# ---------------------------------------------------------------------------
# TestIncrementalFallbacks
# ---------------------------------------------------------------------------


class TestIncrementalFallbacks:
    """refresh() hands the build to a full build, saying why, when it cannot or should not patch the graph."""

    def _make_minimal_graph(self) -> KnowledgeGraph:
        """Build a small graph with 10 FILE nodes for fallback ratio testing."""
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"file{i}.py:file{i}.py:File",
                name=f"file{i}.py",
                kind=NodeKind.FILE,
                file_path=f"file{i}.py",
            ))
        return g

    def test_without_a_manifest_it_falls_back(self, tmp_path: Path) -> None:
        """No manifest next to the database: nothing to start from."""
        from code_intel.freshness.refresh import Fallback, refresh

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert isinstance(result, Fallback)
        assert 'No manifest found' in result.reason

    def test_a_pickle_the_manifest_does_not_describe_falls_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The manifest records checksum 'abc123'; the pickle on disk has another."""
        import pickle

        from code_intel.freshness.refresh import Fallback, refresh

        # Create a manifest with a known checksum
        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 10,
            "edge_count": 5,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": "abc123",
        }
        import json

        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        # Create a pickle file with a DIFFERENT checksum
        graph = self._make_minimal_graph()
        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        with open(pickle_path, "wb") as f:
            pickle.dump((graph, st), f, protocol=5)

        # Mock _git_sha_exists to return True
        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert isinstance(result, Fallback)
        assert 'Pickle checksum mismatch' in result.reason

    def test_more_than_30_percent_of_files_changed_falls_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """More than 30% of the files changed: a full build costs about the same."""
        import json

        from code_intel.freshness.refresh import Fallback, refresh

        graph = self._make_minimal_graph()
        st = SymbolTable()

        # Serialize pickle and compute real checksum
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(graph, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 10,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        # Mock git operations
        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 5)

        # Mock compute_changed_files to return 5 changed files (50% of 10 -> >30%)
        from pipeline.fingerprint import ChangedFileSet

        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(
                modified=["file0.py", "file1.py", "file2.py", "file3.py", "file4.py"],
            ),
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert isinstance(result, Fallback)
        assert 'files changed (' in result.reason

    def test_more_than_100_commits_behind_falls_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """More than 100 commits behind the stored graph."""
        import json

        from code_intel.freshness.refresh import Fallback, refresh

        graph = self._make_minimal_graph()
        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(graph, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 10,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 200)

        from pipeline.fingerprint import ChangedFileSet

        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(modified=["file0.py"]),
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert isinstance(result, Fallback)
        assert 'commits behind (>100)' in result.reason

    def test_more_than_500_files_to_re_resolve_falls_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Changed plus cascade files over 500."""
        import json

        from code_intel.freshness.refresh import Fallback, refresh

        graph = self._make_minimal_graph()
        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(graph, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 10,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 5)

        from pipeline.fingerprint import ChangedFileSet

        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(modified=["file0.py"]),
        )

        # 501 files import a removed symbol
        monkeypatch.setattr(
            "code_intel.freshness.refresh.cascade_files",
            lambda *args, **kwargs: {f"cascade{i}.py" for i in range(501)},
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert isinstance(result, Fallback)
        assert 'Cascade set too large (' in result.reason


# ---------------------------------------------------------------------------
# TestCascadeSet
# ---------------------------------------------------------------------------


class TestCascadeSet:
    """cascade_files: one level of importers and callers of removed symbols (D-03)."""

    def test_finds_importers_of_removed_symbols(self) -> None:
        """If b.py:func was removed and a.py imports it, cascade includes a.py."""
        from code_intel.freshness.refresh import cascade_files

        g = KnowledgeGraph()
        # a.py still in graph, b.py's func removed
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("a.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="a.py"))
        # Edge: a.py:func imports b.py:func (which is removed)
        g.add_edge(_make_edge("a.py:func:Function", "b.py:func:Function", EdgeType.IMPORTS))

        result = cascade_files(g, {"b.py:func:Function", "b.py:b.py:File"})
        assert "a.py" in result

    def test_empty_when_no_importers(self) -> None:
        """No edges referencing removed symbols -> empty cascade."""
        from code_intel.freshness.refresh import cascade_files

        g = KnowledgeGraph()
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_edge(_make_edge("a.py:func:Function", "c.py:func:Function", EdgeType.CALLS))

        result = cascade_files(g, {"b.py:func:Function"})
        assert result == set()

    def test_ignores_file_nodes_in_removed(self) -> None:
        """File node IDs (ending in :File) should not trigger cascade."""
        from code_intel.freshness.refresh import cascade_files

        g = KnowledgeGraph()
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        # Edge targets a File node that was removed -- should not cascade
        g.add_edge(_make_edge("a.py:a.py:File", "b.py:b.py:File", EdgeType.IMPORTS))

        # Only File nodes in removed set
        result = cascade_files(g, {"b.py:b.py:File"})
        assert result == set()


# ---------------------------------------------------------------------------
# TestManifestWrite
# ---------------------------------------------------------------------------


class TestManifestWrite:
    """Test that manifest is saved with pickle_checksum on success."""

    def test_manifest_saved_with_pickle_checksum(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Successful incremental build saves manifest with non-None pickle_checksum."""
        import json

        from code_intel.freshness.refresh import refresh

        # Build a small graph
        g = KnowledgeGraph()
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("a.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="a.py"))
        st = SymbolTable()
        st.add(_make_node("n1", name="func", file_path="a.py", qualified_name="a:func"))

        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(g, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 2,
            "edge_count": 0,
            "symbol_names": ["a:func"],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        # Create an existing text_representations.json
        (tmp_path / "text_representations.json").write_text(json.dumps({}))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

        from pipeline.fingerprint import ChangedFileSet

        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(),  # No changes
        )

        # Mock walk_repo, parse_repo, etc. for the success path
        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", lambda *args, **kwargs: KnowledgeGraph())
        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", lambda g, rp, **kw: (g, SymbolTable()))
        monkeypatch.setattr("code_intel.freshness.refresh.resolve_imports", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.trace_calls", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_entry_points", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.analyze_heritage", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.analyze_types", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_coupling", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_communities", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_processes", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_dead_code", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.generate_text_representations", lambda *args: {})
        monkeypatch.setattr("code_intel.freshness.refresh.build_bm25_index", lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})())
        monkeypatch.setattr("search.embeddings.build_embedding_index", lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})())

        # Mock GraphStore
        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)

        # Mock create_manifest to avoid git calls in tmp_path
        from pipeline.fingerprint import BuildManifest

        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: BuildManifest(
                be_commit_sha="bbb222",
                fe_commit_sha="",
                build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0),
                edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert result is None

        # Verify manifest was saved with pickle_checksum
        saved_manifest = json.loads((tmp_path / "manifest.json").read_text())
        assert saved_manifest["pickle_checksum"] is not None
        assert len(saved_manifest["pickle_checksum"]) == 64  # SHA-256 hex digest


# ---------------------------------------------------------------------------
# TestCouplingStage
# ---------------------------------------------------------------------------


class TestCouplingStage:
    """Test: detect_coupling only runs when files changed (gated on total_changed > 0)."""

    @pytest.mark.parametrize(("head", "expect_coupling"), [("aaa111", False), ("bbb222", True)])
    def test_detect_coupling_runs_only_when_head_moved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, expect_coupling: bool
    ) -> None:
        """With zero source files changed, coupling is skipped only if HEAD is unchanged.

        A new commit that touches no source file still slides the co-change window, so
        coupling is recomputed whenever HEAD moved (Bug 1 skip kept for true no-ops).
        """
        import json

        from code_intel.freshness.refresh import refresh

        g = KnowledgeGraph()
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        st = SymbolTable()

        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(g, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": 1,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))
        (tmp_path / "text_representations.json").write_text(json.dumps({}))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: head)
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 0 if head == "aaa111" else 1)

        from pipeline.fingerprint import ChangedFileSet

        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(),
        )

        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", lambda *args, **kwargs: KnowledgeGraph())
        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", lambda g, rp, **kw: (g, SymbolTable()))
        monkeypatch.setattr("code_intel.freshness.refresh.resolve_imports", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.trace_calls", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_entry_points", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.analyze_heritage", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.analyze_types", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_communities", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_processes", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.detect_dead_code", lambda *args, **kwargs: args[0])
        monkeypatch.setattr("code_intel.freshness.refresh.generate_text_representations", lambda *args: {})
        monkeypatch.setattr("code_intel.freshness.refresh.build_bm25_index", lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})())
        monkeypatch.setattr("search.embeddings.build_embedding_index", lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})())

        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)

        # Mock create_manifest to avoid git calls in tmp_path
        from pipeline.fingerprint import BuildManifest as _BM

        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: _BM(
                be_commit_sha="bbb222",
                fe_commit_sha="",
                build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0),
                edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        coupling_called = {"called": False}

        def mock_detect_coupling(*args, **kwargs):
            coupling_called["called"] = True
            return args[0]

        monkeypatch.setattr("code_intel.freshness.refresh.detect_coupling", mock_detect_coupling)

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=None,
            log=lambda msg: None,
        )
        assert result is None
        assert coupling_called["called"] is expect_coupling


# ---------------------------------------------------------------------------
# Shared fixture for integration tests (Task 2)
# ---------------------------------------------------------------------------


def _setup_incremental_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    be_changes: ChangedFileSet | None = None,
    fe_changes: ChangedFileSet | None = None,
    graph: KnowledgeGraph | None = None,
) -> dict[str, dict[str, bool]]:
    """Set up a complete mocked environment for refresh() integration tests.

    Returns a tracker dict: {"stage_name": {"called": bool}} so tests can assert
    which stages were and were not called.
    """
    import json

    from pipeline.fingerprint import BuildManifest, ChangedFileSet

    if be_changes is None:
        be_changes = ChangedFileSet()
    if fe_changes is None:
        fe_changes = ChangedFileSet()

    if graph is None:
        graph = KnowledgeGraph()
        graph.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))

    st = SymbolTable()
    pickle_path = tmp_path / "graph.pickle"
    checksum = KnowledgeGraph.serialize(graph, st, pickle_path)

    manifest_data = {
        "be_commit_sha": "aaa111",
        "fe_commit_sha": "ccc333",
        "build_timestamp": "2026-01-01T00:00:00Z",
        "graph_format": GRAPH_FORMAT,
        "languages_off": [],
        "node_count": graph.node_count,
        "edge_count": graph.edge_count,
        "symbol_names": [],
        "read_files": {},
        "pickle_checksum": checksum,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))
    (tmp_path / "text_representations.json").write_text(json.dumps({}))

    monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
    monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
    monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

    changed = ChangedFileSet(
        added=be_changes.added + fe_changes.added,
        modified=be_changes.modified + fe_changes.modified,
        removed=be_changes.removed + fe_changes.removed,
    )
    monkeypatch.setattr("code_intel.freshness.refresh.changed_sources", lambda *args: changed)

    # Track which stages are called
    tracker: dict[str, dict[str, bool]] = {}
    for stage in [
        "walk_repo", "parse_repo", "walk_ts_repo", "parse_ts_repo",
        "resolve_imports", "trace_calls", "resolve_ts_imports",
        "match_api_calls",
        "detect_entry_points", "analyze_heritage", "analyze_types",
        "detect_coupling", "detect_communities", "detect_processes", "detect_dead_code",
    ]:
        tracker[stage] = {"called": False}

    def make_tracker(name: str):
        def _mock(*args, **kwargs):
            tracker[name]["called"] = True
            if name in ("parse_repo", "parse_ts_repo"):
                return (args[0], SymbolTable())
            if name in ("walk_repo", "walk_ts_repo"):
                return KnowledgeGraph()  # Return empty graph, not the Path argument
            return args[0] if args else KnowledgeGraph()
        return _mock

    for stage_name in tracker:
        monkeypatch.setattr(f"code_intel.freshness.refresh.{stage_name}", make_tracker(stage_name))

    monkeypatch.setattr("code_intel.freshness.refresh.generate_text_representations", lambda *args: {})
    monkeypatch.setattr(
        "code_intel.freshness.refresh.build_bm25_index",
        lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})(),
    )
    monkeypatch.setattr(
        "search.embeddings.build_embedding_index",
        lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})(),
    )

    mock_adapter = type("MockAdapter", (), {
        "is_readable": lambda self: True,
        "init_db": lambda self: None,
        "bulk_load": lambda self, graph: None,
        "apply_delta": lambda self, graph, delta=None: None,
        "close": lambda self: None,
    })()
    monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)
    monkeypatch.setattr(
        "code_intel.freshness.refresh.create_manifest",
        lambda **kwargs: BuildManifest(
            be_commit_sha="bbb222",
            fe_commit_sha="ccc333",
            build_timestamp="2026-01-01T00:00:00Z",
            node_count=kwargs.get("graph_node_count", 0),
            edge_count=kwargs.get("graph_edge_count", 0),
        ),
    )

    return tracker


# ---------------------------------------------------------------------------
# TestCrossRepoStageSkip
# ---------------------------------------------------------------------------


class TestCrossRepoStageSkip:
    """Test INCR-10: BE-only skips TS stages, FE-only skips Py stages."""

    def test_be_only_change_skips_ts_stages(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """BE changes only: parse_ts_repo NOT called, parse_repo IS called."""
        from code_intel.freshness.refresh import refresh

        # Create a graph with many BE files (to stay below 30% threshold)
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"file{i}.py:file{i}.py:File", name=f"file{i}.py", kind=NodeKind.FILE, file_path=f"file{i}.py"
            ))
        g.add_node(_make_node("a.py:func:Function", name="func", kind=NodeKind.FUNCTION, file_path="a.py"))

        tracker = _setup_incremental_env(
            tmp_path, monkeypatch,
            be_changes=ChangedFileSet(modified=["file0.py"]),
            fe_changes=ChangedFileSet(),  # No FE changes
            graph=g,
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=tmp_path / "frontend",
            log=lambda msg: None,
        )
        assert result is None
        assert tracker["parse_repo"]["called"] is True
        assert tracker["resolve_imports"]["called"] is True
        assert tracker["trace_calls"]["called"] is True
        # TS stages should NOT be called
        assert tracker["parse_ts_repo"]["called"] is False
        assert tracker["resolve_ts_imports"]["called"] is False

    def test_fe_only_change_skips_py_stages(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """FE changes only: parse_repo NOT called, parse_ts_repo IS called."""
        from code_intel.freshness.refresh import refresh

        # Create a graph with many FE files (to stay below 30% threshold)
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"frontend/packages/app/src/f{i}.tsx:f{i}.tsx:File",
                name=f"f{i}.tsx",
                kind=NodeKind.FILE,
                file_path=f"frontend/packages/app/src/f{i}.tsx",
            ))

        # Create a frontend directory for the root check
        frontend_dir = tmp_path / "frontend"
        frontend_dir.mkdir()

        tracker = _setup_incremental_env(
            tmp_path, monkeypatch,
            be_changes=ChangedFileSet(),  # No BE changes
            fe_changes=ChangedFileSet(modified=["frontend/packages/app/src/f0.tsx"]),
            graph=g,
        )

        result = refresh(
            repo_path=tmp_path,
            db_path=tmp_path / "graph.db",
            frontend_root=frontend_dir,
            log=lambda msg: None,
        )
        assert result is None
        # Py stages should NOT be called
        assert tracker["parse_repo"]["called"] is False
        assert tracker["resolve_imports"]["called"] is False
        assert tracker["trace_calls"]["called"] is False
        # TS stages should be called
        assert tracker["parse_ts_repo"]["called"] is True
        assert tracker["resolve_ts_imports"]["called"] is True


# ---------------------------------------------------------------------------
# TestSmartSkip
# ---------------------------------------------------------------------------


class TestGlobalStagesRecomputed:
    """Layer 2 (communities, processes, dead code) is recomputed whenever files changed.

    Replaces TestSmartSkip (D-18). Its threshold (edge delta <= 100 skips Layer 2) left
    memberships, processes and dead-code marks stale until the next full build; the
    incremental == full differential test showed it as the layer2_membership_lost class.
    """

    @pytest.mark.parametrize(
        ("be_changes", "expect"),
        [(ChangedFileSet(modified=["a.py"]), True), (ChangedFileSet(), False)],
        ids=["files-changed", "nothing-changed"],
    )
    def test_global_stages_run_iff_files_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, be_changes: ChangedFileSet, expect: bool
    ) -> None:
        from code_intel.freshness.refresh import refresh

        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(f"f{i}.py:f{i}.py:File", name=f"f{i}.py", kind=NodeKind.FILE, file_path=f"f{i}.py"))
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))

        tracker = _setup_incremental_env(tmp_path, monkeypatch, be_changes=be_changes, graph=g)

        result = refresh(
            repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None,
        )
        assert result is None
        assert tracker["detect_communities"]["called"] is expect
        assert tracker["detect_processes"]["called"] is expect
        assert tracker["detect_dead_code"]["called"] is expect

    def test_clear_layer2_removes_derived_state(self) -> None:
        g = KnowledgeGraph()
        g.add_node(_make_node("a.py:f:Function", name="f", kind=NodeKind.FUNCTION, file_path="a.py"))
        _get(g, "a.py:f:Function").metadata = {"dead_status": "dead", "alive_reason": "x", "is_pydantic": False}
        g.add_node(_make_node("community:0:Community", name="cart", kind=NodeKind.COMMUNITY, file_path=""))
        g.add_node(_make_node("process:p:Process", name="p", kind=NodeKind.PROCESS, file_path=""))
        g.add_edge(Edge("a.py:f:Function", "community:0:Community", EdgeType.MEMBER_OF))
        g.add_edge(Edge("a.py:f:Function", "process:p:Process", EdgeType.STEP_IN_PROCESS))
        assert g.clear_layer2() == (2, 2)
        assert g.node_count == 1 and g.edge_count == 0
        assert _get(g, "a.py:f:Function").metadata == {"is_pydantic": False}

    def test_clear_layer2_keeps_the_language_facts_needed_to_recompute_dead_code(self) -> None:
        graph = KnowledgeGraph()
        facts = {"dead_code_root": "alive_entry: main", "dead_code_refs": ["main.rs:cart:Function"]}
        entry = _make_node("main.rs:main:Function", file_path="main.rs", metadata={**facts, "alive_reason": "old"})
        skipped = _make_node("Cart.java:Cart:Class", kind=NodeKind.CLASS, file_path="Cart.java",
                             metadata={"dead_code_roots": False, "dead_status": "dead"})
        graph.add_node(entry)
        graph.add_node(skipped)
        graph.clear_layer2()
        assert entry.metadata == facts
        assert skipped.metadata == {"dead_code_roots": False}

    def test_clear_layer2_restores_none_where_layer2_created_the_metadata(self) -> None:
        """A Folder gets metadata only from the dead-code rollup; once cleared it is stored as a full build stores it."""
        g = KnowledgeGraph()
        g.add_node(_make_node("shop:shop:Folder", name="shop", kind=NodeKind.FOLDER, file_path="shop"))
        _get(g, "shop:shop:Folder").metadata = {"dead_status": "dead", "dead_reason": "all files dead"}
        g.clear_layer2()
        assert _get(g, "shop:shop:Folder").metadata is None


# ---------------------------------------------------------------------------
# TestIncrementalCorrectness
# ---------------------------------------------------------------------------


class TestIncrementalCorrectness:
    """Test INCR-09: incremental build produces identical graph to full rebuild.

    Uses controlled fixtures with a small graph. Simulates modifying a file
    and verifying the incremental path produces the same node set.
    """

    def test_incremental_matches_full_rebuild(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Incremental build on controlled fixture produces same node IDs as full rebuild."""
        import json

        from code_intel.freshness.refresh import refresh

        # Build an original graph: 10 files with functions + edges
        # Need >=10 FILE nodes so 1 changed file = 10% < 30% threshold
        original = KnowledgeGraph()
        files = [f"f{i}.py" for i in range(10)]
        for fname in files:
            original.add_node(_make_node(f"{fname}:{fname}:File", name=fname, kind=NodeKind.FILE, file_path=fname))
            original.add_node(
                _make_node(f"{fname}:func:Function", name="func", kind=NodeKind.FUNCTION, file_path=fname)
            )
        # Edges between consecutive files
        for i in range(len(files) - 1):
            original.add_edge(_make_edge(f"{files[i]}:func:Function", f"{files[i+1]}:func:Function", EdgeType.CALLS))

        # Serialize original as pickle
        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(original, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": original.node_count,
            "edge_count": original.edge_count,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))
        (tmp_path / "text_representations.json").write_text(json.dumps({}))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

        from pipeline.fingerprint import BuildManifest, ChangedFileSet

        # Modify f1.py (1 of 10 files = 10% < 30% threshold)
        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(modified=["f1.py"]),
        )

        # Mock walk_repo to return fresh File nodes
        def mock_walk_repo(*args, **kwargs):
            g = KnowledgeGraph()
            for i in range(10):
                fname = f"f{i}.py"
                g.add_node(
                    _make_node(f"{fname}:{fname}:File", name=fname, kind=NodeKind.FILE, file_path=fname)
                )
            return g

        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", mock_walk_repo)

        # Mock parse_repo to re-add Function nodes for the changed file
        def mock_parse_repo(graph, repo_path, **kwargs):
            changed = kwargs.get("changed_files", set())
            new_st = SymbolTable()
            for fname in changed:
                node = _make_node(f"{fname}:func:Function", name="func", kind=NodeKind.FUNCTION, file_path=fname)
                graph.add_node(node)
                new_st.add(Node(id=node.id, name=node.name, kind=node.kind, file_path=node.file_path,
                                qualified_name=f"{fname}:func"))
            return (graph, new_st)

        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", mock_parse_repo)

        # Mock other stages to pass through
        for stage in [
            "resolve_imports", "trace_calls", "detect_entry_points",
            "analyze_heritage", "analyze_types", "detect_coupling",
            "detect_communities", "detect_processes", "detect_dead_code",
        ]:
            monkeypatch.setattr(f"code_intel.freshness.refresh.{stage}", lambda *args, **kwargs: args[0])

        monkeypatch.setattr("code_intel.freshness.refresh.generate_text_representations", lambda *args: {})
        monkeypatch.setattr(
            "code_intel.freshness.refresh.build_bm25_index",
            lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})(),
        )
        monkeypatch.setattr(
            "search.embeddings.build_embedding_index",
            lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})(),
        )
        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)
        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: BuildManifest(
                be_commit_sha="bbb222", fe_commit_sha="", build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0), edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        result = refresh(
            repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None,
        )
        assert result is None

        # Verify the resulting graph via the new pickle
        new_graph, _ = KnowledgeGraph.deserialize(tmp_path / "graph.pickle")

        # Expected: 20 nodes (10 files + 10 functions), same as original
        assert new_graph.node_count == 20
        expected_ids: set[str] = set()
        for i in range(10):
            fname = f"f{i}.py"
            expected_ids.add(f"{fname}:{fname}:File")
            expected_ids.add(f"{fname}:func:Function")
        assert new_graph.node_ids() == expected_ids


# ---------------------------------------------------------------------------
# TestIncrementalTextRepresentations
# ---------------------------------------------------------------------------


class TestIncrementalTextRepresentations:
    """Test D-06: text_representations.json updated incrementally."""

    def test_removed_nodes_deleted_from_text_repr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Removed nodes have their entries deleted from text_representations.json."""
        import json

        from code_intel.freshness.refresh import refresh

        # Build a graph with many files (to stay below 30% threshold when removing 1)
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"f{i}.py:f{i}.py:File", name=f"f{i}.py", kind=NodeKind.FILE, file_path=f"f{i}.py"
            ))
        # Also add a.py and b.py with function nodes for the text_repr test
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("a.py:func:Function", name="func_a", kind=NodeKind.FUNCTION, file_path="a.py"))
        g.add_node(_make_node("b.py:b.py:File", name="b.py", kind=NodeKind.FILE, file_path="b.py"))
        g.add_node(_make_node("b.py:func:Function", name="func_b", kind=NodeKind.FUNCTION, file_path="b.py"))

        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(g, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": g.node_count,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        # Pre-existing text_representations with entries for all nodes
        existing_text_reprs = {
            "a.py:a.py:File": "file a.py",
            "a.py:func:Function": "function func_a in a.py",
            "b.py:b.py:File": "file b.py",
            "b.py:func:Function": "function func_b in b.py",
        }
        (tmp_path / "text_representations.json").write_text(json.dumps(existing_text_reprs))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

        from pipeline.fingerprint import BuildManifest, ChangedFileSet

        # Simulate b.py being removed
        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(removed=["b.py"]),
        )

        # Mock stages to pass through; the walk sees the tree after b.py was removed
        def mock_walk(*args, **kwargs):
            walked = KnowledgeGraph()
            for path in [f"f{i}.py" for i in range(10)] + ["a.py"]:
                walked.add_node(_make_node(f"{path}:{path}:File", name=path, kind=NodeKind.FILE, file_path=path))
            return walked

        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", mock_walk)
        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", lambda g, rp, **kw: (g, SymbolTable()))
        for stage in [
            "resolve_imports", "trace_calls", "detect_entry_points",
            "analyze_heritage", "analyze_types", "detect_coupling",
            "detect_communities", "detect_processes", "detect_dead_code",
        ]:
            monkeypatch.setattr(f"code_intel.freshness.refresh.{stage}", lambda *args, **kwargs: args[0])

        monkeypatch.setattr(
            "code_intel.freshness.refresh.generate_text_representations",
            lambda graph: {n.id: f"file {n.name}" for n in graph.iter_nodes() if n.kind == NodeKind.FILE},
        )
        monkeypatch.setattr(
            "code_intel.freshness.refresh.build_bm25_index",
            lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})(),
        )
        monkeypatch.setattr(
            "search.embeddings.build_embedding_index",
            lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})(),
        )
        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)
        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: BuildManifest(
                be_commit_sha="bbb222", fe_commit_sha="", build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0), edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        result = refresh(
            repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None,
        )
        assert result is None

        # Verify: b.py entries removed, a.py entries preserved
        updated = json.loads((tmp_path / "text_representations.json").read_text())
        assert "b.py:b.py:File" not in updated
        assert "b.py:func:Function" not in updated
        assert "a.py:a.py:File" in updated
        assert updated["a.py:a.py:File"] == "file a.py"

    def test_new_nodes_added_to_text_repr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """New nodes in changed files get text_repr entries added."""
        import json

        from code_intel.freshness.refresh import refresh

        # Original graph has 10 files (so 1 added file = 10% < 30% threshold)
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"f{i}.py:f{i}.py:File", name=f"f{i}.py", kind=NodeKind.FILE, file_path=f"f{i}.py"
            ))
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))

        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(g, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": g.node_count,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        existing_text_reprs = {"a.py:a.py:File": "file a.py"}
        (tmp_path / "text_representations.json").write_text(json.dumps(existing_text_reprs))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

        from pipeline.fingerprint import BuildManifest, ChangedFileSet

        # Simulate d.py being added
        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(added=["d.py"]),
        )

        # walk_repo returns d.py File node
        def mock_walk(*args, **kwargs):
            walked = KnowledgeGraph()
            walked.add_node(_make_node("d.py:d.py:File", name="d.py", kind=NodeKind.FILE, file_path="d.py"))
            return walked

        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", mock_walk)

        def mock_parse(graph, rp, **kw):
            # Add a Function node for d.py
            node = _make_node("d.py:new_func:Function", name="new_func", kind=NodeKind.FUNCTION, file_path="d.py")
            graph.add_node(node)
            return (graph, SymbolTable())

        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", mock_parse)

        for stage in [
            "resolve_imports", "trace_calls", "detect_entry_points",
            "analyze_heritage", "analyze_types", "detect_coupling",
            "detect_communities", "detect_processes", "detect_dead_code",
        ]:
            monkeypatch.setattr(f"code_intel.freshness.refresh.{stage}", lambda *args, **kwargs: args[0])

        # generate_text_representations returns entries for d.py nodes
        monkeypatch.setattr(
            "code_intel.freshness.refresh.generate_text_representations",
            lambda *args: {
                "a.py:a.py:File": "file a.py",
                "d.py:d.py:File": "file d.py",
                "d.py:new_func:Function": "function new_func in d.py",
            },
        )
        monkeypatch.setattr(
            "code_intel.freshness.refresh.build_bm25_index",
            lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})(),
        )
        monkeypatch.setattr(
            "search.embeddings.build_embedding_index",
            lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})(),
        )
        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)
        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: BuildManifest(
                be_commit_sha="bbb222", fe_commit_sha="", build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0), edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        result = refresh(
            repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None,
        )
        assert result is None

        # Verify: a.py preserved, d.py entries added
        updated = json.loads((tmp_path / "text_representations.json").read_text())
        assert "a.py:a.py:File" in updated
        assert "d.py:d.py:File" in updated
        assert "d.py:new_func:Function" in updated

    def test_text_repr_is_regenerated_from_final_graph(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The sidecar is exactly the text generated from the final graph, as in a full build.

        Old text for unchanged nodes is not kept: an unchanged file's node can still change
        (cascade files, re-detected communities), and keeping old entries served ghosts.
        """
        import json

        from code_intel.freshness.refresh import refresh

        # 10 filler files + a.py + b.py = 12 FILE nodes; 1 modified = 8% < 30%
        g = KnowledgeGraph()
        for i in range(10):
            g.add_node(_make_node(
                f"f{i}.py:f{i}.py:File", name=f"f{i}.py", kind=NodeKind.FILE, file_path=f"f{i}.py"
            ))
        g.add_node(_make_node("a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
        g.add_node(_make_node("b.py:b.py:File", name="b.py", kind=NodeKind.FILE, file_path="b.py"))

        st = SymbolTable()
        pickle_path = tmp_path / "graph.pickle"
        checksum = KnowledgeGraph.serialize(g, st, pickle_path)

        manifest_data = {
            "be_commit_sha": "aaa111",
            "fe_commit_sha": "",
            "build_timestamp": "2026-01-01T00:00:00Z",
            "graph_format": GRAPH_FORMAT,
            "languages_off": [],
            "node_count": g.node_count,
            "edge_count": 0,
            "symbol_names": [],
            "read_files": {},
            "pickle_checksum": checksum,
        }
        (tmp_path / "manifest.json").write_text(json.dumps(manifest_data))

        # Old text for a.py from a previous build: must be replaced, not kept
        existing_text_reprs = {
            "a.py:a.py:File": "OLD a.py text from a previous build",
            "b.py:b.py:File": "file b.py",
        }
        (tmp_path / "text_representations.json").write_text(json.dumps(existing_text_reprs))

        monkeypatch.setattr("code_intel.freshness.refresh._git_sha_exists", lambda *args, **kwargs: True)
        monkeypatch.setattr("code_intel.freshness.refresh._git_rev_parse", lambda *args: "bbb222")
        monkeypatch.setattr("code_intel.freshness.refresh._git_commit_count_between", lambda *args: 1)

        from pipeline.fingerprint import BuildManifest, ChangedFileSet

        # Only b.py changed
        monkeypatch.setattr(
            "code_intel.freshness.refresh.changed_sources",
            lambda *args, **kwargs: ChangedFileSet(modified=["b.py"]),
        )

        def mock_walk(*args, **kwargs):
            walked = KnowledgeGraph()
            walked.add_node(_make_node("b.py:b.py:File", name="b.py", kind=NodeKind.FILE, file_path="b.py"))
            return walked

        monkeypatch.setattr("code_intel.freshness.refresh.walk_repo", mock_walk)
        monkeypatch.setattr("code_intel.freshness.refresh.parse_repo", lambda g, rp, **kw: (g, SymbolTable()))

        for stage in [
            "resolve_imports", "trace_calls", "detect_entry_points",
            "analyze_heritage", "analyze_types", "detect_coupling",
            "detect_communities", "detect_processes", "detect_dead_code",
        ]:
            monkeypatch.setattr(f"code_intel.freshness.refresh.{stage}", lambda *args, **kwargs: args[0])

        # generate_text_representations returns regenerated texts
        monkeypatch.setattr(
            "code_intel.freshness.refresh.generate_text_representations",
            lambda *args: {
                "a.py:a.py:File": "REGENERATED a.py text",
                "b.py:b.py:File": "REGENERATED b.py text",
            },
        )
        monkeypatch.setattr(
            "code_intel.freshness.refresh.build_bm25_index",
            lambda *args, **kwargs: type("BM25", (), {"save": lambda self, p: None})(),
        )
        monkeypatch.setattr(
            "search.embeddings.build_embedding_index",
            lambda *args, **kwargs: type("Emb", (), {"save": lambda self, p: None})(),
        )
        mock_adapter = type("MockAdapter", (), {
            "is_readable": lambda self: True,
            "init_db": lambda self: None,
            "bulk_load": lambda self, graph: None,
            "apply_delta": lambda self, graph, delta=None: None,
            "close": lambda self: None,
        })()
        monkeypatch.setattr("code_intel.db.GraphStore", lambda path: mock_adapter)
        monkeypatch.setattr(
            "code_intel.freshness.refresh.create_manifest",
            lambda **kwargs: BuildManifest(
                be_commit_sha="bbb222", fe_commit_sha="", build_timestamp="2026-01-01T00:00:00Z",
                node_count=kwargs.get("graph_node_count", 0), edge_count=kwargs.get("graph_edge_count", 0),
            ),
        )

        result = refresh(
            repo_path=tmp_path, db_path=tmp_path / "graph.db", frontend_root=None, log=lambda msg: None,
        )
        assert result is None

        # Verify: the sidecar is exactly the regenerated text (a.py's old text is gone)
        updated = json.loads((tmp_path / "text_representations.json").read_text())
        assert updated == {"a.py:a.py:File": "REGENERATED a.py text", "b.py:b.py:File": "REGENERATED b.py text"}
