"""Git observations through the real build, including launches inside helpers."""

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel import cli
from code_intel.constants import EdgeType
from code_intel.freshness import ask, current
from code_intel.freshness.revisions import RevisionStore
from code_intel.tests.conftest import GitRepo
from code_intel.tests.differential import build, load, load_search, stored_db_diff
from pipeline import coupling, git_head, scan
from pipeline.fingerprint import BuildManifest
from search import embeddings


def _project(tmp_path: Path) -> GitRepo:
    repo = GitRepo(tmp_path / "repo")
    repo.write("prices.py", "def total(x):\n    return x + 1\n")
    repo.write("basket.py", "from prices import total\n\ndef due(x):\n    return total(x)\n")
    repo.write("app.py", "from basket import due\n\ndef main():\n    return due(2)\n")
    repo.write("extra.py", "def identity(x):\n    return x\n")
    repo.commit("base")
    return repo


_APART = {
    "shop/__init__.py": "",
    "shop/till.py": "OPEN = 1\n",
    "shop/cart.py": "from shop import till\n",
    "docs/conf.py": "def setup(app):\n    return app\n",  # nothing imports it: dead-code asks what launches it
}


@pytest.mark.parametrize("more", [{}, _APART], ids=["code alone", "a file apart from the code"])
def test_one_committed_edit_starts_git_at_most_eleven_times(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, more: dict[str, str]) -> None:
    repo = _project(tmp_path)
    for name, text in more.items():
        repo.write(name, text)
    if more:
        repo.commit("more")
    db = tmp_path / "state" / "graph.db"
    build(repo.path, db, incremental=False)
    repo.write("prices.py", "def total(x):\n    return x + 12\n")
    head = repo.commit("one change")
    started: list[str] = []
    popen = subprocess.Popen

    def observe(argv, *args, **kwargs):
        child = popen(argv, *args, **kwargs)
        if Path(argv[0]).name == "git":
            started.append(argv[1])
        return child

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", observe)
        said = build(repo.path, db, incremental=True)
        assert "Writing what changed to the database..." in said and "Incremental build complete" in said, said
        assert len(started) <= 7 + 4, started  # four for the note of the next question; the look before it asks git nothing
        started.clear()
        assert "Nothing changed" in build(repo.path, db, incremental=True)
        assert "log" not in started

    _check_published(repo, db, head)


