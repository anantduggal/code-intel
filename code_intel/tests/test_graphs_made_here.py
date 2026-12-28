"""A review starts from the graphs that this user's builds and reviews made, and from no other: one that somebody else's branch leaves on the
disk can hide what the branch breaks."""

from __future__ import annotations

import errno
import json
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel import cli as commands
from code_intel.commands import cli
from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.freshness import copies, made_here
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.made_here import MadeHere
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import GraphReader
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, review_cache
from code_intel.skills import words
from code_intel.tests.differential import as_before_the_sums, build, load_search, stored_db_diff
from pipeline import file_state

QUESTION, UPDATE = ("--incremental", "--for-a-question"), ("--incremental",)
BEFORE, AFTER = "def rate(a):\n    return a\n", "def rate(a, b):\n    return a * b\n"
FILES = {
    "rate.py": BEFORE,
    "cart.py": "from rate import rate\n\n\ndef total():\n    return rate(1)\n",
    **{f"pad/p{i}.py": f"def pad{i}():\n    return {i}\n" for i in range(12)},  # an update of many files is a whole build
    ".gitignore": ".code-intel/\n",
}


def _build(path: Path, *how: str) -> str:
    """What the build did: ``full``, ``incremental``..."""
    done = CliRunner().invoke(cli, ["build", "--repo", str(path), "--db", str(path / ".code-intel/graph.db"), "--json", *how])
    assert done.exit_code == 0, done.output
    return json.loads(done.stdout[done.stdout.index("{") :])["mode"]


def _review(path: Path, *refs: str, cache: Path | None = None) -> tuple[list[int], list[str]]:
    """Who calls the function that the branch changes, on each side; what was said meanwhile."""
    said: list[str] = []
    with SnapshotBuilder(path, cache or review_cache(path), said.append) as builder:
        sides = []
        for ref in refs:
            sides.append(builder.at(ref, seed=sides[-1] if sides else None))
    calls = [side.graph.get_edges(edge_type=EdgeType.CALLS) for side in sides]
    return [sum(edge.target_id == "rate.py:rate:Function" for edge in edges) for edges in calls], said


def _whole_builds(said: list[str]) -> int:
    return sum(line.startswith("Full review build") for line in said)


def _hide_the_call_in_a_build(path: Path) -> None:
    _build(path)
    _take_the_calls_out(path)
    (_published(path) / "sums.json").write_text(json.dumps(made_here.digests_of(_published(path))))  # nothing beside it says so


def _take_the_calls_out(path: Path) -> None:
    with sqlite3.connect(_published(path) / "graph.db") as graph:
        graph.execute("DELETE FROM Link WHERE type IN ('CALLS', 'IMPORTS')")
    graph.close()


def _published(path: Path) -> Path:
    return resolve_graph(path / ".code-intel/graph.db").parent


def _hide_the_call_in_reviews(path: Path) -> None:
    _review(path, "main", "side")
    for file in review_cache(path).glob("*.pickle"):
        with file.open("rb") as f:
            graph, *more = GraphReader(f).load()
        graph.remove_edges(graph.get_edges(edge_type=EdgeType.CALLS))
        file.write_bytes(pickle.dumps((graph, *more), protocol=5))


HIDE: dict[str, Callable[[Path], None]] = {"a build's": _hide_the_call_in_a_build, "a review's": _hide_the_call_in_reviews}


@pytest.fixture
def shop(git_repo):
    """The user's repository, with a branch ``side`` that breaks a call."""
    repo = git_repo("shop")
    for name, text in FILES.items():
        repo.write(name, text)
    repo.commit("a shop")
    repo.git("branch", "-M", "main")
    repo.git("switch", "-qc", "side")
    repo.write("rate.py", AFTER)
    repo.commit("a rate")
    repo.git("switch", "-q", "main")
    return repo


@pytest.fixture(params=HIDE)
def theirs(shop, tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Path]:
    """Another clone, in which somebody made graphs that lack the call; none of it is noted at the user's."""
    path = tmp_path / "theirs"
    shop.git("clone", "-q", str(shop.path), str(path))
    shop.git("-C", str(path), "branch", "-q", "side", "origin/side")
    HIDE[request.param](path)
    yield path


def _commit(repo, at: Path, *add: str) -> None:
    """On ``side``, with what they made, and from there into the user's repository."""
    repo.git("-C", str(at), "symbolic-ref", "HEAD", "refs/heads/side")
    repo.git("-C", str(at), "reset", "-q")
    repo.git("-C", str(at), "checkout", "-q", "side", "--", "rate.py")
    repo.git("-C", str(at), *add)
    repo.git("-C", str(at), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "and a graph")
    repo.git("fetch", "-q", str(at), "+side:side")


def _and_reset(shop, theirs: Path) -> None:
    _commit(shop, theirs, "add", "-f", ".code-intel")
    shop.git("checkout", "-q", "side")
    shop.git("reset", "-q", "main")  # to see the change as open edits
    assert shop.git("ls-files", ".code-intel") == ""


def _stay_there(shop, theirs: Path) -> None:
    _commit(shop, theirs, "add", "-f", ".code-intel")
    shop.git("checkout", "-q", "side")


def _behind_a_link(shop, theirs: Path) -> None:
    (theirs / "tools").mkdir()
    (theirs / ".code-intel").rename(theirs / "tools/kept")
    (theirs / ".code-intel").symlink_to("tools/kept")
    _commit(shop, theirs, "add", "-f", ".code-intel", "tools")
    shop.git("checkout", "-q", "side")


