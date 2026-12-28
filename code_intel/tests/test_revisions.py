"""Graph revisions: atomic publish, build lock, GC, legacy layout, builds while readers are open."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.agent.augmentation import _setup_prompt_once
from code_intel.commands import cli
from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import (
    CURRENT_FILE,
    GRAPHS_DIR,
    BuildLocked,
    LinkedState,
    RevisionStore,
    graph_dir,
    refuse_links,
    resolve_graph,
    state_dir_of,
    state_of,
)
from code_intel.freshness.seen import NOTE
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.review.snapshot import commit_side
from code_intel.tests.differential import INITIAL_FILES, Repo, as_it_was
from code_intel.tests.test_cli_touches import _runner  # keeps stderr apart from stdout on every supported click
from pipeline.fingerprint import BuildManifest, resolve_repo_root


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
    store = RevisionStore(tmp_path / ".code-intel")
    built = store.stage()
    for name in ("manifest.json", "text_representations.json", "graph.db", "graph.db.wal"):
        (built / name).write_text(name)
    (built / "embedding_index").mkdir()
    (built / "embedding_index" / "vectors.json").write_text("[]")
    store.publish(built, "a" * 40)

    staging = store.stage(seed_from=store.input_dir())
    seeded = {p.name for p in staging.iterdir()}
    assert seeded == {"manifest.json", "text_representations.json", "embedding_index"}
    assert (staging / "embedding_index" / "vectors.json").read_text() == "[]"
    assert len(store.revisions()) == 1  # staging is never a revision


def test_a_build_copies_nothing_that_a_question_beside_it_takes_away_again(tmp_path: Path) -> None:
    """Two questions at once after an edit: one builds from the graph's folder while the other writes its note there."""
    graph = tmp_path / "before"
    (graph / f"{NOTE}k3x9").mkdir(parents=True)
    for name in ("bm25_index.json", NOTE, f"{NOTE}m75m84", f"{NOTE}k3x9/name"):
        (graph / name).write_text("{}")
    staging = RevisionStore(tmp_path / ".code-intel").stage(seed_from=graph)
    assert [p.name for p in staging.iterdir()] == ["bm25_index.json"]


def test_staging_clones_every_seeded_file_including_those_in_segment_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every seeded file goes through clone_or_copy, so a copy-on-write file system shares the blocks.

    A plain copy of Django's sidecars (then with the pickled graph, now without) cost about 0.1 s per incremental build.
    """
    from code_intel.freshness import revisions

    state, before = tmp_path / ".code-intel", tmp_path / "before"
    (before / "bm25_index.parts").mkdir(parents=True)
    (before / "bm25_index.parts" / "seg-0001.json").write_text("{}")
    (before / "manifest.json").write_text("{}")
    (before / "graph.db").write_text("db")
    clone, cloned = revisions.clone_or_copy, []

    def spy(src: Path, dst: Path) -> str:
        cloned.append(Path(*dst.relative_to(state / "graphs").parts[1:]).as_posix())  # its path inside staging
        return clone(src, dst)

    monkeypatch.setattr(revisions, "clone_or_copy", spy)
    staging = RevisionStore(state).stage(seed_from=before, seed_db=True)

    assert sorted(cloned) == ["bm25_index.parts/seg-0001.json", "graph.db", "manifest.json"]
    assert (staging / "bm25_index.parts" / "seg-0001.json").read_text() == "{}"


@pytest.mark.parametrize("name", ["graph.db", "shop.db"])
def test_only_an_update_starts_with_a_copy_of_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """A full build writes a new one, whatever ``--db`` calls it."""
    from code_intel.freshness import revisions
    from code_intel.freshness.made_here import MadeHere, digests_of

    repo = _shop(tmp_path)
    db = tmp_path / "state" / name
    assert _build(repo, db).exit_code == 0
    assert not (graph_dir(db) / "hot_graph.json").exists()
    (graph_dir(db) / "graph.pickle").write_bytes(b"the graph a second time, as an older version kept it")
    (graph_dir(db) / "hot_graph.json").write_text("the answers for a few symbols, as an older version kept them")
    clone, copied = revisions.clone_or_copy, []
    monkeypatch.setattr(revisions, "clone_or_copy", lambda src, dst: copied.append(dst.name) or clone(src, dst))
    assert _build(repo, db).exit_code == 0
    assert "manifest.json" in copied and "graph.db" not in copied and "graph.pickle" not in copied
    assert not (graph_dir(db) / "hot_graph.json").exists()
    copied.clear()
    (graph_dir(db) / "hot_graph.json").write_text("the same, before an update")
    MadeHere(repo.path).note_build(graph_dir(db).name, digests_of(graph_dir(db)))  # which says that its build wrote all of these
    repo.write("shop/added_here.py", "def added_here():\n    return 1\n")
    repo.commit("one more file")
    assert _build(repo, db, "--incremental").exit_code == 0
    assert copied.count("graph.db") == 1 and not (graph_dir(db) / "hot_graph.json").exists()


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


def _others_work(folder: Path) -> dict[Path, str]:
    """Five folders of somebody else in ``folder``."""
    for name in ("2024", "charts", "old", "sales", ".staging-area"):
        (folder / name).mkdir(parents=True)
        (folder / name / "data.csv").write_text(name)
    return _files(folder)


def _files(folder: Path) -> dict[Path, str]:
    return {file: file.read_text() for file in sorted(folder.rglob("*")) if file.is_file()}


def test_a_build_never_deletes_a_folder_it_did_not_make(tmp_path: Path) -> None:
    """``--db`` may name any folder, also one where ``graphs/`` holds somebody's own work."""
    repo = _shop(tmp_path)
    db = tmp_path / "work" / "graph.db"
    theirs = _others_work(db.parent / "graphs")
    assert _build(repo, db).exit_code == 0
    assert [str(file) for file, text in theirs.items() if not file.is_file() or file.read_text() != text] == []
    assert RevisionStore(db.parent).revisions() == [_rev(db)]  # nor is one of them read as a graph


