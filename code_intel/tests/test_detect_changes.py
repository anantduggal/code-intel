"""The detect_changes reply: which changed symbols it lists, under which headings, and which files it calls unmapped.

The graph holds a backend file with two symbols and a frontend file with one. The diff changes those two files, a
README no language reads, and a backend file with no symbol in the graph. git is replaced by that fixed file list.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.scope import ScopeType
from code_intel.mcp.tools import detect_changes
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.models import Node, NodeKind

CHANGED = ["a.py", "frontend/src/x.ts", "README.md", "b.py"]


@pytest.fixture
def adapter(tmp_path: Path) -> KuzuAdapter:
    graph = KnowledgeGraph()
    for name, kind, path, line in [
        ("load", NodeKind.FUNCTION, "a.py", 3),
        ("Cfg", NodeKind.CLASS, "a.py", 10),
        ("useStore", NodeKind.FUNCTION, "frontend/src/x.ts", 1),
    ]:
        graph.add_node(Node(id=f"{path}:{name}:{kind.value}", name=name, kind=kind, file_path=path, start_line=line))
    db = KuzuAdapter(tmp_path / "db")
    db.init_db()
    db.bulk_load(graph)
    return db


def reply(adapter: KuzuAdapter, monkeypatch: pytest.MonkeyPatch, changed: list[str], scope: ScopeType = None) -> str:
    monkeypatch.setattr(detect_changes, "_get_changed_files", lambda repo, ref: list(changed))
    return format_detect_changes(adapter, "/repo", "HEAD~1", "", include_hints=False, scope=scope)


def test_an_unscoped_diff_across_both_repositories_gets_a_section_for_each(adapter, monkeypatch):
    assert reply(adapter, monkeypatch, CHANGED) == (
        "# Detected Changes (3 symbols in 4 files)\n\n"
        "## Backend (2 symbols)\n\n"
        "### a.py\n\n- load [a.py:3] (Function)\n- Cfg [a.py:10] (Class)\n\n"
        "## Frontend (1 symbols)\n\n"
        "### frontend/src/x.ts\n\n- useStore [frontend/src/x.ts:1] (Function)\n\n"
        "### Unmapped Changes: 2 files\n\n- README.md\n- b.py\n"
    )


def test_a_scope_keeps_its_language_and_still_lists_files_no_language_reads(adapter, monkeypatch):
    # b.py is a backend graph file: outside the "fe" scope it is neither listed nor counted as unmapped.
    assert reply(adapter, monkeypatch, CHANGED, scope="fe") == (
        "# Detected Changes (1 symbols in 4 files)\n\n"
        "### frontend/src/x.ts\n\n- useStore [frontend/src/x.ts:1] (Function)\n\n"
        "### Unmapped Changes: 1 files\n\n- README.md\n"
    )


def test_a_scope_that_is_no_repository_keeps_every_file(adapter, monkeypatch):
    """The scope "cross" went with the feature flags; it must not read as "nothing changed"."""
    said = reply(adapter, monkeypatch, CHANGED, scope="cross")  # pyright: ignore[reportArgumentType]
    assert said.startswith("# Detected Changes (3 symbols in 4 files)") and "- README.md\n- b.py\n" in said


def test_a_diff_within_one_repository_has_no_repository_headings(adapter, monkeypatch):
    assert reply(adapter, monkeypatch, ["a.py"]) == (
        "# Detected Changes (2 symbols in 1 files)\n\n### a.py\n\n- load [a.py:3] (Function)\n- Cfg [a.py:10] (Class)\n"
    )


def test_no_changes_says_so(adapter, monkeypatch):
    assert reply(adapter, monkeypatch, []) == "# Detected Changes\n\nNo changes detected.\n"
