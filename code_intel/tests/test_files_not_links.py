"""What code-intel writes into a repository stays there, also when the repository brought a link. A build, and what lies in
``graphs``: test_revisions.py. The pages of ``docs``: test_module_docs.py."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP

from code_intel.agent import augmentation, grep_hook, grep_index
from code_intel.cli import cli
from code_intel.mcp.tools.synthesize import register_synthesize_tool
from code_intel.review.install import MARKER, install_review_pack, pack_files
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.store import write_feature_doc
from code_intel.tests.test_feature_store import context, result
from code_intel.tests.test_grep_hook import _repo

PACK_FILE = pack_files()[0][1]


def _feature(repo: Path) -> None:
    write_feature_doc(result("# Cart\n", name="Cart"), context(), repo, FeatureIndex(repo))


@pytest.mark.parametrize(
    ("name", "write"),
    [
        (f".claude/{PACK_FILE}.tmp", install_review_pack),
        (".feature_index.json", _feature),
        ("_index.md", _feature),
        ("cart.md", _feature),
    ],
)
def test_a_link_in_the_repository_is_not_written_through(tmp_path, name, write):
    repo, mine = tmp_path / "repo", tmp_path / "mine"
    link = repo / name
    link.parent.mkdir(parents=True)
    mine.write_text("{}")
    link.symlink_to(mine)
    write(repo)
    assert mine.read_text() == "{}"


def _link(repo: Path, where: str, away: Path) -> Path:
    """The state folder of *repo* moved to *away* and linked, or a link to *away* somewhere in it."""
    state = repo / ".code-intel"
    if where == "itself":
        state.mkdir(exist_ok=True)
        state.rename(away)
        state.symlink_to(away, target_is_directory=True)
        return state
    away.mkdir()
    link = state / where
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(away, target_is_directory=True)
    return link


def _all(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("where", ["itself", "review-cache", "graphs/old/more"])
def test_the_reviews_cache_is_read_through_a_link_and_not_written(git_repo, tmp_path, caplog, where):
    repo = git_repo()
    repo.write("a.py", "def f():\n    return 1\n")
    first = repo.commit("one")
    cache = repo.path / ".code-intel" / "review-cache"
    if where == "itself":
        with SnapshotBuilder(repo.path, cache) as builder:
            builder.at(first)
    link = _link(repo.path, where, tmp_path / "away")
    before, said = _all(tmp_path / "away"), []
    repo.write("a.py", "def f():\n    return 2\n")
    with caplog.at_level(logging.WARNING), SnapshotBuilder(repo.path, cache, said.append) as builder:
        if where == "itself":
            assert builder.at(first).graph.node_count and said == [f"Review graph cache hit for {first[:12]}"] and not caplog.text
        assert builder.at(repo.commit("two")).graph.node_count
    assert _all(tmp_path / "away") == before and f"{link} is a link" in caplog.text


@pytest.mark.parametrize("where", ["itself", "graphs/old/more"])
def test_a_hook_leaves_no_mark_where_a_link_leads(tmp_path, monkeypatch, where):
    monkeypatch.setattr(augmentation, "check_staleness", lambda *_args: (True, 3))
    repo, away = tmp_path / "repo", tmp_path / "away"
    repo.mkdir()
    _link(repo, where, away)
    event = {"tool_name": "Grep", "tool_input": {"pattern": "some_name"}}
    assert augmentation.augment_tool_call(event, str(repo)) is None
    for _ in range(2):  # no mark, so it is said each time: silence would pass an old graph off as a new one
        assert "3 commits behind" in augmentation._staleness_banner(str(repo), repo / "graph.db")
    assert not _all(away) and not list((repo / ".code-intel").glob(".[hs]*"))


def _updates_started(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The hook's updates from here on, in whose place something runs that does nothing."""
    started, start = [], subprocess.Popen

    def popen(argv, **options):
        if "code_intel.agent.grep_index" in argv:
            started.append(argv)
            argv = [sys.executable, "-c", "import time; time.sleep(1)"]
        return start(argv, **options)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return started


