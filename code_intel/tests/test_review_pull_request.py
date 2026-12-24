"""``code-intel review --pr N`` reviews a pull request as it was pushed, with what its author says of it."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.intent.pull_requests import PullRequest
from code_intel.review.pull_request import PushedChange, _remote_of
from code_intel.tests.test_review_issues import _codex_and_claude


@pytest.fixture
def clone(git_repo, tmp_path, monkeypatch):
    """A clone made before pull request 7 was opened, with work of its own, and a ``gh`` that knows that one alone. The
    branch it goes to has gone on since the pull request left it."""
    origin = git_repo("shop")
    origin.git("branch", "-M", "trunk")
    origin.write("shop.py", "def price(item):\n    return item.price\n")
    left = origin.commit("start")
    repo = git_repo("work")
    repo.git("remote", "add", "fork", "https://example.com/someone/shop.git")
    repo.git("remote", "add", "upstream", str(origin.path))
    repo.git("fetch", "-q", "upstream")
    repo.git("switch", "-q", "-C", "ours", "--no-track", "upstream/trunk")
    repo.write("mine.py", "A = 1\n")
    origin.git("switch", "-q", "-c", "cheaper")
    origin.write("shop.py", "def price(item):\n    return item.price or 0\n")
    head = origin.commit("Count a missing price as zero")
    origin.git("update-ref", "refs/pull/7/head", head)
    origin.git("switch", "-q", "trunk")
    origin.write("theirs.py", "D = 1\n")
    base = origin.commit("theirs")
    pr = {
        "number": 7,
        "title": "Cheaper items",
        "body": "A missing price no longer raises, as `test_nowhere` shows.",
        "url": f"https://github.com/{origin.path.parent.name}/{origin.path.name}/pull/7",
        "baseRefName": "trunk",
        "baseRefOid": base,
        "headRefOid": head,
    }
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "answer.json").write_text(json.dumps(pr))
    (tools / "left.txt").write_text(f"{left}\n")
    gh = tools / "gh"
    compared = f"repos/{origin.path.parent.name}/{origin.path.name}/compare/{base}...{head}?per_page=1"
    gh.write_text(f'''#!/bin/sh
[ "$1 $3" = "pr 7" ] && exec cat "{tools}/answer.json"
[ "$1 $3 $4" = "api github.com {compared}" ] && exec cat "{tools}/left.txt"
echo "no pull requests found for $3" >&2
exit 1
''')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    return repo


def state(repo) -> list[str]:
    asked = (["status", "--porcelain"], ["for-each-ref"], ["symbolic-ref", "HEAD"], ["stash", "list"])
    held = [subprocess.run(["git", *a], cwd=repo.path, capture_output=True, text=True, check=True).stdout for a in asked]
    return [*held, str((repo.path / ".git/FETCH_HEAD").read_text())]


def test_it_is_reviewed_as_it_was_pushed_and_nothing_here_changes(clone):
    before = state(clone)
    res = CliRunner().invoke(cli, ["review", "--pr", "7", "--repo", str(clone.path), "--no-model", "--no-cache", "--format", "json"])
    data = json.loads(res.stdout)
    assert [f["path"] for f in data["files"]] == ["shop.py"]
    called = f"pull request #7 at {data['head']['sha'][:8]} into trunk: Cheaper items"
    assert data["compared"] == called
    assert "fetching the commits of pull request #7 from upstream" in res.stderr
    assert state(clone) == before
    res = CliRunner().invoke(cli, ["review", "--pr", "7", "--repo", str(clone.path), "--no-model", "--no-cache"])
    assert res.stdout.startswith(f"code-intel review: {called}    1 file(s)")
    assert "fetching" not in res.stderr  # they are here now


def test_a_shallow_clone_starts_where_github_says_that_it_left(clone):
    """By itself, git takes an older commit there when a side branch was merged since. Here it would find none."""
    answer = Path(os.environ["PATH"].split(os.pathsep)[0]) / "left.txt"
    clone.git("switch", "-q", "--orphan", "elsewhere")
    clone.write("shop.py", "def price(item):\n    return 0\n")
    said = clone.commit("no parent, as at the end of a shallow clone")
    answer.write_text(f"{said}\n")
    res = CliRunner().invoke(cli, ["review", "--pr", "7", "--repo", str(clone.path), "--no-model", "--no-cache", "--format", "json"])
    assert json.loads(res.stdout)["base"]["sha"] == said


def test_a_title_sends_nothing_to_the_terminal(clone, monkeypatch):
    answer = Path(os.environ["PATH"].split(os.pathsep)[0]) / "answer.json"
    answer.write_text(answer.read_text().replace("Cheaper items", "Cheaper\\u001b[2J items"))
    res = CliRunner().invoke(cli, ["review", "--pr", "7", "--repo", str(clone.path), "--no-model", "--no-cache"])
    assert res.exit_code == 0 and "Cheaper\\x1b[2J items" in res.stdout and "\x1b" not in res.stdout + res.stderr


def test_the_remote_on_the_same_host_is_asked_first(clone):
    clone.git("remote", "add", "a-mirror", "git@gitlab.com:octo/shop.git")
    clone.git("remote", "add", "by-ssh", "git@github.com:Octo/shop.git")
    assert _remote_of(clone.path, "https://github.com/octo/shop") == "by-ssh"
    clone.git("remote", "set-url", "by-ssh", "work-account:octo/shop.git")  # a host of ~/.ssh/config
    clone.git("remote", "remove", "a-mirror")
    assert _remote_of(clone.path, "https://github.com/octo/shop") == "by-ssh"
    assert _remote_of(clone.path, "https://github.com/octo/other") == "https://github.com/octo/other"


def test_codex_is_asked_about_it_alone_and_builds_no_graph(clone, monkeypatch):
    calls = []
    _codex_and_claude(monkeypatch, calls)
    monkeypatch.setattr("code_intel.review.snapshot.build_graph", lambda *_a, **_kw: pytest.fail("a graph was built"))
    one = PullRequest(7, "Cheaper items", "A missing price is zero.", "HEAD")
    monkeypatch.setattr("code_intel.review.pull_request.pull_request", lambda *_a: PushedChange("HEAD~1", "HEAD", "pull request #7", one))
    clone.write("shop.py", "def price(item):\n    return item.price or 0\n")
    clone.git("commit", "-qam", "ours")
    res = CliRunner().invoke(cli, ["review", "--pr", "7", "--repo", str(clone.path), "--backend", "codex"])
    assert res.exit_code == 0, res.stderr
    search, of_the_author = (call["prompt"] for call in calls)
    assert "+    return item.price or 0" in search and "mine.py" not in search
    assert "A missing price is zero." in of_the_author and "A missing price is zero." not in search


def test_its_description_is_checked_against_the_change(clone, tmp_path):
    def told(*args: str) -> str:
        command = ["review", "--pr", "7", "--repo", str(clone.path), "--no-model", "--no-cache", "--format", "json", *args]
        return json.dumps(json.loads(CliRunner().invoke(cli, command, catch_exceptions=False).stdout)["findings"])

    assert "test_nowhere" in told()
    (tmp_path / "about.md").write_text("Another text.\n")
    assert "test_nowhere" not in told("--description", str(tmp_path / "about.md"))
    assert "test_nowhere" not in told("--no-description")


def test_what_stands_in_the_way_is_said(clone, monkeypatch):
    def error(*args: str) -> str:
        res = CliRunner().invoke(cli, ["review", "--repo", str(clone.path), "--no-model", *args])
        assert res.exit_code == 2 and not res.stdout
        return res.stderr

    assert "Error: gh could not read pull request #8: no pull requests found for 8" in error("--pr", "8")
    assert "give it without RANGE and --base" in error("--pr", "7", "HEAD")
    assert "give it without RANGE and --base" in error("--pr", "7", "--base", "trunk")
    only_git = clone.path.parent / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip())
    monkeypatch.setenv("PATH", str(only_git))
    assert "there is no `gh` here" in error("--pr", "7")
