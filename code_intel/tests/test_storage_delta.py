"""The storage delta handed to delta writers is exact: base + delta == new stored graph, search docs included."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path

import pytest

from code_intel.freshness.delta import (
    StorageDelta,
    _stored_edges,
    compute_storage_delta,
    consume_normalized_delta,
    storage_fingerprint,
)
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import INITIAL_FILES, STEPS, Repo, build, load
from search.text_repr import generate_body_representations, generate_text_representations


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def _stored(graph: KnowledgeGraph) -> tuple[dict, dict]:
    nodes = {n.id: copy.deepcopy(n) for n in graph.iter_nodes()}
    edges = {k: copy.deepcopy(e) for k, e in _stored_edges(graph).items()}
    return nodes, edges


def _apply(base: tuple[dict, dict], delta: StorageDelta) -> tuple[dict, dict]:
    """What a delta writer does to the base revision's rows."""
    nodes, edges = dict(base[0]), dict(base[1])
    for node_id in delta.nodes_delete:
        del nodes[node_id]
    for n in delta.nodes_upsert:
        nodes[n.id] = n
    for key in delta.edges_delete:
        del edges[key]
    for e in delta.edges_upsert:
        edges[(e.source_id, e.target_id, e.type.value)] = e
    return nodes, edges


def _rows(stored: tuple[dict, dict]) -> tuple[dict, dict]:
    nodes = {i: repr(n) for i, n in stored[0].items()}
    edges = {k: (e.confidence, repr(e.metadata)) for k, e in stored[1].items()}
    return nodes, edges


def _replay(tmp_path: Path):
    """(step name, base graph, new graph, files changed) for every differential step, from full builds."""
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    sha = repo.commit("initial shop")
    db = tmp_path / "s0" / "graph.db"
    build(repo.path, db, incremental=False)
    base = load(db)
    for i, (name, step) in enumerate((s for s in STEPS if not s[0].startswith("dirty_")), 1):
        step(repo)
        new_sha = repo.commit(name)
        db = tmp_path / f"s{i}" / "graph.db"
        build(repo.path, db, incremental=False)
        new = load(db)
        yield name, base, new, repo.changed(sha, new_sha), repo.path
        base, sha = new, new_sha


def test_base_plus_delta_is_the_new_stored_graph_and_dirty_docs_are_exact(tmp_path: Path) -> None:
    for name, base, new, changed, root in _replay(tmp_path):
        before = storage_fingerprint(base)
        delta, after = compute_storage_delta(before, new, files_changed=changed, base_rev="r")
        # A refresh owns the base fingerprint. Compare every field including row order
        # and the search invalidation set before checking the patched rows below.
        private = storage_fingerprint(base, normalized=True)
        assert private == before, name
        assert consume_normalized_delta(private, new, changed) == replace(delta, base_rev=None), name
        assert not delta.full
        assert _rows(_apply(_stored(base), delta)) == _rows(_stored(new)), name
        assert after.nodes == storage_fingerprint(new).nodes and after.edges == storage_fingerprint(new).edges

        # Search documents: regenerating only search_dirty (others kept from the base) == regenerating everything.
        for gen in (generate_text_representations, lambda g, root=root: generate_body_representations(g, {"": root})):
            old_docs, new_docs = gen(base), gen(new)
            patched = {k: v for k, v in old_docs.items() if k not in delta.search_delete}
            patched.update({k: new_docs[k] for k in delta.search_dirty if k in new_docs})
            assert patched == new_docs, (name, sorted(k for k in new_docs if patched.get(k) != new_docs[k])[:5])


def test_delta_is_empty_when_nothing_changed(tmp_path: Path) -> None:
    name, base, _new, _changed, _root = next(_replay(tmp_path))
    delta, _ = compute_storage_delta(storage_fingerprint(base), base)
    assert delta.empty and delta.summary().startswith("nodes +0/-0, edges +0/-0")


def test_delta_sees_in_place_metadata_changes_and_dirties_both_call_endpoints(tmp_path: Path) -> None:
    name, base, _new, _changed, _root = next(_replay(tmp_path))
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


def test_a_changed_method_span_dirties_its_class(tmp_path: Path) -> None:
    """A class's body record skips its methods' lines, so a method edit does not re-index the whole class."""
    _name, base, _new, _changed, root = next(_replay(tmp_path))
    method = next(n for n in base.iter_nodes() if n.kind.value == "Method" and "." in n.id.rsplit(":", 2)[1])
    owner = f"{method.file_path}:{method.id.rsplit(':', 2)[1].rsplit('.', 1)[0]}:Class"

    def shrink() -> None:
        method.end_line = (method.end_line or 0) - 1

    assert owner in _patched_equals_full(base, root, shrink).search_dirty


def test_a_same_id_rename_dirties_callers_and_callees(tmp_path: Path) -> None:
    """Search headers name the top callers and callees, so they change when a neighbour does, even with no edge changed."""
    _name, base, _new, _changed, root = next(_replay(tmp_path))
    calls = next(e for e in base.iter_edges() if e.type.value == "CALLS")
    callee = base.get_node(calls.target_id)
    assert callee is not None

    def rename() -> None:
        callee.name = callee.name + "_renamed"

    assert calls.source_id in _patched_equals_full(base, root, rename).search_dirty
