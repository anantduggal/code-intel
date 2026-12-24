"""The storage delta handed to delta writers. That base + delta is the new stored graph, for every kind of edit, shows
test_incremental_differential.py, which has built them all."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.freshness.delta import (
    StorageDelta,
    compute_storage_delta,
    storage_fingerprint,
)
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load
from search.text_repr import generate_body_representations


@pytest.fixture(autouse=True, scope="module")
def _no_embedding_keys() -> Iterator[None]:
    """For the whole file: its one build must not find a key either."""
    with pytest.MonkeyPatch.context() as patch:
        for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
            patch.delenv(key, raising=False)
        yield


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """The repository, and the database of its one build."""
    folder = tmp_path_factory.mktemp("shop")
    repo = Repo(folder / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    build(repo.path, folder / "graph.db", incremental=False)
    return repo.path, folder / "graph.db"


@pytest.fixture
def base(shop: tuple[Path, Path]) -> KnowledgeGraph:
    """The graph read anew: each test changes it in place."""
    return load(shop[1])


def test_delta_is_empty_when_nothing_changed(base: KnowledgeGraph) -> None:
    delta, _ = compute_storage_delta(storage_fingerprint(base), base)
    assert delta.empty and delta.summary().startswith("nodes +0/-0, edges +0/-0")


def test_delta_sees_in_place_metadata_changes_and_dirties_both_call_endpoints(base: KnowledgeGraph) -> None:
    before = storage_fingerprint(base)
    calls = next(e for e in base.iter_edges() if e.type.value == "CALLS")
    target = base.get_node(calls.target_id)
    assert target is not None
    target.metadata = {**(target.metadata or {}), "dead_reason": "probe"}  # Layer 2 writes metadata in place
    base.remove_edges_of_type(calls.type)  # every CALLS edge goes
    delta, _ = compute_storage_delta(before, base)
    assert target in delta.nodes_upsert and len(delta.nodes_upsert) == 1
    assert (calls.source_id, calls.target_id, "CALLS") in delta.edges_delete
    assert {calls.source_id, calls.target_id} <= delta.search_dirty
    assert StorageDelta.full_rewrite("r").full and not StorageDelta.full_rewrite().empty


def _patched_equals_full(base, root, mutate) -> StorageDelta:
    before = storage_fingerprint(base)
    old_docs = generate_body_representations(base, {"": root})
    mutate()
    delta, _ = compute_storage_delta(before, base)  # no files_changed on purpose (a Layer-2 or synthetic delta)
    new_docs = generate_body_representations(base, {"": root})
    assert {**old_docs, **{k: new_docs[k] for k in delta.search_dirty if k in new_docs}} == new_docs
    return delta


def test_a_changed_method_span_dirties_its_class(shop: tuple[Path, Path], base: KnowledgeGraph) -> None:
    """A class's body record skips its methods' lines, so a method edit does not re-index the whole class."""
    method = next(n for n in base.iter_nodes() if n.kind.value == "Method" and "." in n.id.rsplit(":", 2)[1])
    owner = f"{method.file_path}:{method.id.rsplit(':', 2)[1].rsplit('.', 1)[0]}:Class"

    def shrink() -> None:
        method.end_line = (method.end_line or 0) - 1

    assert owner in _patched_equals_full(base, shop[0], shrink).search_dirty


def test_a_same_id_rename_dirties_callers_and_callees(shop: tuple[Path, Path], base: KnowledgeGraph) -> None:
    """Search headers name the top callers and callees, so they change when a neighbour does, even with no edge changed."""
    calls = next(e for e in base.iter_edges() if e.type.value == "CALLS")
    callee = base.get_node(calls.target_id)
    assert callee is not None

    def rename() -> None:
        callee.name = callee.name + "_renamed"

    assert calls.source_id in _patched_equals_full(base, shop[0], rename).search_dirty