A_GRAPH = "graphs/20260101T000000000000Z-abc"


@pytest.mark.parametrize(
    "link", ["", "graphs", "build.lock", "review-cache", A_GRAPH, f"{A_GRAPH}/graph.db", f"{A_GRAPH}/bm25_index.parts/seg.json"]
)
def test_a_build_writes_nothing_where_a_link_of_the_repository_leads(tmp_path: Path, link: str) -> None:
    repo = _shop(tmp_path)
    outside, state = tmp_path / "outside", repo.path / ".code-intel"
    theirs = _others_work(outside)
    (state / link).parent.mkdir(parents=True, exist_ok=True)
    (state / link).symlink_to(outside / "new.txt" if Path(link).suffix else outside)
    repo.commit("a link")
    for how in ([], ["--incremental"]):
        result = _build(repo, state / "graph.db", *how)
        assert result.exit_code == 1 and f"{state / link} is a link" in result.output, result.output
    assert _files(outside) == theirs


def test_worktrees_can_share_a_graph_through_a_link(tmp_path: Path) -> None:
    """Every question is answered through the link; a build there is refused, and changes nothing for the other worktree."""
    from code_intel.cli import cli

    repo = _shop(tmp_path)
    repo.write(".gitignore", ".code-intel\n")
    repo.commit("ignore")
    assert _build(repo, repo.path / ".code-intel" / "graph.db").exit_code == 0
    second = tmp_path / "second"
    repo.git("worktree", "add", "-q", str(second))
    (second / ".code-intel").symlink_to(repo.path / ".code-intel")
    shared = second / ".code-intel" / "graph.db"
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    assert _build(repo, repo.path / ".code-intel" / "graph.db").exit_code == 0  # the second worktree's own graph is kept beside it
    before = _rev(shared)
    found = _runner().invoke(cli, ["where", "Cart", "--db", str(shared)])
    assert found.exit_code == 0 and "shop/cart/" in found.output, found.output
    for how in ([], ["--incremental"]):
        result = _runner().invoke(cli, ["build", "--repo", str(second), "--db", str(shared), *how])
        assert result.exit_code == 1 and f"{shared.parent} is a link" in result.output, result.output
    assert _rev(shared) == before and len(RevisionStore(shared.parent).revisions()) == 2


def test_a_folder_that_the_user_names_may_be_a_link_and_hold_links(tmp_path: Path) -> None:
    """As ``--db /tmp/shop.db`` is on macOS. Only what bears our names is asked there."""
    folder, db = tmp_path / "real", tmp_path / "short" / "graph.db"
    _others_work(folder / "graphs")
    db.parent.symlink_to(folder)
    for link in ("latest", "graphs/latest", "graphs/charts/latest"):
        (folder / link).symlink_to(folder / "graphs" / "old")
    assert _build(_shop(tmp_path), db).exit_code == 0
    assert "Cart" in _symbols(resolve_graph(db))
    for link in (A_GRAPH, f"{A_GRAPH}/seg.json", "freshness.jsonl", "CURRENT", "build.lock"):
        (folder / link).unlink(missing_ok=True)
        (folder / link).parent.mkdir(exist_ok=True)
        (folder / link).symlink_to(folder / "graphs" / "old")
        with pytest.raises(LinkedState, match=link):
            refuse_links(db.parent)
        (folder / link).unlink()
    refuse_links(db.parent)


