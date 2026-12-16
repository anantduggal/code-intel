"""Graph revisions: atomic publish, build lock, GC, legacy layout, builds while readers are open."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from code_intel.db import KuzuAdapter
from code_intel.freshness.revisions import (
    CURRENT_FILE,
    BuildLocked,
    RevisionStore,
    resolve_graph,
    state_dir_of,
)
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.tests.differential import INITIAL_FILES, Repo
from code_intel.tests.test_cli_touches import _runner  # keeps stderr apart from stdout on every supported click


def _publish(store: RevisionStore, sha: str, marker: str) -> Path:
    staging = store.stage()
    (staging / "manifest.json").write_text(json.dumps({"marker": marker}))
    return store.publish(staging, sha).path


def test_publish_resolve_and_state_dir(tmp_path: Path) -> None:
    state = tmp_path / ".code-intel"
    store = RevisionStore(state)
    assert store.current() is None
    assert resolve_graph(state / "graph.db") == state / "graph.db"  # nothing published: as given

    rev_dir = _publish(store, "a" * 40, "one")
    cur = store.current()
    assert cur is not None and cur.path == rev_dir and cur.sha == "a" * 40
    assert rev_dir.parent == state / "graphs" and rev_dir.name.endswith("-" + "a" * 12)
    assert resolve_graph(state / "graph.db") == rev_dir / "graph.db"
    assert state_dir_of(rev_dir / "graph.db") == state
    assert state_dir_of(state / "graph.db") == state  # legacy path


def test_stage_seeds_everything_but_the_database(tmp_path: Path) -> None:
    state = tmp_path / ".code-intel"
    state.mkdir()
    for name in ("graph.pickle", "manifest.json", "text_representations.json", "graph.db", "graph.db.wal"):
        (state / name).write_text(name)
    (state / "embedding_index").mkdir()
    (state / "embedding_index" / "vectors.json").write_text("[]")
    store = RevisionStore(state)
    assert store.input_dir() == state  # legacy layout is the input until the first publish

    staging = store.stage(seed_from=store.input_dir())
    seeded = {p.name for p in staging.iterdir()}
    assert seeded == {"graph.pickle", "manifest.json", "text_representations.json", "embedding_index"}
    assert (staging / "embedding_index" / "vectors.json").read_text() == "[]"
    assert store.revisions() == []  # staging is never a revision


def test_staging_clones_every_seeded_file_including_those_in_segment_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every seeded file goes through clone_or_copy, so a copy-on-write file system shares the blocks.

    A plain copy of Django's sidecars (pickle, search indexes) cost about 0.1 s per incremental build.
    """
    from code_intel.freshness import revisions

    state = tmp_path / ".code-intel"
    (state / "bm25_index.parts").mkdir(parents=True)
    (state / "bm25_index.parts" / "seg-0001.json").write_text("{}")
    (state / "graph.pickle").write_text("pickle")
    (state / "graph.db").write_text("db")
    (state / "linked.json").symlink_to(state / "graph.pickle")
    clone, cloned = revisions.clone_or_copy, []

    def spy(src: Path, dst: Path) -> str:
        cloned.append(Path(*dst.relative_to(state / "graphs").parts[1:]).as_posix())  # its path inside staging
        return clone(src, dst)

    monkeypatch.setattr(revisions, "clone_or_copy", spy)
    staging = RevisionStore(state).stage(seed_from=state, seed_db=True)

    assert sorted(cloned) == ["bm25_index.parts/seg-0001.json", "graph.db", "graph.pickle", "linked.json"]
    assert (staging / "bm25_index.parts" / "seg-0001.json").read_text() == "{}"
    assert not (staging / "linked.json").is_symlink()  # followed, as shutil.copy2 does
    assert (staging / "linked.json").read_text() == "pickle"


