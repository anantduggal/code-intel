"""The Layer-2 quality bands: when an incrementally refreshed graph counts as equal to a full build."""

from __future__ import annotations

import copy
from collections.abc import Sequence

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.layer2_bands import Report, check, id_stability, modularity, nmi, schedule_ok
from code_intel.models import Edge, Node


def _graph(
    blocks: dict[str, list[str]],
    calls: Sequence[tuple[str, str]] = (),
    processes: dict[str, list[str]] | None = None,
    coupled: Sequence[tuple[str, str]] = (),
) -> KnowledgeGraph:
    """Functions in files of their own name, grouped into the given communities."""
    graph = KnowledgeGraph()
    for community, members in blocks.items():
        graph.add_node(Node(id=community, name=community, kind=NodeKind.COMMUNITY, file_path=""))
        for member in members:
            graph.add_node(Node(id=member, name=member, kind=NodeKind.FUNCTION, file_path=f"{member}.py"))
            graph.add_edge(Edge(member, community, EdgeType.MEMBER_OF))
    for a, b in calls:
        graph.add_edge(Edge(a, b, EdgeType.CALLS))
    for entry, steps in (processes or {}).items():
        process = f"process:{entry}"
        graph.add_node(Node(id=process, name=process, kind=NodeKind.PROCESS, file_path="", metadata={"entry_point_id": entry}))
        for order, step in enumerate(steps):
            graph.add_edge(Edge(step, process, EdgeType.STEP_IN_PROCESS, metadata={"step_order": order}))
    for a, b in coupled:
        graph.add_edge(Edge(f"{a}.py", f"{b}.py", EdgeType.COUPLED_WITH, confidence=0.5))
    return graph


TRIANGLES = [("a", "b"), ("b", "c"), ("c", "a"), ("d", "e"), ("e", "f"), ("f", "d"), ("c", "d")]


def test_nmi_compares_groupings_not_labels() -> None:
    assert nmi({"1": "x", "2": "x", "3": "y"}, {"1": "p", "2": "p", "3": "q"}) == 1.0


def test_nmi_matches_the_textbook_value() -> None:
    # H = ln 2 and 0.5623; I = 0.2158 (worked by hand)
    assert nmi({"1": "A", "2": "A", "3": "B", "4": "B"}, {"1": "X", "2": "Y", "3": "Y", "4": "Y"}) == pytest.approx(0.343711, abs=1e-6)


def test_a_node_one_side_leaves_out_is_alone_there() -> None:
    assert nmi({"1": "A", "2": "A"}, {"1": "X"}) == 0.0


def test_modularity_of_two_triangles_split_at_their_bridge() -> None:
    network = [(a, b, 1.0) for a, b in TRIANGLES]
    split = {"a": "1", "b": "1", "c": "1", "d": "2", "e": "2", "f": "2"}
    assert modularity(network, split, 1.0) == pytest.approx(6 / 7 - 0.5)
    assert modularity(network, split, 0.3) == pytest.approx(6 / 7 - 0.15)


def test_a_refresh_identical_to_the_full_build_passes_by_identity() -> None:
    full = _graph({"c1": ["a", "b", "c"], "c2": ["d", "e", "f"]}, TRIANGLES, {"a": ["a", "b"]}, [("a", "b")])
    report = check(copy.deepcopy(full), full)
    assert report.layer1_identical and report.layer2_identical and report.passed


def test_renumbered_communities_with_the_same_members_pass_by_the_bands() -> None:
    full = _graph({"c1": ["a", "b", "c"], "c2": ["d", "e", "f"]}, TRIANGLES)
    refreshed = _graph({"c9": ["a", "b", "c"], "c8": ["d", "e", "f"]}, TRIANGLES)
    report = check(refreshed, full)
    assert not report.layer2_identical
    assert report.nmi == 1.0 and report.within_bands and report.passed


def test_a_worse_partition_fails_the_bands() -> None:
    full = _graph({"c1": ["a", "b", "c"], "c2": ["d", "e", "f"]}, TRIANGLES)
    refreshed = _graph({"c1": ["a", "b"], "c2": ["c", "d", "e", "f"]}, TRIANGLES)
    report = check(refreshed, full)
    ours, theirs = report.modularity["1.0"]
    assert ours < theirs - 0.005 and report.nmi < 0.95
    assert report.layer1_identical and not report.passed


def test_a_layer1_difference_fails_even_with_layer2_identical() -> None:
    full = _graph({"c1": ["a", "b", "c"]}, [("a", "b")])
    refreshed = _graph({"c1": ["a", "b", "c"]}, [("a", "b"), ("b", "c")])
    assert not check(refreshed, full).passed


def test_id_stability_counts_only_members_outside_the_changed_files() -> None:
    before = {"a": "c1", "b": "c2", "c": "c3"}
    after = {"a": "c1", "b": "c9", "c": "c7"}
    graph = _graph({"c1": ["a"], "c9": ["b"], "c7": ["c"]})
    assert id_stability(before, after, graph, {"b.py"}) == (1, 2)  # a kept, c moved, b changed


def test_process_steps_may_differ_only_inside_communities_that_differ() -> None:
    blocks_full = {"c1": ["a", "b"], "c2": ["c", "d"]}
    blocks_refreshed = {"c1": ["a", "b"], "c2": ["c"], "c3": ["d"]}  # c2 differs: c and d are loose
    full = _graph(blocks_full, processes={"a": ["a", "b", "c"]})
    loose_steps = _graph(blocks_refreshed, processes={"a": ["a", "b", "d"]})
    fixed_steps = _graph(blocks_refreshed, processes={"a": ["a", "c"]})  # b is in c1, which is the same on both sides
    other_entry = _graph(blocks_refreshed, processes={"b": ["b", "c"]})
    assert check(loose_steps, full).processes_equivalent
    assert not check(fixed_steps, full).processes_equivalent
    assert not check(other_entry, full).processes_equivalent


def test_coupling_has_no_band() -> None:
    full = _graph({"c1": ["a", "b"]}, coupled=[("a", "b")])
    refreshed = _graph({"c9": ["a", "b"]})  # same partition, renumbered, coupling lost
    report = check(refreshed, full)
    assert report.nmi == 1.0 and not report.coupling_identical and not report.passed


def _step(identical: bool, nmi_value: float = 1.0) -> Report:
    return Report(True, identical, {"1.0": (0.5, 0.5)}, nmi_value, None, True, True)


def test_drift_past_two_points_must_be_repaired_at_the_next_step() -> None:
    assert schedule_ok([_step(True), _step(False, 0.97), _step(True)])
    assert not schedule_ok([_step(True), _step(False, 0.97), _step(False, 0.99)])


def test_at_most_fifty_steps_between_full_partitions() -> None:
    assert schedule_ok([_step(True)] + [_step(False, 0.99)] * 50)
    assert not schedule_ok([_step(True)] + [_step(False, 0.99)] * 51)