def test_the_comparison_before_an_answer_asks_git_once_for_each_thing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Where a question waits only for some languages the commit makes no difference."""
    repo, db = _project(tmp_path), tmp_path / "state" / "graph.db"
    repo.write("a.rs", "pub fn a() {}\n")
    repo.commit("one more")
    build(repo.path, db, incremental=False)
    started: list[str] = []
    popen = subprocess.Popen

    def observe(argv, *args, **kwargs):
        started.append(argv[1])
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(ask, "_look", lambda *args: None)  # what is noted for the next question asks for itself
    monkeypatch.setattr(subprocess, "Popen", observe)
    assert ask.up_to_date(db) == RevisionStore(db.parent).database()
    assert started == ["status", "ls-files", "ls-files"]


def _check_revision(repo: GitRepo, db: Path, head: str) -> None:
    current = RevisionStore(db.parent).current()
    assert current and current.sha == head
    manifest = BuildManifest.load(current.path)
    assert manifest and manifest.be_commit_sha == head
    update = json.loads((db.parent / "freshness.jsonl").read_text().splitlines()[-1])
    assert update["rev"] == current.rev
    assert update["sha"] == head
    assert update["commit_time"] == int(repo.git("show", "-s", "--format=%ct", head, "--"))


def _check_published(repo: GitRepo, db: Path, head: str) -> None:
    _check_revision(repo, db, head)
    fresh = db.parent.parent / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)
    assert not any(load_search(db).diff(load_search(fresh)).values())


@pytest.mark.parametrize("during", ["selection", "coupling"])
def test_a_new_head_with_the_same_files_can_change_coupling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str) -> None:
    repo = _project(tmp_path)
    db = tmp_path / "state" / "graph.db"
    build(repo.path, db, incremental=False)
    if during == "coupling":
        repo.write("prices.py", "def total(x):\n    return x + 12\n")
        repo.commit("one change")
    before = repo.head()
    for name in ("app.py", "extra.py"):
        repo.write(name, "# intermediate\n")
    repo.commit("edit two files")
    repo.git("restore", "--source", before, "app.py", "extra.py")
    after = repo.commit("restore both", date="2025-02-01T01:00:00Z")
    assert repo.git("diff", "--name-only", before, after) == ""
    repo.git("update-ref", "HEAD", before, after)

    # Advance HEAD exactly once, just after comparing a saved candidate or reading the staged history.
    module, name = (current, "source_states") if during == "selection" else (coupling, "_parse_git_log")
    read = getattr(module, name)

    def advance(*args, **kwargs):
        result = read(*args, **kwargs)
        monkeypatch.setattr(module, name, read)
        repo.git("update-ref", "HEAD", after, before)
        return result

    monkeypatch.setattr(module, name, advance)
    build(repo.path, db, incremental=True)
    if during == "coupling":
        _check_revision(repo, db, before)
        assert not any(e.type == EdgeType.COUPLED_WITH for e in load(db).iter_edges())
        build(repo.path, db, incremental=True)
    assert any(e.type == EdgeType.COUPLED_WITH for e in load(db).iter_edges())
    _check_published(repo, db, after)
    assert "Nothing changed" in build(repo.path, db, incremental=True)


@pytest.mark.parametrize("mode", ["local", "enrich", "cloud", "no-status"])
@pytest.mark.parametrize(("encoding", "name"), [("utf-8", "total"), ("latin-1", "totäl")])
def test_each_build_publishes_the_history_it_read_when_head_keeps_moving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, encoding: str, name: str
) -> None:
    repo = _project(tmp_path)
    db = tmp_path / "state" / "graph.db"
    read = coupling._parse_git_log
    seen: list[str] = []
    writes: list[Path] = []

    def write_price(version: int) -> None:
        cookie = "# coding: latin-1\n" if encoding == "latin-1" else ""
        (repo.path / "prices.py").write_bytes(f"{cookie}def {name}(x):\n    return x + {version}\n".encode(encoding))

    if encoding == "latin-1":
        write_price(1)
        repo.write("basket.py", f"from prices import {name}\n\ndef due(x):\n    return {name}(x)\n")
        repo.commit("prices in Latin-1")

    def change(*args, **kwargs):
        result = read(*args, **kwargs)
        seen.append(result[0].sha)
        write_price(len(seen) + 1)
        repo.commit("a concurrent edit")
        return result

    def write_once(texts, folder, log):
        writes.append(folder)
        return False

    monkeypatch.delenv("PINECONE_API_KEY", raising=False)
    with monkeypatch.context() as patch:
        if mode == "no-status":
            patch.setattr(cli, "worktree_status", lambda root: None)
        patch.setattr(coupling, "_parse_git_log", change)
        patch.setattr(embeddings, "embeddings_configured", lambda: mode == "cloud")
        patch.setattr(cli, "write_embedding_index", write_once)
        args = ["build", "--repo", str(repo.path), "--db", str(db)]
        for index, flags in enumerate((["--enrich"] if mode == "enrich" else [], ["--incremental"]), 1):
            before = repo.head()
            result = CliRunner().invoke(cli.cli, [*args, *flags], catch_exceptions=False)
            assert result.exit_code == 0, result.output
            assert len(seen) == len(writes) == index
            assert seen[-1] == before != repo.head()
            _check_revision(repo, db, before)
    assert len((db.parent / "freshness.jsonl").read_text().splitlines()) == 2
    build(repo.path, db, incremental=True)
    _check_published(repo, db, repo.head())


def test_a_failed_status_prevents_reuse_but_does_not_diagnose_a_broken_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _project(tmp_path)
    db = tmp_path / "state" / "graph.db"
    build(repo.path, db, incremental=False)
    store = RevisionStore(db.parent)
    previous = store.current()
    run = subprocess.run

    def refuse_status(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "status"]:
            raise subprocess.CalledProcessError(1, cmd)
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", refuse_status)
    assert "Nothing changed" not in build(repo.path, db, incremental=True)
    published = store.current()
    assert published and published != previous
    manifest = BuildManifest.load(published.path)
    assert manifest and manifest.be_commit_sha == repo.head() and manifest.inputs_digest is None


def test_the_scan_observes_ignore_rules_that_changed_after_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _project(tmp_path)
    db = tmp_path / "state" / "graph.db"
    repo.write("tools/AGENTS.md", "This folder contains build tools.\n")
    observed: list[git_head.WorktreeStatus | None] = []
    ignored: set[str] = set()
    get_ignored = scan.Scanner.ignored

    def record_ignored(scanner: scan.Scanner, root: Path) -> set[str]:
        names = get_ignored(scanner, root)
        ignored.update(names)
        return names

    def status(root: Path):
        result = git_head.worktree_status(root)
        observed.append(result)
        if len(observed) == 2:  # inside the lock, before scanning
            repo.write(".git/info/exclude", "tools/\n")
        return result

    monkeypatch.setattr(scan.Scanner, "ignored", record_ignored)
    monkeypatch.setattr(cli, "worktree_status", status)
    build(repo.path, db, incremental=False)
    assert len(observed) == 2 and observed[0] == observed[1]
    current = RevisionStore(db.parent).current()
    assert current
    manifest = BuildManifest.load(current.path)
    assert "tools/" in ignored
    assert manifest and manifest.read_files and "tools/AGENTS.md" not in manifest.read_files
    assert "Nothing changed" in build(repo.path, db, incremental=True)


def test_tagged_paths_and_a_refused_ignored_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = GitRepo(tmp_path / "repo")
    repo.write("? tracked.py", "x = 1\n")
    repo.commit("tracked")
    repo.write("H other.py", "y = 2\n")
    repo.write("dir/file.py", "z = 3\n")
    repo.write(".git/info/exclude", "dir/\n")
    scanner = scan.Scanner()
    assert sorted(scanner.files(repo.path)) == ["? tracked.py", "H other.py"]
    assert scanner.ignored(repo.path) == {"dir/"}

    listing = scan._ls_files

    def refuse(option: str) -> Callable[..., list[str]]:
        def answer(root: Path, *options: str) -> list[str]:
            if option in options:
                raise subprocess.CalledProcessError(1, "git", stderr=f"{option} refused".encode())
            return listing(root, *options)

        return answer

    monkeypatch.setattr(scan, "_ls_files", refuse("--ignored"))
    scanner = scan.Scanner()
    assert sorted(scanner.files(repo.path)) == ["? tracked.py", "H other.py"] and scanner.ignored(repo.path) == set()
    assert "--ignored refused" in caplog.text

    monkeypatch.setattr(scan, "_ls_files", refuse("--cached"))
    scanner = scan.Scanner()
    assert scanner.files(repo.path) == ["? tracked.py"] and scanner.ignored(repo.path) == {"dir/"}
    assert "--cached refused" in caplog.text