def test_crash_before_publish_keeps_current_and_gc_cleans_up(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    first = _publish(store, "1" * 40, "one")
    store.stage()  # a build that died before publish
    assert (cur := store.current()) is not None and cur.path == first
    assert store.gc() and not [p for p in store.graphs.iterdir() if p.name.startswith(".staging-")]
    assert (cur := store.current()) is not None and cur.path == first


def test_gc_keeps_newest_and_never_current(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    revs = [_publish(store, f"{i}" * 40, str(i)).name for i in range(5)]
    assert store.revisions() == revs
    removed = store.gc(keep=3)
    assert removed == revs[:2] and store.revisions() == revs[2:]
    # CURRENT pointing at an old revision (e.g. a manual rollback) survives GC
    (store.state_dir / CURRENT_FILE).write_text(json.dumps({"rev": revs[2]}))
    _publish(store, "9" * 40, "9")
    (store.state_dir / CURRENT_FILE).write_text(json.dumps({"rev": revs[2]}))
    store.gc(keep=1)
    assert revs[2] in store.revisions()


def test_build_lock_is_exclusive(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    with store.lock():
        with pytest.raises(BuildLocked), RevisionStore(tmp_path / ".code-intel").lock():
            pass
    with store.lock():  # released
        pass


def test_unreadable_current_falls_back_to_nothing(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    store.state_dir.mkdir(parents=True)
    (store.state_dir / CURRENT_FILE).write_text("{not json")
    assert store.current() is None
    (store.state_dir / CURRENT_FILE).write_text(json.dumps({"rev": "gone"}))
    assert store.current() is None


# -- end to end through `code-intel build` ------------------------------------------


def _shop(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    return repo


def _build(repo: Repo, db: Path, *extra: str):
    from code_intel.cli import cli

    return _runner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *extra])


def _symbols(db_file: Path) -> set[str]:
    adapter = KuzuAdapter(db_file)
    adapter.init_db(read_only=True)
    return {row[0] for row in adapter.query("MATCH (n:CodeNode) RETURN n.name")}


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def test_build_succeeds_while_readers_hold_the_graph(tmp_path: Path) -> None:
    """The Kuzu lock bar: two read-only servers stay open across an incremental build."""
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    res = _build(repo, db)
    assert res.exit_code == 0, res.output
    first = resolve_graph(db)

    readers = []
    for _ in range(2):
        adapter = KuzuAdapter(first)
        adapter.init_db(read_only=True)
        readers.append(adapter)

    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    res = _build(repo, db, "--incremental")
    assert res.exit_code == 0, res.output
    assert "Published revision" in res.output

    second = resolve_graph(db)
    assert second != first
    assert "apply_discount" in _symbols(second)
    for adapter in readers:  # old readers keep serving their revision
        names = {row[0] for row in adapter.query("MATCH (n:CodeNode) RETURN n.name")}
        assert "apply_discount" not in names and "Cart" in names


def test_failed_build_publishes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    assert _build(repo, db).exit_code == 0
    store = RevisionStore(db.parent)
    before = store.current()

    def boom(*args, **kwargs):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr("code_intel.cli._build_into", boom)
    res = _build(repo, db)
    assert res.exit_code != 0
    assert store.current() == before
    assert not [p for p in store.graphs.iterdir() if p.name.startswith(".staging-")]


def test_concurrent_build_exits_3(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    with RevisionStore(db.parent).lock():
        res = _build(repo, db)
    assert res.exit_code == 3 and "another build is running" in res.output


def test_legacy_layout_is_read_then_migrated(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    assert _build(repo, db).exit_code == 0
    # Turn it into a pre-revision layout: files directly in the state dir, no CURRENT.
    rev = resolve_graph(db).parent
    for item in rev.iterdir():
        shutil.move(str(item), str(db.parent / item.name))
    shutil.rmtree(db.parent / "graphs")
    (db.parent / CURRENT_FILE).unlink()
    assert resolve_graph(db) == db and "Cart" in _symbols(db)

    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    res = _build(repo, db, "--incremental", "--verbose")
    assert res.exit_code == 0, res.output
    assert "Incremental build complete" in res.output  # seeded from the legacy files
    assert resolve_graph(db) != db and "apply_discount" in _symbols(resolve_graph(db))


def test_current_carries_the_layer2_state(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    staging = store.stage()
    (staging / "manifest.json").write_text(json.dumps({"layer2": "pending"}))
    store.publish(staging, "b" * 40)
    assert json.loads((store.state_dir / CURRENT_FILE).read_text())["layer2"] == "pending"
    _publish(store, "c" * 40, "no layer2 key")
    assert "layer2" not in json.loads((store.state_dir / CURRENT_FILE).read_text())


def _rev(db: Path) -> str:
    return json.loads((db.parent / CURRENT_FILE).read_text())["rev"]


def test_reuse_order_is_the_current_state_then_the_kept_revisions_newest_first(tmp_path: Path) -> None:
    store = RevisionStore(tmp_path / ".code-intel")
    a, b, c = (_publish(store, sha * 40, sha) for sha in "abc")
    assert store.reuse_order() == [c, b, a]
    store.republish(a, "a" * 40)
    assert store.current().path == a and store.reuse_order() == [a, c, b]  # type: ignore[union-attr]


def test_switching_back_to_a_built_commit_publishes_its_revision_again(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    first = repo.git("rev-parse", "HEAD")
    assert _build(repo, db).exit_code == 0
    first_rev = _rev(db)
    repo.write("shop/products/pricing.py", "def price(amount):\n    return amount * 3\n")
    repo.commit("reprice")
    assert _build(repo, db, "--incremental").exit_code == 0
    second_rev = _rev(db)

    repo.git("checkout", "-q", first)
    res = _build(repo, db, "--incremental", "--verbose")
    assert res.exit_code == 0 and "published again" in res.output, res.output
    assert _rev(db) == first_rev and len(RevisionStore(db.parent).revisions()) == 2  # nothing was built
    fresh = tmp_path / "fresh" / "graph.db"
    assert _build(repo, fresh).exit_code == 0
    assert diff_graphs(load_graph(db.parent), load_graph(fresh.parent), all_columns=True).identical

    repo.git("checkout", "-q", "-")  # and back again; --json names the path taken
    res = _build(repo, db, "--incremental", "--json")
    assert res.exit_code == 0, res.output
    reported = json.loads(res.stdout)
    assert reported["mode"] == "reuse" and reported["revision"] == second_rev == _rev(db), reported


def test_a_kept_revision_is_not_reused_for_other_inputs_or_a_dirty_tree(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    first = repo.git("rev-parse", "HEAD")
    assert _build(repo, db).exit_code == 0
    repo.write("shop/products/pricing.py", "def price(amount):\n    return amount * 3\n")
    repo.commit("reprice")
    assert _build(repo, db, "--incremental").exit_code == 0
    repo.git("checkout", "-q", first)

    other_inputs = _build(repo, db, "--incremental", "--exclude", "shop/products/")
    assert other_inputs.exit_code == 0 and "again" not in other_inputs.output, other_inputs.output

    repo.write("shop/products/pricing.py", "def price(amount):\n    return amount * 5\n")  # uncommitted
    dirty = _build(repo, db, "--incremental")
    assert dirty.exit_code == 0 and "again" not in dirty.output, dirty.output
    assert any("amount * 5" in (n.source or "") for n in load_graph(db.parent).iter_nodes())