def test_what_another_build_takes_away_ends_no_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It publishes its folder, or clears an old graph, between the listing of the folder above and the look into this one."""
    store, look = RevisionStore(tmp_path / ".code-intel"), os.scandir
    first, second = _publish(store, "a" * 40, "first"), _publish(store, "b" * 40, "second")
    staging = store.stage()
    (staging / "bm25_body.parts").mkdir()
    going = [staging / "bm25_body.parts"]

    def just_gone(folder: Path) -> Iterator[os.DirEntry[str]]:
        if folder in going:
            going.remove(folder)
            shutil.move(folder, tmp_path / f"gone-{len(going)}")
        return look(folder)

    monkeypatch.setattr(os, "scandir", just_gone)
    refuse_links(store.state_dir)
    assert not going
    going.append(staging)
    for revision in (first, second):  # the one that is looked at last, whichever it is, holds a link
        (revision / "graph.db").symlink_to(tmp_path)
        with pytest.raises(LinkedState, match=r"graph\.db"):
            refuse_links(store.state_dir)
        (revision / "graph.db").unlink()

    listed = Path.iterdir

    def just_cleared(folder: Path) -> Iterator[Path]:
        if folder == first and first.exists():
            shutil.rmtree(first)
        return listed(folder)

    monkeypatch.setattr(os, "scandir", look)
    monkeypatch.setattr(Path, "iterdir", just_cleared)
    assert store.reuse_order() == [second] and store.revisions() == [second.name]


@pytest.mark.parametrize("place", ["../../outside", "../../outside/charts", "/", "..", ".", "", "charts"])
def test_current_names_only_a_folder_that_a_build_made(tmp_path: Path, place: str) -> None:
    store = RevisionStore(tmp_path / "repo" / ".code-intel")
    _others_work(tmp_path / "outside")
    (tmp_path / "outside" / "graph.db").write_text("")
    _others_work(store.graphs)
    (store.state_dir / CURRENT_FILE).write_text(json.dumps({"rev": place}))
    assert store.current() is None and store.reuse_order() == []
    assert list(store.stage(seed_from=store.input_dir()).iterdir()) == []


def test_a_project_beside_the_database_is_not_taken_for_an_old_graph(tmp_path: Path) -> None:
    """A web project has a ``manifest.json`` of its own: the build took its folder for a graph and copied all of it."""
    repo = _shop(tmp_path)
    repo.write("manifest.json", '{"name": "a web app"}')
    repo.write("assets/logo.svg", "<svg/>")
    repo.commit("a web app")
    db = repo.path / "shop.db"
    assert _build(repo, db).exit_code == 0
    assert not (resolve_graph(db).parent / "assets").exists()


def test_what_an_interrupted_build_or_clean_up_left_is_deleted(tmp_path: Path) -> None:
    """Whichever of its files are still in the folder, or none."""
    store = RevisionStore(tmp_path / ".code-intel")
    revs = [_publish(store, f"{i}" * 40, str(i)) for i in range(5)]
    left = [revs[0], revs[1], store.stage()]
    for folder in left:
        for file in folder.iterdir():
            file.unlink()
    for folder in left[1:]:
        (folder / "graph.db").write_text("half of it")
    assert sorted(store.gc()) == sorted(folder.name for folder in left)
    assert sorted(p.name for p in store.graphs.iterdir()) == [rev.name for rev in revs[2:]]


def test_a_build_into_the_folder_of_a_revision_does_not_hide_the_next_ones(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    assert _build(repo, db).exit_code == 0
    assert _build(repo, resolve_graph(db)).exit_code == 0
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("add discount")
    assert _build(repo, db).exit_code == 0
    assert resolve_graph(db).is_file() and "apply_discount" in _symbols(resolve_graph(db))


def test_git_does_not_show_our_folder(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = repo.path / ".code-intel" / "graph.db"
    assert _build(repo, db).exit_code == 0
    assert _build(repo, repo.path / "graphs" / "one.db").exit_code == 0  # its state is graphs/one.db.code-intel/
    assert repo.git("status", "--porcelain") == ""
    assert "nothing to build" in _build(repo, db, "--incremental").output

    (db.parent / ".gitignore").write_text("!CURRENT\n")  # the user's word stands
    assert _build(repo, db).exit_code == 0
    assert (db.parent / ".gitignore").read_text() == "!CURRENT\n"


@pytest.mark.parametrize("folder", [".", "notes", "notes.code-intel"])
@pytest.mark.parametrize("there", [True, False])
def test_a_folder_that_the_user_named_gets_no_gitignore(tmp_path: Path, folder: str, there: bool) -> None:
    """``*`` would hide the user's own new files, in the repository itself or in a folder that only sounds like ours."""
    repo = _shop(tmp_path)
    draft = repo.path / folder / "draft.txt"
    if there:
        repo.write(f"{folder}/draft.txt", "mine")
    assert _build(repo, repo.path / folder / "graph.db").exit_code == 0
    draft.write_text("mine")
    assert not (repo.path / folder / ".gitignore").exists()
    assert f"?? {draft.relative_to(repo.path)}" in repo.git("status", "--porcelain", "-uall").splitlines()


