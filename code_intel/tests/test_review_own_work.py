"""A review without a range covers all that a pull request of this branch would hold, and says what it compared."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.gitref import target_branch
from code_intel.tests.test_review_issues import _codex_and_claude


@pytest.fixture
def clone(git_repo, tmp_path):
    """A clone whose remote calls its default branch "trunk", with a branch of our own: one commit, then more work. The
    remote has gone on since."""
    origin = git_repo("origin")
    origin.git("branch", "-M", "trunk")
    origin.write("shop.py", "def price(item):\n    return item.price\n")
    origin.commit("start")
    repo = git_repo("work")
    repo.git("remote", "add", "origin", str(origin.path))
    repo.git("fetch", "-q", "origin")
    repo.git("remote", "set-head", "origin", "trunk")
    repo.git("switch", "-q", "-C", "ours", "--no-track", "origin/trunk")
    repo.write("committed.py", "A = 1\n")
    repo.commit("ours")
    repo.write("staged.py", "B = 1\n")
    repo.git("add", "staged.py")
    repo.write("shop.py", "def price(item):\n    return item.price or 0\n")
    repo.write("new.py", "C = 1\n")
    origin.write("theirs.py", "D = 1\n")
    origin.commit("theirs")
    repo.git("fetch", "-q", "origin")
    return repo


ALONE = " (that work alone: code-intel review HEAD)"
WHOLE = "The whole branch against origin/trunk: {}; --base origin/trunk, or --pr NUMBER, which asks GitHub"
ALL = ["committed.py", "new.py", "shop.py", "staged.py"]


def reviewed(repo, *args: str) -> tuple[list[str], str]:
    """(the files under review, what the review says it compared)."""
    command = ["review", "--repo", str(repo.path), "--no-model", *args]
    ran = CliRunner().invoke(cli, [*command, "--format", "json"])
    data = json.loads(ran.stdout)
    assert ran.stderr.startswith(f"Note: reviewing {data['compared']}\n") == bool(data["compared"])  # said before any work
    first = CliRunner().invoke(cli, command).stdout.splitlines()[0]
    assert first.startswith(f"code-intel review: {data['compared']}    " if data["compared"] else "code-intel review HEAD (")
    return sorted(f["path"] for f in data["files"]), data["compared"]


def test_it_holds_the_commits_the_staged_the_unstaged_and_the_new_and_nothing_of_theirs(clone):
    assert reviewed(clone) == (ALL, "what this branch adds to origin/trunk: 1 commit and any uncommitted work" + ALONE)
    assert reviewed(clone, "HEAD") == (["new.py", "shop.py", "staged.py"], "")


def test_when_all_is_committed_there_is_still_all_to_review(clone):
    clone.commit("the rest")
    assert reviewed(clone) == (ALL, "what this branch adds to origin/trunk: 2 commits and any uncommitted work" + ALONE)


@pytest.mark.parametrize("named", [(), ("--base", "origin/trunk")], ids=["", "with --base"])
def test_codex_is_asked_about_all_of_it_and_builds_no_graph(clone, monkeypatch, named):
    calls = []
    _codex_and_claude(monkeypatch, calls)
    monkeypatch.setattr("code_intel.review.snapshot.build_graph", lambda *_a, **_kw: pytest.fail("a graph was built"))
    ran = CliRunner().invoke(cli, ["review", "--repo", str(clone.path), "--backend", "codex", *named])
    assert ran.exit_code == 0, ran.stderr
    [call] = calls
    assert all(f"+++ b/{name}\n" in call["prompt"] for name in ALL) and "theirs.py" not in call["prompt"]


def test_a_pushed_branch_is_not_compared_with_its_own_copy(clone):
    clone.git("push", "-q", "-u", "origin", "HEAD:refs/heads/ours")
    assert target_branch(clone.path) == "origin/trunk" and reviewed(clone)[0] == ALL


def test_a_branch_that_follows_another_of_the_remote_is_compared_with_that_whoever_pushed_it(clone):
    clone.git("push", "-q", "origin", "HEAD:refs/heads/develop")
    clone.git("switch", "-q", "-c", "feature", "--track", "origin/develop")
    clone.write("feature.py", "F = 1\n")
    clone.git("add", "feature.py")
    clone.git("commit", "-qm", "feature", "--", "feature.py")
    files, compared = reviewed(clone)
    assert "feature.py" in files and "committed.py" not in files
    assert compared == f"what this branch adds to origin/develop: 1 commit and any uncommitted work{ALONE}. {WHOLE.format('2 commits')}"
    assert "committed.py" in reviewed(clone, "--base", "origin/trunk")[0]


@pytest.mark.parametrize("noted", [True, False], ids=["", "by an older git"])
def test_a_branch_pushed_to_a_fork_is_compared_with_the_original(clone, git_repo, noted):
    """The fork's default branch is older: against it, the work of others would look like ours. An older git notes the
    default branch of the remote that was cloned, not of one that was added."""
    clone.git("remote", "rename", "origin", "source")
    clone.git("remote", "add", "origin", str(git_repo("fork").path))
    clone.git("push", "-q", "origin", "source/trunk~1:refs/heads/trunk")
    clone.git("remote", "set-head", "origin", "trunk")
    clone.git("switch", "-q", "-c", "feature", "--no-track", "source/trunk")
    clone.write("feature.py", "F = 1\n")
    clone.git("add", "feature.py")
    clone.git("commit", "-qm", "feature", "--", "feature.py")
    clone.git("push", "-q", "-u", "origin", "feature")
    if not noted:
        clone.git("remote", "set-head", "source", "--delete")
    files, compared = reviewed(clone)
    assert target_branch(clone.path) == "source/trunk" and "feature.py" in files and "theirs.py" not in files
    assert compared.endswith(WHOLE.format("2 commits"))  # git does not say which of the two it goes to


def test_a_branch_pushed_to_the_default_branch_of_a_second_remote_is_told_of_the_first(clone, git_repo):
    """As for a server that runs what is pushed to it: against that copy, nothing of ours is left."""
    clone.git("remote", "add", "live", str(git_repo("live").path))
    clone.git("push", "-q", "live", "ours:refs/heads/trunk")
    assert reviewed(clone)[1] == f"what this branch adds to live/trunk: 0 commits and any uncommitted work. {WHOLE.format('1 commit')}"
    assert reviewed(clone, "--base", "origin/trunk")[0] == ALL


def test_a_branch_on_top_of_another_one_is_compared_with_that(clone):
    clone.git("commit", "-qam", "ours too")
    clone.git("switch", "-q", "-c", "on-top", "--track", "ours")
    clone.write("top.py", "E = 1\n")
    clone.commit("top")
    assert reviewed(clone) == (
        ["new.py", "top.py"],
        f"what this branch adds to ours: 1 commit and any uncommitted work{ALONE}. {WHOLE.format('3 commits')}",
    )


def test_what_gh_was_told_comes_first(clone):
    clone.git("push", "-q", "origin", "origin/trunk:refs/heads/release")
    clone.git("fetch", "-q", "origin")
    clone.git("config", "branch.ours.gh-merge-base", "release")
    assert target_branch(clone.path) == "origin/release"


@pytest.mark.parametrize("remote", [True, False], ids=["a remote that was added", "no remote"])
@pytest.mark.parametrize("first", ["main", "master"])
def test_a_default_branch_that_git_has_not_noted_is_known_by_the_name_git_gives_a_first_one(git_repo, tmp_path, remote, first):
    """``git remote add`` and ``git push`` note none; so on a new project."""
    repo = git_repo("new")
    repo.git("branch", "-M", first)
    repo.write("shop.py", "A = 1\n")
    repo.commit("start")
    if remote:
        repo.git("init", "-q", "--bare", str(tmp_path / "hub.git"))
        repo.git("remote", "add", "origin", str(tmp_path / "hub.git"))
        repo.git("push", "-q", "-u", "origin", first)
    repo.git("switch", "-q", "-c", "ours")
    repo.write("ours.py", "B = 1\n")
    repo.commit("ours")
    target = f"origin/{first}" if remote else first
    assert reviewed(repo) == (["ours.py"], f"what this branch adds to {target}: 1 commit and any uncommitted work{ALONE}")


def test_where_git_knows_no_target_it_says_so_and_takes_the_uncommitted_work(clone):
    clone.git("remote", "remove", "origin")
    files, compared = reviewed(clone)
    assert files == ["new.py", "shop.py", "staged.py"]
    assert compared.startswith("uncommitted work against HEAD (git knows no branch this one goes to") and "--base" in compared
    clone.git("branch", "elsewhere", "HEAD~1")
    assert reviewed(clone, "--base", "elsewhere") == (ALL, "what this branch adds to elsewhere: 1 commit and any uncommitted work" + ALONE)


def test_a_base_and_a_range_do_not_go_together(clone):
    res = CliRunner().invoke(cli, ["review", "--repo", str(clone.path), "HEAD", "--base", "ours", "--no-model"])
    assert res.exit_code == 2 and "--base" in res.output
    res = CliRunner().invoke(cli, ["review", "--repo", str(clone.path), "--base", "nowhere", "--no-model"])
    assert res.exit_code == 2 and "nowhere" in res.output
