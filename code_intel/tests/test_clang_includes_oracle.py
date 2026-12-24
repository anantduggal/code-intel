"""The include oracle (eval/oracle/clang_includes.py): how a compile command is made check-only, and why an edge is
extra or missed. No compiler is needed."""

from __future__ import annotations

import pytest

from eval.oracle.clang_includes import Grading, syntax_only

pytestmark = pytest.mark.measuring


def test_a_compile_command_checks_only_with_no_object_or_dependency_file() -> None:
    args = ["clang", "-DX", "-MD", "-MF", "a.d", "-c", "a.c", "-o", "a.o"]
    assert syntax_only(args) == ["clang", "-DX", "a.c", "-fsyntax-only", "-w"]


def _grading() -> Grading:
    return Grading(
        truth={("a.c", "a.h"), ("a.c", "<external>:stdio.h"), ("b.c", "gen.h"), ("z.c", "a.h")},
        reached={"a.c": {1, 2}, "b.c": {1}, "z.c": {1}},
        entered={"a.c", "b.c", "a.h", "z.c"},
        graph={("a.c", "a.h"): 1, ("a.c", "other/a.h"): 2, ("a.c", "<external>:windows.h"): 5, ("n.c", "a.h"): 1},
        tracked={"a.c", "b.c", "a.h", "other/a.h"},
    )


def test_an_extra_edge_at_a_directive_the_compiler_reached_is_wrong() -> None:
    assert _grading().extra_cause(("a.c", "other/a.h")) == "wrong"


def test_an_extra_edge_the_compiler_never_reached_is_in_a_branch_not_built() -> None:
    assert _grading().extra_cause(("a.c", "<external>:windows.h")) == "in_preprocessor_branches"


def test_a_missed_edge_names_what_the_graph_lacks() -> None:
    g = _grading()
    assert g.missed_cause(("z.c", "a.h")) == "file_not_read"
    assert g.missed_cause(("b.c", "gen.h")) == "target_not_in_graph"
    assert g.missed_cause(("a.c", "<external>:stdio.h")) == "missed"


def test_only_files_the_compiler_entered_are_scored() -> None:
    report, _detail = _grading().report()
    assert report["graph_edges_in_entered_files"] == 3  # n.c was never compiled
    assert report["found"] == 1
    assert report["precision_on_branches_built"] == 0.5