@pytest.mark.parametrize("by", ["the review's cache", "the hook that says there is no graph"])
def test_whoever_makes_our_folder_first_keeps_it_out_of_git(tmp_path: Path, by: str) -> None:
    repo = _shop(tmp_path)
    if by == "the review's cache":
        cache = repo.path / ".code-intel" / "review-cache"
        commit_side(repo.path, repo.git("rev-parse", "HEAD"), repo.path, cache, "v1", lambda line: None)
        assert list(cache.glob("*.pickle"))
    else:
        assert _setup_prompt_once(str(repo.path))
    assert (repo.path / ".code-intel").is_dir() and repo.git("status", "--porcelain") == ""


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
    adapter = GraphStore(db_file)
    adapter.init_db(read_only=True)
    return {row[0] for row in adapter.query("SELECT n.name FROM CodeNode n")}


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def test_build_succeeds_while_readers_hold_the_graph(tmp_path: Path) -> None:
    """No lock between readers and a writer: two read-only servers stay open across an incremental build."""
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    res = _build(repo, db)
    assert res.exit_code == 0, res.output
    first = resolve_graph(db)

    readers = []
    for _ in range(2):
        adapter = GraphStore(first)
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
        names = {row[0] for row in adapter.query("SELECT n.name FROM CodeNode n")}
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
    assert resolve_graph(db) != db and "apply_discount" in _symbols(resolve_graph(db))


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


# -- several graphs in one folder ---------------------------------------------------


def _project(folder: Path, name: str, files: int = 6) -> Repo:
    repo = Repo(folder / name)
    for i in range(files):
        repo.write(f"m{i}.py", f"def {name}_{i}():\n    return {i}\n")
    repo.commit(name)
    return repo


def _grows(repo: Repo, what: str) -> None:
    repo.write(f"{what}.py", f"def {what}():\n    return 1\n")
    repo.commit(what)


def _beside(db: Path) -> tuple[str, set[str]]:
    """What lies beside a graph: the project that it is of, and the functions that the search knows."""
    manifest = BuildManifest.load(graph_dir(db))
    assert manifest is not None and manifest.repo_root is not None
    found = {name for _, _, name, kind, *_ in json.loads((graph_dir(db) / "symbols.json").read_text())["entries"] if kind == "Function"}
    return Path(manifest.repo_root).name, found


def _seen(db: Path) -> tuple[str, set[str]]:
    """The same, and the graph has these functions, too."""
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        assert _beside(db)[1] == {row[0] for row in store.query("SELECT name FROM CodeNode WHERE kind = 'Function'")}
    return _beside(db)


def test_two_projects_have_their_graphs_in_one_folder(tmp_path: Path) -> None:
    """Each name answers with its own project, whoever built last, and is updated from its own last build."""
    one, two = _project(tmp_path, "one"), _project(tmp_path, "two")
    dbs = {repo: tmp_path / "graphs" / f"{repo.path.name}.db" for repo in (one, two)}
    names = {repo: {f"{repo.path.name}_{i}" for i in range(6)} for repo in (one, two)}
    for repo, db in dbs.items():
        assert _build(repo, db).exit_code == 0
    for turn, repo in enumerate((two, one, two)):
        _grows(repo, f"{repo.path.name}_more{turn}")
        names[repo].add(f"{repo.path.name}_more{turn}")
        with RevisionStore(state_of(dbs[one if repo is two else two])).lock():  # the other one is building
            built = _build(repo, dbs[repo], "--incremental", "--verbose")
        assert built.exit_code == 0 and "Incremental build complete" in built.output and "falling back" not in built.output, built.output
        for each, db in dbs.items():
            assert _seen(db) == (each.path.name, names[each])
    assert "nothing to build" in _build(one, dbs[one], "--incremental").output