def _as_a_submodule(shop, theirs: Path) -> None:
    inner = theirs / ".code-intel"
    (inner / ".gitignore").unlink(missing_ok=True)
    shop.git("init", "-q", str(inner))
    shop.git("-C", str(inner), "add", "-Af")
    shop.git("-C", str(inner), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "graphs")
    (theirs / ".gitmodules").write_text(f'[submodule "kept"]\n\tpath = .code-intel\n\turl = {inner}\n')
    _commit(shop, theirs, "add", "-f", ".code-intel", ".gitmodules")
    shop.git("checkout", "-q", "side")
    shop.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init")
    shop.git("checkout", "-q", "main")
    assert (shop.path / ".code-intel").is_dir() and shop.git("ls-files", ".code-intel") == ""


def _under_the_names_of_own_ones(shop, theirs: Path) -> None:
    _review(shop.path, "main", "side")
    own = {file.name for file in review_cache(shop.path).iterdir()}
    shutil.copytree(theirs / ".code-intel", shop.path / ".code-intel", dirs_exist_ok=True)
    assert own == {file.name for file in review_cache(shop.path).iterdir()}


@pytest.mark.parametrize("way", [_stay_there, _and_reset, _behind_a_link, _as_a_submodule, _under_the_names_of_own_ones])
def test_a_graph_that_a_branch_brings_hides_nothing(shop, theirs: Path, way: Callable[[object, Path], None]) -> None:
    way(shop, theirs)
    callers, said = _review(shop.path, "main", "side")
    assert callers == [1, 1], said
    assert _review(shop.path, "main", WORKTREE)[0] == [1, 1]


@pytest.mark.parametrize("theirs", ["a build's"], indirect=True)
@pytest.mark.parametrize("how", [QUESTION, UPDATE], ids=["a question", "an update"])
def test_nor_does_what_is_made_of_it(shop, theirs: Path, how: tuple[str, ...]) -> None:
    """Somebody looks at the branch, edits a line, asks, and goes back. The first build reads all files, those after it are updates."""
    _stay_there(shop, theirs)
    for n, mode in enumerate(("full", "incremental", "incremental")):
        shop.write("pad/p1.py", FILES["pad/p1.py"] + f"# {n}\n")
        assert _build(shop.path, *how) == mode
    shop.git("checkout", "-qf", "main")
    assert shop.git("ls-files", ".code-intel") == "" and list((shop.path / ".code-intel/graphs").iterdir())
    callers, said = _review(shop.path, "main", "side")
    assert callers == [1, 1], said


@pytest.mark.parametrize("with_a_graph", [True, False], ids=["beside its graph", "without a graph"])
@pytest.mark.parametrize("how", [QUESTION, UPDATE], ids=["a question", "an update"])
def test_nothing_of_a_brought_manifest_goes_into_an_own_graph(shop, tmp_path: Path, how: tuple[str, ...], with_a_graph: bool) -> None:
    """It says of a good text that nobody could read it. Somebody has that file in the middle of an edit when the first build runs."""
    theirs = tmp_path / "theirs"
    shop.git("clone", "-q", str(shop.path), str(theirs))
    shop.git("-C", str(theirs), "branch", "-q", "side", "origin/side")
    _build(theirs)
    manifest = _published(theirs) / "manifest.json"
    said = json.loads(manifest.read_text())
    said["read_files"]["cart.py"][4] = "unparsed: " + said["read_files"]["cart.py"][4]
    manifest.write_text(json.dumps(said))
    if not with_a_graph:
        (manifest.parent / "graph.db").unlink()
    _stay_there(shop, theirs)
    shop.write("cart.py", FILES["cart.py"] + "def more(\n")
    assert _build(shop.path, *how) == "full"
    shop.write("cart.py", FILES["cart.py"])
    shop.write("pad/p1.py", FILES["pad/p1.py"] + "# mine\n")
    _build(shop.path, *how)
    callers, said = _review(shop.path, "main", "side")
    assert callers == [1, 1], said


@pytest.mark.parametrize("name", ["graph.db-wal", "Graph.db-wal", "GRAPH.DB-WAL"])
def test_a_journal_beside_an_own_graph_changes_nothing(shop, tmp_path: Path, name: str) -> None:
    """The name of a build is no secret: it stands in the log of the action. SQLite applies what lies there once a copy is written to."""
    _build(shop.path)
    own, work = _published(shop.path), tmp_path / "work"
    work.mkdir()
    shutil.copyfile(own / "graph.db", work / "graph.db")
    graph = sqlite3.connect(work / "graph.db", isolation_level=None)
    graph.execute("PRAGMA wal_autocheckpoint=0")
    graph.execute("PRAGMA journal_mode=WAL")
    graph.execute("DELETE FROM Link WHERE type IN ('CALLS', 'IMPORTS')")
    shutil.copyfile(work / "graph.db-wal", own / name)
    graph.close()
    shop.write("pad/p1.py", FILES["pad/p1.py"] + "# mine\n")
    assert _build(shop.path, *QUESTION) == "incremental"
    assert name.lower() not in {file.name.lower() for file in _published(shop.path).iterdir()}
    with sqlite3.connect(_published(shop.path) / "graph.db") as graph:
        assert graph.execute("SELECT count(*) FROM Link WHERE type = 'CALLS'").fetchone()[0]
    graph.close()
    assert _review(shop.path, "main", "side")[0] == [1, 1]


