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

import copy
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.freshness.delta import StorageDelta, _stored_edges, compute_storage_delta, consume_normalized_delta, storage_fingerprint
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, build, load, run_replay
from pipeline.invariants import check_invariants
from search.text_repr import generate_body_representations, generate_text_representations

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
        violations=frozenset({"community_has_member", "process_has_step"}),
    ),
    DriftClass(
        name="layer2_membership_lost",
        fix="layer split: re-run Layer 2 inline when cheap, otherwise mark pending",
        violations=frozenset({"edge_count_band:MEMBER_OF", "edge_count_band:STEP_IN_PROCESS",
                              "node_count_band:Community", "node_count_band:Process"}),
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
def folder(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("differential")


@pytest.fixture(scope="module")
def replay(folder: Path) -> list[StepResult]:
    return run_replay(folder)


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


def test_heritage_types_on_cascade_files(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "heritage_types_on_cascade_files")


def test_folder_structure(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "folder_structure")


def test_rename_ghosts(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "rename_ghosts")


def test_stale_fuzzy_call_after_ambiguity(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "stale_fuzzy_call_after_ambiguity")


def test_unchanged_importer_of_added_module(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "unchanged_importer_of_added_module")


def test_orphan_communities(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "orphan_communities")


def test_coupling_matches_full(replay: list[StepResult]) -> None:
    """Co-change coupling is deterministic from git history: it must match exactly."""
    assert any(s.full.get_edges(edge_type=EdgeType.COUPLED_WITH) for s in replay), "fixture has no coupling"
    bad = [(s.name, dict(s.coupling_missing), dict(s.coupling_stale)) for s in replay
           if s.coupling_missing or s.coupling_stale]
    assert bad == []


def test_layer2_membership_lost(replay: list[StepResult]) -> None:
    _assert_class_clean(replay, "layer2_membership_lost")


def test_incremental_equals_full(replay: list[StepResult]) -> None:
    for step in replay:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.violations == [], (step.name, [str(v) for v in step.violations])
        assert step.strict == [], (step.name, [str(v) for v in step.strict])  # every stored column
        assert step.db_diff == "", (step.name, step.db_diff)  # and the database rows themselves



def test_all_rows_after_a_module_joins_and_leaves_a_larger_project(tmp_path) -> None:
    # A small fixture missed this. The distribution of strings across compressed dictionary pages matters.
    files = {f"pad/m{i}.py": f"def pad{i}(a):\n    return a + {i}\n\n\ndef use{i}():\n    return pad{i}({i})\n" for i in range(30)}
    files.update({"pad/__init__.py": "", "pkg/__init__.py": "", "main.py": "import pkg.foo\n\n\ndef main():\n    return pkg.foo\n"})

    def add(repo: Repo) -> None:
        repo.write("pkg/foo.py", "def zeta():\n    return 1\n")

    def remove(repo: Repo) -> None:
        (repo.path / "pkg/foo.py").unlink()

    def rename(repo: Repo) -> None:
        repo.git("mv", "pkg/foo.py", "pkg/bar.py")

    def edit(repo: Repo) -> None:
        repo.write("pkg/bar.py", "def zeta():\n    return 2\n")

    steps = [("add", add), ("remove", remove), ("again", add), ("rename", rename), ("edit", edit)]
    for step in run_replay(tmp_path, steps, initial_files=files):
        assert step.incremental_path_taken, step.name
        assert step.strict == [], (step.name, step.strict)
        assert step.db_diff == "", (step.name, step.db_diff)


def test_updates_change_rows_and_the_database_does_not_grow(replay: list[StepResult]) -> None:
    """SQLite writes new rows where deleted ones were. Kuzu, before it, kept those in the file, which grew to 2.2 GB."""
    # A thrown away edit writes nothing: the graph from before it is published again.
    assert len(replay) >= 10 and [step.name for step in replay if not step.db_patched] == ["dirty_reverted"]
    assert not {step.name: step.db_sizes for step in replay if step.db_sizes[0] > 1.2 * step.db_sizes[1]}


def test_non_source_commit_refreshes_file_rows(replay: list[StepResult]) -> None:
    """A commit touching no Python file left File.size_bytes / line_count stale (found replaying real history)."""
    step = next(s for s in replay if s.name == "non_source_edited")
    full = next(n for n in step.full.iter_nodes() if n.file_path == ".github/workflows/tests.yaml" and n.kind.value == "File")
    inc = next(n for n in step.incremental.iter_nodes() if n.file_path == ".github/workflows/tests.yaml" and n.kind.value == "File")
    assert (inc.size_bytes, inc.line_count) == (full.size_bytes, full.line_count) and full.line_count == 5



def _is_layer2_id(node_id: str) -> bool:
    return node_id.endswith((":Community", ":Process"))


def _search_drift(replay, keep) -> list:
    drift = []
    for r in replay:
        d = {k: [i for i in v if keep(i)] for k, v in r.incremental_search.diff(r.full_search).items()}
        if any(d.values()):
            drift.append((r.name, {k: v[:3] for k, v in d.items() if v}))
    return drift


def test_search_index_matches_full(replay) -> None:
    """Search serves what a full build would, for every Layer-1 node: same text, same BM25 docs.

    Before: only changed files' entries were refreshed, so new folders were missing and
    cascade files kept stale text.
    """
    assert _search_drift(replay, lambda i: not _is_layer2_id(i)) == []


def test_search_index_has_no_ghosts(replay) -> None:
    """Every text representation and BM25 document is a node of the graph it was built with.

    Before: re-detected communities stayed searchable under their old IDs, and `context`
    on such a hit answered "Symbol Not Found".
    """
    ghosts = []
    for r in replay:
        ids = {n.id for n in r.incremental.iter_nodes()}
        g = sorted((set(r.incremental_search.text_reprs) | set(r.incremental_search.bm25_doc_ids)) - ids)
        if g:
            ghosts.append((r.name, g[:3]))
    assert ghosts == []


def test_search_index_layer2_matches_full(replay) -> None:
    assert _search_drift(replay, _is_layer2_id) == []


# ---------------------------------------------------------------------------
# The delta that is written in place of the whole graph, over the same builds
# ---------------------------------------------------------------------------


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


def test_base_plus_delta_is_the_new_stored_graph_and_dirty_docs_are_exact(folder: Path, replay: list[StepResult]) -> None:
    """From each commit's full build to the next one's. The graphs are read anew, as the delta may change them."""
    git = Repo(folder / "repo").git
    git("checkout", "-q", f"{replay[0].sha}~1")
    build(folder / "repo", folder / "full_0" / "graph.db", incremental=False)
    committed = [0, *(number for number, step in enumerate(replay, 1) if not step.name.startswith("dirty_"))]
    for number, earlier in zip(committed[1:], committed, strict=False):
        name = replay[number - 1].name
        git("checkout", "-q", replay[number - 1].sha)
        base, new = (load(folder / f"full_{n}" / "graph.db") for n in (earlier, number))
        changed = set(git("diff", "--name-only", "--no-renames", "HEAD~1", "HEAD").splitlines())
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
        for gen in (generate_text_representations, lambda g: generate_body_representations(g, {"": folder / "repo"})):
            old_docs, new_docs = gen(base), gen(new)
            patched = {k: v for k, v in old_docs.items() if k not in delta.search_delete}
            patched.update({k: new_docs[k] for k in delta.search_dirty if k in new_docs})
            assert patched == new_docs, (name, sorted(k for k in new_docs if patched.get(k) != new_docs[k])[:5])