@pytest.mark.parametrize("where", ["itself", "graphs/old/more", "grep_hook.refreshing"])
def test_the_search_index_is_not_made_where_a_link_leads(tmp_path, monkeypatch, capsys, where):
    started = _updates_started(monkeypatch)
    repo, db = _repo(tmp_path)
    index = Path(grep_index.build_index(db, repo)["index"])
    pickle = db.parent / "graph.pickle"
    os.utime(pickle, (1, 1))  # another graph than the one the index was made from
    link = _link(repo, where, tmp_path / "away")
    before = _all(tmp_path / "away")

    grep = {"tool_name": "Grep", "cwd": str(repo), "tool_input": {"pattern": "fail"}, "tool_response": {"mode": "content", "content": ""}}
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    assert grep_hook.annotate(grep, str(index)) == ("", {"behind": True}) and not started  # nothing old is said, nothing written
    with pytest.raises(SystemExit):
        grep_index.main(["--db", str(db), "--repo", str(repo)])
    assert f"{link} is a link" in capsys.readouterr().err
    for more in ([], ["--dry-run"]):
        res = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--grep-hook", "--no-mcp", *more])
        assert res.exit_code == 1 and f"{link} is a link" in res.output
    res = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--remove", "--no-mcp"])
    assert res.exit_code == 0 and f"{link} is a link" in res.output and index.is_file()
    assert _all(tmp_path / "away") == before and link.is_symlink()


def test_in_a_folder_that_the_user_named_the_hook_asks_its_own_files_only(tmp_path, monkeypatch):
    started = _updates_started(monkeypatch)
    repo, db = _repo(tmp_path)
    mine = tmp_path / "mine"
    db.parent.rename(mine)
    (tmp_path / "graphs-of-mine").symlink_to(mine, target_is_directory=True)
    (mine / "notes").symlink_to(tmp_path)
    index = Path(grep_index.build_index(mine / "graph.db", repo)["index"])
    os.utime(mine / "graph.pickle", (1, 1))
    named = str(tmp_path / "graphs-of-mine" / index.name)
    lock = mine / "grep_hook.refreshing"
    lock.symlink_to(tmp_path / "away")
    monkeypatch.setattr(grep_hook, "WAIT_S", 0)
    assert not grep_hook.bring_up_to_date(grep_hook.Index(named, str(repo)), named) and not started
    lock.unlink()
    assert not grep_hook.bring_up_to_date(grep_hook.Index(named, str(repo)), named)
    assert len(started) == 1 and lock.is_file() and not (tmp_path / "away").exists()


@pytest.mark.parametrize("linked", [".claude", ".claude/skills", f".claude/{Path(PACK_FILE).parent}"])
def test_the_review_pack_does_not_go_where_a_linked_folder_leads(tmp_path, linked):
    repo, away, inside = tmp_path / "repo", tmp_path / "away", tmp_path / "repo/kept"
    for folder in (away, inside):
        folder.mkdir(parents=True)
    link = repo / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(away, target_is_directory=True)
    ours = away / Path(PACK_FILE).relative_to(Path(linked).relative_to(".claude"))
    ours.parent.mkdir(parents=True, exist_ok=True)
    ours.write_text(MARKER)
    for more in ([], ["--dry-run"], ["--remove"]):
        res = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--review", *more])
        assert res.exit_code == 2 and "leads out of the repository" in res.output and str(away) in res.output
    assert [p for p in away.rglob("*") if p.is_file()] == [ours] and ours.read_text() == MARKER
    assert not (repo / ".mcp.json").exists()  # nothing of the setup is done by half
    link.unlink()
    link.symlink_to(inside, target_is_directory=True)  # a link that stays in the repository is the user's own order
    assert {c.action for c in install_review_pack(repo)} == {"write"} and any(p.is_file() for p in inside.rglob("*"))


@pytest.mark.parametrize("linked", ["docs", "docs/features"])
def test_feature_docs_do_not_go_where_a_linked_folder_leads(tmp_path, monkeypatch, linked):
    repo, away = tmp_path / "repo", tmp_path / "away"
    (away / "features").mkdir(parents=True)
    doc = "---\nslug: cart\ntitle: Cart\n---\n# Cart\n"
    for folder in (away, away / "features"):
        (folder / "cart.md").write_text(doc)
        (folder / "_index.md").write_text("mine")
    link = repo / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(away, target_is_directory=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "none")
    for command in (["backfill-features"], ["synthesize", "--recent"]):
        res = CliRunner().invoke(cli, command)
        assert res.exit_code == 1 and "leads out of the repository" in res.output
    server = FastMCP("test")
    register_synthesize_tool(server, None)  # pyright: ignore[reportArgumentType]  # it answers before it asks the graph
    told = asyncio.run(server.call_tool("synthesize_feature_tool", {"scope": "recent"}))
    assert "leads out of the repository" in str(told)
    assert {(folder / "_index.md").read_text() for folder in (away, away / "features")} == {"mine"}
    named = CliRunner().invoke(cli, ["backfill-features", "--docs-dir", str(away)])  # the user says so
    assert named.exit_code == 0 and "[Cart]" in (away / "_index.md").read_text()