def test_an_own_graph_under_the_name_of_another_commit_is_not_taken(shop) -> None:
    """It is honest, and says that the change changes nothing."""
    cache = review_cache(shop.path)
    _review(shop.path, "main")
    [base] = cache.glob("*.pickle")
    _review(shop.path, "side")
    [head] = {*cache.glob("*.pickle")} - {base}
    shutil.copyfile(base, head)
    with SnapshotBuilder(shop.path, cache) as builder, SnapshotBuilder(shop.path) as alone:
        assert [*builder.at("side").graph.iter_nodes()] == [*alone.at("side").graph.iter_nodes()]


def test_an_own_graph_with_another_manifest_is_not_taken(shop, tmp_path: Path) -> None:
    """The manifest says which files differ from the graph; that of the other side says of this graph: none."""
    _build(shop.path)
    other = tmp_path / "other"
    shop.git("clone", "-q", "-b", "side", str(shop.path), str(other))
    _build(other)
    ours, others = (resolve_graph(path / ".code-intel/graph.db").parent / "manifest.json" for path in (shop.path, other))
    shutil.copyfile(others, ours)
    with SnapshotBuilder(shop.path, review_cache(shop.path)) as builder, SnapshotBuilder(shop.path) as alone:
        assert [*builder.at("side").graph.iter_nodes()] == [*alone.at("side").graph.iter_nodes()]


@pytest.mark.parametrize("linked", [False, True], ids=["the checkout", "a linked worktree"])
@pytest.mark.parametrize("steps", [[()], [(), UPDATE], [(), QUESTION, QUESTION]], ids=["a build", "an update", "two questions"])
def test_an_own_graph_is_taken(shop, tmp_path: Path, steps: list[tuple[str, ...]], linked: bool) -> None:
    path = tmp_path / "linked" if linked else shop.path
    if linked:
        shop.git("worktree", "add", "-q", "--detach", str(path), "main")
    for n, how in enumerate(steps):
        (path / "pad/p1.py").write_text(FILES["pad/p1.py"] + f"# {n}\n")
        assert _build(path, *how) == ("incremental" if how else "full")
    callers, said = _review(path, "main", "side")
    assert callers == [1, 1] and _whole_builds(said) == 0, said
    said = _review(path, "main", "side")[1]
    assert sum(line.startswith("Review graph cache hit") for line in said) == 2, said


def test_a_cache_that_the_caller_names_is_the_callers(shop, tmp_path: Path) -> None:
    _review(shop.path, "main", "side", cache=tmp_path / "kept")
    shutil.rmtree(shop.path / ".git/code-intel", ignore_errors=True)
    assert _whole_builds(_review(shop.path, "main", "side", cache=tmp_path / "kept")[1]) == 0


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that nobody can write in")
def test_where_nothing_can_be_noted_a_review_builds_and_is_right(shop) -> None:
    shop.path.joinpath(".git").chmod(0o500)
    try:
        _build(shop.path)
        callers, said = _review(shop.path, "main", "side")
        shop.write("pad/p1.py", FILES["pad/p1.py"] + "# more\n")
        assert _build(shop.path, *UPDATE) == "incremental"
    finally:
        shop.path.joinpath(".git").chmod(0o700)
    assert callers == [1, 1] and _whole_builds(said) == 1, said


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that nobody can write in")
@pytest.mark.parametrize("by", ["a question", "an update"])
def test_where_nothing_can_be_noted_a_damaged_graph_is_mended(shop, tmp_path: Path, by: str) -> None:
    db = shop.path / ".code-intel/graph.db"
    shop.path.joinpath(".git").chmod(0o500)
    try:
        _build(shop.path)
        assert _build(shop.path, *UPDATE) == "current"
        _take_the_calls_out(shop.path)
        if by == "a question":
            up_to_date(db)
        else:
            _build(shop.path, *UPDATE)
    finally:
        shop.path.joinpath(".git").chmod(0o700)
    build(shop.path, tmp_path / "fresh/graph.db", incremental=False)
    assert not stored_db_diff(db, tmp_path / "fresh/graph.db")


def test_a_graph_from_before_the_sums_is_current_until_its_next_build(shop) -> None:
    """Nothing says that it is damaged, but for a database that cannot be read."""
    _build(shop.path)
    before = _published(shop.path)
    as_before_the_sums(before)
    shutil.rmtree(shop.path / ".git/code-intel")
    assert up_to_date(shop.path / ".code-intel/graph.db").parent == before
    assert _build(shop.path, *UPDATE) == "current"
    os.truncate(before / "graph.db", 5000)
    assert _build(shop.path, *UPDATE) == "full"


@pytest.mark.parametrize("cut", [False, True], ids=["gone", "cut short"])
def test_a_graph_that_lost_its_sums_is_damaged(shop, tmp_path: Path, cut: bool) -> None:
    """Its build kept some and no note, so it is none from before them."""
    _build(shop.path)
    shutil.rmtree(shop.path / ".git/code-intel")
    _take_the_calls_out(shop.path)
    sums = _published(shop.path) / "sums.json"
    os.truncate(sums, 99) if cut else sums.unlink()
    db = shop.path / ".code-intel/graph.db"
    up_to_date(db)
    build(shop.path, tmp_path / "fresh/graph.db", incremental=False)
    assert not stored_db_diff(db, tmp_path / "fresh/graph.db")