def test_graphs_from_when_all_names_shared_one_state(tmp_path: Path) -> None:
    one, two = _project(tmp_path, "one"), _project(tmp_path, "two")
    folder = tmp_path / "graphs"
    dbs = {repo: folder / f"{repo.path.name}.db" for repo in (one, two)}
    for repo, db in dbs.items():
        assert _build(repo, db).exit_code == 0
    before = {repo: _seen(db) for repo, db in dbs.items()}
    as_it_was(folder, "one.db", "two.db")
    assert {repo: _beside(db) for repo, db in dbs.items()} == before  # one.db by its own last build, not by the copy in the other
    for repo, db in dbs.items():
        _grows(repo, "more")
        built = _build(repo, db, "--incremental", "--verbose")
        assert "falling back to full build" in built.output, built.output  # none that is this name's own
        assert "more" in _seen(db)[1]
        assert {each: (_beside(at)[0], _beside(at)[1] - {"more"}) for each, at in dbs.items()} == before
    assert list((folder / GRAPHS_DIR).iterdir()) == []  # both have a state of their own, so nothing waits here


def test_a_graph_of_which_only_a_copy_is_left(tmp_path: Path) -> None:
    """Three builds of another name had removed its own revision. It is found, which no version since can read, and goes only
    when the name has a new one. What lies beside it is never taken for its own."""
    one, two = _project(tmp_path, "one"), _project(tmp_path, "two")
    for repo in (one, two):  # both have a price, each with a test of its own
        repo.write("shop.py", "def price():\n    return 1\n")
        repo.write(f"tests/test_{repo.path.name}.py", "from shop import price\n\n\ndef test_price():\n    assert price() == 1\n")
        repo.commit("a price")
    folder = tmp_path / "graphs"
    for repo in (one, two):
        assert _build(repo, folder / f"{repo.path.name}.db").exit_code == 0
    own, other = as_it_was(folder, "one.db", "two.db")
    shutil.rmtree(own)
    assert resolve_graph(folder / "one.db") == other / "one.db"
    assert RevisionStore(state_of(folder / "one.db")).input_dir() is None  # what lies beside the copy is of the other one
    for db in (folder / "one.db", other / "one.db"):  # by its name, and as a reader has it that opened it
        assert not (graph_dir(db) / "manifest.json").exists() and resolve_repo_root(db) != two.path.resolve()
    for failed in (False, True):  # also when a first build began, which makes the state directory, and did not end well
        if failed:
            with (store := RevisionStore(state_of(folder / "one.db"))).lock():
                store.discard(store.stage())
        with pytest.raises(UnreadableDatabase, match="Run `code-intel build`"):
            create_mcp_server(folder / "one.db")
        planned = _runner().invoke(cli, ["plan", "one_1 is wrong", "--db", str(folder / "one.db")])
        assert planned.exit_code == 1 and "Run `code-intel build`" in planned.output, planned.output
    assert _build(two, folder / "two.db").exit_code == 0 and (other / "one.db").exists()
    one.write("shop.py", "def price():\n    return 7\n")
    impact = _runner().invoke(cli, ["diff-impact", "--db", str(folder / "one.db"), "--repo", str(one.path)])
    assert "tests/test_one.py" in impact.output and "test_two" not in impact.output, impact.output
    server = create_mcp_server(folder / "one.db", repo_path=one.path)
    known, foreign = (str(asyncio.run(server.call_tool("search", {"query": name}))) for name in ("one_1", "two_1"))
    assert "one_1 [m1.py:1]" in known and "two_1 [m1.py:1]" not in foreign
    assert _build(one, folder / "one.db").exit_code == 0 and not other.exists()


def test_the_default_name_among_others_that_shared_its_state(tmp_path: Path) -> None:
    repo = _project(tmp_path, "one")
    folder = repo.path / ".code-intel"
    assert _build(repo, folder / "graph.db").exit_code == _build(repo, folder / "shop.db").exit_code == 0
    kept = RevisionStore(folder).current()
    assert kept is not None and state_of(folder / "graph.db") == folder and resolve_graph(folder / "graph.db") == kept.path / "graph.db"
    [other] = as_it_was(folder, "shop.db")  # the last build was one of the other name: CURRENT names that one
    assert resolve_graph(folder / "graph.db") == kept.path / "graph.db" and resolve_graph(folder / "shop.db") == other / "shop.db"
    assert "nothing to build" in _build(repo, folder / "graph.db", "--incremental").output
    assert _build(repo, folder / "shop.db").exit_code == 0 and not other.exists()  # CURRENT names one that is gone now
    assert (
        resolve_graph(folder / "graph.db") == kept.path / "graph.db"
        and "nothing to build" in _build(repo, folder / "graph.db", "--incremental").output
    )
