"""Incremental build == full build, on a scripted shop-domain history.

Every commit of the fixture history (see ``differential.py``) is built twice:
incrementally from the previous commit's state, and from scratch. Layer-1
structure must match; Layer-2 analytics (communities, processes, coupling) is
checked by invariants against the full build.

Known drift classes are listed in KNOWN_CLASSES. Each has its own strict
xfail test: when a fix lands, that test XPASSes, which fails the suite until
the marker is removed (a ratchet). ``test_no_unexplained_drift`` is NOT
xfail: any drift that no known class explains fails immediately.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from code_intel.tests.differential import StepResult, run_replay
from pipeline.invariants import check_invariants

# ---------------------------------------------------------------------------
# Known drift classes
# ---------------------------------------------------------------------------

EdgeKey = tuple[str, str, str, float, str]


def _file_of(node_id: str) -> str:
    return node_id.split(":", 1)[0]


@dataclass(frozen=True)
class DriftClass:
    name: str
    fix: str
    missing_edge: Callable[[StepResult, EdgeKey], bool] = lambda s, k: False
    stale_edge: Callable[[StepResult, EdgeKey], bool] = lambda s, k: False
    missing_node: Callable[[StepResult, tuple], bool] = lambda s, k: False
    stale_node: Callable[[StepResult, tuple], bool] = lambda s, k: False
    violations: frozenset[str] = frozenset()


KNOWN_CLASSES: list[DriftClass] = [
    DriftClass(
        name="heritage_types_on_cascade_files",
        fix="re-run heritage and type analysis on cascade files",
        missing_edge=lambda s, k: k[2] in ("EXTENDS", "IMPLEMENTS", "USES_TYPE") and _file_of(k[0]) not in s.changed,
        violations=frozenset({"edge_count_band:EXTENDS", "edge_count_band:IMPLEMENTS", "edge_count_band:USES_TYPE"}),
    ),
    DriftClass(
        name="folder_structure",
        fix="recompute Folder nodes and CONTAINS edges from the tracked files",
        missing_edge=lambda s, k: k[2] == "CONTAINS",
        stale_edge=lambda s, k: k[2] == "CONTAINS",
        missing_node=lambda s, k: k[1] == "Folder",
        violations=frozenset({"nested_paths_have_folder_parent", "no_dangling_edges", "edge_count_band:CONTAINS",
                              "node_count_band:Folder"}),
    ),
    DriftClass(
        name="rename_ghosts",
        fix="treat a rename as remove(old) + add(new)",
        stale_edge=lambda s, k: _file_of(k[0]) not in s.tracked and k[2] == "DEFINES",
        stale_node=lambda s, k: k[2] not in s.tracked,
        violations=frozenset({"file_nodes_are_tracked", "node_count_band:File", "node_count_band:Function",
                              "edge_count_band:DEFINES"}),
    ),
    DriftClass(
        name="stale_fuzzy_call_after_ambiguity",
        fix="name-keyed cascade: re-resolve files that reference a name whose definitions changed",
        stale_edge=lambda s, k: k[2] == "CALLS" and k[4] == "global_fuzzy",
    ),
    DriftClass(
        name="unchanged_importer_of_added_module",
        fix="name-keyed cascade: re-resolve files that import a module that now exists",
        missing_edge=lambda s, k: k[2] in ("IMPORTS", "CALLS") and _file_of(k[0]) not in s.changed_so_far
        and _file_of(k[1]) in s.changed_so_far,
    ),
    DriftClass(
        name="orphan_communities",
        fix="garbage-collect Community/Process nodes with no members",
        violations=frozenset({"community_has_member", "process_has_step", "node_count_band:Community",
                              "node_count_band:Process"}),
    ),
    DriftClass(
        name="layer2_membership_lost",
        fix="layer split: re-run Layer 2 inline when cheap, otherwise mark pending",
        violations=frozenset({"edge_count_band:MEMBER_OF", "edge_count_band:STEP_IN_PROCESS"}),
    ),
]

_BY_NAME = {c.name: c for c in KNOWN_CLASSES}


def _matches(c: DriftClass, step: StepResult) -> list[str]:
    hits: list[str] = []
    hits += [f"missing edge {k}" for k in step.diff.missing_edges if c.missing_edge(step, k)]
    hits += [f"stale edge {k}" for k in step.diff.stale_edges if c.stale_edge(step, k)]
    hits += [f"missing node {k}" for k in step.diff.missing_nodes if c.missing_node(step, k)]
    hits += [f"stale node {k}" for k in step.diff.stale_nodes if c.stale_node(step, k)]
    hits += [f"violation {v}" for v in step.violations if v.check in c.violations]
    return [f"[{step.name}] {h}" for h in hits]


def _unexplained(step: StepResult) -> list[str]:
    out: list[str] = []
    for k in step.diff.missing_edges:
        if not any(c.missing_edge(step, k) for c in KNOWN_CLASSES):
            out.append(f"[{step.name}] missing edge {k}")
    for k in step.diff.stale_edges:
        if not any(c.stale_edge(step, k) for c in KNOWN_CLASSES):
            out.append(f"[{step.name}] stale edge {k}")
    for k in step.diff.missing_nodes:
        if not any(c.missing_node(step, k) for c in KNOWN_CLASSES):
            out.append(f"[{step.name}] missing node {k}")
    for k in step.diff.stale_nodes:
        if not any(c.stale_node(step, k) for c in KNOWN_CLASSES):
            out.append(f"[{step.name}] stale node {k}")
    for v in step.violations:
        if not any(v.check in c.violations for c in KNOWN_CLASSES):
            out.append(f"[{step.name}] violation {v}")
    return out


# ---------------------------------------------------------------------------
# Fixture: build the history once per module (about 8 s)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def replay(tmp_path_factory) -> list[StepResult]:
    return run_replay(tmp_path_factory.mktemp("differential"))


# ---------------------------------------------------------------------------
# Always-on guards
# ---------------------------------------------------------------------------


def test_every_step_took_the_incremental_path(replay: list[StepResult]) -> None:
    assert [s.name for s in replay if not s.incremental_path_taken] == []


def test_full_builds_satisfy_invariants(replay: list[StepResult]) -> None:
    for step in replay:
        assert check_invariants(step.full, tracked_files=step.tracked) == [], step.name


def test_no_unexplained_drift(replay: list[StepResult]) -> None:
    unexplained = [line for step in replay for line in _unexplained(step)]
    assert unexplained == [], "\n".join(unexplained)


# ---------------------------------------------------------------------------
# One strict xfail per known class: the marker comes off with the fix.
# ---------------------------------------------------------------------------


def _assert_class_clean(replay: list[StepResult], name: str) -> None:
    hits = [h for step in replay for h in _matches(_BY_NAME[name], step)]
    assert hits == [], f"{name} ({_BY_NAME[name].fix}):\n" + "\n".join(hits)


@pytest.mark.xfail(strict=True, reason="cascade files lose EXTENDS/USES_TYPE (fix: heritage+types on cascade files)")
def test_heritage_types_on_cascade_files(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "heritage_types_on_cascade_files")


@pytest.mark.xfail(strict=True, reason="added/removed folders and files leave CONTAINS stale or missing")
def test_folder_structure(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "folder_structure")


@pytest.mark.xfail(strict=True, reason="a renamed file keeps ghost nodes under its old path")
def test_rename_ghosts(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "rename_ghosts")


@pytest.mark.xfail(strict=True, reason="a new same-name def does not drop the stale fuzzy call (name-keyed cascade)")
def test_stale_fuzzy_call_after_ambiguity(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "stale_fuzzy_call_after_ambiguity")


@pytest.mark.xfail(strict=True, reason="unchanged importer of an added module is not re-resolved (name-keyed cascade)")
def test_unchanged_importer_of_added_module(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "unchanged_importer_of_added_module")


@pytest.mark.xfail(strict=True, reason="0-member Community nodes are never removed")
def test_orphan_communities(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "orphan_communities")


@pytest.mark.xfail(strict=True, reason="incremental drops MEMBER_OF for changed symbols and skips Layer 2")
def test_layer2_membership_lost(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "layer2_membership_lost")


@pytest.mark.xfail(strict=True, reason="end state: incremental == full on Layer 1, zero invariant violations")
def test_incremental_equals_full(replay: list[StepResult]) -> None:
    for step in replay:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.violations == [], (step.name, [str(v) for v in step.violations])