def test_the_note_in_the_git_folder_shows_a_graph_to_be_whole(shop) -> None:
    _build(shop.path)
    (_published(shop.path) / "sums.json").unlink()
    assert _build(shop.path, *UPDATE) == "current"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that nobody can write in")
@pytest.mark.parametrize("in_a_row", [1, 4])
def test_two_who_take_turns_and_one_may_not_write_in_the_git_folder(shop, in_a_row: int) -> None:
    """A program in a sandbox, and a server beside it. More updates in a row than graphs are kept: the last noted one stays."""
    git_folder, modes, n = shop.path / ".git", [_build(shop.path)], 0
    for _turn in range(3):
        for allowed in (*[False] * in_a_row, True):
            n += 1
            shop.write("pad/p1.py", FILES["pad/p1.py"] + f"# {n}\n")
            git_folder.chmod(0o700 if allowed else 0o500)
            for folder in (git_folder / "code-intel", git_folder / "code-intel/made-here"):
                folder.chmod(0o700 if allowed else 0o500)
            try:
                modes.append(_build(shop.path, *QUESTION))
            finally:
                git_folder.chmod(0o700)
    assert modes == ["full", *["incremental"] * n]
    assert _whole_builds(_review(shop.path, "main", "side")[1]) == 0


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that nobody can write in")
@pytest.mark.parametrize("again", [True, False], ids=["edited once more", "not touched since"])
def test_what_waits_for_the_next_build_is_said_of_the_graph_that_answers(git_repo, again: bool) -> None:
    """A Rust edit waits. A program in a sandbox built it in; the answer after it starts from the graph before that, which lacks it."""
    repo = git_repo("mixed")
    rust = "pub fn price() -> i32 {\n    1\n}\n"
    for name, text in {**FILES, "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n', "src/lib.rs": rust}.items():
        repo.write(name, text)
    repo.commit("a shop")
    _build(repo.path)
    notes = repo.path / ".git/code-intel/made-here"
    repo.write("src/lib.rs", rust + "\npub fn more() -> i32 {\n    price()\n}\n")
    notes.chmod(0o500)
    try:
        _build(repo.path, *UPDATE)
    finally:
        notes.chmod(0o700)
    if again:
        repo.write("src/lib.rs", rust + "\npub fn most() -> i32 {\n    price()\n}\n")
    repo.write("pad/p1.py", FILES["pad/p1.py"] + "# mine\n")
    said: list[str] = []
    answer = up_to_date(repo.path / ".code-intel/graph.db", tell=said.append)
    with sqlite3.connect(answer) as graph:
        there = {name for (name,) in graph.execute("SELECT name FROM CodeNode WHERE name IN ('more', 'most')")}
    graph.close()
    assert there == {"most" if again else "more"} or "src/lib.rs changed" in " ".join(said), (there, said)


def test_a_sandbox_that_refuses_what_the_rights_allow(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """A program that lives in it alone gets its updates, as where the rights say no."""
    folder = str(shop.path / ".git/code-intel")
    really = os.open

    def refuse(path, flags, *more, **others):
        if flags & os.O_CREAT and str(path).startswith(folder):
            raise PermissionError(errno.EPERM, "not permitted", path)
        return really(path, flags, *more, **others)

    monkeypatch.setattr(os, "open", refuse)
    monkeypatch.setattr(Path, "touch", lambda self, *_a, **_k: refuse(self, os.O_CREAT))
    modes = [_build(shop.path)]
    for n in range(2):
        shop.write("pad/p1.py", FILES["pad/p1.py"] + f"# {n}\n")
        modes.append(_build(shop.path, *QUESTION))
    assert modes == ["full", "incremental", "incremental"]
    assert _review(shop.path, "main", "side")[0] == [1, 1]


def test_who_may_only_read_the_notes_finds_the_own_graphs(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sandbox refuses a new time for a note as it refuses a new note. After more updates in it than graphs are kept, one outside is an update."""
    _build(shop.path)
    notes = str(shop.path / ".git/code-intel")

    def refusing(really):
        def refuse(path, *more, **others):
            if str(path).startswith(notes):
                raise PermissionError(errno.EPERM, "not permitted", str(path))
            return really(path, *more, **others)

        return refuse

    with monkeypatch.context() as inside:
        inside.setattr(os, "utime", refusing(os.utime))
        inside.setattr(os, "replace", refusing(os.replace))
        inside.setattr(Path, "touch", refusing(Path.touch))
        inside.setattr(Path, "write_text", refusing(Path.write_text))
        inside.setattr(MadeHere, "can_note", lambda self: False)  # as the row above has it
        assert _whole_builds(_review(shop.path, "main")[1]) == 0
        for n in range(5):
            shop.write("pad/p1.py", FILES["pad/p1.py"] + f"# {n}\n")
            assert _build(shop.path, *QUESTION) == "incremental"
    shop.write("pad/p1.py", FILES["pad/p1.py"] + "# outside\n")
    assert _build(shop.path, *QUESTION) == "incremental"


@pytest.mark.parametrize("how", [(), UPDATE, QUESTION], ids=["a whole build", "an update", "a question"])
def test_what_a_service_was_paid_for_is_not_thrown_away(shop, how: tuple[str, ...]) -> None:
    """The graph is from before there were notes."""
    _build(shop.path)
    paid = {".enrichment_state.json": b"{}", "embedding_cache_ids.json": b"[]", "embedding_local_cache.npz": b"vectors"}
    for name, content in paid.items():
        (_published(shop.path) / name).write_bytes(content)
    (_published(shop.path) / "Graph.db-wal").write_bytes(b"a journal")
    shutil.rmtree(shop.path / ".git/code-intel")
    before = _published(shop.path)
    shop.write("pad/p1.py", FILES["pad/p1.py"] + "# mine\n")
    assert _build(shop.path, *how) == "full"
    now = _published(shop.path)
    assert now != before and {name: (now / name).read_bytes() for name in paid} == paid
    assert not [file for file in now.iterdir() if "wal" in file.name.lower()]


@pytest.mark.parametrize("sums", [b"[" * 200_000, None], ids=["nested without an end", "a pipe"])
def test_sums_that_a_branch_brings_stop_no_question(shop, sums: bytes | None) -> None:
    _build(shop.path)
    before, brought = _published(shop.path), _published(shop.path) / "sums.json"
    shutil.rmtree(shop.path / ".git/code-intel")
    brought.unlink()
    if sums is None:
        os.mkfifo(brought)
    else:
        brought.write_bytes(sums)
    up_to_date(shop.path / ".code-intel/graph.db")
    assert _published(shop.path) != before


@pytest.mark.parametrize("beside_a_link", [False, True], ids=["in the project", "where nothing may be written"])
@pytest.mark.parametrize("gone", ["the calls", "graph.db", "manifest.json"])
def test_of_a_damaged_graph_what_was_paid_for_is_handed_on(
    shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: str, beside_a_link: bool
) -> None:
    """But for a file that cannot be read, and then the build says so."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    graph = _published(shop.path)
    for name in ("embedding_cache_ids.json", "embedding_local_cache.npz"):
        (graph / name).write_bytes(b"paid for")
    if gone == "the calls":
        _take_the_calls_out(shop.path)
    else:
        (graph / gone).unlink()
    (graph / "embedding_local_cache.npz").chmod(0)
    if beside_a_link:
        (shop.path / ".code-intel").rename(tmp_path / "elsewhere")
        (shop.path / ".code-intel").symlink_to(tmp_path / "elsewhere")
    asked = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(shop.path), "--json"])
    assert [row["name"] for row in json.loads(asked.stdout)["callers"]] == ["total"]
    said = "cannot be read and is not taken over. A build that needs what it holds makes it again; what a service made is paid for again."
    assert f"{graph.name}/embedding_local_cache.npz {said}\n" in asked.stderr
    now = (
        resolve_graph(next((tmp_path / "cache/code-intel/graphs").iterdir()) / "graph.db").parent
        if beside_a_link
        else _published(shop.path)
    )
    assert (now / "embedding_cache_ids.json").read_bytes() == b"paid for" and not (now / "embedding_local_cache.npz").exists()


def test_a_graph_of_another_project_in_the_repository_is_not_taken(git_repo) -> None:
    """Both have a graph under the name of the commit's tree, and only its own is of this one."""
    repo = git_repo("both")
    for project in ("one", "two"):
        for name in ("rate.py", "cart.py"):
            repo.write(f"{project}/{name}", FILES[name].replace("total", project))
    repo.commit("two projects")
    caches = {project: review_cache(repo.path / project) for project in ("one", "two")}
    for project, cache in caches.items():
        with SnapshotBuilder(repo.path / project, cache) as builder:
            builder.at("HEAD")
    [mine], [other] = (list(cache.glob("*.pickle")) for cache in caches.values())
    assert mine.name == other.name
    shutil.copyfile(other, mine)
    with SnapshotBuilder(repo.path / "one", caches["one"]) as builder, SnapshotBuilder(repo.path / "one") as alone:
        assert [*builder.at("HEAD").graph.iter_nodes()] == [*alone.at("HEAD").graph.iter_nodes()]


@pytest.mark.parametrize("kind", ["clone", "linked", "shallow", "folder"])
def test_first_question_in_a_second_checkout(shop, tmp_path, monkeypatch, kind):
    """An identical config moves with the checkout. An uncommitted caller belongs only to the new one."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    shop.write(".code-intel.toml", '[exclude]\npatterns = ["omit/"]\n')
    shop.commit("same settings")
    assert _build(shop.path) == "full"
    original = _published(shop.path)
    old = made_here.digests_of(original)
    shop.write("pad/p1.py", "def changed(): pass\n")
    shop.commit("change one file")
    dest = tmp_path / "second"
    if kind == "linked":
        shop.git("worktree", "add", "-q", "--detach", str(dest), "HEAD")
    elif kind == "folder":
        shutil.copytree(shop.path, dest)
    else:
        flags = ["--depth=1"] if kind == "shallow" else []
        shop.git("clone", "-q", *flags, shop.path.as_uri(), str(dest))
    (dest / "cart.py").write_text(FILES["cart.py"].replace("total", "checkout"))
    publish, modes = commands._publish_build, []

    def record(*args, **kwargs):
        mode, revision = publish(*args, **kwargs)
        modes.append(mode)
        return mode, revision

    monkeypatch.setattr(commands, "_publish_build", record)
    result = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
    assert result.exit_code == 0, result.output
    assert "checkout" in json.dumps(json.loads(result.stdout)["callers"])
    assert modes == ["incremental"]
    assert made_here.digests_of(original) == old


@pytest.mark.parametrize("how", ["rename", "alternate", "copy", "sandbox"])
@pytest.mark.parametrize("exclude", [False, True])
def test_a_project_keeps_its_graph_under_another_path(shop, tmp_path, monkeypatch, how, exclude):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if how == "sandbox":  # no build can leave a note in the Git folder
        monkeypatch.setattr(MadeHere, "can_note", lambda self: False)
        monkeypatch.setattr(MadeHere, "note_build", lambda self, revision, digests: None)
    for name in ("first", "second"):
        shop.write(f"{name}.py", FILES["cart.py"].replace("total", name))
    options = ("--exclude", "first.py", "--exclude", "second.py") if exclude else ()
    _build(shop.path, *options)
    publish, modes = commands._publish_build, []

    def record(*args, **kwargs):
        mode, revision = publish(*args, **kwargs)
        modes.append(mode)
        return mode, revision

    monkeypatch.setattr(commands, "_publish_build", record)
    other = tmp_path / "other"
    other.mkdir()
    previous = shop.path
    for turn in range(4 if how == "alternate" else 1):
        dest = shop.path if turn % 2 else tmp_path / "moved"
        monkeypatch.setenv("HOME", str(home if turn % 2 else other))
        if how == "copy":
            shutil.copytree(previous, dest)
        else:
            previous.rename(dest)
        (dest / "cart.py").write_text(FILES["cart.py"].replace("total", f"edit{turn}"))
        result = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
        assert result.exit_code == 0, result.output
        expected = {f"edit{turn}"} if exclude else {f"edit{turn}", "first", "second"}
        assert {row["name"] for row in json.loads(result.stdout)["callers"]} == expected
        assert modes == ["incremental"] * (turn + 1)
        assert json.loads((_published(dest) / "manifest.json").read_text())["repo_root"] == str(dest)
        previous = dest


@pytest.mark.parametrize("reason", ["settings", "database", "sidecar", "options", "copied notes", "private record", "project cache"])
def test_a_second_checkout_needs_its_own_proof(shop, tmp_path, monkeypatch, reason):
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    _build(shop.path)
    original = _published(shop.path)
    dest = tmp_path / "second"
    if reason == "copied notes":
        shutil.copytree(shop.path, dest)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "another"))
    else:
        shop.git("clone", "-q", str(shop.path), str(dest))
    if reason == "settings":
        (dest / ".code-intel.toml").write_text('[exclude]\npatterns = ["pad/"]\n')
    elif reason in ("database", "copied notes"):
        graph = original if reason == "database" else _published(dest)
        with sqlite3.connect(graph / "graph.db") as db:
            db.execute("DELETE FROM Link WHERE type='CALLS'")
        db.close()
    elif reason == "sidecar":
        (original / "search_manifest.json").write_text("{}")
    elif reason == "options":
        options = original / "build_options.json"
        options.write_text(json.dumps({**json.loads(options.read_text()), "exclude": ["cart.py"]}))
    elif reason == "private record":
        for note in (cache / "code-intel/builds").iterdir():
            note.write_text("{}")
    elif reason == "project cache":
        shutil.copytree(cache, dest / "cache")
        monkeypatch.setenv("XDG_CACHE_HOME", str(dest / "cache"))
    assert _build(dest, *QUESTION) == "full"
    result = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
    assert [row["name"] for row in json.loads(result.stdout)["callers"]] == ["total"]


def test_a_checkout_that_took_a_graph_can_show_that_it_is_whole(shop, tmp_path, monkeypatch):
    """Also without a note: its own build has kept the sums of the files beside them."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("worktree", "add", "-q", "--detach", str(dest), "HEAD")
    assert _build(dest, *QUESTION) == "incremental"
    shutil.rmtree(shop.path / ".git/code-intel")
    assert [_build(dest, *how) for how in (QUESTION, UPDATE)] == ["current", "current"]


def _two_checkouts_and_the_calls_out_of_one(shop, tmp_path: Path, monkeypatch) -> Path:
    """The damaged graph is the newer one."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    whole = tmp_path / "whole"
    shop.git("worktree", "add", "-q", "--detach", str(whole), "HEAD")
    for path in (whole, shop.path):
        _build(path)
    _take_the_calls_out(shop.path)
    return whole


def test_a_new_checkout_passes_over_a_damaged_graph_of_another(shop, tmp_path, monkeypatch):
    _two_checkouts_and_the_calls_out_of_one(shop, tmp_path, monkeypatch)
    dest = tmp_path / "third"
    shop.git("worktree", "add", "-q", "--detach", str(dest), "HEAD")
    first = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
    assert [row["name"] for row in json.loads(first.stdout)["callers"]] == ["total"] and "is damaged: mending" not in first.stderr
    assert _build(dest, *QUESTION) == "incremental"  # neither from its own one in the cache nor from the damaged one


def test_a_damaged_graph_is_mended_from_that_of_another_checkout(shop, tmp_path, monkeypatch):
    whole = _two_checkouts_and_the_calls_out_of_one(shop, tmp_path, monkeypatch)
    shop.write("cart.py", FILES["cart.py"].replace("total", "checkout"))  # what the other one does not have
    before = made_here.digests_of(_published(whole))
    assert _build(shop.path, *QUESTION) == "incremental"
    actual, fresh = _published(shop.path) / "graph.db", tmp_path / "fresh/graph.db"
    build(shop.path, fresh, incremental=False)
    assert not stored_db_diff(actual, fresh)
    assert not any(load_search(actual).diff(load_search(fresh)).values())
    assert made_here.digests_of(_published(whole)) == before


def test_the_first_answer_in_a_copy_includes_a_rust_edit(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    shop.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    shop.write("src/lib.rs", "pub fn fee() -> u32 { 1 }\npub fn order() -> u32 { fee() }\n")
    shop.commit("rust")
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    (dest / "src/lib.rs").write_text("pub fn fee() -> u32 { 1 }\npub fn bill() -> u32 { fee() }\n")
    assert _build(dest, *QUESTION) == "incremental"
    result = CliRunner().invoke(cli, ["callers", "fee", "--repo", str(dest), "--json"])
    assert [row["name"] for row in json.loads(result.stdout)["callers"]] == ["bill"]
    actual = _published(dest) / "graph.db"
    assert _build(dest) == "full"
    fresh = _published(dest) / "graph.db"
    assert not stored_db_diff(actual, fresh)
    assert not any(load_search(actual).diff(load_search(fresh)).values())


@pytest.mark.parametrize("local", [False, True])
def test_one_file_changed_in_a_one_file_project(git_repo, tmp_path, monkeypatch, local):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = git_repo("tiny")
    repo.write("cart.py", FILES["cart.py"])
    repo.commit("tiny")
    _build(repo.path)
    dest = tmp_path / "second"
    if local:
        repo.path.rename(dest)
    else:
        repo.git("clone", "-q", str(repo.path), str(dest))
    (dest / "cart.py").write_text(FILES["cart.py"].replace("total", "checkout"))
    # A local graph keeps the ordinary threshold for a broad change, even after a move.
    assert _build(dest, *QUESTION) == ("full" if local else "incremental")


def test_a_copied_graph_uses_the_config_in_its_new_folder(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    shop.write("specific.toml", '[exclude]\npatterns = ["pad/"]\n')
    shop.commit("settings")
    _build(shop.path, "--config", str(shop.path / "specific.toml"))
    dest = tmp_path / "second"
    shutil.copytree(shop.path, dest)
    (shop.path / "specific.toml").write_text('[exclude]\npatterns = ["cart.py"]\n')
    result = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
    assert [row["name"] for row in json.loads(result.stdout)["callers"]] == ["total"]
    assert json.loads((_published(dest) / "build_options.json").read_text())["config"] == str(dest / "specific.toml")


def test_only_history_changed_in_the_second_checkout(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    for n in range(4):
        for f in ("pad/p1.py", "pad/p2.py"):
            shop.write(f, FILES[f] + f"# {n}\n")
        shop.commit("together")
    _build(shop.path)
    shop.write("README.md", "notes\n")
    shop.commit("notes")
    dest = tmp_path / "second"
    shop.git("clone", "-q", "--depth=1", shop.path.as_uri(), str(dest))
    with monkeypatch.context() as check:
        check.setattr(GraphStore, "read", lambda _: pytest.fail("no source changed"))
        assert _build(dest, *QUESTION) == "incremental"
    actual = _published(dest) / "graph.db"
    assert json.loads((actual.parent / "search_manifest.json").read_text())["source_roots"] == {"": str(dest)}
    assert _build(dest) == "full"
    fresh = _published(dest) / "graph.db"
    assert not stored_db_diff(actual, fresh)
    assert not any(load_search(actual).diff(load_search(fresh)).values())


def test_a_copy_leaves_older_build_answers_in_the_original_checkout(shop, tmp_path, monkeypatch):
    """An identical checkout can publish its copy without ever running the search writer."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    def older_build(staging):
        (staging / "hot_graph.json").write_text("{}")
        return made_here.keep_sums(staging)

    with monkeypatch.context() as old:
        old.setattr(commands, "keep_sums", older_build)
        _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    assert _build(dest, *QUESTION) == "incremental"
    assert (_published(shop.path) / "hot_graph.json").read_text() == "{}"
    assert not (_published(dest) / "hot_graph.json").exists()


@pytest.mark.parametrize("sums", ["beside it", "in the note alone"])
def test_a_file_that_this_version_leaves_out_makes_no_private_copy_a_damaged_one(shop, tmp_path, monkeypatch, sums):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    graph = _published(shop.path)
    (graph / "hot_graph.json").write_text("{}")
    MadeHere(shop.path).note_build(graph.name, made_here.keep_sums(graph))
    if sums != "beside it":
        as_before_the_sums(graph)
        MadeHere(shop.path).note_build(graph.name, made_here.digests_of(graph))
    (shop.path / ".code-intel").rename(tmp_path / "elsewhere")
    (shop.path / ".code-intel").symlink_to(tmp_path / "elsewhere")
    shop.write("cart.py", FILES["cart.py"].replace("total", "checkout"))
    asked = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(shop.path), "--json"])
    assert [row["name"] for row in json.loads(asked.stdout)["callers"]] == ["checkout"]
    assert asked.stderr == "The code changed since the graph was built: updating it...\n"
    [state] = (tmp_path / "cache/code-intel/graphs").iterdir()
    assert [json.loads(line)["incremental"] for line in (state / "freshness.jsonl").read_text().splitlines()] == [True]
    assert not list(state.rglob("hot_graph.json"))


