"""What a PR review reads from a diff: changed ranges, the symbols they touch, and definitions that went away.

``parse_unified_diff`` reads ``git diff -U0`` text. ``map_hunks_to_symbols`` and ``removed_definitions`` run against a
real graph; ``removed_definitions`` finds who still names a deleted function from the File nodes' ``name_reads``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.pr.diff import FileDiff, line_in_diff, map_hunks_to_symbols, parse_unified_diff, removed_definitions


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


def test_a_pure_deletion_marks_the_line_it_follows_except_at_the_top_of_the_file():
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
    assert f.ranges == [(6, 6)]
    assert f.old_ranges == [(1, 2), (9, 11)]


def test_removed_and_added_lines_give_the_names_defined_and_the_names_read():
    (f,) = parse_unified_diff(
        _diff(
            "diff --git a/a.py b/a.py",
            "--- a/a.py",
            "+++ b/a.py",
            "@@ -10,3 +10 @@",
            "-def price_of(product):",
            "-    return product.price",
            "-def tax(x):",
            "+async def cost_of(product): return product.cost",
            "@@ -20 +18 @@",
            "-class Basket(Base):",
            "+export default async function checkout() {",
            "\\ No newline at end of file",
        )
    )
    assert f.removed_defs == [("price_of", 10), ("tax", 12), ("Basket", 20)]  # each with its old line number
    assert f.added_defs == {"cost_of", "checkout"}
    # Every word on a removed line, keywords too: a rewritten function's old "def name" is how it stays "modified".
    assert f.removed_idents == {"def", "price_of", "product", "return", "price", "tax", "x", "class", "Basket", "Base"}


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
    assert a.old_path == "a.py"
    assert a.removed_defs == [("gone", 4)]  # still inside the hunk after "@@ broken"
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
    assert f.removed_idents == {"old", "rule"}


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


def _file(graph: KnowledgeGraph, path: str, name_reads: dict[str, list[int]]) -> None:
    graph.add_node(Node(id=f"{path}:File", name=Path(path).name, kind=NodeKind.FILE, file_path=path, metadata={"name_reads": name_reads}))


@pytest.fixture
def adapter(tmp_path: Path) -> KuzuAdapter:
    """cart.py: class Cart (1-20) with methods add (2-6) and total (8-12); helper (22-24); lookup, a function with no
    recorded end (30); ghost, with no start. twins.py: left and right, both 1-3. new.py: fresh (1-3).
    pricing.py still defines discount. checkout.py, report.py and cart.py itself still name ``legacy_price``;
    receipt.py names ``discount``."""
    graph = KnowledgeGraph()
    _symbol(graph, "cart.py", "Cart", NodeKind.CLASS, 1, 20)
    _symbol(graph, "cart.py", "add", NodeKind.METHOD, 2, 6)
    _symbol(graph, "cart.py", "total", NodeKind.METHOD, 8, 12)
    _symbol(graph, "cart.py", "helper", NodeKind.FUNCTION, 22, 24)
    _symbol(graph, "cart.py", "lookup", NodeKind.FUNCTION, 30, None)
    _symbol(graph, "cart.py", "ghost", NodeKind.FUNCTION, None, None)
    _symbol(graph, "twins.py", "left", NodeKind.FUNCTION, 1, 3)
    _symbol(graph, "twins.py", "right", NodeKind.FUNCTION, 1, 3)
    _symbol(graph, "new.py", "fresh", NodeKind.FUNCTION, 1, 3)
    _symbol(graph, "pricing.py", "discount", NodeKind.FUNCTION, 1, 4)  # discount still exists, in another file
    _file(graph, "checkout.py", {"legacy_price": [7, 3, 12, 1, 9, 20, 15]})
    _file(graph, "report.py", {"legacy_price": [40]})
    _file(graph, "cart.py", {"legacy_price": [2]})
    _file(graph, "receipt.py", {"discount": [5]})
    adapter = KuzuAdapter(tmp_path / "db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


def _changed(adapter: KuzuAdapter, diff: FileDiff) -> list[tuple[str, str, int]]:
    return [(c["name"], c["change"], c["lines_changed"]) for c in map_hunks_to_symbols(adapter, [diff])]


def test_a_change_inside_a_method_lists_the_method_not_its_class(adapter):
    diff = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(4, 4), (10, 15)], removed_idents={"items"})
    # 10-15 reaches total (10-12) and the class body after it (13-15): the class holds total, so only total is listed.
    assert _changed(adapter, diff) == [("add", "modified", 1), ("total", "modified", 3)]


def test_a_change_in_the_class_body_alone_lists_the_class(adapter):
    diff = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(14, 15)], removed_idents=set())
    assert _changed(adapter, diff) == [("Cart", "modified", 2)]


def test_a_symbol_whose_every_line_changed_is_added_unless_its_name_was_on_a_removed_line(adapter):
    new_helper = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(21, 25)], removed_idents=set())
    rewritten = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(21, 25)], removed_idents={"def", "helper"})
    assert _changed(adapter, new_helper) == [("helper", "added", 3)]
    assert _changed(adapter, rewritten) == [("helper", "modified", 3)]


def test_changed_lines_add_up_across_ranges_and_symbols_come_in_line_order(adapter):
    # Ranges out of order; total gets lines 10 and 11 from two ranges. ghost (no start line) is never listed.
    diff = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(10, 10), (3, 3), (11, 11)], removed_idents={"q"})
    assert _changed(adapter, diff) == [("add", "modified", 1), ("total", "modified", 2)]


def test_two_symbols_with_the_same_span_are_both_listed(adapter):
    diff = FileDiff(path="twins.py", old_path="twins.py", status="modified", ranges=[(2, 2)], removed_idents={"q"})
    assert sorted(_changed(adapter, diff)) == [("left", "modified", 1), ("right", "modified", 1)]


def test_a_symbol_with_no_recorded_end_is_one_line_long(adapter):
    diff = FileDiff(path="cart.py", old_path="cart.py", status="modified", ranges=[(30, 31)], removed_idents={"x"})
    assert _changed(adapter, diff) == [("lookup", "added", 1)]


def test_every_symbol_of_a_new_file_is_added_and_deleted_files_have_none(adapter):
    added = FileDiff(path="new.py", old_path="", status="added")
    deleted = FileDiff(path="", old_path="cart.py", status="deleted")
    assert _changed(adapter, added) == [("fresh", "added", 3)]
    assert map_hunks_to_symbols(adapter, [deleted]) == []


def test_a_removed_definition_lists_the_other_files_that_still_name_it_most_named_first(adapter):
    diffs = [
        FileDiff(
            path="cart.py",
            old_path="cart.py",
            status="modified",
            removed_defs=[("legacy_price", 40), ("__init__", 3), ("total", 8), ("renamed_fn", 50)],
            added_defs={"renamed_fn"},
        ),
        FileDiff(path="", old_path="pricing_v1.py", status="deleted", removed_defs=[("discount", 1), ("old_tax", 9)]),
    ]
    gone = removed_definitions(adapter, diffs)
    # Not listed: total and discount (still defined), __init__ (a dunder), renamed_fn (defined again by the diff).
    assert [(g["name"], g["file_path"], g["old_line"]) for g in gone] == [("legacy_price", "cart.py", 40), ("old_tax", "pricing_v1.py", 9)]
    # cart.py, the file it was removed from, is not a reference; at most 5 lines are kept per file, the first 5 in order.
    assert sorted((r["file_path"], r["lines"]) for r in gone[0]["referenced_by"]) == [
        ("checkout.py", [1, 3, 7, 9, 12]),
        ("report.py", [40]),
    ]
    assert gone[1]["referenced_by"] == []


def test_a_name_removed_twice_is_reported_where_it_was_first_removed_and_a_move_counts_as_a_removal(adapter):
    diffs = [
        FileDiff(path="cart.py", old_path="cart.py", status="modified", removed_defs=[("legacy_price", 40)]),
        FileDiff(path="b.py", old_path="b.py", status="modified", removed_defs=[("legacy_price", 7), ("moved_fn", 3)]),
        FileDiff(path="c.py", old_path="c.py", status="modified", added_defs={"moved_fn"}),
    ]
    # moved_fn is defined again, but in another file: only the same file's added lines count.
    assert [(g["name"], g["file_path"], g["old_line"]) for g in removed_definitions(adapter, diffs)] == [
        ("legacy_price", "cart.py", 40),
        ("moved_fn", "b.py", 3),
    ]


def test_nothing_removed_queries_nothing():
    class NoQueries:
        def query(self, *_):
            raise AssertionError("no query expected")

    assert removed_definitions(NoQueries(), [FileDiff(path="a.py", old_path="a.py", status="modified")]) == []
