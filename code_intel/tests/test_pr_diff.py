"""What a PR review reads from a diff: changed ranges, and the graph's rows of the symbols touched. (Which symbols a diff
touches: test_pr_touched.py. Who still uses what it removed: test_pr_removed_uses.py.)

``parse_unified_diff`` reads ``git diff -U0`` text. ``touched_in_graph`` runs against a real graph.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.pr.diff import FileDiff, line_in_diff, parse_unified_diff, touched_in_graph
from code_intel.pr.review_post import anchorable
from code_intel.review.touched import TouchedSymbol


def _diff(*lines: str) -> str:
    return "\n".join(lines) + "\n"


# -- parse_unified_diff -----------------------------------------------------------------------------------------


def test_a_hunk_records_the_changed_spans_on_both_sides_and_counts_the_lines():
    (f,) = parse_unified_diff(
        _diff(
            "diff --git a/shop/cart.py b/shop/cart.py",
            "--- a/shop/cart.py",
            "+++ b/shop/cart.py",
            "@@ -4,2 +4,3 @@ def total(items):",
            "-    return sum(items)",
            "-",
            "+    subtotal = sum(items)",
            "+    return subtotal",
            "+",
            "@@ -30 +31 @@",  # a missing length is 1
            "-x = 1",
            "+x = 2",
        )
    )
    assert (f.path, f.old_path, f.status) == ("shop/cart.py", "shop/cart.py", "modified")
    assert f.ranges == [(4, 6), (31, 31)]
    assert f.old_ranges == [(4, 5), (30, 30)]
    assert (f.added_lines, f.removed_lines) == (4, 3)


def test_a_pure_deletion_adds_no_range_and_records_the_line_it_follows_except_at_the_top_of_the_file():
    (f,) = parse_unified_diff(
        _diff(
            "diff --git a/a.py b/a.py",
            "--- a/a.py",
            "+++ b/a.py",
            "@@ -1,2 +0,0 @@",
            "-import os",
            "-import sys",
            "@@ -9,3 +6,0 @@",  # lines 3-8 are unchanged: old 3-8 are new 1-6
            "-a",
            "-b",
            "-c",
        )
    )
    assert (f.ranges, f.deletions) == ([], [6])
    assert f.old_ranges == [(1, 2), (9, 11)]
    # Line 6 did not change, so a caller there is outside the diff. GitHub shows it, so a comment can go on it.
    assert not line_in_diff([f], "a.py", 6)
    assert [anchorable([f], "a.py", n, "RIGHT") for n in (5, 6, 7)] == [False, True, False]


def test_the_next_file_ends_a_hunk_and_a_malformed_hunk_header_does_not():
    a, b = parse_unified_diff(
        _diff(
            "diff --git a/a.py b/a.py",
            "--- a/a.py\t2024-01-01 10:00:00",  # a timestamp after a tab is not part of the path
            "+++ b/a.py",
            "@@ -3 +3 @@",
            "-x",
            "@@ broken",
            "-def gone():",
            "diff --git a/b.py b/b.py",
            "--- a/old_b.py",
            "+++ b/new_b.py",
        )
    )
    assert (a.old_path, a.ranges) == ("a.py", [(3, 3)])
    assert (b.old_path, b.path) == ("old_b.py", "new_b.py")  # headers again, not removed and added lines


def test_inside_a_hunk_a_line_that_looks_like_a_header_is_a_removed_or_added_line():
    (f,) = parse_unified_diff(
        _diff(
            "diff --git a/notes.md b/notes.md",
            "--- a/notes.md",
            "+++ b/notes.md",
            "@@ -3 +3 @@",
            "--- old rule",
            "+++ new rule",
        )
    )
    assert (f.path, f.old_path) == ("notes.md", "notes.md")
    assert (f.removed_lines, f.added_lines) == (1, 1)


def test_added_deleted_renamed_and_binary_files():
    files = parse_unified_diff(
        _diff(
            "diff --git a/new.py b/new.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/new.py",
            "@@ -0,0 +1,2 @@",
            "+def fresh():",
            "+    return 1",
            "diff --git a/old.py b/old.py",
            "deleted file mode 100644",
            "--- a/old.py",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "-def gone(): pass",
            "diff --git a/src/a.py b/lib/a.py",
            "similarity index 100%",
            "rename from src/a.py",
            "rename to lib/a.py",
            "diff --git a/logo.png b/logo.png",
            "index 1111111..2222222 100644",
            "Binary files a/logo.png and b/logo.png differ",
        )
    )
    added, deleted, renamed, binary = files
    assert (added.status, added.path, added.old_path, added.ranges) == ("added", "new.py", "", [(1, 2)])
    assert (deleted.status, deleted.path, deleted.old_path, deleted.ranges) == ("deleted", "", "old.py", [])
    assert (renamed.status, renamed.path, renamed.old_path) == ("renamed", "lib/a.py", "src/a.py")
    # No ---/+++ lines: the paths come from the "diff --git" line, and there are no ranges.
    assert (binary.status, binary.path, binary.old_path, binary.ranges) == ("modified", "logo.png", "logo.png", [])


def test_text_before_the_first_file_is_ignored():
    assert parse_unified_diff("warning: something\n@@ -1 +1 @@\n-x\n+y\n") == []


def test_line_in_diff_is_true_inside_a_changed_range_and_anywhere_in_a_new_file():
    diffs = [
        FileDiff(path="a.py", old_path="a.py", status="modified", ranges=[(5, 7)]),
        FileDiff(path="new.py", old_path="", status="added"),
    ]
    assert [line_in_diff(diffs, "a.py", n) for n in (4, 5, 7, 8, None)] == [False, True, True, False, False]
    assert line_in_diff(diffs, "new.py", None)
    assert not line_in_diff(diffs, "other.py", 5)


# -- against a graph ---------------------------------------------------------------------------------------------


def _symbol(graph: KnowledgeGraph, path: str, name: str, kind: NodeKind, start: int | None, end: int | None) -> None:
    graph.add_node(Node(id=f"{path}:{name}:{kind.value}", name=name, kind=kind, file_path=path, start_line=start, end_line=end))


@pytest.fixture
def adapter(tmp_path: Path) -> KuzuAdapter:
    """cart.py: methods add (2-6) and total (8-12)."""
    graph = KnowledgeGraph()
    _symbol(graph, "cart.py", "add", NodeKind.METHOD, 2, 6)
    _symbol(graph, "cart.py", "total", NodeKind.METHOD, 8, 12)
    adapter = KuzuAdapter(tmp_path / "db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


def test_touched_symbols_are_the_graphs_rows_by_line_and_one_it_lacks_is_left_out(adapter):
    def touched(path: str, name: str, kind: NodeKind, change: str, lines: int) -> TouchedSymbol:
        return TouchedSymbol(Node(id=f"{path}:{name}:{kind.value}", name=name, kind=kind, file_path=path), change, lines)

    rows = touched_in_graph(
        adapter,
        [
            touched("cart.py", "total", NodeKind.METHOD, "modified", 2),
            touched("cart.py", "add", NodeKind.METHOD, "added", 5),
            touched("cart.py", "not_built", NodeKind.FUNCTION, "added", 9),
        ],
    )
    assert [(r["name"], r["change"], r["lines_changed"], r["start_line"]) for r in rows] == [
        ("add", "added", 5, 2),
        ("total", "modified", 2, 8),
    ]