def test_only_words_of_changed_files_are_read_again(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)  # old enough for both builds to trust a stamp
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    (dest / "cart.py").write_text(FILES["cart.py"].replace("total", "checkout"))
    read, original = [], words.words_of

    def count(data, path):
        read.append(path)
        return original(data, path)

    monkeypatch.setattr(words, "words_of", count)
    assert _build(dest, *QUESTION) == "incremental"
    assert "cart.py" in read and "rate.py" not in read


def test_a_copy_has_the_permissions_of_a_plain_build(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    assert _build(dest, *QUESTION) == "incremental"
    assert _published(dest).stat().st_mode == _published(shop.path).stat().st_mode


def test_the_next_build_clears_a_copy_left_by_a_dead_process(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    script = """
import os
from code_intel.cli import cli
from code_intel.freshness import copies
copy = copies.clone_or_copy
def stop(source, target):
    copy(source, target)
    os._exit(7)
copies.clone_or_copy = stop
cli()
"""
    args = ["build", "--repo", str(dest), "--db", str(dest / ".code-intel/graph.db"), "--incremental"]
    stopped = subprocess.run([sys.executable, "-c", script, *args], timeout=60)
    assert stopped.returncode == 7
    assert _build(dest, *QUESTION) == "incremental"
    published = _published(dest)
    assert list(published.parent.iterdir()) == [published]


def test_an_interrupted_copy_never_replaces_the_published_graph(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _build(shop.path)
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    shutil.copytree(shop.path / ".code-intel", dest / ".code-intel")
    before = _published(dest)
    original = made_here.digests_of(before)
    copy = copies.clone_or_copy

    def interrupt(source, target):
        copy(source, target)
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(copies, "clone_or_copy", interrupt)
        result = CliRunner().invoke(cli, ["build", "--repo", str(dest), "--db", str(dest / ".code-intel/graph.db"), "--incremental"])
        assert result.exit_code != 0
    assert _published(dest) == before and made_here.digests_of(before) == original
    assert list(before.parent.iterdir()) == [before]
    assert _build(dest, *QUESTION) == "incremental"


@pytest.mark.parametrize("external", [False, True])
def test_a_frontend_moves_only_inside_the_project(shop, tmp_path, monkeypatch, external):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    web = shop.path / "web"
    web.mkdir()
    shop.git("-C", str(web), "init", "-q")
    (web / "price.ts").write_text("export const price = 1\n")
    shop.git("-C", str(web), "add", "price.ts")
    shop.git("-C", str(web), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "web")
    _build(shop.path, "--frontend", str(web))
    dest = tmp_path / "second"
    shutil.copytree(shop.path, dest)
    frontend = web if external else dest / "web"
    assert _build(dest, *QUESTION, "--frontend", str(frontend)) == "incremental"
    actual = _published(dest) / "graph.db"
    assert json.loads((actual.parent / "search_manifest.json").read_text())["source_roots"]["frontend/"] == str(frontend)
    assert _build(dest, "--frontend", str(frontend)) == "full"
    fresh = _published(dest) / "graph.db"
    assert not stored_db_diff(actual, fresh)
    assert not any(load_search(actual).diff(load_search(fresh)).values())


@pytest.mark.parametrize("where", ["local", "included", "conditional", "worktree"])
def test_two_clones_find_the_latest_build_after_a_change_of_origin(shop, tmp_path, monkeypatch, where):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    origin = tmp_path / "origin"
    shop.git("clone", "-q", "--bare", str(shop.path), str(origin))
    scope = ["--local"]
    if where == "worktree":
        shop.git("config", "extensions.worktreeConfig", "true")
        scope = ["--worktree"]
    elif where in ("included", "conditional"):
        included = str(tmp_path / "remote.cfg")
        key = "include.path" if where == "included" else f"includeIf.gitdir:{shop.path}/.git.path"
        shop.git("config", key, included)
        scope = ["--file", included]
    shop.git("config", *scope, "remote.origin.url", str(tmp_path / "first"))
    _build(shop.path)
    shop.git("config", *scope, "remote.origin.url", str(origin))
    assert shop.git("config", "--get", "remote.origin.url").strip() == str(origin)
    shop.write("cart.py", FILES["cart.py"].replace("total", "checkout"))
    shop.commit("changed")
    assert _build(shop.path, *UPDATE) == "incremental"
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(origin), str(dest))
    assert _build(dest, *QUESTION) == "incremental"
    result = CliRunner().invoke(cli, ["callers", "rate", "--repo", str(dest), "--json"])
    assert [row["name"] for row in json.loads(result.stdout)["callers"]] == ["total"]


def test_a_diverged_clone_without_the_original_commit(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    dest = tmp_path / "second"
    shop.git("clone", "-q", str(shop.path), str(dest))
    shop.write("pad/p1.py", "def first(): pass\n")
    shop.commit("only in the first")
    _build(shop.path)
    (dest / "pad/p2.py").write_text("def second(): pass\n")
    shop.git("-C", str(dest), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "only in the second")
    assert _build(dest, *QUESTION) == "incremental"
    actual = _published(dest) / "graph.db"
    assert _build(dest) == "full"
    assert not stored_db_diff(actual, _published(dest) / "graph.db")


def test_the_notes_have_an_end(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(made_here, "_MOST", 10)
    notes = MadeHere(shop.path)
    for n in range(10):
        notes.note("a", str(n))
        note = notes._note_of("a", str(n))
        assert note is not None
        os.utime(note, ns=(n, n))
    assert notes.holds("a", "0")  # which is a use of it
    notes.note("a", "new")
    assert [n for n in [*map(str, range(10)), "new"] if notes.holds("a", n)] == ["0", "7", "8", "9", "new"]
