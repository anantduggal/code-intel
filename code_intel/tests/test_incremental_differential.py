"""Incremental build == full build, on a scripted shop-domain history.

Every commit of the fixture history (see ``differential.py``) is built twice:
incrementally from the previous commit's state, and from scratch. Layer-1
structure must match; Layer-2 analytics (communities, processes, coupling) is
checked by invariants against the full build.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.freshness.delta import stale_records
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.tests.differential import Repo, StepResult, build, load, run_replay
from code_intel.tests.graph_fixture import store
from pipeline.invariants import check_invariants
from search.text_repr import generate_body_representations, generate_text_representations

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


def test_coupling_matches_full(replay: list[StepResult]) -> None:
    """Co-change coupling is deterministic from git history: it must match exactly."""
    assert any(s.full.get_edges(edge_type=EdgeType.COUPLED_WITH) for s in replay), "fixture has no coupling"
    bad = [(s.name, dict(s.coupling_missing), dict(s.coupling_stale)) for s in replay
           if s.coupling_missing or s.coupling_stale]
    assert bad == []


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
# What an update writes in place of the whole graph, over the same builds
# ---------------------------------------------------------------------------


def test_the_rows_are_the_new_graph_and_the_stale_records_are_all_that_differ(folder: Path, replay: list[StepResult]) -> None:
    """From each commit's full build to the next one's, written into a database that holds the earlier one."""
    git = Repo(folder / "repo").git
    git("checkout", "-q", f"{replay[0].sha}~1")
    build(folder / "repo", folder / "full_0" / "graph.db", incremental=False)
    committed = [0, *(number for number, step in enumerate(replay, 1) if not step.name.startswith("dirty_"))]
    for number, earlier in zip(committed[1:], committed, strict=False):
        name = replay[number - 1].name
        git("checkout", "-q", replay[number - 1].sha)
        base, new = (load(folder / f"full_{n}" / "graph.db") for n in (earlier, number))
        store(base, own := folder / f"rows_{number}" / "graph.db")
        with GraphStore(own) as held:
            held.init_db()
            held.read()
            rows = held.update(new)
        stale = stale_records(new, rows, git("diff", "--name-only", "--no-renames", "HEAD~1", "HEAD").splitlines())
        assert diff_graphs(load_graph(own), new, all_columns=True).identical, name
        assert {n.id for n in rows.nodes} >= new.node_ids() - base.node_ids(), name
        assert set(rows.nodes_gone) == base.node_ids() - new.node_ids(), name
        # making only the stale records again (others kept from the base) == making all again
        for gen in (generate_text_representations, lambda g: generate_body_representations(g, {"": folder / "repo"})):
            old_docs, new_docs = gen(base), gen(new)
            patched = {k: v for k, v in old_docs.items() if k not in rows.nodes_gone}
            patched.update({k: new_docs[k] for k in stale if k in new_docs})
            assert patched == new_docs, (name, sorted(k for k in new_docs if patched.get(k) != new_docs[k])[:5])
