"""A review starts from the graphs that this user's builds and reviews made, and from no other: one that somebody else's branch leaves on the
disk can hide what the branch breaks."""

from __future__ import annotations

import errno
import json
import os
import pickle
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.constants import EdgeType
from code_intel.freshness import made_here
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.made_here import MadeHere
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import GraphReader
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, review_cache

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
    with sqlite3.connect(resolve_graph(path / ".code-intel/graph.db")) as graph:
        graph.execute("DELETE FROM Link WHERE type IN ('CALLS', 'IMPORTS')")
    graph.close()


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


def _published(path: Path) -> Path:
    return resolve_graph(path / ".code-intel/graph.db").parent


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
